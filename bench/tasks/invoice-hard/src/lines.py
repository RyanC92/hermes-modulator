"""lines.py — invoice line items and totals (starter)."""
from dataclasses import dataclass

from money import apply_pct, to_cents
from tax import is_exempt, tax_rate_pct


@dataclass
class Line:
    desc: str
    qty: int
    unit_price: str  # dollars, e.g. "19.99"
    category: str = "general"


def line_net_cents(line: Line) -> int:
    """Net (pre-tax) cents for one line: qty * unit price in cents.
    qty must be a positive int (bool excluded), else ValueError."""
    if isinstance(line.qty, bool) or not isinstance(line.qty, int) or line.qty <= 0:
        raise ValueError("qty must be a positive int")
    return line.qty * to_cents(line.unit_price)


def invoice_totals(lines, region: str, discount_pct="0"):
    """Return dict with keys: subtotal_cents, discount_cents, tax_cents,
    total_cents.

    Contract (see spec.md REQ-3/REQ-4):
    - discount applies to the subtotal first (half-up cents).
    - tax applies per TAXABLE line on its discounted share: each line's
      net is reduced by discount proportionally (half-up per line), exempt
      categories pay no tax; remaining lines pay region rate on their
      discounted amount (half-up per line), summed.
    - total = subtotal - discount + tax.
    """
    subtotal = sum(line_net_cents(l) for l in lines)
    discount = apply_pct(subtotal, discount_pct)
    if discount < 0 or discount > subtotal:
        raise ValueError("discount out of range")
    rate = tax_rate_pct(region)
    # BUG (starter): tax computed on the whole discounted subtotal,
    # ignoring per-category exemptions.
    taxable_base = subtotal - discount
    tax = apply_pct(taxable_base, rate)
    return {
        "subtotal_cents": subtotal,
        "discount_cents": discount,
        "tax_cents": tax,
        "total_cents": subtotal - discount + tax,
    }
