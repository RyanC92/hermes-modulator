import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from cart import Cart, Item  # noqa: E402


def test_empty_cart():
    assert Cart().total_cents() == 0
    assert Cart().total_cents(discount_pct=50, tax_pct=10) == 0


def test_basic_discount_tax():
    c = Cart([Item("a", 10000, 1)])
    assert c.total_cents(discount_pct=10, tax_pct=10) == 9900


def test_stepwise_rounding():
    # subtotal 9999; 15% off -> 8499.15 -> 8499 (half-up); 8% tax -> 9178.92 -> 9179
    c = Cart([Item("a", 9999, 1)])
    assert c.total_cents(discount_pct=15, tax_pct=8) == 9179


def test_qty_and_multiple_items():
    c = Cart([Item("a", 250, 4), Item("b", 125, 2)])
    assert c.subtotal_cents() == 1250
    assert c.total_cents(discount_pct=0, tax_pct=0) == 1250
