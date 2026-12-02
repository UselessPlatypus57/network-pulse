"""At-least-once delivery of metric batches, with exponential backoff and jitter.

A failed POST no longer drops its readings. Batches wait in a bounded,
in-order buffer and are retried; together with the API's idempotent ingest
(duplicates ignored on (site_id, ts)), at-least-once delivery becomes
effectively-once: every reading is counted exactly once.

- Exponential backoff: wait base, 2*base, 4*base ... capped at max_delay, so a
  struggling API isn't hammered.
- Full jitter: the actual wait is uniform(0, backoff), so many collectors that
  failed together don't all retry in lockstep (a thundering herd).
- Bounded: if the API stays down, the *oldest* batches are dropped first (and
  counted), so memory can't grow without limit and fresh data wins.
- Retryable vs permanent: network errors, 429 and 5xx are retried; any other
  4xx means the batch itself is bad and retrying can never succeed, so it is
  dropped rather than blocking everything queued behind it.
"""

from __future__ import annotations

import logging
import random
import time
from collections import deque
from collections.abc import Callable

log = logging.getLogger("simulator.delivery")


class RetryableError(Exception):
    """Temporary failure: connection refused, timeout, 429, 5xx."""


class PermanentError(Exception):
    """The batch itself was rejected (4xx); resending it can't succeed."""


class DeliveryQueue:
    def __init__(
        self,
        send: Callable[[list[dict]], None],
        *,
        batch_size: int = 2000,
        max_samples: int = 50_000,
        base_delay: float = 0.5,
        max_delay: float = 30.0,
        rng: random.Random | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._send = send
        self._chunks: deque[list[dict]] = deque()
        self.batch_size = batch_size
        self.max_samples = max_samples
        self.base_delay = base_delay
        self.max_delay = max_delay
        self._rng = rng or random.Random()
        self._clock = clock
        self.buffered = 0  # samples waiting
        self.failures = 0  # consecutive failed attempts
        self.retry_at = 0.0  # clock() time of the next attempt
        self.delivered = 0
        self.dropped = 0  # discarded to stay under max_samples
        self.rejected = 0  # discarded because the API refused them (4xx)

    @property
    def pending(self) -> bool:
        return bool(self._chunks)

    def enqueue(self, samples: list[dict]) -> None:
        for i in range(0, len(samples), self.batch_size):
            chunk = samples[i : i + self.batch_size]
            self._chunks.append(chunk)
            self.buffered += len(chunk)
        while self.buffered > self.max_samples and len(self._chunks) > 1:
            oldest = self._chunks.popleft()
            self.buffered -= len(oldest)
            self.dropped += len(oldest)
            log.warning("buffer full: dropped %d oldest samples (%d dropped in total)", len(oldest), self.dropped)

    def due(self) -> bool:
        return self.pending and self._clock() >= self.retry_at

    def flush(self) -> int:
        """Send queued batches oldest-first until one fails. Returns samples delivered."""
        sent = 0
        while self._chunks:
            chunk = self._chunks[0]
            try:
                self._send(chunk)
            except RetryableError as exc:
                self.failures += 1
                backoff = min(self.max_delay, self.base_delay * 2 ** (self.failures - 1))
                delay = self._rng.uniform(0, backoff)  # full jitter
                self.retry_at = self._clock() + delay
                log.warning("delivery failed (attempt %d): %s -- retrying in %.1fs, %d samples buffered",
                            self.failures, exc, delay, self.buffered)
                return sent
            except PermanentError as exc:
                log.error("API rejected a batch of %d samples, dropping it: %s", len(chunk), exc)
                self.rejected += len(chunk)
            else:
                sent += len(chunk)
                self.delivered += len(chunk)
            self._chunks.popleft()
            self.buffered -= len(chunk)
        if self.failures:
            log.info("delivery recovered after %d failed attempts; backlog cleared", self.failures)
        self.failures = 0
        self.retry_at = 0.0
        return sent
