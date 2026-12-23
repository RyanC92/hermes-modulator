import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from api import InvoiceStore, Line, invoice_totals, line_net_cents, to_cents  # noqa: E402


def test_to_cents_basic():
    assert to_cents("19.99") == 1999
    assert to_cents(10) == 1000


def test_line_net():
    assert line_net_cents(Line("x", 3, "0.10")) == 30


def test_totals_no_discount():
    lines = [Line("a", 1, "100.00")]
    t = invoice_totals(lines, "ZZ-FREE")
    assert t["subtotal_cents"] == 10000
    assert t["tax_cents"] == 0
    assert t["total_cents"] == 10000


def test_store_happy_path():
    s = InvoiceStore()
    i = s.add({"total": 100})
    assert i == 1
    assert s.get(1)["total"] == 100
    assert s.remove(1) is True
    assert s.remove(1) is False
