"""
ecbfx — ECB foreign exchange rate lookup tool.
"""

from .api import (
    ECBError,
    validate_currency,
    fetch_rates,
    fetch_rates_for_pairs,
    fetch_latest,
    fetch_ecb_raw,
    parse_ecb_csv,
    resolve_rate,
)

try:
    from importlib.metadata import version as _v
    __version__ = _v("ecbfx")
except Exception:
    __version__ = "unknown"

__all__ = [
    "ECBError",
    "validate_currency",
    "fetch_rates",
    "fetch_rates_for_pairs",
    "fetch_latest",
    "fetch_ecb_raw",
    "parse_ecb_csv",
    "resolve_rate",
]
