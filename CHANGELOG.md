# Changelog

## 0.2.0 — 2026-05-01
- Added `fetch_rates_for_pairs()` — sparse transaction date support
- Added `fetch_latest()` — most recent available rate
- Added `validate_currency()` — public input validation
- Added `--pairs`, `--latest`, `--quiet`, `--decimal`, `--no-gap-fill` CLI flags
- LOCF gap-filling — always uses prior trading day, never look-ahead
- HTTP session reuse, exponential backoff with jitter
- Fixed: `re.fullmatch` for currency validation (trailing newline bypass)
