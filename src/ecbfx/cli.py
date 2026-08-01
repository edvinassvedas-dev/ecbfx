"""
ecbfx.cli
==========
Command-line interface for ECB FX rate lookup.

Usage examples live in the parser's epilog, which is what `ecbfx --help` prints —
keeping a second copy here only guarantees the two drift apart.
"""

from __future__ import annotations

import argparse
import contextlib
import csv
import re
import sys
from datetime import date
from typing import List, Optional, Tuple

import requests

from .api import (ECBError, fetch_latest, fetch_rates, fetch_rates_for_pairs,
                  package_version, validate_currency)


# ── Formatting ─────────────────────────────────────────────────────────────────

# ANSI colours (suppressed when stdout is not a tty)
def _ansi(code: str, text: str) -> str:
    if not sys.stdout.isatty():
        return text
    return f"\033[{code}m{text}\033[0m"

DIM    = lambda t: _ansi("2",  t)
BOLD   = lambda t: _ansi("1",  t)
CYAN   = lambda t: _ansi("36", t)
GREEN  = lambda t: _ansi("32", t)
RED    = lambda t: _ansi("31", t)


PLAIN   = lambda t: t
INDENT  = "  "
GUTTER  = 2

_HEADERS = ("Date", "CCY", "Convention", "Rate")
# One colour per column, header row excepted (it is uniformly BOLD).
_COLOURS = (CYAN, PLAIN, DIM, GREEN)


def _print_table(rows: List[dict]) -> None:
    """Pretty-print rows as an aligned table to stdout."""
    if not rows:
        print(DIM("  (no data)"))
        return

    cells = [
        (r["date"], r["currency"], r["convention"], str(r["rate"]))
        for r in rows
    ]

    # Size each column against its header label as well as its data: the label
    # "Convention" is wider than a value like "USD/EUR", and sizing on the data
    # alone is what made the header labels run together in tty mode.
    widths = [
        max(len(head), *(len(row[i]) for row in cells))
        for i, head in enumerate(_HEADERS)
    ]

    def _row(values, colours) -> str:
        # Pad first, colour second. ANSI escapes occupy no width on screen but
        # do count against an f-string field width, and the overhead varies by
        # code (BOLD/DIM 8, CYAN/GREEN 9, non-tty 0), so padding an
        # already-coloured string cannot align.
        painted = []
        for i, (text, width) in enumerate(zip(values, widths)):
            last = i == len(widths) - 1
            painted.append(colours[i](text.rjust(width) if last
                                      else text.ljust(width)))
        return INDENT + (" " * GUTTER).join(painted)

    # The separator spans exactly the columns plus the gutters between them,
    # derived from the same widths rather than a fourth ad-hoc formula.
    rule_width = sum(widths) + GUTTER * (len(widths) - 1)

    print(_row(_HEADERS, (BOLD,) * len(_HEADERS)))
    print(INDENT + DIM("─" * rule_width))
    for row in cells:
        print(_row(row, _COLOURS))
    print()


def _print_csv(rows: List[dict]) -> None:
    """Write rows as CSV to stdout."""
    if not rows:
        return
    writer = csv.DictWriter(
        sys.stdout,
        fieldnames=["date", "currency", "convention", "rate"],
        lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)


def _print_quiet(rows: List[dict]) -> None:
    """Print only the rate value(s), one per line. Ideal for scripting."""
    for r in rows:
        print(r["rate"])


def _output(rows: List[dict], args: argparse.Namespace) -> None:
    """Route to the correct output formatter."""
    if args.quiet:
        _print_quiet(rows)
    elif args.csv:
        _print_csv(rows)
    else:
        _print_table(rows)


# ── Pairs input ────────────────────────────────────────────────────────────────

def _unquote(field: str) -> str:
    """
    Trim whitespace and one matched pair of surrounding quotes.

    Spreadsheet and bank exports quote every field by default, and neither a
    date nor a three-letter currency code can legitimately contain a quote, so
    removing a matched pair can never alter a valid value.

    This is not CSV quoting: a separator *inside* a quoted field still splits
    the line. Supporting that would mean parsing properly, which the comma /
    tab / space heuristic below deliberately does not do.
    """
    field = field.strip()
    if len(field) >= 2 and field[0] == field[-1] and field[0] in "\"'":
        return field[1:-1].strip()
    return field


