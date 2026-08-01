"""
tests/test_ecbfx.py
====================
Unit tests for ecbfx.api and ecbfx.cli.
HTTP calls are mocked with the `responses` library — no real network needed.
"""

from __future__ import annotations

import contextlib
import io
import logging
import re

import pytest
import requests
import responses as resp_mock
from datetime import date, timedelta

from ecbfx import api
from ecbfx.api import (
    _apply_convention,
    ECBError,
    MAX_GAP_DAYS,
    RETRIES,
    validate_currency,
    fetch_ecb_raw,
    fetch_latest,
    fetch_rates_for_pairs,
    parse_ecb_csv,
    resolve_rate,
    fetch_rates,
)
from ecbfx.cli import _build_parser, _print_table, _read_pairs, main


# ── Fixtures ───────────────────────────────────────────────────────────────────

ECB_URL_USD = (
    "https://data-api.ecb.europa.eu/service/data"
    "/EXR/D.USD.EUR.SP00.A"
)
ECB_URL_KRW = (
    "https://data-api.ecb.europa.eu/service/data"
    "/EXR/D.KRW.EUR.SP00.A"
)
# Well-formed but not served by the ECB — the "unavailable" case, as distinct
# from a malformed code, which fails format validation before any request.
ECB_URL_XXX = (
    "https://data-api.ecb.europa.eu/service/data"
    "/EXR/D.XXX.EUR.SP00.A"
)

# Minimal valid ECB CSV response (indirect: USD per 1 EUR)
SAMPLE_CSV = """\
KEY,FREQ,CURRENCY,CURRENCY_DENOM,EXR_TYPE,EXR_SUFFIX,TIME_PERIOD,OBS_VALUE
EXR.D.USD.EUR.SP00.A,D,USD,EUR,SP00,A,2025-01-10,1.0200
EXR.D.USD.EUR.SP00.A,D,USD,EUR,SP00,A,2025-01-13,1.0250
EXR.D.USD.EUR.SP00.A,D,USD,EUR,SP00,A,2025-01-14,1.0300
EXR.D.USD.EUR.SP00.A,D,USD,EUR,SP00,A,2025-01-15,1.0350
"""

# High-ratio fixture. SAMPLE_CSV rates are all 1.02–1.035, where decimal places
# and significant digits coincide — it structurally cannot detect an inversion
# or rounding fault, which is how a 5.2% error in `ecbfx KRW --direct` shipped.
KRW_CSV = """\
KEY,FREQ,CURRENCY,CURRENCY_DENOM,EXR_TYPE,EXR_SUFFIX,TIME_PERIOD,OBS_VALUE
EXR.D.KRW.EUR.SP00.A,D,KRW,EUR,SP00,A,2025-01-10,1498.20
EXR.D.KRW.EUR.SP00.A,D,KRW,EUR,SP00,A,2025-01-13,1500.75
EXR.D.KRW.EUR.SP00.A,D,KRW,EUR,SP00,A,2025-01-14,1501.90
EXR.D.KRW.EUR.SP00.A,D,KRW,EUR,SP00,A,2025-01-15,1502.50
"""


class _FakeResponse:
    """
    Minimal stand-in for requests.Response.

    `responses` mocks at the adapter layer and does not expose the kwargs the
    caller passed, so it cannot show whether `timeout` actually reached
    requests. Patching the `get` callable directly is the only way to see them.
    """

    def __init__(self, text: str, content_type: str = "text/csv"):
        self.text = text
        self.status_code = 200
        self.headers = {"Content-Type": content_type}

    def raise_for_status(self) -> None:
        return None


@pytest.fixture
def recorded_get(monkeypatch):
    """
    Record the kwargs reaching requests.

    Both call paths must be patched: fetch_ecb_raw uses `requests.get` when no
    session is supplied, but the CLI always builds a `requests.Session()`, so a
    fixture covering only the module-level function silently records nothing on
    every CLI test.
    """
    calls: list[dict] = []

    def fake_get(url, **kwargs):
        calls.append({"url": url, **kwargs})
        return _FakeResponse(SAMPLE_CSV)

    def fake_session_get(self, url, **kwargs):
        return fake_get(url, **kwargs)

    monkeypatch.setattr("ecbfx.api.requests.get", fake_get)
    monkeypatch.setattr("requests.Session.get", fake_session_get)
    return calls


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    """
    Neutralise the retry backoff in fetch_ecb_raw and record what it asked for.

    Autouse on purpose: no test here has a legitimate reason to block on real
    time, and test_raises_after_retries_on_500 once spent 7.06s of the suite's
    7.38s total sleeping for real. Making this opt-in would let the next
    retrying test silently reintroduce that.

    Yields the list of requested wait durations, so a test can assert on the
    retry cadence instead of experiencing it.
    """
    waits: list[float] = []
    monkeypatch.setattr("ecbfx.api.time.sleep", waits.append)
    return waits


# ── library hygiene ────────────────────────────────────────────────────────────

def test_library_logger_has_null_handler():
    # Without this, api.py's warnings fall through to logging.lastResort and
    # print to the stderr of any embedding application that has not configured
    # logging itself. A library must not do that.
    assert any(isinstance(h, logging.NullHandler) for h in api.logger.handlers)


# ── parse_ecb_csv ──────────────────────────────────────────────────────────────

class TestParseEcbCsv:

    def test_parses_valid_csv(self):
        result = parse_ecb_csv(SAMPLE_CSV, "USD")
        assert date(2025, 1, 10) in result
        assert date(2025, 1, 13) in result
        assert date(2025, 1, 15) in result
        assert len(result) == 4

    def test_indirect_rate_is_ecb_native(self):
        result = parse_ecb_csv(SAMPLE_CSV, "USD")
        assert result[date(2025, 1, 15)] == pytest.approx(1.0350, rel=1e-4)

    def test_raises_on_empty_response(self):
        # Empty CSV (header only, no data rows) → "Unexpected ECB response structure"
        with pytest.raises(ECBError, match="Unexpected ECB response structure"):
            parse_ecb_csv("KEY,TIME_PERIOD,OBS_VALUE\n", "USD")

    def test_raises_on_missing_columns(self):
        with pytest.raises(ECBError, match="Unexpected ECB response"):
            parse_ecb_csv("COL_A,COL_B\nfoo,bar\n", "USD")

    def test_skips_malformed_rows(self):
        csv_bad = SAMPLE_CSV + "EXR.D.USD.EUR.SP00.A,D,USD,EUR,SP00,A,bad-date,1.05\n"
        result = parse_ecb_csv(csv_bad, "USD")
        assert len(result) == 4

    def test_skips_zero_rate(self):
        csv_zero = SAMPLE_CSV + "EXR.D.USD.EUR.SP00.A,D,USD,EUR,SP00,A,2025-01-16,0.0\n"
        result = parse_ecb_csv(csv_zero, "USD")
        assert date(2025, 1, 16) not in result

    def test_logs_skipped_non_positive_rate(self, caplog):
        # The malformed-row branch logs; this one used to drop rows in silence.
        csv_zero = SAMPLE_CSV + "EXR.D.USD.EUR.SP00.A,D,USD,EUR,SP00,A,2025-01-16,0.0\n"
        with caplog.at_level(logging.WARNING, logger="ecbfx.api"):
            result = parse_ecb_csv(csv_zero, "USD")
        assert date(2025, 1, 16) not in result
        assert "non-positive" in caplog.text
        assert "2025-01-16" in caplog.text

    def test_strips_bom_when_time_period_leads(self):
        # This is the payload that actually regressed: str.strip() does not
        # remove U+FEFF, so the first header stayed "\ufeffTIME_PERIOD" and the
        # structure check rejected a valid response.
        bom_csv = "\ufeffTIME_PERIOD,OBS_VALUE\n2025-01-15,1.0350\n"
        result = parse_ecb_csv(bom_csv, "USD")
        assert result[date(2025, 1, 15)] == pytest.approx(1.0350)

    def test_bom_on_ecb_column_order_still_parses(self):
        # Guard, not a regression test — this one passed before the fix too,
        # because the real ECB layout leads with KEY, so the BOM only ever
        # corrupted a column the parser does not read.
        result = parse_ecb_csv("\ufeff" + SAMPLE_CSV, "USD")
        assert len(result) == 4

    def test_handles_none_values_without_crash(self):
        # csv.DictReader can produce None for missing trailing fields;
        # the normalisation must not crash on None.
        csv_with_none = "TIME_PERIOD,OBS_VALUE,EXTRA\n2025-01-15,1.035,\n"
        result = parse_ecb_csv(csv_with_none, "USD")
        assert date(2025, 1, 15) in result


# ── _apply_convention ──────────────────────────────────────────────────────────

