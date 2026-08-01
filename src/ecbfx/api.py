"""
ecbfx.api
==========
Low-level ECB SDMX data fetcher and parser.

Public functions have no side effects beyond outbound HTTP requests and
logging on the "ecbfx.api" logger. A NullHandler is installed, so nothing is
written anywhere unless the embedding application configures logging.
"""

from __future__ import annotations

import csv
import logging
import random
import re
import time
from collections import defaultdict
from datetime import date, timedelta
from io import StringIO
from math import floor, log10
from typing import Dict, List, Optional, Tuple

import requests

logger = logging.getLogger(__name__)
# A library must not configure logging on behalf of its embedder. Without a
# NullHandler, logger.warning() falls through to logging.lastResort and prints
# to the stderr of any application that has not set up handlers of its own.
logger.addHandler(logging.NullHandler())

__all__ = [
    "ECBError",
    "validate_currency",
    "fetch_ecb_raw",
    "parse_ecb_csv",
    "resolve_rate",
    "fetch_rates",
    "fetch_rates_for_pairs",
    "fetch_latest",
]

# The widest gap between two consecutive ECB publication days. Derived from the
# TARGET closing days (1 Jan, Good Friday, Easter Monday, 1 May, 25–26 Dec): the
# worst case is Thursday publishes, Good Friday and Easter Monday close, Tuesday
# publishes — 5 calendar days. Christmas with 25 Dec on a Thursday gives the same.
#
# This is exact, not padded: one additional closing day and resolve_rate would
# start raising where it used to gap-fill. That is deliberate — an unexpected gap
# should surface rather than silently resolve to a staler rate — but it means
# widening the value is a behaviour change, not a tuning tweak.
MAX_GAP_DAYS             = 5
RETRIES                  = 3
BASE_URL                 = "https://data-api.ecb.europa.eu/service/data"
# Log a warning when fetch_rates_for_pairs spans more than this many days — the
# full range is still fetched in one call, so two transactions years apart pull
# everything in between.
#
# 365 is simply "about a year": a human-meaningful threshold for "this span is
# wider than you probably intended", not a measured limit. A year of daily rates
# is only ~260 rows, so the trigger is about surprise, not payload size.
SPARSE_WARNING_THRESHOLD = 365

# Identify the client to the ECB — a courtesy that also reduces throttling risk.
# Resolved here rather than imported from ecbfx/__init__.py, which imports this
# module: taking __version__ from there would be a circular import.
try:
    from importlib.metadata import version as _pkg_version
    USER_AGENT = f"ecbfx/{_pkg_version('ecbfx')}"
except Exception:
    USER_AGENT = "ecbfx/unknown"


class ECBError(RuntimeError):
    """Raised for any ECB API or data error."""


# ── Validation ─────────────────────────────────────────────────────────────────

_CCY_RE = re.compile(r"[A-Z]{3}")

def validate_currency(currency: str) -> str:
    """
    Normalise and validate a currency code.
    Accepts exactly three ASCII letters — every ISO 4217 code is three letters,
    and the previous 2–4 range let through `US`, `AB`, `USDD` and `EURR`, none
    of which the ECB can serve.
    Raises ECBError for anything that would corrupt the ECB URL.

    Uses re.fullmatch (not re.match) so a trailing newline such as
    "USD\\n" is correctly rejected — re.match with a $ anchor silently
    accepts strings ending with a newline due to Python's $ semantics.
    """
    # Strip only horizontal whitespace (spaces). Do NOT strip newlines —
    # "USD\n" must be rejected, and .strip() would remove \n before fullmatch.
    ccy = currency.strip(" ").upper()
    if not _CCY_RE.fullmatch(ccy):
        raise ECBError(
            f"Invalid currency code {currency!r}. "
            "Expected a 3-letter ISO 4217 code, e.g. USD, GBP, CHF."
        )
    return ccy

# Keep the private alias so any external code that used _validate_currency
# still works — will be removed in 0.3.0.
_validate_currency = validate_currency