def _read_pairs(
    source: str,
    date_from: Optional[date] = None,
    date_to:   Optional[date] = None,
) -> List[Tuple[date, str]]:
    """
    Read (date, currency) pairs from a file or stdin.

    source   : path to a CSV/TSV file, or "-" to read from stdin
    date_from: optional lower bound filter (inclusive)
    date_to  : optional upper bound filter (inclusive)

    One pair per line, date first: "2025-01-15,USD". The separator may be a
    comma, tab or single space. An all-alphabetic first field is treated as a
    header row and skipped; lines starting with '#' are comments.
    """
    pairs: List[Tuple[date, str]] = []
    seen_header = False

    ctx = contextlib.ExitStack()
    if source == "-":
        fh = sys.stdin
    else:
        fh = ctx.enter_context(open(source, encoding="utf-8-sig"))

    with ctx:
        for lineno, raw in enumerate(fh, 1):
            line = raw.strip()
            if not line or line.startswith("#"):
                continue

            # Detect separator: comma, tab, or space
            if "\t" in line:
                parts = line.split("\t", 1)
            elif "," in line:
                parts = line.split(",", 1)
            else:
                parts = line.split(None, 1)

            if len(parts) < 2:
                raise ValueError(
                    f"Line {lineno}: expected 'date,currency', got: {line!r}"
                )

            raw_date, raw_ccy = _unquote(parts[0]), _unquote(parts[1])

            # Skip a header row only if the first field is purely alphabetic
            # (e.g. "date", "Date", "DATE"). This correctly accepts:
            #   "date,currency"    → skip as header ✓
            # And correctly rejects as malformed (not silently skipped):
            #   "not-a-date,USD"   → '-' makes isalpha() False → error ✓
            #   "2025-02-29,USD"   → digits make isalpha() False → error ✓
            if not seen_header:
                seen_header = True
                if raw_date.isalpha():
                    continue  # purely alphabetic label → header row, skip

            try:
                d = _parse_date(raw_date)
            except ValueError as exc:
                raise ValueError(f"Line {lineno}: {exc}") from exc

            try:
                raw_ccy = validate_currency(raw_ccy)
            except ECBError as exc:
                raise ValueError(f"Line {lineno}: {exc}") from exc

            # Apply optional date filters
            if date_from and d < date_from:
                continue
            if date_to and d > date_to:
                continue

            pairs.append((d, raw_ccy))

    if not pairs:
        raise ValueError(
            "No valid pairs found in input"
            + (f" after applying date filters ({date_from} → {date_to})"
               if date_from or date_to else "") + "."
        )

    return pairs


# ── Argument parsing ───────────────────────────────────────────────────────────