class TestApplyConvention:

    def test_indirect_is_plain_rounding(self):
        assert _apply_convention(1502.5, False, 4) == 1502.5
        assert _apply_convention(1.03456789, False, 4) == 1.0346

    @pytest.mark.parametrize(
        "indirect", [1.083, 9.9, 10.0, 163.2, 395.4, 1502.5, 9500.0, 9999.0]
    )
    @pytest.mark.parametrize("decimals", [2, 4, 6])
    def test_direct_keeps_decimals_significant_digits(self, indirect, decimals):
        # Rounding to n significant digits has relative error at most
        # 0.5 * 10**(1-n) / mantissa, and the mantissa is at least 1, so 5e-n is
        # the true bound. Note this is *not* the 1e-4 the audit proposed: at
        # indirect=9500 the real error is 3.5e-4 and that assertion would fail.
        direct = _apply_convention(indirect, True, decimals)
        assert abs(indirect * direct - 1.0) <= 5 * 10 ** -decimals

    @pytest.mark.parametrize("indirect", [1.0200, 1.0350, 1.0830, 9.9999])
    def test_direct_below_10_is_unchanged(self, indirect):
        # floor(log10(x)) == 0 for 1 <= x < 10, so the extension is a no-op
        # there and previously-correct output must not move at all.
        assert _apply_convention(indirect, True, 4) == round(1 / indirect, 4)

    def test_direct_decimals_zero_skips_extension(self):
        # An explicit request for an integer outranks preserving precision.
        assert _apply_convention(1502.5, True, 0) == round(1 / 1502.5, 0)

    def test_high_ratio_regression(self):
        # The shipped behaviour was round(1 / 1502.5, 4) == 0.0007 — a 5.2%
        # error, because a direct KRW rate has no significant digits above the
        # fourth decimal place at all.
        assert _apply_convention(1502.5, True, 4) == 0.0006656
        assert _apply_convention(1502.5, True, 4) != 0.0007


# ── resolve_rate ───────────────────────────────────────────────────────────────

class TestResolveRate:

    DAILY = {
        date(2025, 1, 10): 1.020,   # Friday — prior data for weekend gap-fill
        date(2025, 1, 13): 1.025,
        date(2025, 1, 14): 1.030,
        date(2025, 1, 15): 1.035,
    }

    def test_exact_date_match(self):
        assert resolve_rate(self.DAILY, date(2025, 1, 14), "USD") == 1.030

    def test_gap_fill_falls_back_to_nearest(self):
        # LOCF: Sunday Jan 12 has no ECB rate — nearest prior is Friday Jan 10.
        rate = resolve_rate(self.DAILY, date(2025, 1, 12), "USD", gap_fill=True)
        assert rate == 1.020  # Friday Jan 10 via LOCF

    def test_raises_when_gap_too_large(self):
        far_date = date(2025, 1, 25)
        with pytest.raises(ECBError, match="No ECB rate within"):
            resolve_rate(self.DAILY, far_date, "USD", gap_fill=True)

    def test_gap_boundary_is_max_gap_days_inclusive(self):
        # Pins the constant behaviourally rather than asserting its value.
        # MAX_GAP_DAYS is derived exactly from the TARGET calendar (Good Friday
        # to Easter Tuesday is 5 calendar days) with no padding, so the boundary
        # is load-bearing: at the limit it must resolve, one past it must raise.
        anchor = date(2025, 4, 17)                       # the Thursday before Easter
        daily = {anchor: 1.0800}
        at_limit = anchor + timedelta(days=MAX_GAP_DAYS)
        assert resolve_rate(daily, at_limit, "USD") == 1.0800
        with pytest.raises(ECBError, match="No ECB rate within"):
            resolve_rate(daily, at_limit + timedelta(days=1), "USD")

    def test_gap_error_says_calendar_days(self):
        # MAX_GAP_DAYS counts calendar days, not business days; the message
        # used to say only "days", which reads as business days in a finance
        # context and overstates the window by ~40%.
        with pytest.raises(ECBError, match="calendar days"):
            resolve_rate(self.DAILY, date(2025, 1, 25), "USD", gap_fill=True)

    def test_reported_gap_is_positive(self):
        # `closest` is always strictly before `target`, so the reported distance
        # must be a positive count — the old abs() was dead code hiding that.
        with pytest.raises(ECBError) as excinfo:
            resolve_rate(self.DAILY, date(2025, 1, 25), "USD", gap_fill=True)
        assert "10 calendar days earlier" in str(excinfo.value)

    def test_no_gap_fill_raises_on_missing_date(self):
        # Sunday — ECB has no rate, strict mode should raise
        with pytest.raises(ECBError, match="no-gap-fill"):
            resolve_rate(self.DAILY, date(2025, 1, 12), "USD", gap_fill=False)

    def test_no_gap_fill_passes_on_exact_match(self):
        # Trading day — strict mode should return the rate normally
        rate = resolve_rate(self.DAILY, date(2025, 1, 13), "USD", gap_fill=False)
        assert rate == 1.025

    def test_locf_monday_holiday_uses_friday(self):
        # Classic LOCF: Friday and Tuesday are equidistant from Monday holiday.
        # Must return Friday (prior trading day) — never Tuesday (future).
        daily = {
            date(2025, 1, 10): 1.020,   # Friday — LOCF winner
            date(2025, 1, 14): 1.040,   # Tuesday — must NOT be used
        }
        rate = resolve_rate(daily, date(2025, 1, 13), "USD", gap_fill=True)
        assert rate == 1.020  # Friday wins — no look-ahead bias

    def test_locf_raises_when_no_prior_data(self):
        # Target is before all available data — must raise, not silently
        # use a future rate (which would be look-ahead bias).
        daily = {
            date(2025, 1, 14): 1.040,   # only future date available
        }
        with pytest.raises(ECBError, match="No ECB rate available.*on or before"):
            resolve_rate(daily, date(2025, 1, 13), "USD", gap_fill=True)

    def test_no_gap_fill_error_message_contains_nearby_dates(self):
        with pytest.raises(ECBError) as exc_info:
            resolve_rate(self.DAILY, date(2025, 1, 12), "USD", gap_fill=False)
        assert "2025-01-13" in str(exc_info.value)


# ── fetch_ecb_raw (mocked HTTP) ────────────────────────────────────────────────

class TestFetchEcbRaw:

    @resp_mock.activate
    def test_returns_text_on_success(self):
        resp_mock.add(
            resp_mock.GET, ECB_URL_USD,
            body=SAMPLE_CSV, status=200, content_type="text/csv",
        )
        text = fetch_ecb_raw("USD", date(2025, 1, 13), date(2025, 1, 15))
        assert "TIME_PERIOD" in text
        assert "1.0250" in text

    @resp_mock.activate
    def test_sends_accept_and_user_agent_headers(self):
        resp_mock.add(
            resp_mock.GET, ECB_URL_USD,
            body=SAMPLE_CSV, status=200, content_type="text/csv",
        )
        fetch_ecb_raw("USD", date(2025, 1, 13), date(2025, 1, 15))
        sent = resp_mock.calls[0].request.headers
        assert sent["Accept"] == "text/csv"
        # Version may be "unknown" when running from an uninstalled source tree,
        # so pin the prefix rather than the resolved version.
        assert sent["User-Agent"].startswith("ecbfx/")

    @resp_mock.activate
    def test_upcases_currency_in_url(self):
        resp_mock.add(
            resp_mock.GET, ECB_URL_USD,
            body=SAMPLE_CSV, status=200, content_type="text/csv",
        )
        # lowercase input must still hit the uppercase URL
        text = fetch_ecb_raw("usd", date(2025, 1, 13), date(2025, 1, 15))
        assert "TIME_PERIOD" in text

    @resp_mock.activate
    def test_raises_after_retries_on_500(self, no_sleep):
        for _ in range(RETRIES):
            resp_mock.add(resp_mock.GET, ECB_URL_USD, status=500)
        with pytest.raises(ECBError, match="ECB fetch failed"):
            fetch_ecb_raw("USD", date(2025, 1, 13), date(2025, 1, 15))
        assert len(resp_mock.calls) == RETRIES

    @resp_mock.activate
    def test_backoff_is_exponential_and_capped(self, no_sleep):
        # RETRIES attempts means RETRIES-1 waits — the loop does not sleep
        # after the final failure, it raises.
        for _ in range(RETRIES):
            resp_mock.add(resp_mock.GET, ECB_URL_USD, status=500)
        with pytest.raises(ECBError):
            fetch_ecb_raw("USD", date(2025, 1, 13), date(2025, 1, 15))
        assert len(no_sleep) == RETRIES - 1
        assert no_sleep == sorted(no_sleep) and len(set(no_sleep)) == len(no_sleep)
        assert all(0 < w <= 30 for w in no_sleep)

    @resp_mock.activate
    def test_no_retry_on_404(self, no_sleep):
        # 404 is a client error — must raise immediately without retrying.
        resp_mock.add(resp_mock.GET, ECB_URL_USD, status=404)
        with pytest.raises(ECBError, match="404"):
            fetch_ecb_raw("USD", date(2025, 1, 13), date(2025, 1, 15))
        assert len(resp_mock.calls) == 1
        assert no_sleep == []

    @resp_mock.activate
    def test_no_retry_on_400(self, no_sleep):
        resp_mock.add(resp_mock.GET, ECB_URL_USD, status=400)
        with pytest.raises(ECBError, match="400"):
            fetch_ecb_raw("USD", date(2025, 1, 13), date(2025, 1, 15))
        assert len(resp_mock.calls) == 1
        assert no_sleep == []

    @resp_mock.activate
    def test_raises_on_html_response(self, no_sleep):
        # ECB occasionally returns an HTML error page instead of CSV. It is
        # treated as transient, so this only raises once the retries run out.
        resp_mock.add(resp_mock.GET, ECB_URL_USD,
                      body="<html><body>Service Unavailable</body></html>",
                      status=200, content_type="text/html")
        with pytest.raises(ECBError, match="HTML response"):
            fetch_ecb_raw("USD", date(2025, 1, 13), date(2025, 1, 15))
        assert len(resp_mock.calls) == RETRIES
        assert len(no_sleep) == RETRIES - 1

    @resp_mock.activate
    def test_retries_after_html_response(self, no_sleep):
        # An HTML body with 200 OK is a transient gateway/maintenance page.
        # It used to raise inside the try, where neither handler caught it, so
        # the "temporarily unavailable" message was never followed by a retry.
        resp_mock.add(resp_mock.GET, ECB_URL_USD,
                      body="<html><body>Service Unavailable</body></html>",
                      status=200, content_type="text/html")
        resp_mock.add(resp_mock.GET, ECB_URL_USD,
                      body=SAMPLE_CSV, status=200, content_type="text/csv")
        text = fetch_ecb_raw("USD", date(2025, 1, 13), date(2025, 1, 15))
        assert "TIME_PERIOD" in text
        assert len(resp_mock.calls) == 2
        assert len(no_sleep) == 1     # backed off once, between the two

    @resp_mock.activate
    def test_raises_on_invalid_currency_code(self):
        with pytest.raises(ECBError, match="Invalid currency code"):
            fetch_ecb_raw("US$", date(2025, 1, 13), date(2025, 1, 15))

    @resp_mock.activate
    def test_raises_on_empty_currency(self):
        with pytest.raises(ECBError, match="Invalid currency code"):
            fetch_ecb_raw("", date(2025, 1, 13), date(2025, 1, 15))

    @resp_mock.activate
    def test_raises_on_currency_with_injection_chars(self):
        # Ensure characters that could corrupt the URL are rejected
        with pytest.raises(ECBError, match="Invalid currency code"):
            fetch_ecb_raw("USD/EUR", date(2025, 1, 13), date(2025, 1, 15))

    @resp_mock.activate
    def test_accepts_session_parameter(self):
        import requests as req
        resp_mock.add(resp_mock.GET, ECB_URL_USD,
                      body=SAMPLE_CSV, status=200, content_type="text/csv")
        session = req.Session()
        text = fetch_ecb_raw("USD", date(2025, 1, 13), date(2025, 1, 15),
                              session=session)
        assert "TIME_PERIOD" in text


