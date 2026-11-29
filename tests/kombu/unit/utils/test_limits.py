import pytest

from kombu.utils import limits


@pytest.fixture
def clock(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(limits, "monotonic", lambda: now[0])
    return now


class test_TokenBucket:
    def test_can_consume_does_not_double_admit_after_idle(self, clock):
        bucket = limits.TokenBucket(fill_rate=0.1, capacity=1)
        clock[0] = 1600.0

        first = bucket.can_consume()
        clock[0] = 1600.001
        second = bucket.can_consume()

        assert first is True
        assert second is False

    def test_idle_bucket_admits_only_its_capacity(self, clock):
        bucket = limits.TokenBucket(fill_rate=0.1, capacity=10)
        clock[0] = 1600.0

        admitted = [bucket.can_consume() for _ in range(12)]

        assert admitted == [True] * 10 + [False] * 2

    def test_refills_at_fill_rate(self, clock):
        bucket = limits.TokenBucket(fill_rate=0.1, capacity=1)
        assert bucket.can_consume()

        clock[0] = 1005.0
        too_soon = bucket.can_consume()
        clock[0] = 1010.0
        on_time = bucket.can_consume()

        assert too_soon is False
        assert on_time is True
        assert bucket.expected_time() == pytest.approx(10.0)