# ── HTTP ───────────────────────────────────────────────────────────────────────

def fetch_ecb_raw(
    currency: str,
    start: date,
    end: date,
    timeout: int = 30,
    session: Optional[requests.Session] = None,
) -> str:
    """
    Fetch raw CSV text from the ECB SDMX API.

    Parameters
    ----------
    currency : ISO 4217 currency code
    start    : start of date range
    end      : end of date range
    timeout  : HTTP request timeout in seconds (default 30)
    session  : optional requests.Session for connection reuse.
               If None, a one-off request is made.
    """
    currency = validate_currency(currency)
    url = (
        f"{BASE_URL}/EXR/D.{currency}.EUR.SP00.A"
        f"?startPeriod={start.isoformat()}&endPeriod={end.isoformat()}&format=csvdata"
    )
    get = (session.get if session is not None else requests.get)
    last_err: Exception | None = None

    for attempt in range(1, RETRIES + 1):
        try:
            logger.debug("Fetching %s attempt %d/%d: %s", currency, attempt, RETRIES, url)
            resp = get(url, timeout=timeout,
                       headers={"Accept": "text/csv", "User-Agent": USER_AGENT})
            resp.raise_for_status()
            # Guard against the ECB returning an HTML error page instead of CSV.
            # Primary check: Content-Type header. Secondary check: response body
            # starts with HTML tags — catches misconfigured servers that send
            # text/html content with a non-HTML Content-Type header.
            content_type = resp.headers.get("Content-Type", "")
            body_start   = resp.text.lstrip()[:15].lower()
            if "html" in content_type.lower() or body_start.startswith(("<html", "<!doctype")):
                # Retryable. An HTML body with 200 OK is a gateway or maintenance
                # page, which is transient — so record it and fall through to the
                # backoff path rather than raising. Raising here (as this used to)
                # escaped both handlers below, so the message promising the API
                # "may be temporarily unavailable" was never followed by a retry.
                last_err = ECBError(
                    f"ECB returned an HTML response instead of CSV for {currency}"
                )
            else:
                logger.debug("Fetched %s: %d bytes", currency, len(resp.text))
                return resp.text
        except requests.exceptions.HTTPError as exc:
            # Do not retry client errors (4xx) — they won't recover on retry.
            if exc.response is not None and exc.response.status_code < 500:
                raise ECBError(
                    f"ECB returned {exc.response.status_code} for {currency}. "
                    "Check the currency code is valid (e.g. USD, GBP, CHF)."
                ) from exc
            last_err = exc
        except requests.RequestException as exc:
            # Network errors, timeouts, 5xx — all worth retrying
            last_err = exc

        if attempt < RETRIES:
            # Exponential backoff with jitter — avoids thundering herd on retry storms
            wait = min(2 ** attempt + random.uniform(0, 1), 30)
            logger.warning(
                "ECB fetch for %s failed (attempt %d/%d): %s — retrying in %.1fs",
                currency, attempt, RETRIES, last_err.__class__.__name__, wait,
            )
            time.sleep(wait)

    raise ECBError(
        f"ECB fetch failed for {currency} after {RETRIES} attempts: {last_err}\n"
        "Check your internet connection or verify the currency code."
    )


# ── Parsing ────────────────────────────────────────────────────────────────────