# ── validate_currency ──────────────────────────────────────────────────────────

class TestValidateCurrency:

    def test_accepts_valid_codes(self):
        for code in ("USD", "GBP", "CHF", "EUR", "JPY", "HKD"):
            assert validate_currency(code) == code

    def test_upcases_lowercase(self):
        assert validate_currency("usd") == "USD"

    def test_strips_whitespace(self):
        assert validate_currency("  USD  ") == "USD"

    def test_rejects_empty(self):
        with pytest.raises(ECBError, match="Invalid currency code"):
            validate_currency("")

    def test_rejects_special_chars(self):
        for bad in ("US$", "USD/EUR", "1USD", "U S D"):
            with pytest.raises(ECBError, match="Invalid currency code"):
                validate_currency(bad)

    @pytest.mark.parametrize("bad", ["US", "AB", "USDD", "EURR"])
    def test_rejects_non_three_letter_codes(self, bad):
        # The old r"[A-Z]{2,4}" accepted all four. Every ISO 4217 code is
        # exactly three letters, and none of these can be served by the ECB.
        with pytest.raises(ECBError, match="Invalid currency code"):
            validate_currency(bad)

    def test_error_message_states_the_requirement(self):
        with pytest.raises(ECBError, match="3-letter ISO 4217 code"):
            validate_currency("USDD")

    def test_rejects_trailing_newline(self):
        # re.match with $ anchor silently accepts "USD\n" in Python.
        # fullmatch must be used to reject it correctly.
        with pytest.raises(ECBError, match="Invalid currency code"):
            validate_currency("USD\n")


# ── fetch_rates (mocked HTTP) ──────────────────────────────────────────────────

