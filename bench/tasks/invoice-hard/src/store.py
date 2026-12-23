"""store.py — in-memory invoice repository (starter)."""
import copy


class InvoiceStore:
    """Stores invoice dicts by id. IDs are sequential ints starting at 1.

    Contract (see spec.md REQ-5/REQ-6):
    - add(invoice) -> returns new id; stored copy is deep-copied so later
      mutation of the caller's dict does not affect the store.
    - get(id) -> deep copy of stored invoice, or KeyError if missing.
      Mutating the returned dict must not affect the store.
    - all() -> list of deep copies sorted by id.
    - remove(id) -> True if removed, False if missing. IDs are never
      reused after removal.
    """

    def __init__(self):
        self._data = {}
        self._next = 1

    def add(self, invoice: dict) -> int:
        # BUG (starter): shallow dict(invoice) copy; nested mutation leaks.
        stored = dict(invoice)
        stored["id"] = self._next
        self._data[self._next] = stored
        self._next += 1
        return stored["id"]

    def get(self, invoice_id: int) -> dict:
        if invoice_id not in self._data:
            raise KeyError(invoice_id)
        return dict(self._data[invoice_id])  # BUG (starter): shallow copy

    def all(self) -> list:
        return [dict(self._data[k]) for k in sorted(self._data)]

    def remove(self, invoice_id: int) -> bool:
        if invoice_id in self._data:
            del self._data[invoice_id]
            return True
        return False
