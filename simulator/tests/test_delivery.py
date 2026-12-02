"""DeliveryQueue: retries with backoff + jitter, bounded buffer, in-order delivery."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # simulator/ (no package)

from delivery import DeliveryQueue, PermanentError, RetryableError  # noqa: E402


class FakeClock:
    def __init__(self) -> None:
        self.t = 100.0

    def __call__(self) -> float:
        return self.t


class MaxJitter:
    """Deterministic 'random': always the top of the jitter range, to test the backoff bound."""

    def uniform(self, a: float, b: float) -> float:
        return b


class ScriptedApi:
    """Fails with the given exceptions in order, then succeeds; records what got through."""

    def __init__(self, *failures: Exception) -> None:
        self.failures = list(failures)
        self.received: list[dict] = []

    def __call__(self, chunk: list[dict]) -> None:
        if self.failures:
            raise self.failures.pop(0)
        self.received.extend(chunk)


def samples(n: int, start: int = 0) -> list[dict]:
    return [{"i": i} for i in range(start, start + n)]


def make(api, **kw):
    clock = FakeClock()
    q = DeliveryQueue(api, batch_size=2, base_delay=1.0, max_delay=8.0, rng=MaxJitter(), clock=clock, **kw)
    return q, clock


def test_delivers_everything_in_order_when_api_is_up():
    api = ScriptedApi()
    q, _ = make(api)
    q.enqueue(samples(5))  # 3 batches of <= 2
    assert q.flush() == 5
    assert api.received == samples(5)
    assert not q.pending and q.delivered == 5


def test_failed_batch_is_retried_not_dropped():
    api = ScriptedApi(RetryableError("connection refused"))
    q, clock = make(api)
    q.enqueue(samples(4))

    assert q.flush() == 0  # first attempt fails
    assert q.pending and q.buffered == 4
    assert not q.due()  # backing off

    clock.t = q.retry_at
    assert q.due()
    assert q.flush() == 4
    assert api.received == samples(4)  # nothing lost, original order
    assert q.failures == 0 and q.retry_at == 0.0


def test_backoff_doubles_and_is_capped():
    api = ScriptedApi(*[RetryableError("503")] * 6)
    q, clock = make(api)
    q.enqueue(samples(1))
    delays = []
    for _ in range(6):
        clock.t += 1000  # well past any retry time
        start = clock.t
        q.flush()
        delays.append(q.retry_at - start)
    assert delays == [1.0, 2.0, 4.0, 8.0, 8.0, 8.0]  # base * 2^n, capped at max_delay


def test_jitter_spreads_retries_below_the_backoff():
    import random

    q = DeliveryQueue(ScriptedApi(RetryableError("x")), base_delay=10.0, rng=random.Random(7), clock=FakeClock())
    q.enqueue(samples(1))
    q.flush()
    assert 0 <= q.retry_at - 100.0 <= 10.0  # uniform(0, backoff): "full jitter"


def test_partial_flush_keeps_order_and_counts():
    api = ScriptedApi()
    q, clock = make(api)
    q.enqueue(samples(4))
    api.failures = [RetryableError("timeout")]
    # First batch fails; nothing delivered yet, queue intact.
    assert q.flush() == 0
    clock.t = q.retry_at
    q.enqueue(samples(2, start=4))  # newer data arrives while backing off
    assert q.flush() == 6
    assert api.received == samples(6)  # oldest first, no gaps, no repeats


def test_permanent_rejection_drops_only_that_batch():
    api = ScriptedApi(PermanentError("422 bad payload"))
    q, _ = make(api)
    q.enqueue(samples(4))  # 2 batches
    assert q.flush() == 2
    assert api.received == samples(2, start=2)  # the bad first batch didn't block the second
    assert q.rejected == 2 and not q.pending


def test_buffer_is_bounded_dropping_oldest_first():
    api = ScriptedApi(*[RetryableError("down")] * 10)
    q, _ = make(api, max_samples=4)
    q.flush()
    q.enqueue(samples(6))  # 3 batches, bound is 4 samples
    assert q.buffered == 4 and q.dropped == 2
    api.failures = []
    q.flush()
    assert api.received == samples(4, start=2)  # the 2 oldest were sacrificed