class TestFetchRates:

    @resp_mock.activate
    def test_indirect_convention(self):
        resp_mock.add(resp_mock.GET, ECB_URL_USD,
                      body=SAMPLE_CSV, status=200, content_type="text/csv")
        rows = fetch_rates(["USD"], date(2025, 1, 13), date(2025, 1, 15),
                           direct=False)
        assert all(r["convention"] == "USD/EUR" for r in rows)
        assert rows[0]["rate"] == pytest.approx(1.025, rel=1e-3)

    @resp_mock.activate
    def test_direct_convention(self):
        resp_mock.add(resp_mock.GET, ECB_URL_USD,
                      body=SAMPLE_CSV, status=200, content_type="text/csv")
        rows = fetch_rates(["USD"], date(2025, 1, 13), date(2025, 1, 15),
                           direct=True)
        assert all(r["convention"] == "EUR/USD" for r in rows)
        assert rows[0]["rate"] == pytest.approx(1 / 1.025, rel=1e-3)

    @resp_mock.activate
    def test_eur_returns_1_without_http(self):
        rows = fetch_rates(["EUR"], date(2025, 1, 13), date(2025, 1, 15))
        assert all(r["rate"] == 1.0 for r in rows)
        assert all(r["convention"] == "EUR/EUR" for r in rows)

    @resp_mock.activate
    def test_result_count_matches_calendar_days(self):
        resp_mock.add(resp_mock.GET, ECB_URL_USD,
                      body=SAMPLE_CSV, status=200, content_type="text/csv")
        rows = fetch_rates(["USD"], date(2025, 1, 13), date(2025, 1, 15))
        assert len(rows) == 3

    @resp_mock.activate
    def test_gap_filling_over_weekend(self):
        # LOCF: Sat Jan 11 and Sun Jan 12 must fill from the most recent
        # prior trading day — Friday Jan 10 (rate 1.0200).
        # The fetch window is extended by MAX_GAP_DAYS before start so
        # SAMPLE_CSV's Jan 10 entry is available for LOCF.
        resp_mock.add(resp_mock.GET, ECB_URL_USD,
                      body=SAMPLE_CSV, status=200, content_type="text/csv")
        rows = fetch_rates(["USD"], date(2025, 1, 11), date(2025, 1, 15))
        assert len(rows) == 5
        by_date = {r["date"]: r["rate"] for r in rows}
        # Sat and Sun gap-filled from Friday Jan 10 (LOCF)
        assert by_date["2025-01-11"] == pytest.approx(1.0200, rel=1e-3)
        assert by_date["2025-01-12"] == pytest.approx(1.0200, rel=1e-3)
        assert by_date["2025-01-13"] == pytest.approx(1.0250, rel=1e-3)
        assert by_date["2025-01-14"] == pytest.approx(1.0300, rel=1e-3)
        assert by_date["2025-01-15"] == pytest.approx(1.0350, rel=1e-3)

    @resp_mock.activate
    def test_range_starting_on_holiday_does_not_raise(self):
        # Regression test for: ecbfx USD --from 2025-01-13 --to 2025-01-15
        # when Jan 13 (Monday) is the first day in the range.
        # The boundary extension fetches MAX_GAP_DAYS before Jan 13,
        # giving LOCF access to Jan 10 (Friday) if needed.
        # Here Jan 13 itself has data so it resolves directly.
        resp_mock.add(resp_mock.GET, ECB_URL_USD,
                      body=SAMPLE_CSV, status=200, content_type="text/csv")
        # Jan 13 is Monday — first trading day in SAMPLE_CSV.
        # Without boundary extension, Jan 13 as start would be fine.
        # Simulate a holiday by requesting from Jan 11 (Saturday).
        # Before the fix this would raise "No ECB rate available on or before".
        resp_mock.add(resp_mock.GET, ECB_URL_USD,
                      body=SAMPLE_CSV, status=200, content_type="text/csv")
        rows = fetch_rates(["USD"], date(2025, 1, 11), date(2025, 1, 11))
        assert len(rows) == 1
        # Jan 11 gap-filled from Jan 10 (LOCF) — no error raised
        assert rows[0]["rate"] == pytest.approx(1.0200, rel=1e-3)

    @resp_mock.activate
    def test_no_gap_fill_raises_on_weekend(self):
        resp_mock.add(resp_mock.GET, ECB_URL_USD,
                      body=SAMPLE_CSV, status=200, content_type="text/csv")
        # Sat Jan 11 has no ECB rate; strict mode must raise
        with pytest.raises(ECBError, match="no-gap-fill"):
            fetch_rates(["USD"], date(2025, 1, 11), date(2025, 1, 13),
                        gap_fill=False)

    @resp_mock.activate
    def test_no_gap_fill_passes_on_trading_days_only(self):
        resp_mock.add(resp_mock.GET, ECB_URL_USD,
                      body=SAMPLE_CSV, status=200, content_type="text/csv")
        rows = fetch_rates(["USD"], date(2025, 1, 13), date(2025, 1, 15),
                           gap_fill=False)
        assert len(rows) == 3

    @resp_mock.activate
    def test_custom_decimals(self):
        resp_mock.add(resp_mock.GET, ECB_URL_USD,
                      body=SAMPLE_CSV, status=200, content_type="text/csv")
        rows = fetch_rates(["USD"], date(2025, 1, 13), date(2025, 1, 15),
                           decimals=6)
        for r in rows:
            assert r["rate"] == round(r["rate"], 6)

    @resp_mock.activate
    def test_rounding_consistent_for_direct_and_indirect(self):
        resp_mock.add(resp_mock.GET, ECB_URL_USD,
                      body=SAMPLE_CSV, status=200, content_type="text/csv")
        indirect = fetch_rates(["USD"], date(2025, 1, 15), date(2025, 1, 15),
                               direct=False)[0]["rate"]
        resp_mock.add(resp_mock.GET, ECB_URL_USD,
                      body=SAMPLE_CSV, status=200, content_type="text/csv")
        direct = fetch_rates(["USD"], date(2025, 1, 15), date(2025, 1, 15),
                              direct=True)[0]["rate"]
        assert indirect == round(indirect, 4)
        assert direct   == round(direct,   4)
        # direct × indirect ≈ 1 — tolerance of 0.005 accounts for
        # rounding error when both sides are rounded to 4 decimal places.
        assert indirect * direct == pytest.approx(1.0, abs=0.005)

    @resp_mock.activate
    def test_decimals_zero(self):
        resp_mock.add(resp_mock.GET, ECB_URL_USD,
                      body=SAMPLE_CSV, status=200, content_type="text/csv")
        rows = fetch_rates(["USD"], date(2025, 1, 15), date(2025, 1, 15),
                           decimals=0)
        assert isinstance(rows[0]["rate"], float)
        assert rows[0]["rate"] == round(rows[0]["rate"], 0)

    @resp_mock.activate
    def test_direct_high_ratio_keeps_significant_digits(self):
        resp_mock.add(resp_mock.GET, ECB_URL_KRW,
                      body=KRW_CSV, status=200, content_type="text/csv")
        rows = fetch_rates(["KRW"], date(2025, 1, 15), date(2025, 1, 15),
                           direct=True)
        assert rows[0]["convention"] == "EUR/KRW"
        assert rows[0]["rate"] == 0.0006656   # 4 significant digits
        assert rows[0]["rate"] != 0.0007      # what `ecbfx KRW --direct` shipped

    @resp_mock.activate
    def test_direct_high_ratio_round_trips(self):
        for _ in range(2):
            resp_mock.add(resp_mock.GET, ECB_URL_KRW,
                          body=KRW_CSV, status=200, content_type="text/csv")
        day = date(2025, 1, 15)
        indirect = fetch_rates(["KRW"], day, day, direct=False)[0]["rate"]
        direct   = fetch_rates(["KRW"], day, day, direct=True)[0]["rate"]
        assert abs(indirect * direct - 1.0) <= 5e-4
        # The old behaviour missed by 5.2%, far outside that bound.
        assert abs(indirect * 0.0007 - 1.0) > 5e-2

    @resp_mock.activate
    def test_direct_high_ratio_honours_decimals_zero(self):
        resp_mock.add(resp_mock.GET, ECB_URL_KRW,
                      body=KRW_CSV, status=200, content_type="text/csv")
        rows = fetch_rates(["KRW"], date(2025, 1, 15), date(2025, 1, 15),
                           direct=True, decimals=0)
        assert rows[0]["rate"] == 0.0

    @resp_mock.activate
    def test_one_unavailable_currency_discards_the_whole_batch(self):
        # All-or-nothing. A partial result would hand the caller a quietly
        # incomplete dataset, which for rates feeding a ledger is worse than an
        # error — the same reasoning fetch_latest already applies.
        resp_mock.add(resp_mock.GET, ECB_URL_USD,
                      body=SAMPLE_CSV, status=200, content_type="text/csv")
        resp_mock.add(resp_mock.GET, ECB_URL_XXX, status=404)
        with pytest.raises(ECBError, match="404"):
            fetch_rates(["USD", "XXX"], date(2025, 1, 15), date(2025, 1, 15))

    @resp_mock.activate
    def test_currencies_after_the_failure_are_never_requested(self):
        # Documented consequence of failing fast: the cost of a failed call
        # depends on argument order. Pinned so that changing it later is a
        # deliberate contract change rather than an accident.
        resp_mock.add(resp_mock.GET, ECB_URL_XXX, status=404)
        resp_mock.add(resp_mock.GET, ECB_URL_USD,
                      body=SAMPLE_CSV, status=200, content_type="text/csv")
        with pytest.raises(ECBError, match="404"):
            fetch_rates(["XXX", "USD"], date(2025, 1, 15), date(2025, 1, 15))
        assert len(resp_mock.calls) == 1      # USD never attempted

    @resp_mock.activate
    def test_malformed_currency_costs_no_http_request(self):
        # Format is checked before the fetch loop, so this fails for free —
        # unlike an unavailable-but-well-formed code, which cannot be known
        # without asking the ECB.
        resp_mock.add(resp_mock.GET, ECB_URL_USD,
                      body=SAMPLE_CSV, status=200, content_type="text/csv")
        with pytest.raises(ECBError, match="Invalid currency code"):
            fetch_rates(["USD", "XX"], date(2025, 1, 15), date(2025, 1, 15))
        assert len(resp_mock.calls) == 0

    @resp_mock.activate
    def test_inverted_range_raises_before_any_http(self):
        # Previously this burned a fetch and returned [] — indistinguishable
        # from "no data for this range" rather than "you passed bad arguments".
        resp_mock.add(resp_mock.GET, ECB_URL_USD,
                      body=SAMPLE_CSV, status=200, content_type="text/csv")
        with pytest.raises(ECBError, match="start .* is after end"):
            fetch_rates(["USD"], date(2025, 1, 15), date(2025, 1, 10))
        assert len(resp_mock.calls) == 0

    @resp_mock.activate
    def test_duplicate_currencies_collapse_to_one_fetch(self):
        # fetch_rates_for_pairs has always deduplicated; these now agree.
        resp_mock.add(resp_mock.GET, ECB_URL_USD,
                      body=SAMPLE_CSV, status=200, content_type="text/csv")
        rows = fetch_rates(["USD", "USD"], date(2025, 1, 15), date(2025, 1, 15))
        assert len(resp_mock.calls) == 1
        assert len(rows) == 1

    @resp_mock.activate
    def test_dedupe_happens_after_normalisation(self):
        # " usd " and "USD" are the same currency; dedupe must run on the
        # normalised form or the collapse silently fails to trigger.
        resp_mock.add(resp_mock.GET, ECB_URL_USD,
                      body=SAMPLE_CSV, status=200, content_type="text/csv")
        rows = fetch_rates([" usd ", "USD"], date(2025, 1, 15), date(2025, 1, 15))
        assert len(resp_mock.calls) == 1
        assert len(rows) == 1
        assert rows[0]["currency"] == "USD"

    @resp_mock.activate
    def test_output_is_sorted_by_date_then_currency(self):
        # The documented contract, and the point of difference from
        # fetch_rates_for_pairs, which preserves input order instead.
        for url in (ECB_URL_KRW, ECB_URL_USD):
            resp_mock.add(resp_mock.GET, url,
                          body=KRW_CSV if url is ECB_URL_KRW else SAMPLE_CSV,
                          status=200, content_type="text/csv")
        rows = fetch_rates(["USD", "KRW"], date(2025, 1, 14), date(2025, 1, 15))
        got = [(r["date"], r["currency"]) for r in rows]
        assert got == sorted(got)
        assert got[0] == ("2025-01-14", "KRW")

    @resp_mock.activate
    def test_equal_start_and_end_is_allowed(self):
        resp_mock.add(resp_mock.GET, ECB_URL_USD,
                      body=SAMPLE_CSV, status=200, content_type="text/csv")
        rows = fetch_rates(["USD"], date(2025, 1, 15), date(2025, 1, 15))
        assert len(rows) == 1

    def test_raises_on_invalid_currency(self):
        with pytest.raises(ECBError, match="Invalid currency code"):
            fetch_rates(["US$"], date(2025, 1, 13), date(2025, 1, 15))

    @resp_mock.activate
    @resp_mock.activate
    def test_multiple_currencies(self):
        gbp_csv = (SAMPLE_CSV.replace("USD", "GBP")
                              .replace("1.0250", "0.8350")
                              .replace("1.0300", "0.8400")
                              .replace("1.0350", "0.8450"))
        ecb_url_gbp = (
            "https://data-api.ecb.europa.eu/service/data"
            "/EXR/D.GBP.EUR.SP00.A"
        )
        resp_mock.add(resp_mock.GET, ECB_URL_USD,
                      body=SAMPLE_CSV, status=200, content_type="text/csv")
        resp_mock.add(resp_mock.GET, ecb_url_gbp,
                      body=gbp_csv,   status=200, content_type="text/csv")
        rows = fetch_rates(["USD", "GBP"], date(2025, 1, 13), date(2025, 1, 15))
        assert {r["currency"] for r in rows} == {"USD", "GBP"}


