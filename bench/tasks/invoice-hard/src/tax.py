"""tax.py — regional tax tables (starter)."""
from decimal import Decimal

# region -> (rate_pct, exempt_categories)
TAX_TABLE = {
    "US-CA": ("8.625", {"food", "medicine"}),
    "US-NY": ("8.875", {"food"}),
    "EU-DE": ("19.0", set()),
    "AU": ("10.0", set()),
    "ZZ-FREE": ("0.0", set()),
}


def tax_rate_pct(region: str) -> Decimal:
    """Rate percent for region. Unknown region raises KeyError."""
    return Decimal(TAX_TABLE[region][0])


def is_exempt(region: str, category: str) -> bool:
    """True if category is tax-exempt in region. Unknown region raises."""
    return category in TAX_TABLE[region][1]


def regions() -> list:
    return sorted(TAX_TABLE)
