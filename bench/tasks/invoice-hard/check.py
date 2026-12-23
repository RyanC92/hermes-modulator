#!/usr/bin/env python3
"""Hidden grader for invoice-hard. Prints score to $AB_SCORE_FILE, exits 0 iff 8/8."""
import os
import sys
from decimal import Decimal, InvalidOperation
from pathlib import Path

work = Path(os.environ.get("AB_TASK_DIR") or ".")
sys.path.insert(0, str(work / "src"))
score_path = os.environ.get("AB_SCORE_FILE")
results = []


def check(name, fn):
    try:
        fn()
        results.append((name, True, ""))
    except Exception as exc:  # noqa: BLE001
        results.append((name, False, f"{type(exc).__name__}: {exc}"))


def fresh():
    import api
    return api


def c1_money_float():
    api = fresh()
    assert api.to_cents(2.675) == 268, api.to_cents(2.675)
    assert api.to_cents(1.005) == 101, api.to_cents(1.005)
    assert api.to_cents("19.99") == 1999
    assert api.to_cents(Decimal("0.005")) == 1
    assert api.to_cents("999999999.99") == 99999999999


def c2_apply_pct():
    api = fresh()
    assert api.apply_pct(9999, "15") == 1500
    assert api.apply_pct(100, "8.625") == 9
    assert api.apply_pct(0, "19") == 0
    assert api.apply_pct(5050, "1") == 51


def c3_qty_validation():
    api = fresh()
    Line = api.Line
    assert api.line_net_cents(Line("x", 3, "0.10")) == 30
    for bad_qty in (True, False, 0, -1, 2.0, "2", None):
        try:
            api.line_net_cents(Line("x", bad_qty, "1.00"))
            raise AssertionError(f"qty {bad_qty!r} accepted")
        except ValueError:
            pass


def c4_totals_exempt():
    api = fresh()
    Line = api.Line
    # US-CA: food exempt, general taxable at 8.625%
    lines = [Line("bread", 1, "10.00", "food"), Line("widget", 1, "10.00", "general")]
    t = api.invoice_totals(lines, "US-CA")
    assert t["subtotal_cents"] == 2000, t
    assert t["tax_cents"] == 86, t  # only widget: 1000*8.625% = 86.25 -> 86
    assert t["total_cents"] == 2086, t
    # exempt-only -> zero tax
    t2 = api.invoice_totals([Line("bread", 2, "5.00", "food")], "US-CA")
    assert t2["tax_cents"] == 0, t2
    # with discount: per-line discounted shares
    t3 = api.invoice_totals(lines, "US-CA", discount_pct="10")
    # subtotal 2000, discount 200; each line share 900; tax on widget 900*8.625%=77.625->78
    assert t3["discount_cents"] == 200, t3
    assert t3["tax_cents"] == 78, t3
    assert t3["total_cents"] == 2000 - 200 + 78, t3


def c5_tax_table():
    api = fresh()
    assert api.is_exempt("US-CA", "food") is True
    assert api.is_exempt("US-CA", "medicine") is True
    assert api.is_exempt("US-CA", "Food") is False  # case-sensitive
    assert api.is_exempt("US-NY", "medicine") is False
    assert api.tax_rate_pct("EU-DE") == Decimal("19.0")
    for fn in (lambda: api.tax_rate_pct("NOPE"), lambda: api.is_exempt("NOPE", "food")):
        try:
            fn()
            raise AssertionError("unknown region accepted")
        except KeyError:
            pass
    assert api.regions() == ["AU", "EU-DE", "US-CA", "US-NY", "ZZ-FREE"]


def c6_store_isolation():
    api = fresh()
    s = api.InvoiceStore()
    orig = {"items": [{"sku": "a", "qty": 1}], "meta": {"tag": "x"}}
    i1 = s.add(orig)
    assert i1 == 1
    assert "id" not in orig, "add() mutated caller's dict with id"
    orig["items"][0]["qty"] = 99
    orig["meta"]["tag"] = "hacked"
    got = s.get(1)
    assert got["items"][0]["qty"] == 1, got
    assert got["meta"]["tag"] == "x", got
    got["items"][0]["qty"] = 42
    assert s.get(1)["items"][0]["qty"] == 1
    a, b = s.all(), s.all()
    a[0]["items"][0]["qty"] = 7
    assert b[0]["items"][0]["qty"] == 1
    assert s.remove(1) is True
    try:
        s.get(1)
        raise AssertionError("removed id gettable")
    except KeyError:
        pass
    assert s.add({"x": 2}) == 2, "id reused after remove"


def c7_facade():
    api = fresh()
    for name in api.__all__:
        assert hasattr(api, name), f"api missing {name}"
    # modules import-clean, no circularity
    import importlib
    for mod in ("money", "tax", "lines", "store"):
        importlib.import_module(mod)


def c8_basics_and_faults():
    api = fresh()
    Line = api.Line
    # empty invoice -> zeros
    t = api.invoice_totals([], "US-CA", discount_pct="10")
    assert t == {"subtotal_cents": 0, "discount_cents": 0,
                 "tax_cents": 0, "total_cents": 0}, t
    # invalid discounts
    for bad in ("-1", "101"):
        try:
            api.invoice_totals([Line("a", 1, "1.00")], "US-CA", discount_pct=bad)
            raise AssertionError(f"discount {bad} accepted")
        except ValueError:
            pass
    # unknown region propagates KeyError
    try:
        api.invoice_totals([Line("a", 1, "1.00")], "NOPE")
        raise AssertionError("unknown region accepted in totals")
    except KeyError:
        pass
    # invalid money inputs raise InvalidOperation, not silent 0
    for bad in (None, "abc"):
        try:
            api.to_cents(bad)
            raise AssertionError(f"to_cents({bad!r}) accepted")
        except InvalidOperation:
            pass


for name, fn in [("REQ-1 float money via str", c1_money_float),
                 ("REQ-2 apply_pct half-up", c2_apply_pct),
                 ("REQ-3 qty validation incl bool", c3_qty_validation),
                 ("REQ-4 per-line exempt tax + discount", c4_totals_exempt),
                 ("REQ-5 tax table/helpers", c5_tax_table),
                 ("REQ-6 store deep-copy isolation", c6_store_isolation),
                 ("REQ-7 facade/import hygiene", c7_facade),
                 ("REQ-8 basics + fault propagation", c8_basics_and_faults)]:
    check(name, fn)

score = sum(1 for _, ok, _ in results if ok)
for name, ok, err in results:
    print(f"{'PASS' if ok else 'FAIL'} {name} {err}")
print(f"SCORE {score}/8")
if score_path:
    Path(score_path).write_text(str(score))
sys.exit(0 if score == 8 else 1)