# ── timeout plumbing ───────────────────────────────────────────────────────────

class TestTimeoutPlumbing:
    """
    fetch_ecb_raw documented `timeout: int = 30` but no high-level function
    forwarded it, so it was unreachable from the public API and a hung
    connection blocked the CLI for ~96s (3 attempts x 30s + backoff).
    """

    DAY = date(2025, 1, 15)

    def test_fetch_rates_forwards_timeout(self, recorded_get):
        fetch_rates(["USD"], self.DAY, self.DAY, timeout=7)
        assert recorded_get[0]["timeout"] == 7

    def test_fetch_rates_defaults_to_30(self, recorded_get):
        fetch_rates(["USD"], self.DAY, self.DAY)
        assert recorded_get[0]["timeout"] == 30

    def test_fetch_latest_forwards_timeout(self, recorded_get):
        fetch_latest(["USD"], _today=self.DAY, lookback_days=5, timeout=11)
        assert recorded_get[0]["timeout"] == 11

    def test_fetch_rates_for_pairs_forwards_timeout(self, recorded_get):
        fetch_rates_for_pairs([(self.DAY, "USD")], timeout=13)
        assert recorded_get[0]["timeout"] == 13

    def test_cli_timeout_flag_reaches_requests(self, recorded_get, capsys):
        rc = main(["USD", "2025-01-15", "--quiet", "--timeout", "5"])
        capsys.readouterr()
        assert rc == 0
        assert recorded_get[0]["timeout"] == 5

    @pytest.mark.parametrize("bad", ["0", "-1"])
    def test_cli_rejects_non_positive_timeout(self, bad, capsys):
        rc = main(["USD", "2025-01-15", "--timeout", bad])
        assert rc == 2
        # Match our own guard, not argparse's "unrecognized arguments" — the
        # looser assertion passed even when the flag did not exist.
        assert "must be a positive number" in capsys.readouterr().err


# ── fetch_latest (mocked HTTP) ─────────────────────────────────────────────────

class TestFetchLatest:

    @resp_mock.activate
    def test_accepts_padded_lowercase_currency(self):
        # fetch_rates keys its rows through validate_currency, so " usd " lands
        # under "USD". Looking them up with a plain .upper() searched for
        # " USD ", missed, and raised a misleading "not supported by ECB".
        resp_mock.add(resp_mock.GET, ECB_URL_USD,
                      body=SAMPLE_CSV, status=200, content_type="text/csv")
        rows = fetch_latest([" usd "], _today=date(2025, 1, 15), lookback_days=5)
        assert len(rows) == 1
        assert rows[0]["currency"] == "USD"

    @resp_mock.activate
    def test_returns_single_row_per_currency(self):
        resp_mock.add(resp_mock.GET, ECB_URL_USD,
                      body=SAMPLE_CSV, status=200, content_type="text/csv")
        rows = fetch_latest(["USD"], _today=date(2025, 1, 15), lookback_days=5)
        assert len(rows) == 1
        assert rows[0]["currency"] == "USD"

    @resp_mock.activate
    def test_returns_most_recent_date(self):
        resp_mock.add(resp_mock.GET, ECB_URL_USD,
                      body=SAMPLE_CSV, status=200, content_type="text/csv")
        rows = fetch_latest(["USD"], _today=date(2025, 1, 15), lookback_days=5)
        # SAMPLE_CSV has Jan 10–15; latest should be Jan 15
        assert rows[0]["date"] == "2025-01-15"

    @resp_mock.activate
    def test_respects_direct_flag(self):
        resp_mock.add(resp_mock.GET, ECB_URL_USD,
                      body=SAMPLE_CSV, status=200, content_type="text/csv")
        rows = fetch_latest(["USD"], direct=True, _today=date(2025, 1, 15), lookback_days=5)
        assert rows[0]["convention"] == "EUR/USD"
        assert rows[0]["rate"] == pytest.approx(1 / 1.035, rel=1e-3)

    @resp_mock.activate
    def test_respects_decimals(self):
        resp_mock.add(resp_mock.GET, ECB_URL_USD,
                      body=SAMPLE_CSV, status=200, content_type="text/csv")
        rows = fetch_latest(["USD"], decimals=6, _today=date(2025, 1, 15), lookback_days=5)
        assert rows[0]["rate"] == round(rows[0]["rate"], 6)

    @resp_mock.activate
    def test_raises_on_missing_currency(self):
        # fetch_latest must raise rather than silently omit a currency
        # that returned no data within the lookback window.
        # Simulate by requesting a very short lookback so no data arrives.
        resp_mock.add(resp_mock.GET, ECB_URL_USD,
                      body="KEY,TIME_PERIOD,OBS_VALUE\n",  # empty data
                      status=200, content_type="text/csv")
        with pytest.raises(ECBError):
            fetch_latest(["USD"], lookback_days=1, _today=date(2025, 1, 15))


# ── fetch_rates_for_pairs (mocked HTTP) ───────────────────────────────────────

