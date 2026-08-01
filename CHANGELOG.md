# Changelog

## 0.2.1 — unreleased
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