def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ecbfx",
        # Set explicitly: a trailing DATE is accepted (see _split_trailing_date)
        # but is consumed by the CCY positional, so argparse cannot infer it.
        usage=(
            "%(prog)s [-h] [--latest] [--from YYYY-MM-DD] [--to YYYY-MM-DD] [--direct]\n"
            "             [--no-gap-fill] [--decimal N] [--timeout N] [--quiet] [--csv]\n"
            "             [--version] [--pairs FILE|- | CCY ...] [DATE]"
        ),
        description=(
            "Fetch EUR foreign exchange rates from the ECB SDMX API.\n\n"
            "CONVENTION\n"
            "  Indirect (default) : foreign units per 1 EUR  e.g. 1 EUR = 1.0830 USD\n"
            "  Direct (--direct)  : EUR per 1 foreign unit   e.g. 1 USD = 0.9234 EUR\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "examples:\n"
            "  ecbfx USD\n"
            "  ecbfx USD 2025-01-15\n"
            "  ecbfx USD GBP CHF 2025-01-15\n"
            "  ecbfx USD GBP --from 2025-01-01 --to 2025-03-31\n"
            "  ecbfx USD --from 2025-01-01 --to 2025-01-31 --direct\n"
            "  ecbfx USD --from 2025-01-01 --to 2025-01-31 --csv > rates.csv\n"
            "  ecbfx USD --latest\n"
            "  ecbfx USD --latest --quiet\n"
            "  ecbfx USD --decimal 6\n"
            "  ecbfx USD 2025-01-13 --no-gap-fill\n"
            "  ecbfx --pairs transactions.csv --direct --csv\n"
            "  ecbfx --pairs - --direct --csv < transactions.csv\n"
            "  cat transactions.csv | ecbfx --pairs - --quiet\n"
        ),
    )

    # ── Mode selection (mutually exclusive) ──────────────────────────────────
    # --pairs and positional CCY codes are mutually exclusive.
    # --latest is a separate flag that works alongside CCY positional args.
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "currencies",
        nargs="*",
        # `default` is load-bearing, not cosmetic. Python 3.9's argparse marks a
        # nargs="*" positional as required when no default is given, and a
        # required argument cannot sit in a mutually-exclusive group — so
        # omitting this raises ValueError at parser construction, breaking every
        # CLI invocation on 3.9. Later versions dropped that rule, which is why
        # it only shows up at the bottom of the supported range.
        default=[],
        metavar="CCY",
        help="ISO 4217 currency code(s), e.g. USD GBP CHF",
    )
    mode.add_argument(
        "--pairs", dest="pairs_source", default=None, metavar="FILE|-",
        help=(
            "Read (date, currency) pairs from FILE or stdin (-). "
            "One pair per line: '2025-01-15,USD'. "
            "Comma, tab, or space separators are all accepted. "
            "An optional header row (first line starting with a non-date) "
            "and comment lines starting with '#' are skipped automatically."
        ),
    )

    parser.add_argument(
        "--latest", action="store_true", default=False,
        help="Return the most recent available rate, regardless of today's date.",
    )

    # Do not add a `date` positional: `currencies` uses nargs="*" and consumes
    # every positional, so a second one can never receive a value.
    # _split_trailing_date() recovers a trailing date from the tail instead.
    parser.add_argument(
        "--from", dest="date_from", default=None, metavar="YYYY-MM-DD",
        help="Start of date range (inclusive). Also filters --pairs input.",
    )
    parser.add_argument(
        "--to", dest="date_to", default=None, metavar="YYYY-MM-DD",
        help=(
            "End of date range (inclusive). Also filters --pairs input. "
            "Requires --from when used in range mode."
        ),
    )
    parser.add_argument(
        "--direct", action="store_true", default=False,
        help="Return EUR per 1 foreign unit (inverted). Default: foreign units per 1 EUR.",
    )
    parser.add_argument(
        "--no-gap-fill", dest="no_gap_fill", action="store_true", default=False,
        help=(
            "Strict mode: raise an error if a requested date has no ECB rate "
            "(e.g. weekend or public holiday) instead of substituting the "
            "nearest available rate."
        ),
    )
    parser.add_argument(
        "--decimal", "--decimals", dest="decimals", type=int, default=4, metavar="N",
        help="Number of decimal places in the output rate (default: 4).",
    )
    parser.add_argument(
        "--timeout", dest="timeout", type=int, default=30, metavar="N",
        help=(
            "HTTP request timeout in seconds (default: 30). Applies per attempt; "
            "a failed fetch is retried up to 3 times with backoff."
        ),
    )
    parser.add_argument(
        "--quiet", "-q", action="store_true", default=False,
        help=(
            "Print only the rate value(s), one per line. "
            "Useful for shell scripting: $(ecbfx USD --quiet)"
        ),
    )
    parser.add_argument(
        "--csv", action="store_true", default=False,
        help="Output as CSV instead of a formatted table.",
    )
    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {package_version()}",
    )

    return parser


# date.fromisoformat was widened in 3.11 and now also accepts "20250115" and
# ISO week dates like "2025-W03-1". Against requires-python = ">=3.9" that means
# the same input parses differently depending on the interpreter, and a week date
# silently resolves to a day nobody named. Gate on the shape first so every
# supported version behaves identically.
_ISO_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


