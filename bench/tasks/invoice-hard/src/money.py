"""money.py — Decimal money helpers (starter)."""
from decimal import Decimal, ROUND_HALF_UP


def to_cents(amount) -> int:
    """Convert a dollar amount (str/int/float/Decimal) to integer cents,
    rounding half-up. Floats must go through str() to avoid binary error."""
    # BUG (starter): float path uses Decimal(amount) directly -> binary
    # expansion error (e.g. 2.675 dollars -> 267 cents instead of 268).
    if isinstance(amount, float):
        d = Decimal(amount)
    else:
        d = Decimal(str(amount))
    return int((d * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def apply_pct(cents: int, pct) -> int:
    """Apply a percentage to cents, half-up: result = cents * pct / 100
    rounded half-up to integer cents. pct may be Decimal/str/int."""
    p = Decimal(str(pct))
    return int((Decimal(cents) * p / 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
