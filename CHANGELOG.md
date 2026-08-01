# Changelog

## 0.3.0 — 2026-08-01
- Removed `_validate_currency`, the deprecated alias for `validate_currency`
- Added `--timeout N`, and a `timeout` parameter on the three fetch functions
- Added `--decimals` as an alias for `--decimal`
- Added `py.typed` — annotations are now visible to type checkers
- Added Python 3.14 classifier; CI runs the suite on 3.9–3.14
- Added `User-Agent: ecbfx/<version>` on outgoing requests
- `--pairs` accepts quoted fields — spreadsheet exports work as-is
- Currency codes must now be exactly three letters (`US`, `USDD` were accepted)
- Dates must now be `YYYY-MM-DD` — `20250115` and ISO week dates parsed only on 3.11+
- `fetch_rates()` collapses duplicate currencies, matching `fetch_rates_for_pairs()`
- Library installs a `logging.NullHandler`; skipped non-positive rates are logged
- Fixed: CLI was unusable on Python 3.9 — argparse rejected the `nargs="*"` positional
- Fixed: `--direct` lost precision above ratio 10 — KRW gave `0.0007`, not `0.0006656`
- Fixed: table output misaligned in both tty and non-tty modes
- Fixed: mistyped dates reported as invalid currency codes, exit 1 instead of 2
- Fixed: `USD 2025-01-15 --latest` exited 1 — the unreachable `DATE` positional is gone
- Fixed: `--pairs` with a malformed `--from`/`--to` crashed with a traceback
- Fixed: `fetch_latest()` rejected padded codes (`" usd "`)
- Fixed: `fetch_rates()` with `start` after `end` fetched, then returned `[]`
- Fixed: HTML error pages from the ECB are retried instead of failing outright
- Fixed: a UTF-8 BOM could be reported as a bad payload
- Fixed: HTTP session is closed on every exit path (`ResourceWarning` under `-W error`)
- Fixed: gap-fill error says "calendar days"; `resolve_rate()` docstring matches the code

Minor bump, not a patch: currency and date validation both narrowed, duplicate
currencies collapse, an inverted range raises instead of returning `[]`, and
direct-mode output changes for rates above 10 (JPY, HUF, KRW). Rates below 10 —
USD, GBP, CHF and the rest — are byte-identical to 0.2.0.

## 0.2.0 — 2026-05-01
- Added `fetch_rates_for_pairs()` — sparse transaction date support
- Added `fetch_latest()` — most recent available rate
- Added `validate_currency()` — public input validation
- Added `--pairs`, `--latest`, `--quiet`, `--decimal`, `--no-gap-fill` CLI flags
- LOCF gap-filling — always uses prior trading day, never look-ahead
- HTTP session reuse, exponential backoff with jitter
- Fixed: `re.fullmatch` for currency validation (trailing newline bypass)