def _is_iso_date(token: str) -> bool:
    if not _ISO_DATE_RE.fullmatch(token):
        return False
    try:
        date.fromisoformat(token)
    except ValueError:
        return False
    return True


def _is_date_attempt(token: str) -> bool:
    """
    Whether a positional was meant as a date rather than a currency code.

    `_CCY_RE` is `[A-Z]{3}`, so a currency can never contain a digit. Anything
    digit-bearing in the positional list is a date the user typed, valid or not.
    """
    return any(ch.isdigit() for ch in token)


def _parse_date(token: str, flag: Optional[str] = None) -> date:
    """Parse YYYY-MM-DD, raising a ValueError that main() routes to exit 2."""
    if _ISO_DATE_RE.fullmatch(token):
        try:
            return date.fromisoformat(token)
        except ValueError:
            pass
    where = f" for {flag}" if flag else ""
    raise ValueError(
        f"{token!r} is not a valid date{where}. "
        "Expected YYYY-MM-DD, e.g. 2025-01-15."
    )


def _split_trailing_date(currencies: List[str]) -> Tuple[List[str], Optional[str]]:
    """
    Split a trailing ISO-date token off the positional arguments.

    `currencies` is declared with nargs="*", so it swallows every positional —
    `ecbfx USD GBP 2025-01-15` arrives as ["USD", "GBP", "2025-01-15"]. This is
    the only way to recover the date; a separate `date` positional can never be
    reached.

    Returns (currencies_without_date, date_token_or_None).
    """
    if currencies and _is_iso_date(currencies[-1]):
        return list(currencies[:-1]), currencies[-1]
    return list(currencies), None


def _resolve_dates(args: argparse.Namespace):
    """
    Resolve the final (start, end) date pair for range mode.

    Precedence:
      1. --latest flag                   → handled separately in main()
      2. --pairs flag                    → handled separately in main()
      3. Trailing positional DATE        → single date
      4. --from / --to flags             → explicit range
      5. No date arguments               → today (single date)
    """
    today = date.today()

    currencies, positional_date = _split_trailing_date(list(args.currencies))

    # Whatever is left must be currency codes. A digit-bearing leftover is a
    # date the user typed — either malformed, or correct but not in the trailing
    # position where it can be recognised. Reporting it here keeps it a usage
    # error; falling through would surface it as "Invalid currency code
    # '2025/01/15'" at exit 1, which is neither accurate nor the documented code.
    for token in currencies:
        if not _is_date_attempt(token):
            continue
        if _is_iso_date(token):
            raise ValueError(
                f"Date {token!r} must come last, after the currency codes — "
                "e.g. 'ecbfx USD GBP 2025-01-15'."
            )
        _parse_date(token)      # malformed: raises with the date message

    if not currencies:
        raise ValueError("At least one currency code is required.")

    if positional_date:
        if args.date_from or args.date_to:
            raise ValueError(
                "Positional DATE and --from/--to cannot be used together."
            )
        d = _parse_date(positional_date)
        return currencies, d, d

    start = _parse_date(args.date_from, "--from") if args.date_from else today
    end   = _parse_date(args.date_to, "--to")     if args.date_to   else (
        start if args.date_from else today
    )

    if args.date_to and not args.date_from:
        raise ValueError(
            "--to requires --from. "
            "Please provide a start date, e.g. --from 2025-01-01 --to 2025-03-31"
        )

    if end < start:
        raise ValueError("--to date must not be earlier than --from date.")

    return currencies, start, end


# ── Entry point ────────────────────────────────────────────────────────────────