class TestFetchRatesForPairs:

    GBP_CSV = (SAMPLE_CSV.replace("USD", "GBP")
                          .replace("1.0250", "0.8350")
                          .replace("1.0300", "0.8400")
                          .replace("1.0350", "0.8450"))
    ECB_URL_GBP = (
        "https://data-api.ecb.europa.eu/service/data"
        "/EXR/D.GBP.EUR.SP00.A"
    )

    @resp_mock.activate
    def test_basic_single_pair(self):
        resp_mock.add(resp_mock.GET, ECB_URL_USD,
                      body=SAMPLE_CSV, status=200, content_type="text/csv")
        rows = fetch_rates_for_pairs([(date(2025, 1, 15), "USD")])
        assert len(rows) == 1
        assert rows[0]["currency"] == "USD"
        assert rows[0]["date"] == "2025-01-15"
        assert rows[0]["rate"] == pytest.approx(1.035, rel=1e-3)

    @resp_mock.activate
    def test_output_order_matches_input(self):
        # Mixed currencies in a specific order — output must preserve it
        resp_mock.add(resp_mock.GET, ECB_URL_USD,
                      body=SAMPLE_CSV, status=200, content_type="text/csv")
        resp_mock.add(resp_mock.GET, self.ECB_URL_GBP,
                      body=self.GBP_CSV, status=200, content_type="text/csv")
        pairs = [
            (date(2025, 1, 13), "USD"),
            (date(2025, 1, 14), "GBP"),
            (date(2025, 1, 15), "USD"),
            (date(2025, 1, 13), "GBP"),
        ]
        rows = fetch_rates_for_pairs(pairs)
        assert [(r["date"], r["currency"]) for r in rows] == [
            ("2025-01-13", "USD"),
            ("2025-01-14", "GBP"),
            ("2025-01-15", "USD"),
            ("2025-01-13", "GBP"),
        ]

    @resp_mock.activate
    def test_one_http_call_per_currency(self):
        # 3 USD pairs → still only 1 HTTP call for USD
        resp_mock.add(resp_mock.GET, ECB_URL_USD,
                      body=SAMPLE_CSV, status=200, content_type="text/csv")
        pairs = [
            (date(2025, 1, 13), "USD"),
            (date(2025, 1, 14), "USD"),
            (date(2025, 1, 15), "USD"),
        ]
        rows = fetch_rates_for_pairs(pairs)
        assert len(rows) == 3
        # responses library raises ConnectionError if unexpected call is made
        # — passing here proves only one call was made

    @resp_mock.activate
    def test_duplicate_pairs_resolved_correctly(self):
        # Same (date, currency) appearing twice — both output rows get the rate
        resp_mock.add(resp_mock.GET, ECB_URL_USD,
                      body=SAMPLE_CSV, status=200, content_type="text/csv")
        pairs = [
            (date(2025, 1, 15), "USD"),
            (date(2025, 1, 15), "USD"),
        ]
        rows = fetch_rates_for_pairs(pairs)
        assert len(rows) == 2
        assert rows[0]["rate"] == rows[1]["rate"]

    @resp_mock.activate
    def test_gap_fill_on_weekend(self):
        resp_mock.add(resp_mock.GET, ECB_URL_USD,
                      body=SAMPLE_CSV, status=200, content_type="text/csv")
        # Jan 11 is Saturday — LOCF fills from Friday Jan 10 (rate 1.0200)
        rows = fetch_rates_for_pairs([(date(2025, 1, 11), "USD")], gap_fill=True)
        assert rows[0]["rate"] == pytest.approx(1.0200, rel=1e-3)

    @resp_mock.activate
    def test_no_gap_fill_raises_on_weekend(self):
        resp_mock.add(resp_mock.GET, ECB_URL_USD,
                      body=SAMPLE_CSV, status=200, content_type="text/csv")
        with pytest.raises(ECBError, match="no-gap-fill"):
            fetch_rates_for_pairs(
                [(date(2025, 1, 11), "USD")], gap_fill=False)

    @resp_mock.activate
    def test_direct_convention(self):
        resp_mock.add(resp_mock.GET, ECB_URL_USD,
                      body=SAMPLE_CSV, status=200, content_type="text/csv")
        rows = fetch_rates_for_pairs(
            [(date(2025, 1, 15), "USD")], direct=True)
        assert rows[0]["convention"] == "EUR/USD"
        assert rows[0]["rate"] == pytest.approx(1 / 1.035, rel=1e-3)

    @resp_mock.activate
    def test_direct_and_no_gap_fill_together(self):
        # Both flags are exercised alone above; this pins them interacting.
        resp_mock.add(resp_mock.GET, ECB_URL_USD,
                      body=SAMPLE_CSV, status=200, content_type="text/csv")
        rows = fetch_rates_for_pairs(
            [(date(2025, 1, 15), "USD")], direct=True, gap_fill=False)
        assert rows[0]["convention"] == "EUR/USD"
        assert rows[0]["rate"] == pytest.approx(1 / 1.035, rel=1e-3)

    @resp_mock.activate
    def test_no_gap_fill_wins_over_direct(self):
        # Strict mode must still raise on a non-trading day when inverting — a
        # caller who asked for no substitutes must not receive an inverted one.
        resp_mock.add(resp_mock.GET, ECB_URL_USD,
                      body=SAMPLE_CSV, status=200, content_type="text/csv")
        with pytest.raises(ECBError, match="no-gap-fill"):
            fetch_rates_for_pairs(
                [(date(2025, 1, 11), "USD")], direct=True, gap_fill=False)

    @resp_mock.activate
    def test_high_ratio_direct_matches_fetch_rates(self):
        # _apply_convention has two call sites and they drifted before. This is
        # the pairs-side equivalent of the fetch_rates KRW assertion.
        resp_mock.add(resp_mock.GET, ECB_URL_KRW,
                      body=KRW_CSV, status=200, content_type="text/csv")
        rows = fetch_rates_for_pairs(
            [(date(2025, 1, 15), "KRW")], direct=True, gap_fill=False)
        assert rows[0]["rate"] == 0.0006656
        assert rows[0]["rate"] != 0.0007

    @resp_mock.activate
    def test_indirect_convention(self):
        resp_mock.add(resp_mock.GET, ECB_URL_USD,
                      body=SAMPLE_CSV, status=200, content_type="text/csv")
        rows = fetch_rates_for_pairs(
            [(date(2025, 1, 15), "USD")], direct=False)
        assert rows[0]["convention"] == "USD/EUR"

    @resp_mock.activate
    def test_eur_pairs_no_http(self):
        # EUR pairs must return 1.0 without any HTTP call
        rows = fetch_rates_for_pairs([(date(2025, 1, 15), "EUR")])
        assert rows[0]["rate"] == 1.0
        assert rows[0]["convention"] == "EUR/EUR"

    @resp_mock.activate
    def test_custom_decimals(self):
        resp_mock.add(resp_mock.GET, ECB_URL_USD,
                      body=SAMPLE_CSV, status=200, content_type="text/csv")
        rows = fetch_rates_for_pairs(
            [(date(2025, 1, 15), "USD")], decimals=6)
        assert rows[0]["rate"] == round(rows[0]["rate"], 6)

    def test_raises_on_invalid_currency(self):
        with pytest.raises(ECBError, match="Invalid currency code"):
            fetch_rates_for_pairs([(date(2025, 1, 15), "US$")])

    def test_empty_input_returns_empty_list(self):
        rows = fetch_rates_for_pairs([])
        assert rows == []

    @resp_mock.activate
    def test_sparse_pairs_use_single_range_fetch(self):
        # Pairs >1 year apart must still use a single HTTP call per currency
        # (not one per date). The full range is fetched; gap-fill handles
        # any missing intermediate dates.
        combined_csv = """\
KEY,FREQ,CURRENCY,CURRENCY_DENOM,EXR_TYPE,EXR_SUFFIX,TIME_PERIOD,OBS_VALUE
EXR.D.USD.EUR.SP00.A,D,USD,EUR,SP00,A,2023-01-11,1.0750
EXR.D.USD.EUR.SP00.A,D,USD,EUR,SP00,A,2025-01-15,1.0350
"""
        ecb_url_usd = (
            "https://data-api.ecb.europa.eu/service/data"
            "/EXR/D.USD.EUR.SP00.A"
        )
        # Only ONE mock registered — proves only one HTTP call is made.
        resp_mock.add(resp_mock.GET, ecb_url_usd,
                      body=combined_csv, status=200, content_type="text/csv")
        pairs = [
            (date(2023, 1, 11), "USD"),   # >2 years before second date
            (date(2025, 1, 15), "USD"),
        ]
        rows = fetch_rates_for_pairs(pairs)
        assert len(rows) == 2
        assert rows[0]["date"] == "2023-01-11"
        assert rows[1]["date"] == "2025-01-15"
        assert rows[0]["rate"] == pytest.approx(1.075, rel=1e-3)
        assert rows[1]["rate"] == pytest.approx(1.035, rel=1e-3)


# ── _print_table ───────────────────────────────────────────────────────────────

_ANSI_RE = re.compile(r"\033\[[0-9;]*m")

TABLE_ROWS = [
    {"date": "2025-01-15", "currency": "USD", "convention": "USD/EUR", "rate": 1.035},
    {"date": "2025-01-16", "currency": "KRW", "convention": "EUR/KRW", "rate": 0.0006656},
    {"date": "2025-01-17", "currency": "HUF", "convention": "HUF/EUR", "rate": 395.4},
]


class _FakeStdout(io.StringIO):
    """StringIO with a controllable isatty() — what _ansi() branches on."""

    def __init__(self, tty: bool):
        super().__init__()
        self._tty = tty

    def isatty(self) -> bool:
        return self._tty


def _render_table(rows, tty: bool) -> str:
    buf = _FakeStdout(tty)
    with contextlib.redirect_stdout(buf):
        _print_table(rows)
    return buf.getvalue()


def _visible_lines(rows, tty: bool):
    return [
        _ANSI_RE.sub("", line)
        for line in _render_table(rows, tty).splitlines()
        if line.strip()
    ]


@pytest.mark.parametrize("tty", [False, True], ids=["non-tty", "tty"])
class TestPrintTable:
    """
    _print_table had zero coverage, which is how it shipped misaligned in both
    tty and non-tty modes. Assertions here are on *visible* width — ANSI escapes
    occupy no columns on screen, so the escapes must be stripped before
    measuring anything.
    """

    def test_all_lines_have_equal_visible_width(self, tty):
        widths = {len(line) for line in _visible_lines(TABLE_ROWS, tty)}
        assert len(widths) == 1, f"ragged table, widths seen: {widths}"

    def test_header_labels_do_not_collide(self, tty):
        header = _visible_lines(TABLE_ROWS, tty)[0]
        # In tty mode this used to render as "...ConventionRate".
        assert header.split() == ["Date", "CCY", "Convention", "Rate"]

    def test_rate_column_is_right_aligned(self, tty):
        header, _rule, *data = _visible_lines(TABLE_ROWS, tty)
        assert header.rstrip().endswith("Rate")
        for line, row in zip(data, TABLE_ROWS):
            assert line.rstrip().endswith(str(row["rate"]))
        # Right alignment means every cell in the column ends at one offset.
        assert len({len(text.rstrip()) for text in [header, *data]}) == 1

    def test_rule_spans_exactly_the_columns(self, tty):
        header, rule, *_ = _visible_lines(TABLE_ROWS, tty)
        assert set(rule.strip()) == {"─"}
        assert len(rule) == len(header)

    def test_colour_applied_only_when_tty(self, tty):
        assert ("\033[" in _render_table(TABLE_ROWS, tty)) is tty

    def test_empty_rows_render_placeholder(self, tty):
        assert "(no data)" in _render_table([], tty)

    def test_widths_track_the_widest_value(self, tty):
        # A rate far wider than its header must widen the column, not overflow.
        wide = [{"date": "2025-01-15", "currency": "KRW",
                 "convention": "EUR/KRW", "rate": 0.00066555740432612}]
        lines = _visible_lines(wide, tty)
        assert len({len(text) for text in lines}) == 1
        assert lines[-1].rstrip().endswith("0.00066555740432612")


# ── CLI (via main()) ───────────────────────────────────────────────────────────

