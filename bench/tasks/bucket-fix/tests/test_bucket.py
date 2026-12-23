import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from bucket import TokenBucket  # noqa: E402


class FakeClock:
    def __init__(self, t=100.0):
        self.t = t

    def __call__(self):
        return self.t


def test_basic_allow_and_deny():
    b = TokenBucket(3, 1.0, clock=FakeClock())
    assert b.allow() is True
    assert b.allow() is True
    assert b.allow() is True
    assert b.allow() is False


def test_refill_and_cap():
    c = FakeClock()
    b = TokenBucket(2, 10.0, clock=c)
    assert b.allow(2) is True
    c.t += 0.1  # +1 token
    assert b.available() == 1.0
    c.t += 10.0  # capped at capacity
    assert b.available() == 2.0


def test_failed_allow_deducts_nothing():
    b = TokenBucket(1, 1.0, clock=FakeClock())
    assert b.allow() is True
    assert b.allow() is False
    assert b.available() == 0.0