def main(argv: List[str] | None = None) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        # argparse calls sys.exit() on usage errors; convert to return code
        # so callers (and tests) always get an integer back.
        return int(exc.code) if exc.code is not None else 0

    # ── Validate decimals ──────────────────────────────────────────────────────
    if args.decimals < 0 or args.decimals > 10:
        print(RED("Error: --decimal must be between 0 and 10."), file=sys.stderr)
        return 2

    if args.timeout <= 0:
        print(RED("Error: --timeout must be a positive number of seconds."),
              file=sys.stderr)
        return 2

    # Shared session reuses TCP connections across all fetch calls, and the
    # `with` closes it on every exit path — a bare Session() leaks the
    # connection pool and emits ResourceWarning under `python -W error`.
    with requests.Session() as session:

        # ── --pairs mode ───────────────────────────────────────────────────────────
        if args.pairs_source is not None:
            if args.latest:
                print(RED("Error: --pairs cannot be combined with --latest."),
                      file=sys.stderr)
                return 2
            # Parsed under a guard: these used to run bare, so a malformed
            # --from escaped main() as an uncaught ValueError traceback.
            try:
                date_from = _parse_date(args.date_from, "--from") if args.date_from else None
                date_to   = _parse_date(args.date_to, "--to")     if args.date_to   else None
            except ValueError as exc:
                print(RED(f"Error: {exc}"), file=sys.stderr)
                return 2

            try:
                pairs = _read_pairs(args.pairs_source, date_from, date_to)
            except (ValueError, OSError) as exc:
                print(RED(f"Error reading pairs: {exc}"), file=sys.stderr)
                return 2

            if not args.quiet and not args.csv and sys.stdout.isatty():
                conv   = "direct (EUR/CCY)" if args.direct else "indirect (CCY/EUR)"
                strict = "  ·  strict (no gap fill)" if args.no_gap_fill else ""
                print(DIM(f"\n  ECB rates  {len(pairs)} pairs  ·  {conv}{strict}\n"))

            try:
                rows = fetch_rates_for_pairs(
                    pairs,
                    direct=args.direct,
                    decimals=args.decimals,
                    gap_fill=not args.no_gap_fill,
                    session=session,
                    timeout=args.timeout,
                )
            except ECBError as exc:
                print(RED(f"Error: {exc}"), file=sys.stderr)
                return 1

            _output(rows, args)
            return 0

        # ── --latest mode ──────────────────────────────────────────────────────────
        if args.latest:
            # A trailing date is a positional, so it lands in args.currencies —
            # `ecbfx USD 2025-01-15 --latest` must be rejected as a usage error, not
            # fail later with "Invalid currency code '2025-01-15'".
            currencies, trailing_date = _split_trailing_date(list(args.currencies))
            # A malformed date is still a date argument for this guard's
            # purposes — reporting the conflict is more useful than a format
            # complaint about a value that would be rejected regardless.
            supplied_a_date = bool(trailing_date) or any(
                _is_date_attempt(t) for t in currencies
            )
            if args.date_from or args.date_to or supplied_a_date:
                print(RED("Error: --latest cannot be combined with date arguments."),
                      file=sys.stderr)
                return 2
            if not currencies:
                print(RED("Error: at least one currency code is required with --latest."),
                      file=sys.stderr)
                return 2
            if args.no_gap_fill:
                print(RED("Error: --latest and --no-gap-fill cannot be combined."),
                      file=sys.stderr)
                return 2
            try:
                rows = fetch_latest(currencies, direct=args.direct,
                                    decimals=args.decimals, session=session,
                                    timeout=args.timeout)
            except ECBError as exc:
                print(RED(f"Error: {exc}"), file=sys.stderr)
                return 1
            _output(rows, args)
            return 0

        # ── Normal date-range mode ─────────────────────────────────────────────────
        try:
            currencies, start, end = _resolve_dates(args)
        except ValueError as exc:
            print(RED(f"Error: {exc}"), file=sys.stderr)
            return 2

        if not args.quiet and not args.csv and sys.stdout.isatty():
            label  = str(start) if start == end else f"{start} → {end}"
            conv   = "direct (EUR/CCY)" if args.direct else "indirect (CCY/EUR)"
            strict = "  ·  strict (no gap fill)" if args.no_gap_fill else ""
            print(DIM(f"\n  ECB rates  {label}  ·  {conv}{strict}\n"))

        try:
            rows = fetch_rates(
                currencies, start, end,
                direct=args.direct,
                decimals=args.decimals,
                gap_fill=not args.no_gap_fill,
                session=session,
                timeout=args.timeout,
            )
        except ECBError as exc:
            print(RED(f"Error: {exc}"), file=sys.stderr)
            return 1

        _output(rows, args)
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
