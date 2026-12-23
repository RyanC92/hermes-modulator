"""cart.py — small shopping-cart module (starter, partially broken)."""
from dataclasses import dataclass, field


@dataclass
class Item:
    name: str
    price_cents: int
    qty: int = 1


@dataclass
class Cart:
    items: list = field(default_factory=list)

    def add(self, item: Item) -> None:
        self.items.append(item)

    def subtotal_cents(self) -> int:
        return sum(i.price_cents * i.qty for i in self.items)

    def total_cents(self, discount_pct: float = 0.0, tax_pct: float = 0.0) -> int:
        """Total after percentage discount, then percentage tax.

        Contract (see README/spec):
        - discount_pct and tax_pct are percentages (10 means 10%).
        - Rounding: round half up to the nearest cent at EACH step
          (discount step, then tax step). Do not round only at the end.
        - Negative percentages or percentages >= 100 discount are invalid
          and must raise ValueError. tax_pct must be >= 0.
        - Empty cart total is 0.
        """
        subtotal = self.subtotal_cents()
        if discount_pct < 0 or discount_pct >= 100:
            raise ValueError("discount_pct out of range")
        if tax_pct < 0:
            raise ValueError("tax_pct out of range")
        discounted = subtotal * (1 - discount_pct / 100.0)
        taxed = discounted * (1 + tax_pct / 100.0)
        return int(taxed)
