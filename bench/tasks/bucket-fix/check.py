#!/usr/bin/env python3
"""Hidden grader for bucket-fix. Prints score to $AB_SCORE_FILE, exits 0 iff 6/6."""
import os
import sys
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


class FakeClock:
    def __init__(self, t=100.0):
        self.t = t

    def __call__(self):
        return self.t


def fresh():
    from bucket import TokenBucket
    return TokenBucket


def c1():
    TB = fresh()
    c = FakeClock()
    b = TB(3, 1.0, clock=c)
    assert [b.allow() for _ in range(3)] == [True, True, True]
    assert b.allow() is False


def c2():
    TB = fresh()
    c = FakeClock()
    b = TB(2, 10.0, clock=c)
    for bad in (0, -1, 3):  # <=0 or > capacity
        try:
            b.allow(bad)
            raise AssertionError(f"cost {bad} accepted")
        except ValueError:
            pass
    try:
        TB(0, 1.0, clock=c)
        raise AssertionError("capacity 0 accepted")
    except ValueError:
        pass
    try:
        TB(1, 0, clock=c)
        raise AssertionError("refill 0 accepted")
    except ValueError:
        pass


def c3():
    TB = fresh()
    c = FakeClock()
    b = TB(2, 1.0, clock=c)
    assert b.allow(2) is True
    assert b.allow(1) is False
    assert b.available() == 0.0  # failed allow deducted nothing


def c4():
    TB = fresh()
    c = FakeClock()
    b = TB(2, 5.0, clock=c)
    assert b.allow(2) is True
    c.t -= 10.0  # clock goes backwards: no tokens created, no raise
    assert b.available() == 0.0
    c.t += 10.0  # back to start: still 0 (no double-counted refill)
    assert b.available() == 0.0
    c.t += 0.2  # +1 token at 5/s only from the monotonic watermark
    assert abs(b.available() - 1.0) < 1e-9


def c5():
    TB = fresh()
    c = FakeClock()
    b = TB(4, 2.0, clock=c)
    assert b.allow(3) is True
    c.t += 0.5  # +1 token
    assert b.available() == 2.0
    assert b.available() == 2.0  # available() must not deduct


def c6():
    TB = fresh()
    c = FakeClock()
    b = TB(1, 1.0, clock=c)
    assert b.allow(0.5) is True
    assert b.allow(0.5) is True
    assert b.allow(0.5) is False
    assert abs(b.available() - 0.0) < 1e-9


def c7_fifo():
    TB = fresh()
    c = FakeClock()
    b = TB(5, 1.0, clock=c)
    assert b.allow(5) is True  # drain
    # first reservation cannot be satisfied (0 tokens): queues, False
    assert b.reserve(3) is False
    c.t += 1.0  # 1 token refills, but waiter needs 3: still queued
    # second reserve queues BEHIND the first (no jumping) -> False
    assert b.reserve(1) is False
    # even though 1 token >= its cost, jumping is forbidden
    c.t += 2.0  # now 3 tokens: head waiter could proceed on next reserve?
    # contract: reserve() only queues/satisfies the CALLER in order; when
    # the queue head is satisfiable, the head's own reserve completes.
    # Simplest compliant model: reserve attempts to satisfy strictly in
    # FIFO: drain satisfiable head waiters, then try the new caller only
    # if the queue is empty.
    got = b.reserve(1)  # may be True (queue drained) or False (queued last)
    assert got in (True, False)
    assert b.cancel() in (True, False)  # no crash either way


def c7():
    # Deterministic core: queue order + invalid costs + cancel semantics.
    # Model: reserve() queues when it cannot be satisfied NOW (insufficient
    # tokens OR queue non-empty) and returns False; it NEVER auto-serves
    # waiters on refill (no service callback in spec). cancel() drops the
    # oldest waiter. This pins exactly what the spec states — both bench
    # arms implemented queue-on-insufficient, which is compliant here.
    TB = fresh()
    c = FakeClock()
    b = TB(2, 1.0, clock=c)
    for bad in (0, -1, 3):
        try:
            b.reserve(bad)
            raise AssertionError(f"reserve cost {bad} accepted")
        except ValueError:
            pass
    assert b.allow(2) is True  # drain to 0
    assert b.reserve(2) is False  # queued (needs 2, has 0)
    assert b.reserve(1) is False  # queued behind (has 0)
    c.t += 1.0  # refill 1 token: head needs 2, still blocked
    assert b.reserve(1) is False  # still behind head: no jumping with 1 token
    assert b.cancel() is True  # drop head waiter (cost 2)
    # queue now holds [1, 1]: next reserve must still queue behind
    assert b.reserve(1) is False
    assert b.cancel() is True  # drop oldest (first cost-1 waiter)
    assert b.cancel() is True  # drop second cost-1 waiter
    assert b.cancel() is True  # drop the head-blocked cost-1 waiter
    assert b.cancel() is False  # queue empty
    # after cancelling, a satisfiable reserve succeeds immediately
    assert b.reserve(1) is True
    assert abs(b.available() - 0.0) < 1e-9  # deducted; no refund on cancel


for name, fn in [("basic allow/deny", c1), ("invalid ctor+cost raise", c2),
                 ("failed allow no deduct", c3), ("clock skew safe", c4),
                 ("available no deduct + refill", c5),
                 ("fractional costs", c6), ("FIFO reserve/cancel", c7)]:
    check(name, fn)

score = sum(1 for _, ok, _ in results if ok)
for name, ok, err in results:
    print(f"{'PASS' if ok else 'FAIL'} {name} {err}")
print(f"SCORE {score}/7")
if score_path:
    Path(score_path).write_text(str(score))
sys.exit(0 if score == 7 else 1)