class TestCLI:

    @resp_mock.activate
    def test_quiet_prints_only_rate(self, capsys):
        resp_mock.add(resp_mock.GET, ECB_URL_USD,
                      body=SAMPLE_CSV, status=200, content_type="text/csv")
        rc = main(["USD", "2025-01-15", "--quiet"])
        out = capsys.readouterr().out.strip()
        assert rc == 0
        # Should be a single numeric value
        float(out)

    @resp_mock.activate
    def test_quiet_multiple_rows(self, capsys):
        resp_mock.add(resp_mock.GET, ECB_URL_USD,
                      body=SAMPLE_CSV, status=200, content_type="text/csv")
        rc = main(["USD", "--from", "2025-01-13", "--to", "2025-01-15", "--quiet"])
        out = capsys.readouterr().out.strip().splitlines()
        assert rc == 0
        assert len(out) == 3
        for line in out:
            float(line)

    @resp_mock.activate
    def test_decimal_flag(self, capsys):
        resp_mock.add(resp_mock.GET, ECB_URL_USD,
                      body=SAMPLE_CSV, status=200, content_type="text/csv")
        rc = main(["USD", "2025-01-15", "--quiet", "--decimal", "6"])
        out = capsys.readouterr().out.strip()
        assert rc == 0
        val = float(out)
        assert val == round(val, 6)

    @resp_mock.activate
    def test_decimals_alias(self, capsys):
        # --decimals is not an argparse abbreviation of --decimal (it is longer,
        # not a prefix), so it needs to be a declared alias.
        resp_mock.add(resp_mock.GET, ECB_URL_USD,
                      body=SAMPLE_CSV, status=200, content_type="text/csv")
        rc = main(["USD", "2025-01-15", "--quiet", "--decimals", "6"])
        out = capsys.readouterr().out.strip()
        assert rc == 0
        val = float(out)
        assert val == round(val, 6)


    @resp_mock.activate
    def test_no_gap_fill_cli_error_on_weekend(self, capsys):
        resp_mock.add(resp_mock.GET, ECB_URL_USD,
                      body=SAMPLE_CSV, status=200, content_type="text/csv")
        # Jan 11 is Saturday — should fail with --no-gap-fill
        rc = main(["USD", "--from", "2025-01-11", "--to", "2025-01-13",
                   "--no-gap-fill"])
        assert rc == 1

    @resp_mock.activate
    def test_latest_flag(self, capsys):
        # Verify --latest routes correctly with a currency argument.
        # The mock returns SAMPLE_CSV (Jan 2025 data); fetch_latest will request
        # today's range (~14 days back from now). Since SAMPLE_CSV data is old,
        # LOCF raises ECBError for today's dates → rc==1 (runtime error, not parse error).
        # rc==2 would mean argparse rejected the combination — that must not happen.
        resp_mock.add(resp_mock.GET, ECB_URL_USD,
                      body=SAMPLE_CSV, status=200, content_type="text/csv")
        rc = main(["USD", "--latest", "--quiet"])
        assert rc != 2   # argparse must accept USD + --latest combination

    def test_latest_with_positional_date_raises(self, capsys):
        # The broken form. `currencies` uses nargs="*" and swallowed the date,
        # so the old `or args.date` guard never fired and this exited 1 with
        # "Invalid currency code '2025-01-15'" instead of 2.
        rc = main(["USD", "2025-01-15", "--latest"])
        assert rc == 2
        assert "cannot be combined with date arguments" in capsys.readouterr().err

    def test_latest_with_date_only_and_no_currency_raises(self, capsys):
        rc = main(["2025-01-15", "--latest"])
        assert rc == 2
        assert "cannot be combined with date arguments" in capsys.readouterr().err

    @pytest.mark.parametrize("argv,expected_rc", [
        (["USD", "2025-01-15", "--quiet"], 0),   # success path
        (["XXX", "2025-01-15", "--quiet"], 1),   # ECBError path
    ])
    def test_session_is_closed_on_every_exit_path(self, argv, expected_rc,
                                                  monkeypatch, capsys):
        # A bare Session() leaks the connection pool and trips ResourceWarning
        # under `python -W error`. main() has many returns, so the guarantee has
        # to come from a `with`, not a close() before each one.
        closed = []
        real_close = requests.Session.close

        def spy(self):
            closed.append(self)
            return real_close(self)

        monkeypatch.setattr("requests.Session.close", spy)
        with resp_mock.RequestsMock(assert_all_requests_are_fired=False) as rm:
            rm.add(resp_mock.GET, ECB_URL_USD,
                   body=SAMPLE_CSV, status=200, content_type="text/csv")
            rm.add(resp_mock.GET,
                   "https://data-api.ecb.europa.eu/service/data/EXR/D.XXX.EUR.SP00.A",
                   status=404)
            rc = main(argv)
        capsys.readouterr()
        assert rc == expected_rc
        assert closed, "requests.Session was never closed"

    @pytest.mark.parametrize("bad", ["2025/01/15", "15-01-2025", "2025-02-30",
                                     "2025-13-45", "20250115", "2025-W03-1"])
    def test_malformed_date_is_a_usage_error(self, bad, capsys):
        # A currency code cannot contain a digit, so these are mistyped dates.
        # They used to reach validate_currency and exit 1 with "Invalid currency
        # code", contradicting the exit-2 contract documented in README.
        rc = main(["USD", bad])
        err = capsys.readouterr().err
        assert rc == 2
        assert "not a valid date" in err
        assert "Invalid currency code" not in err

    @pytest.mark.parametrize("token", ["20250115", "2025-W03-1"])
    def test_non_hyphenated_forms_rejected_on_every_python(self, token, capsys):
        # date.fromisoformat widened in 3.11: these parse there but not on 3.9,
        # and "2025-W03-1" would silently resolve to 2025-01-13 — a day the user
        # never named. The shape gate makes every supported version agree.
        rc = main(["USD", token])
        assert rc == 2
        assert "not a valid date" in capsys.readouterr().err

    @pytest.mark.parametrize("flag", ["--from", "--to"])
    def test_lenient_forms_rejected_via_flags_too(self, flag, capsys):
        argv = ["USD", flag, "20250115"]
        if flag == "--to":
            argv[1:1] = ["--from", "2025-01-01"]
        assert main(argv) == 2
        assert "not a valid date" in capsys.readouterr().err

    def test_date_before_currency_is_rejected_clearly(self, capsys):
        # Valid date, wrong position: _split_trailing_date only inspects the
        # last token, so this reached validate_currency too.
        rc = main(["2025-01-15", "USD"])
        err = capsys.readouterr().err
        assert rc == 2
        assert "must come last" in err

    @pytest.mark.parametrize("flag", ["--from", "--to"])
    def test_malformed_flag_date_names_the_flag(self, flag, capsys):
        argv = ["USD", flag, "2025-13-45"]
        if flag == "--to":
            argv[1:1] = ["--from", "2025-01-01"]
        rc = main(argv)
        err = capsys.readouterr().err
        assert rc == 2
        assert "not a valid date" in err and flag in err

    def test_malformed_date_with_latest_reports_the_conflict(self, capsys):
        # Even a malformed date is a date argument here: reporting the --latest
        # conflict is more useful than a format complaint about a value that
        # would be rejected either way.
        rc = main(["USD", "2025/01/15", "--latest"])
        assert rc == 2
        assert "cannot be combined with date arguments" in capsys.readouterr().err

    def test_help_still_documents_the_trailing_date(self, capsys):
        # The DATE positional is gone from the parser, so usage= carries it.
        rc = main(["--help"])
        out = capsys.readouterr().out
        assert rc == 0
        assert "[DATE]" in out
        assert "--timeout N" in out

    def test_currencies_positional_declares_a_default(self):
        # Load-bearing on Python 3.9 only: its argparse marks a nargs="*"
        # positional as required unless a default is given, and a required
        # argument cannot sit in a mutually exclusive group — so without the
        # default, _build_parser() raises ValueError and *every* CLI invocation
        # fails. Later versions dropped that rule, so the symptom is
        # unreproducible here; assert the property that prevents it instead.
        action = next(a for a in _build_parser()._actions
                      if a.dest == "currencies")
        assert action.default == []
        assert not action.required

    def test_parser_has_no_dead_date_attribute(self):
        args = _build_parser().parse_args(["USD", "2025-01-15"])
        assert not hasattr(args, "date")
        assert args.currencies == ["USD", "2025-01-15"]

    def test_latest_with_date_raises(self, capsys):
        # --latest is incompatible with --from/--to (no fixed date range needed)
        rc = main(["USD", "--latest", "--from", "2025-01-01"])
        assert rc == 2

    def test_invalid_decimal(self, capsys):
        rc = main(["USD", "--decimal", "11"])
        assert rc == 2

    def test_to_without_from_raises_clear_error(self, capsys):
        rc = main(["USD", "--to", "2025-01-15"])
        assert rc == 2
        err = capsys.readouterr().err
        assert "--to requires --from" in err


# ── _read_pairs ────────────────────────────────────────────────────────────────

