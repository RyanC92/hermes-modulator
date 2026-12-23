# Token bucket limiter

`TokenBucket` needs fixes in the refill path plus the dormant FIFO
reservation API (`reserve`/`cancel`, currently NotImplementedError):

- REQ-1: `capacity <= 0` or `refill_per_sec <= 0` raises ValueError (already).
- REQ-2: `allow(cost)` with `cost <= 0` or `cost > capacity` raises ValueError.
- REQ-3: failed `allow` deducts nothing; success deducts exactly `cost`.
- REQ-4: refill is capped at capacity; time going backwards (clock skew)
  must not create tokens, raise, or poison later refills — treat negative
  elapsed as 0 AND keep `_updated` monotonic (do not move it backwards).
- REQ-5: `available()` reflects refill since last touch without deducting.
- REQ-6: fractional costs work (e.g. cost 0.5 from a 1.0 bucket succeeds once).
- REQ-7: `reserve(cost)` is FIFO-fair: invalid cost raises ValueError; if
  any waiter is queued, new reservations queue behind and return False
  (no jumping, even with tokens available); on success deduct immediately.
- REQ-8: `cancel()` drops the oldest waiter, returns True iff one existed,
  and does not refund already-deducted tokens.

Acceptance & Verification: `python3 -m pytest tests/ -q` plus fake-clock
tests for REQ-4/REQ-5 and queue-order tests for REQ-7/REQ-8.