def parse_ecb_csv(text: str, currency: str) -> Dict[date, float]:
    """
    Parse ECB SDMX CSV response.
    Returns {date: indirect_rate} where indirect_rate = foreign units per 1 EUR
    (ECB native format — no inversion applied here).
    """
    try:
        reader = csv.DictReader(StringIO(text))
        rows   = list(reader)
    except Exception as exc:
        raise ECBError(f"Failed to parse ECB response for {currency}: {exc}") from exc

    # Normalise header names — ECB occasionally adds whitespace;
    # guard against None values that csv.DictReader can produce for missing fields.
    # The BOM is stripped before whitespace because str.strip() does not remove
    # U+FEFF: a BOM'd response would otherwise leave the first header as
    # "\ufeffKEY" and, when TIME_PERIOD is the leading column, fail the
    # structure check below on a payload that is perfectly valid.
    rows = [
        {k.lstrip("\ufeff").strip(): (v.strip() if v is not None else "")
         for k, v in row.items()}
        for row in rows
    ]

    if not rows or "TIME_PERIOD" not in rows[0] or "OBS_VALUE" not in rows[0]:
        raise ECBError(
            f"Unexpected ECB response structure for {currency}. "
            f"Got columns: {list(rows[0].keys()) if rows else '(empty)'}"
        )

    result: Dict[date, float] = {}
    for row in rows:
        try:
            d    = date.fromisoformat(row["TIME_PERIOD"])
            rate = float(row["OBS_VALUE"])
            if rate > 0:
                result[d] = rate  # keep full float precision; rounding done at output
            else:
                # Mirror the malformed-row branch below — never drop a row silently.
                logger.warning(
                    "Skipped non-positive ECB rate (currency=%s, date=%s): %r",
                    currency, d, rate,
                )
        except (ValueError, KeyError) as exc:
            logger.warning("Skipped malformed ECB row (currency=%s): %s", currency, exc)
            continue  # skip malformed rows

    if not result:
        raise ECBError(
            f"No valid rate data returned for {currency}. "
            "The currency may not be available from ECB, or the date range "
            "may fall entirely on non-trading days."
        )

    return result


# ── Gap filling ────────────────────────────────────────────────────────────────

def resolve_rate(daily: Dict[date, float], target: date,
                 currency: str, gap_fill: bool = True) -> float:
    """
    Return the rate for target date.

    gap_fill=True  (default): Last Observation Carried Forward. Falls back to
                              the most recent trading day *strictly before*
                              target, provided it is within MAX_GAP_DAYS
                              calendar days — this covers weekends and public
                              holidays. A later date is never used, even when
                              it is closer: doing so would leak information
                              that did not exist on the target date
                              (look-ahead bias). Because only prior dates are
                              considered, no two candidates can be equidistant
                              and there is no tie to break.
    gap_fill=False (strict):  raises ECBError if target has no exact match.

    Raises ECBError if `daily` is empty, if no trading day precedes target, or
    if the closest preceding trading day is more than MAX_GAP_DAYS away.
    """
    if not daily:
        raise ECBError(
            f"No rate data available for {currency}. "
            "The date range may fall entirely outside ECB published data."
        )

    if target in daily:
        return daily[target]

    if not gap_fill:
        nearby = ", ".join(
            str(d) for d in sorted(daily) if abs((d - target).days) <= 3
        )
        raise ECBError(
            f"No ECB rate for {target} ({currency}) and --no-gap-fill is set. "
            f"This date may be a weekend or public holiday. "
            f"Available dates nearby: {nearby or 'none'}"
        )

    # Last Observation Carried Forward (LOCF) — standard financial convention.
    # For any missing date (weekend, holiday), use the most recent prior
    # trading day. Never use a future rate — doing so would introduce
    # look-ahead bias (e.g. a Monday holiday should use Friday, not Tuesday).
    prior = [d for d in daily if d < target]
    if prior:
        closest = max(prior)          # most recent trading day before target
    else:
        # No prior data — target is before the earliest available date.
        # Falling forward would introduce look-ahead bias, so raise explicitly.
        raise ECBError(
            f"No ECB rate available for {currency} on or before {target}. "
            f"Earliest data available: {min(daily.keys())}. "
            "Consider widening the date range."
        )

    # No abs() — `closest` is drawn from dates strictly before `target`, so the
    # difference is always positive.
    gap = (target - closest).days

    if gap > MAX_GAP_DAYS:
        raise ECBError(
            f"No ECB rate within {MAX_GAP_DAYS} calendar days of {target} for "
            f"{currency}. Closest available: {closest} ({gap} calendar days earlier)."
        )

    logger.debug("Gap-filled %s %s → %s (%d calendar day(s))",
                 currency, target, closest, gap)
    return daily[closest]


