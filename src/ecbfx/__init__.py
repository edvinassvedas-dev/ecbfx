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

from .api import package_version

__version__ = package_version()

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
