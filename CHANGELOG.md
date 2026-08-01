# Changelog

## 0.2.1 — 2026-08-01
- Added: `--pairs` now tolerates quoted fields, so a spreadsheet or bank export
  (`"2025-01-15","USD"`) is read as-is instead of failing as a malformed date.
  A quoted header row is now skipped correctly too
- Added: `py.typed`, so type checkers now use the package's annotations instead
  of treating it as untyped
- Fixed: **the CLI did not work at all on Python 3.9.** Its argparse marks a
  `nargs="*"` positional as required unless a default is given, and a required
  argument cannot sit in a mutually exclusive group, so building the parser raised
  `ValueError` before any command could run. 0.2.0 advertised 3.9 support and
  never had it
- Added: Python 3.14 to the supported-version classifiers, and CI now runs the
  suite on every advertised version (3.9-3.14) rather than none of them
- Fixed: `--pairs` with a malformed `--from`/`--to` crashed with an uncaught
  traceback instead of reporting a usage error
- Changed: dates must be written `YYYY-MM-DD` everywhere. Python 3.11 widened
  `date.fromisoformat`, so `20250115` and ISO week dates like `2025-W03-1` were
  accepted on new interpreters and rejected on old ones — and a week date
  resolved to a day the user never named. All supported versions now agree
- Fixed: a mistyped date was reported as an invalid currency code and exited 1
  instead of 2 — `ecbfx USD 2025/01/15` now says the date is invalid. Also covers
  a valid date given before the currency codes, and names the offending flag when
  `--from`/`--to` is malformed
- Changed: `fetch_rates()` now collapses duplicate currencies, so
  `fetch_rates(["USD", "usd"])` makes one HTTP call and returns one row per
  date instead of two. `fetch_rates_for_pairs()` already behaved this way
- Fixed: the CLI closes its HTTP session on every exit path; it previously
  leaked the connection pool and emitted `ResourceWarning` under `-W error`
- Fixed: the gap-fill error now says "calendar days" — `MAX_GAP_DAYS` counts
  calendar days, and "days" read as business days in a finance context
- Fixed: `resolve_rate()`'s docstring described falling back to the *nearest*
  available date with a tie-break rule. It has always used the most recent
  *prior* date only, and no tie is possible
- Added: `--timeout N` (default 30), and a `timeout` parameter on `fetch_rates()`,
  `fetch_rates_for_pairs()` and `fetch_latest()`. `fetch_ecb_raw()` documented one
  but no caller forwarded it, so a hung connection blocked the CLI for ~96s with
  no way to shorten it
- Fixed: `ecbfx USD 2025-01-15 --latest` exited 1 with "Invalid currency code
  '2025-01-15'" instead of 2 with the usage error. The dead `DATE` positional it
  relied on could never receive a value and has been removed
- Fixed: an HTML error page from the ECB is now retried rather than failing on the
  first attempt — the error already claimed the API "may be temporarily
  unavailable", but no retry followed
- Fixed: `fetch_rates()` with `start` after `end` returned an empty list after
  making a pointless HTTP request; it now raises `ECBError` before any request
- Changed: currency validation now requires exactly three letters. `US`, `AB`,
  `USDD` and `EURR` were accepted and passed through to the ECB, which cannot
  serve them
- Fixed: `--direct` lost most of the rate for high-ratio currencies — `ecbfx KRW
  --direct` reported `0.0007` instead of `0.0006656`, a 5.2% error. `decimals`
  is now a floor on significant digits when inverting, so JPY, HUF and KRW keep
  full precision. **Output changes for direct mode on rates above 10 only**;
  rates below 10 (USD, GBP, CHF, …) are byte-identical to 0.2.0
- Fixed: the default table output was misaligned in both tty and non-tty modes —
  column widths were measured on uncoloured text but applied to coloured text,
  and header labels ran together (`ConventionRate`) in a terminal
- Fixed: `fetch_latest()` raised a misleading "not supported by ECB" error for
  currency codes with surrounding spaces (e.g. `" usd "`), which every other
  entry point accepts
- Fixed: a UTF-8 BOM in the ECB response could be reported as "Unexpected ECB
  response structure" on a payload that was valid
- Added: `--decimals` accepted as an alias for `--decimal`
- Added: requests now send `User-Agent: ecbfx/<version>`
- Changed: the library installs a `logging.NullHandler`, so it no longer writes
  to the stderr of an embedding application that has not configured logging
- Changed: rates skipped for being non-positive are now logged, matching the
  existing behaviour for malformed rows

## 0.2.0 — 2026-05-01
- Added `fetch_rates_for_pairs()` — sparse transaction date support
- Added `fetch_latest()` — most recent available rate
- Added `validate_currency()` — public input validation
- Added `--pairs`, `--latest`, `--quiet`, `--decimal`, `--no-gap-fill` CLI flags
- LOCF gap-filling — always uses prior trading day, never look-ahead
- HTTP session reuse, exponential backoff with jitter
- Fixed: `re.fullmatch` for currency validation (trailing newline bypass)