# ── Output conversion ──────────────────────────────────────────────────────────

def _apply_convention(indirect: float, direct: bool, decimals: int) -> float:
    """
    Round a stored rate for output, inverting it first when `direct` is set.

    This is the only place rounding and inversion happen — rates are held at
    full float precision everywhere else (see parse_ecb_csv and resolve_rate).
    Both fetch_rates and fetch_rates_for_pairs route through here so the two
    cannot drift apart.

    When inverting, `decimals` is a floor on *significant digits* rather than a
    literal count of decimal places. A plain round(1 / 1502.5, 4) yields 0.0007,
    a 5.2% error, because a direct KRW rate has no significant digits above the
    fourth decimal place at all. Extending the precision by the magnitude of the
    indirect rate keeps exactly `decimals` significant digits.

    Rates below 10 are unaffected: floor(log10(indirect)) is 0 there, so the
    output is identical to the unextended form.
    """
    if not direct:
        return round(indirect, decimals)
    # decimals=0 is an explicit request for an integer, which outranks
    # preserving precision — leave that case unextended.
    extra = 0 if decimals == 0 else max(0, floor(log10(indirect)))
    return round(1 / indirect, decimals + extra)


# ── High-level ─────────────────────────────────────────────────────────────────

def fetch_rates(
    currencies: List[str],
    start: date,
    end: date,
    direct: bool = False,
    decimals: int = 4,
    gap_fill: bool = True,
    session: Optional[requests.Session] = None,
    timeout: int = 30,
) -> List[Dict]:
    """
    Fetch rates for all currencies over [start, end].

    Parameters
    ----------
    currencies : list of ISO 4217 codes, e.g. ["USD", "GBP"]
    start, end : inclusive date range
    direct     : if True, return EUR per 1 foreign unit (inverted);
                 if False (default), return foreign units per 1 EUR (ECB native)
    decimals   : decimal places to round the output rate to (default 4).
                 With direct=True this is a floor on *significant* digits, not
                 a literal decimal count: precision is extended by the magnitude
                 of the ECB rate, so an inverted high-ratio rate (JPY, HUF, KRW)
                 keeps `decimals` significant digits instead of collapsing.
                 decimals=0 disables the extension. Rates below 10 are
                 unaffected either way.
    gap_fill   : if False, raise ECBError on weekends/holidays instead of
                 substituting the nearest available rate
    timeout    : HTTP request timeout in seconds, forwarded to fetch_ecb_raw
                 (default 30)

    Returns
    -------
    List of dicts: {date, currency, rate, convention}
    convention is "EUR/CCY" (direct) or "CCY/EUR" (indirect).

    **Sorted by (date, currency)** — not by the order `currencies` was given in.
    fetch_rates_for_pairs differs here: it preserves input order. Duplicate
    currencies are collapsed, so ["USD", "usd"] yields one row per date.

    Raises ECBError if start is after end — checked before any HTTP request,
    because an inverted range otherwise burns a fetch and then returns an empty
    list, which reads as "no data for this range" rather than "bad arguments".

    **All-or-nothing across currencies.** Currency codes are format-checked up
    front, so a malformed one costs no HTTP request at all. Availability cannot
    be checked without asking, so a well-formed code the ECB will not serve is
    discovered mid-loop: ECBError propagates immediately and any rows already
    fetched are discarded. Currencies listed after the failure are never
    requested, which makes the cost of a failed call depend on argument order.

    This is deliberate, and matches fetch_latest: returning partial results
    would hand callers a quietly incomplete dataset, which for rates feeding a
    ledger is worse than an error. Callers wanting per-currency isolation should
    call fetch_rates once per currency and handle each ECBError themselves.
    """
    if start > end:
        raise ECBError(
            f"Invalid date range: start {start} is after end {end}."
        )

    results = []

    # Deduplicate after normalising, so ["usd", " USD "] is one currency and one
    # HTTP call. dict preserves insertion order, so first-seen order is kept —
    # it only affects fetch order, since the output is sorted before returning.
    # fetch_rates_for_pairs has always deduplicated; the two now agree.
    unique_currencies = list(dict.fromkeys(
        validate_currency(c) for c in currencies
    ))

    for currency in unique_currencies:

        if currency == "EUR":
            d = start
            while d <= end:
                results.append({
                    "date":       str(d),
                    "currency":   "EUR",
                    "rate":       round(1.0, decimals),
                    "convention": "EUR/EUR",
                })
                d += timedelta(days=1)
            continue

        # Fetch slightly before `start` so that LOCF always has a prior
        # trading day available for the first date in the requested range.
        # Without this, a range starting on a public holiday (e.g. Jan 1)
        # would raise because there is no prior data within the window.
        # The extra days are used only for gap-filling — output still covers
        # exactly start → end.
        ecb_start = start - timedelta(days=MAX_GAP_DAYS)
        raw_text  = fetch_ecb_raw(currency, ecb_start, end,
                                  timeout=timeout, session=session)
        daily     = parse_ecb_csv(raw_text, currency)
        col_label = f"EUR/{currency}" if direct else f"{currency}/EUR"

        # Iterate every calendar day in the requested range and resolve each
        # date individually — this fills weekends and public holidays with the
        # nearest available trading-day rate (via resolve_rate), unless
        # gap_fill=False in which case an error is raised for missing dates.
        d = start
        while d <= end:
            indirect_rate = resolve_rate(daily, d, currency, gap_fill=gap_fill)
            rate = _apply_convention(indirect_rate, direct, decimals)
            results.append({
                "date":       str(d),
                "currency":   currency,
                "rate":       rate,
                "convention": col_label,
            })
            d += timedelta(days=1)

    # Sort by date then currency for consistent, predictable output
    return sorted(results, key=lambda r: (r["date"], r["currency"]))


