#!/usr/bin/env python3
"""Hidden grader for cart-fix. Prints score to $AB_SCORE_FILE, exits 0 iff 6/6."""
import os
import sys
from decimal import ROUND_HALF_UP, Decimal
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


def exp_total(subtotal, discount_pct, tax_pct):
    d = Decimal(str(subtotal))
    disc = (d * (Decimal(1) - Decimal(str(discount_pct)) / 100)).quantize(
        Decimal("1"), rounding=ROUND_HALF_UP)
    taxed = (disc * (Decimal(1) + Decimal(str(tax_pct)) / 100)).quantize(
        Decimal("1"), rounding=ROUND_HALF_UP)
    return int(taxed)


def fresh():
    from cart import Cart, Item
    return Cart, Item


def c1():
    Cart, Item = fresh()
    c = Cart([Item("a", 10000, 1)])
    assert c.total_cents(discount_pct=10, tax_pct=10) == 9900


def c2():
    Cart, Item = fresh()
    c = Cart([Item("a", 9999, 1)])
    assert c.total_cents(discount_pct=15, tax_pct=8) == exp_total(9999, 15, 8) == 9179


def c3():
    Cart, Item = fresh()
    # half-up tie: 5050 * 0.99 = 4999.5 -> 5000 (half up), tax 0
    c = Cart([Item("a", 5050, 1)])
    assert c.total_cents(discount_pct=1, tax_pct=0) == 5000


def c4():
    Cart, Item = fresh()
    for bad in (-1, 100, 150):
        try:
            Cart([Item("a", 100, 1)]).total_cents(discount_pct=bad)
            raise AssertionError(f"discount {bad} accepted")
        except ValueError:
            pass
    try:
        Cart([Item("a", 100, 1)]).total_cents(tax_pct=-5)
        raise AssertionError("negative tax accepted")
    except ValueError:
        pass


def c5():
    Cart, Item = fresh()
    assert Cart().total_cents() == 0
    assert Cart().total_cents(discount_pct=99, tax_pct=50) == 0


def c6():
    Cart, Item = fresh()
    c = Cart([Item("a", 333, 3), Item("b", 1, 1)])  # subtotal 1000
    assert c.total_cents(discount_pct=33, tax_pct=7) == exp_total(1000, 33, 7)


for name, fn in [("basic discount+tax", c1), ("stepwise rounding 9999",
               c2), ("half-up tie 4999.5->5000", c3),
               ("invalid pcts raise", c4), ("empty cart zero", c5),
               ("multi-item stepwise", c6)]:
    check(name, fn)

score = sum(1 for _, ok, _ in results if ok)
for name, ok, err in results:
    print(f"{'PASS' if ok else 'FAIL'} {name} {err}")
print(f"SCORE {score}/6")
if score_path:
    Path(score_path).write_text(str(score))
sys.exit(0 if score == 6 else 1)