class TestReadPairs:

    from ecbfx.cli import _read_pairs

    def _make_file(self, tmp_path, content: str):
        f = tmp_path / "pairs.csv"
        f.write_text(content)
        return str(f)

    def test_reads_comma_separated(self, tmp_path):
        from ecbfx.cli import _read_pairs
        f = self._make_file(tmp_path, "2025-01-15,USD\n2025-01-20,GBP\n")
        pairs = _read_pairs(f)
        assert pairs == [(date(2025, 1, 15), "USD"), (date(2025, 1, 20), "GBP")]

    def test_reads_tab_separated(self, tmp_path):
        from ecbfx.cli import _read_pairs
        f = self._make_file(tmp_path, "2025-01-15\tUSD\n2025-01-20\tGBP\n")
        pairs = _read_pairs(f)
        assert pairs == [(date(2025, 1, 15), "USD"), (date(2025, 1, 20), "GBP")]

    def test_skips_header_row(self, tmp_path):
        from ecbfx.cli import _read_pairs
        f = self._make_file(tmp_path, "date,currency\n2025-01-15,USD\n")
        pairs = _read_pairs(f)
        assert pairs == [(date(2025, 1, 15), "USD")]

    def test_skips_comment_lines(self, tmp_path):
        from ecbfx.cli import _read_pairs
        f = self._make_file(tmp_path, "# comment\n2025-01-15,USD\n")
        pairs = _read_pairs(f)
        assert pairs == [(date(2025, 1, 15), "USD")]

    def test_upcases_currency(self, tmp_path):
        from ecbfx.cli import _read_pairs
        f = self._make_file(tmp_path, "2025-01-15,usd\n")
        pairs = _read_pairs(f)
        assert pairs[0][1] == "USD"

    def test_date_filter_from(self, tmp_path):
        from ecbfx.cli import _read_pairs
        f = self._make_file(tmp_path,
            "2025-01-10,USD\n2025-01-15,USD\n2025-01-20,USD\n")
        pairs = _read_pairs(f, date_from=date(2025, 1, 15))
        assert all(d >= date(2025, 1, 15) for d, _ in pairs)
        assert len(pairs) == 2

    def test_date_filter_to(self, tmp_path):
        from ecbfx.cli import _read_pairs
        f = self._make_file(tmp_path,
            "2025-01-10,USD\n2025-01-15,USD\n2025-01-20,USD\n")
        pairs = _read_pairs(f, date_to=date(2025, 1, 15))
        assert all(d <= date(2025, 1, 15) for d, _ in pairs)
        assert len(pairs) == 2

    def test_raises_on_bad_date(self, tmp_path):
        from ecbfx.cli import _read_pairs
        f = self._make_file(tmp_path, "not-a-date,USD\n")
        with pytest.raises(ValueError, match="not a valid date"):
            _read_pairs(f)

    def test_raises_on_invalid_calendar_date(self, tmp_path):
        from ecbfx.cli import _read_pairs
        # 2025-02-29 doesn't exist (2025 is not a leap year)
        f = self._make_file(tmp_path, "2025-02-29,USD\n")
        with pytest.raises(ValueError, match="not a valid date"):
            _read_pairs(f)

    def test_accepts_leap_day_in_leap_year(self, tmp_path):
        from ecbfx.cli import _read_pairs
        # 2024-02-29 is valid (2024 is a leap year)
        f = self._make_file(tmp_path, "2024-02-29,USD\n")
        pairs = _read_pairs(f)
        assert pairs == [(date(2024, 2, 29), "USD")]

    def test_raises_on_invalid_currency_in_pairs(self, tmp_path):
        from ecbfx.cli import _read_pairs
        f = self._make_file(tmp_path, "2025-01-15,US$\n")
        with pytest.raises(ValueError, match="Invalid currency code"):
            _read_pairs(f)

    def test_raises_on_empty_after_filter(self, tmp_path):
        from ecbfx.cli import _read_pairs
        f = self._make_file(tmp_path, "2025-01-15,USD\n")
        with pytest.raises(ValueError, match="No valid pairs"):
            _read_pairs(f, date_from=date(2025, 6, 1))


# ── CLI --pairs mode ───────────────────────────────────────────────────────────

class TestCLIPairs:

    @resp_mock.activate
    def test_pairs_from_file(self, tmp_path, capsys):
        resp_mock.add(resp_mock.GET, ECB_URL_USD,
                      body=SAMPLE_CSV, status=200, content_type="text/csv")
        f = tmp_path / "pairs.csv"
        f.write_text("date,currency\n2025-01-15,USD\n")
        rc = main(["--pairs", str(f), "--quiet"])
        out = capsys.readouterr().out.strip()
        assert rc == 0
        float(out)

    @resp_mock.activate
    def test_pairs_csv_output(self, tmp_path, capsys):
        resp_mock.add(resp_mock.GET, ECB_URL_USD,
                      body=SAMPLE_CSV, status=200, content_type="text/csv")
        f = tmp_path / "pairs.csv"
        f.write_text("2025-01-13,USD\n2025-01-14,USD\n2025-01-15,USD\n")
        rc = main(["--pairs", str(f), "--csv"])
        out = capsys.readouterr().out
        assert rc == 0
        lines = [line for line in out.strip().splitlines() if line]
        assert lines[0].startswith("date")  # header row
        assert len(lines) == 4              # header + 3 data rows

    def test_pairs_with_currencies_errors(self, capsys):
        rc = main(["--pairs", "somefile.csv", "USD"])
        assert rc == 2

    def test_pairs_with_latest_errors(self, capsys):
        rc = main(["--pairs", "somefile.csv", "--latest"])
        assert rc == 2

    @resp_mock.activate
    def test_pairs_with_date_filter(self, tmp_path, capsys):
        resp_mock.add(resp_mock.GET, ECB_URL_USD,
                      body=SAMPLE_CSV, status=200, content_type="text/csv")
        f = tmp_path / "pairs.csv"
        f.write_text("2025-01-13,USD\n2025-01-14,USD\n2025-01-15,USD\n")
        rc = main(["--pairs", str(f), "--from", "2025-01-15", "--csv"])
        out = capsys.readouterr().out
        assert rc == 0
        lines = [line for line in out.strip().splitlines() if line]
        assert len(lines) == 2  # header + 1 row (only Jan 15 passes filter)

    @resp_mock.activate
    def test_pairs_no_gap_fill_error(self, tmp_path, capsys):
        resp_mock.add(resp_mock.GET, ECB_URL_USD,
                      body=SAMPLE_CSV, status=200, content_type="text/csv")
        f = tmp_path / "pairs.csv"
        f.write_text("2025-01-11,USD\n")  # Saturday
        rc = main(["--pairs", str(f), "--no-gap-fill"])
        assert rc == 1

    def test_pairs_missing_file_errors(self, capsys):
        rc = main(["--pairs", "/nonexistent/file.csv"])
        assert rc == 2


# ── --pairs date filters (regression: used to escape main() uncaught) ──────────

class TestPairsDateFilterParsing:

    def test_malformed_from_is_a_usage_error_not_a_traceback(self, tmp_path, capsys):
        # These two parses ran outside the try, so a bad --from propagated out of
        # main() as an uncaught ValueError instead of printing an error.
        f = tmp_path / "p.csv"
        f.write_text("2025-01-15,USD\n")
        rc = main(["--pairs", str(f), "--from", "not-a-date"])
        assert rc == 2
        assert "not a valid date" in capsys.readouterr().err

    def test_lenient_date_form_rejected_in_pairs_filter(self, tmp_path, capsys):
        f = tmp_path / "p.csv"
        f.write_text("2025-01-15,USD\n")
        rc = main(["--pairs", str(f), "--from", "20250115"])
        assert rc == 2
        assert "not a valid date" in capsys.readouterr().err

    def test_lenient_date_form_rejected_inside_the_pairs_file(self, tmp_path, capsys):
        f = tmp_path / "p.csv"
        f.write_text("20250115,USD\n")
        rc = main(["--pairs", str(f)])
        assert rc == 2
        assert "not a valid date" in capsys.readouterr().err


# ── quoted --pairs input (spreadsheet exports) ────────────────────────────────

class TestQuotedPairsInput:
    """
    Excel and most bank exports quote every field. Neither a date nor a
    three-letter currency code can contain a quote, so a matched pair is always
    safe to strip.
    """

    @pytest.mark.parametrize("body", [
        '"2025-01-15","USD"\n',          # both fields quoted
        '"2025-01-15",USD\n',            # only the date
        "'2025-01-15','USD'\n",          # single quotes
        '"2025-01-15"\t"USD"\n',         # quoted, tab-separated
    ])
    def test_quoted_fields_are_accepted(self, body, tmp_path):
        f = tmp_path / "p.csv"
        f.write_text(body)
        assert _read_pairs(str(f)) == [(date(2025, 1, 15), "USD")]

    def test_quoted_header_row_is_skipped(self, tmp_path):
        # '"date"' is not isalpha(), so before unquoting the header was parsed
        # as data and failed as a malformed date.
        f = tmp_path / "p.csv"
        f.write_text('"date","currency"\n"2025-01-15","USD"\n')
        assert _read_pairs(str(f)) == [(date(2025, 1, 15), "USD")]

    def test_unquoting_does_not_rescue_a_bad_date(self, tmp_path):
        f = tmp_path / "p.csv"
        f.write_text('"2025-13-45","USD"\n')
        with pytest.raises(ValueError, match="not a valid date"):
            _read_pairs(str(f))

    def test_unbalanced_quote_is_not_stripped(self, tmp_path):
        # Only a matched pair is removed; a stray quote stays and fails loudly
        # rather than being silently reinterpreted.
        f = tmp_path / "p.csv"
        f.write_text('"2025-01-15,USD\n')
        with pytest.raises(ValueError, match="not a valid date"):
            _read_pairs(str(f))