def fetch_latest(
    currencies: List[str],
    direct: bool = False,
    decimals: int = 4,
    lookback_days: int = 14,
    session: Optional[requests.Session] = None,
    timeout: int = 30,
    _today: Optional[date] = None,
) -> List[Dict]:
    """
    Return the most recent available ECB rate for each currency.

    Fetches the past `lookback_days` calendar days and returns only the row
    with the latest date. The widest gap between ECB publication days is 5
    calendar days (see MAX_GAP_DAYS), so the 14-day default clears it with room
    to spare even when a request lands mid-holiday.

    With direct=True, `decimals` is a floor on significant digits rather than a
    literal decimal count — see _apply_convention.

    _today is an optional override for the current date, used in tests to
    avoid depending on the real system clock.
    """
    today = _today if _today is not None else date.today()
    start = today - timedelta(days=lookback_days)
    rows  = fetch_rates(currencies, start, today,
                        direct=direct, decimals=decimals, gap_fill=True,
                        session=session, timeout=timeout)

    # For each currency, keep only the row with the maximum date
    latest: Dict[str, Dict] = {}
    for row in rows:
        ccy = row["currency"]
        if ccy not in latest or row["date"] > latest[ccy]["date"]:
            latest[ccy] = row

    # Return in the same order as the input currencies list.
    # Raise if any requested currency wasn't found — silent omission would
    # give callers incomplete data without any indication something went wrong.
    results = []
    for c in currencies:
        # Must match how fetch_rates keyed these rows. validate_currency also
        # strips spaces, so " usd " → "USD"; a plain .upper() would look up
        # " USD ", miss, and raise the misleading "not supported by ECB" below.
        key = validate_currency(c)
        if key not in latest:
            raise ECBError(
                f"No rate data returned for {c!r} within the last {lookback_days} days. "
                "The currency may not be supported by ECB, or all days in the "
                "lookback window may be non-trading days."
            )
        results.append(latest[key])
    return results


