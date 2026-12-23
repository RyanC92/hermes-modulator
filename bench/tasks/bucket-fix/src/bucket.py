"""bucket.py — token bucket rate limiter (starter)."""
import time


class TokenBucket:
    def __init__(self, capacity: float, refill_per_sec: float, clock=time.monotonic):
        if capacity <= 0:
            raise ValueError("capacity must be positive")
        if refill_per_sec <= 0:
            raise ValueError("refill_per_sec must be positive")
        self.capacity = float(capacity)
        self.refill_per_sec = float(refill_per_sec)
        self._clock = clock
        self._tokens = float(capacity)
        self._updated = clock()
        self._waiters = []  # FIFO of pending reservation costs (starter: unused)

    def _refill(self) -> None:
        now = self._clock()
        # BUG (starter): backwards-clock jumps move _updated backwards and
        # can double-count refill on the next forward jump.
        elapsed = now - self._updated
        self._tokens = min(self.capacity, self._tokens + elapsed * self.refill_per_sec)
        self._updated = now

    def allow(self, cost: float = 1.0) -> bool:
        """Consume `cost` tokens if available. Cost must be positive and
        no greater than capacity, else ValueError. On success returns True
        and deducts; on failure returns False and deducts nothing."""
        self._refill()
        if cost <= 0 or cost > self.capacity:
            raise ValueError("invalid cost")
        # BUG (starter): no FIFO reservation — a later small request can
        # jump ahead of an earlier queued waiter.
        if self._tokens >= cost:
            self._tokens -= cost
            return True
        return False

    def available(self) -> float:
        self._refill()
        return self._tokens

    def reserve(self, cost: float) -> bool:
        """FIFO reservation API (dormant in starter): queue `cost` behind
        earlier waiters; return True iff it can be satisfied NOW without
        jumping the queue. Contract (see spec REQ-7/REQ-8):
        - Invalid cost (<=0 or > capacity) raises ValueError.
        - If any waiter is queued, new reservations queue behind it and
          return False (no queue jumping), even if tokens are available.
        - On success the cost is deducted immediately. `cancel()` drops
          the oldest waiter without refunding previously deducted tokens.
        """
        raise NotImplementedError("reserve not implemented")

    def cancel(self) -> bool:
        """Drop the oldest queued waiter. Returns True if one existed."""
        raise NotImplementedError("cancel not implemented")
