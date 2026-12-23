# Cart pricing fix

`total_cents` currently rounds only once at the end (`int(taxed)` truncates)
and accepts out-of-range percentages. Fix it to match its docstring contract:

- REQ-1: discount applies first, tax applies to the discounted amount.
- REQ-2: round half up at EACH step (discount step, then tax step) to cents.
- REQ-3: `discount_pct` must satisfy `0 <= discount_pct < 100`, else ValueError.
- REQ-4: `tax_pct` must be `>= 0`, else ValueError.
- REQ-5: empty cart returns 0 for any valid percentages.
- REQ-6: multi-cent cases: e.g. subtotal 9999, discount 15%, tax 8% must equal
  the stepwise-rounded result computed by the grader.

Acceptance & Verification: `python3 -m pytest tests/ -q` and your own extra
boundary tests for rounding ties (x.5 cents) and invalid percentages.