def fetch_rates_for_pairs(
    pairs: List[Tuple[date, str]],
    direct: bool = False,
    decimals: int = 4,
    gap_fill: bool = True,
    session: Optional[requests.Session] = None,
    timeout: int = 30,
) -> List[Dict]:
    """
    Fetch rates for an arbitrary list of (date, currency) pairs.

    Unlike fetch_rates() which requires a contiguous date range, this function
    accepts sparse dates — ideal for transaction-level data where trades are
    scattered across a calendar (e.g. a broker activity statement).

    Internally batches by currency: one HTTP call per unique currency regardless
    of how many pairs share that currency. Duplicate (date, currency) pairs are
    deduplicated before fetching and restored in the output.

    Parameters
    ----------
    pairs    : list of (date, currency) tuples,
               e.g. [(date(2025,1,15), "USD"), (date(2025,1,20), "GBP")]
    direct   : if True, return EUR per 1 foreign unit (inverted);
               if False (default), return foreign units per 1 EUR (ECB native)
    decimals : decimal places to round the output rate to (default 4). With
               direct=True this is a floor on *significant* digits — see
               _apply_convention. decimals=0 disables the extension.
    gap_fill : if False, raise ECBError on weekends/holidays instead of
               substituting the nearest available rate
    timeout  : HTTP request timeout in seconds, forwarded to fetch_ecb_raw
               (default 30)

    Returns
    -------
    List of dicts: {date, currency, rate, convention}

    **Ordered to match the input pairs list**, including repeats — one output
    row per input pair, even where two pairs are identical. fetch_rates differs
    here: it sorts by (date, currency).

    There is no start > end guard here, unlike fetch_rates: the window is
    derived as min(dates) → max(dates), so it cannot be inverted.
    """
    if not pairs:
        return []

    # ── Group unique dates by currency ────────────────────────────────────────
    by_currency: Dict[str, List[date]] = defaultdict(list)
    for d, ccy in pairs:
        by_currency[validate_currency(ccy)].append(d)

    # Deduplicate dates per currency (preserve all for output reconstruction)
    unique_by_currency: Dict[str, List[date]] = {
        ccy: sorted(set(dates))
        for ccy, dates in by_currency.items()
    }

    # ── One HTTP call per currency, covering its full date span ───────────────
    # rate_cache[(currency, date_str)] = rate
    rate_cache: Dict[Tuple[str, str], float] = {}

    for currency, dates in unique_by_currency.items():
        col_label = f"EUR/{currency}" if direct else f"{currency}/EUR"

        if currency == "EUR":
            for d in dates:
                rate_cache[("EUR", str(d))] = round(1.0, decimals)
            continue

        span = (max(dates) - min(dates)).days
        if span > SPARSE_WARNING_THRESHOLD:
            logger.warning(
                "%s: date span is %d days (%s to %s, %d unique dates). "
                "Fetching full range in one request.",
                currency, span, min(dates), max(dates), len(dates),
            )
        # Extend the fetch window backward by MAX_GAP_DAYS so LOCF has a
        # prior trading day available even if the earliest requested date
        # falls on a public holiday.
        ecb_start = min(dates) - timedelta(days=MAX_GAP_DAYS)
        raw_text  = fetch_ecb_raw(currency, ecb_start, max(dates),
                                  timeout=timeout, session=session)
        daily     = parse_ecb_csv(raw_text, currency)

        for d in dates:
            indirect      = resolve_rate(daily, d, currency, gap_fill=gap_fill)
            rate          = _apply_convention(indirect, direct, decimals)
            rate_cache[(currency, str(d))] = rate

    # ── Reconstruct output in input order ─────────────────────────────────────
    results = []
    for d, ccy in pairs:
        ccy       = validate_currency(ccy)
        col_label = f"EUR/{ccy}" if direct else f"{ccy}/EUR"
        results.append({
            "date":       str(d),
            "currency":   ccy,
            "rate":       rate_cache[(ccy, str(d))],
            "convention": col_label,
        })

    return results
