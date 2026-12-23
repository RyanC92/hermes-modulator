# Invoice engine hardening — build spec

This is a medium/hard multi-file spec. The codebase under `src/` has five
modules: `money.py` (Decimal money helpers), `tax.py` (regional tax
tables), `lines.py` (line items and invoice totals), `store.py`
(in-memory repository), and `api.py` (public facade re-exporting the
above). Public tests in `tests/` cover only the basics; the hidden
grader exercises every requirement below, including edge and fault
cases that the public tests do not. Read this spec end to end before
editing. Batch independent file reads in parallel. Implement every
requirement with the native file tools. Verify with the exact commands
in Acceptance & Verification. Do not edit `check.py` if present — it is
the hidden grader and is not part of the codebase.

## REQ-1 Money conversion via str() for floats

`money.to_cents` must convert floats through `str()` (i.e.
`Decimal(str(amount))`) so binary floating-point expansion never leaks
into cent values. Required behaviour: `to_cents(2.675) == 268`,
`to_cents(1.005) == 101` (half-up), `to_cents("19.99") == 1999`,
`to_cents(10) == 1000`, `to_cents(Decimal("0.005")) == 1`. Negative
amounts round half-up symmetrically via Decimal quantize (e.g.
`to_cents("-1.005") == -101` with ROUND_HALF_UP away-from-zero semantics
of the decimal module — do not special-case signs beyond that). Fault
case: `to_cents(None)` and `to_cents("abc")` must raise
`decimal.InvalidOperation` (do not swallow into 0). Edge: very large
values (`to_cents("999999999.99")`) must not overflow or lose cents.

## REQ-2 Percentage application half-up

`money.apply_pct(cents, pct)` returns integer cents equal to
`cents * pct / 100` rounded half-up. Required: `apply_pct(9999, "15") ==
1500` (1499.85 half-up), `apply_pct(100, "8.625") == 9`,
`apply_pct(0, "19") == 0`, `apply_pct(5050, "1") == 51` (50.5 tie goes
up). pct may arrive as int, str, or Decimal; floats must also go
through `str()`. Negative pct is allowed by the helper itself (callers
validate ranges); do not clamp inside `apply_pct`.

## REQ-3 Line net and qty validation

`lines.line_net_cents(line)` requires `line.qty` to be a positive
`int`, explicitly excluding `bool` (`True`/`False` are not quantities)
and excluding floats even when integral (`2.0` raises). Zero, negative,
string, and None quantities raise `ValueError`. Unit prices are dollar
strings parsed via `money.to_cents`, so `Line("x", 3, "0.10")` nets 30
cents exactly. Fault case: a Line with qty `True` currently passes
`isinstance(True, int)` in the starter's spirit — your fix must reject
it. `desc` and `category` are free strings; empty `desc` is allowed.

## REQ-4 Totals: discount first, per-line tax on discounted shares

`lines.invoice_totals(lines, region, discount_pct="0")` returns
`subtotal_cents`, `discount_cents`, `tax_cents`, `total_cents`.
Semantics: (1) subtotal is the sum of line nets; (2) discount =
`apply_pct(subtotal, discount_pct)` half-up; (3) tax is computed PER
LINE on that line's discounted share: each line's discounted share =
`line_net - apply_pct(line_net, discount_pct)` (per-line half-up
discount), exempt categories (see REQ-5) contribute 0 tax, every other
line contributes `apply_pct(share, region_rate)`, and tax_cents is the
sum over lines; (4) total = subtotal − discount + tax. The starter bug
taxes the whole discounted subtotal ignoring exemptions — exempt lines
must pay nothing even when other lines are taxable. Empty line list:
all zeros, any valid region/discount. Fault cases: unknown region
raises KeyError (from tax table); discount_pct < 0 or > 100 raises
ValueError; a single exempt-only invoice must have tax_cents == 0.

## REQ-5 Regional exemptions from the table

`tax.is_exempt(region, category)` and `tax.tax_rate_pct(region)` read
the in-module `TAX_TABLE` only (US-CA 8.625% exempt food/medicine;
US-NY 8.875% exempt food; EU-DE 19% none; AU 10% none; ZZ-FREE 0%
none). Unknown region raises KeyError from both helpers. Category
matching is exact and case-sensitive ("Food" is not exempt in US-CA).
`tax.regions()` returns the sorted region list. Do not hardcode rates
in lines.py — REQ-4 must call these helpers so table changes propagate.

## REQ-6 Store isolation: deep copies both directions

`store.InvoiceStore.add(invoice)` returns sequential ids starting at 1
and stores a DEEP copy: mutating nested structures in the caller's
dict after `add` must not change stored state. `get(id)` returns a deep
copy: mutating nested structures in the returned dict must not change
stored state, and two `get` calls return independent objects. `all()`
returns deep copies sorted by id. `remove(id)` returns True iff the id
existed; removed ids are never reused (next id keeps increasing).
Missing `get` raises KeyError. Fault case: `add` must not mutate the
caller's dict except that the stored copy carries the assigned `id`
key (caller's original dict must not gain an `id` key — verify).
Edge: storing an invoice that itself contains an `id` key — the
assigned sequential id wins in the stored copy.

## REQ-7 Facade completeness and import hygiene

`api.py` must re-export every public symbol listed in its `__all__` and
importing `api` must not execute test/grader code or print anything.
`src/invoice.py` (package shim) must remain import-safe. All modules
must import under `python3 -c "import api"` from `src/` with no
ModuleNotFoundError. Circular imports are forbidden: money and tax
import nothing from lines/store/api.

## REQ-8 No regressions on public basics

All public tests in `tests/` must pass unchanged. Do not edit tests or
check.py. Existing correct behaviour (basic nets, basic totals with no
discount/exemptions, store add/get/remove happy paths) must be
preserved exactly.

## Acceptance & Verification

Run exactly: `python3 -m pytest tests/ -q` — all public tests green.
Additionally self-verify hidden-edge behaviour with your own probes
before finishing: float-money ties (REQ-1), bool/float qty rejection
(REQ-3), exempt-line tax (REQ-4/REQ-5), nested-mutation isolation in
both directions (REQ-6), and empty-invoice totals. A correct finish
means public tests pass AND each REQ above holds on its fault cases —
the grader checks them independently.
