"""Alert lifecycle and outbound notifications.

Alerts are driven by *state transitions*, never by raw samples. Combined with
the hysteresis in ``app.health`` this means:

- at most one OPEN alert per site (no alert storms from a noisy site),
- DEGRADED -> OFFLINE escalates the existing alert instead of opening another,
- recovery to HEALTHY resolves it and records how long the incident lasted.
"""

from __future__ import annotations

import contextlib
import logging
import queue
import random
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal, Protocol

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import observability as obs
from app.health import Transition
from app.models import Alert, AlertSeverity, AlertState, Site, SiteStatus

log = logging.getLogger("network_pulse.alerts")

EventKind = Literal["opened", "escalated", "deescalated", "resolved"]


@dataclass(frozen=True)
class AlertEvent:
    kind: EventKind
    alert_id: int
    site_id: str
    site_name: str
    severity: AlertSeverity
    status: SiteStatus
    reason: str
    at: datetime
    duration: timedelta | None = None

    def message(self) -> str:
        icon = {"opened": "🔴" if self.severity == AlertSeverity.CRITICAL else "🟠",
                "escalated": "🔴", "deescalated": "🟠", "resolved": "✅"}[self.kind]
        head = f"{icon} [{self.kind.upper()}] {self.site_id} ({self.site_name})"
        if self.kind == "resolved":
            return f"{head} recovered after {_fmt_duration(self.duration)}"
        return f"{head} is {self.status.value.upper()}: {self.reason or 'threshold breached'}"


def _fmt_duration(d: timedelta | None) -> str:
    if d is None:
        return "?"
    secs = int(d.total_seconds())
    m, s = divmod(secs, 60)
    h, m = divmod(m, 60)
    return f"{h}h{m:02d}m" if h else f"{m}m{s:02d}s"


class Notifier(Protocol):
    def notify(self, event: AlertEvent) -> None: ...


class NullNotifier:
    def notify(self, event: AlertEvent) -> None:
        log.info("alert: %s", event.message())

    def close(self, timeout_s: float = 5.0) -> None:
        pass


class PermanentDeliveryError(Exception):
    """The endpoint rejected the event in a way a retry won't fix (e.g. 404)."""


def _retry_after_s(resp: httpx.Response) -> float | None:
    """Seconds from a ``Retry-After`` header (only the delta-seconds form)."""
    try:
        return max(0.0, float(resp.headers["retry-after"]))
    except (KeyError, ValueError):
        return None


#: Per-message text limits. Discord rejects content over 2,000 characters; Slack
#: accepts far more but recommends staying under 4,000 for readability.
CHAT_TEXT_LIMIT = {"discord": 2000, "slack": 3500}


def _style_for(url: str) -> str:
    if "discord.com" in url or "discordapp.com" in url:
        return "discord"
    if "hooks.slack.com" in url:
        return "slack"
    return "generic"


class WebhookNotifier:
    """Posts alert events to a Slack/Discord/generic JSON webhook.

    Delivery is decoupled from evaluation: ``notify`` only enqueues, so a slow
    or dead endpoint can never stall a health tick. Events are then sent by a
    **single** background thread, in order, with retries:

    - *Ordering.* "opened", "escalated" and "resolved" for one incident must
      arrive in that order, or the channel shows a recovery before the outage.
      One sender gives FIFO for free; a pool of N senders does not.
    - *Rate limits.* A webhook URL is one rate-limited resource (Slack allows
      about one message per second and answers 429 + ``Retry-After``). Sending
      in parallel only gets more of an alert storm rejected; serialising and
      honouring ``Retry-After`` gets all of it through.
    - *Coalescing (chat only).* Serialising alone means the 40th page of a
      40-site outage arrives ~40 s late. So when events are already waiting,
      Slack/Discord get them as **one message** (up to ``max_batch`` events
      and the platform's text limit). This is natural batching: the sender
      never waits to fill a batch, so a lone alert goes out as fast as before;
      batches only form when the endpoint is the bottleneck, and grow with the
      backlog. Generic webhooks stay one event per request, because machine
      receivers (an incident tool keyed on each alert, say) expect that shape.
    - *Retries.* Transport errors, 408, 429 and 5xx are retried with
      exponential backoff and full jitter. Other 4xx (bad URL, revoked token)
      are permanent and dropped at once.
    - *Bounded.* The queue holds at most ``max_queue`` events and an event is
      abandoned after ``max_age_s``, so a webhook that is down for good can't
      grow memory or hold the queue forever. Every give-up is counted.
    """

    def __init__(
        self,
        url: str,
        timeout_s: float = 3.0,
        *,
        max_queue: int = 1000,
        max_batch: int = 25,
        max_age_s: float = 600.0,
        base_backoff_s: float = 1.0,
        max_backoff_s: float = 30.0,
        post: Callable[[str, dict], httpx.Response] | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        jitter: Callable[[float, float], float] = random.uniform,
    ) -> None:
        self.url = url
        self.style = _style_for(url)
        self.timeout_s = timeout_s
        self.max_batch = max_batch
        self.max_age_s = max_age_s
        self.base_backoff_s = base_backoff_s
        self.max_backoff_s = max_backoff_s
        self._post = post or self._http_post
        self._sleep, self._clock, self._jitter = sleep, clock, jitter
        self._queue: queue.Queue[tuple[float, AlertEvent] | None] = queue.Queue(maxsize=max_queue)
        self._client: httpx.Client | None = None
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    def payload(self, events: AlertEvent | list[AlertEvent]) -> dict:
        events = [events] if isinstance(events, AlertEvent) else events
        if len(events) == 1:
            text = events[0].message()
        else:
            text = f"{len(events)} alert updates:\n" + "\n".join(e.message() for e in events)
        if self.style == "discord":
            return {"content": text}
        if self.style == "slack":
            return {"text": text}
        if len(events) != 1:
            raise ValueError("generic webhooks are sent one event per request")
        event = events[0]
        return {
            "text": text,
            "event": {
                "kind": event.kind,
                "alert_id": event.alert_id,
                "site_id": event.site_id,
                "severity": event.severity.value,
                "status": event.status.value,
                "reason": event.reason,
                "at": event.at.isoformat(),
            },
        }

    def notify(self, event: AlertEvent) -> None:
        log.info("alert: %s", event.message())
        self._ensure_sender()
        try:
            self._queue.put_nowait((self._clock(), event))
        except queue.Full:
            obs.NOTIFICATIONS.labels("dropped").inc()
            log.error("webhook queue full, dropping alert %s (%s)", event.alert_id, event.kind)
        obs.NOTIFICATION_QUEUE.set(self._queue.qsize())

    def close(self, timeout_s: float = 5.0) -> None:
        """Give the sender up to ``timeout_s`` to finish what's queued."""
        if self._thread is None:
            return
        with contextlib.suppress(queue.Full):
            self._queue.put_nowait(None)
        self._thread.join(timeout_s)

    def _ensure_sender(self) -> None:
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._run, name="webhook-sender", daemon=True)
                self._thread.start()

    def _run(self) -> None:
        pending: deque[tuple[float, AlertEvent]] = deque()  # taken off the queue, not yet sent
        stopping = False
        while pending or not stopping:
            if not pending:
                item = self._queue.get()  # block only when there's nothing to send
                if item is None:
                    stopping = True
                    continue
                pending.append(item)
            # Take whatever else is *already* waiting, but never wait for more.
            while not stopping and len(pending) < self.max_batch:
                try:
                    item = self._queue.get_nowait()
                except queue.Empty:
                    break
                if item is None:
                    stopping = True
                else:
                    pending.append(item)
            batch = self._take_batch(pending)
            events = [event for _, event in batch]
            try:
                self.deliver(events, enqueued_at=batch[0][0])
            except Exception:  # never let one bad batch kill the sender
                obs.NOTIFICATIONS.labels("dropped").inc(len(events))
                log.exception("webhook sender failed on alert(s) %s", [e.alert_id for e in events])
            obs.NOTIFICATION_QUEUE.set(self._queue.qsize() + len(pending))

    def _take_batch(self, pending: deque[tuple[float, AlertEvent]]) -> list[tuple[float, AlertEvent]]:
        """Pop the longest prefix of ``pending`` that fits in one message (at least one event)."""
        batch = [pending.popleft()]
        if self.style == "generic":
            return batch
        limit = CHAT_TEXT_LIMIT[self.style]
        header = len(f"{self.max_batch} alert updates:")
        size = header + 1 + len(batch[0][1].message())
        while pending and len(batch) < self.max_batch:
            line = len(pending[0][1].message()) + 1
            if size + line > limit:
                break
            size += line
            batch.append(pending.popleft())
        return batch

    def deliver(self, events: AlertEvent | list[AlertEvent], enqueued_at: float | None = None) -> bool:
        """Send one message, retrying until it lands, is rejected or gets too old.
        ``enqueued_at`` is the oldest event's, so the age limit holds for all of them."""
        events = [events] if isinstance(events, AlertEvent) else events
        enqueued_at = self._clock() if enqueued_at is None else enqueued_at
        ids = [e.alert_id for e in events]
        attempt = 0
        while True:
            try:
                retry_after = self._attempt(events)
            except PermanentDeliveryError as exc:
                obs.NOTIFICATIONS.labels("dropped").inc(len(events))
                log.error("webhook rejected alert(s) %s, not retrying: %s", ids, exc)
                return False
            if retry_after is None:
                obs.NOTIFICATIONS.labels("sent").inc(len(events))
                obs.NOTIFICATION_REQUESTS.inc()
                return True

            # Full jitter: anywhere in [0, cap]. The server's Retry-After wins.
            cap = min(self.max_backoff_s, self.base_backoff_s * 2**attempt)
            delay = retry_after if retry_after >= 0 else self._jitter(0, cap)
            if self._clock() + delay - enqueued_at > self.max_age_s:
                obs.NOTIFICATIONS.labels("dropped").inc(len(events))
                log.error("giving up on alert(s) %s after %d attempts", ids, attempt + 1)
                return False
            obs.NOTIFICATIONS.labels("retried").inc()
            self._sleep(delay)
            attempt += 1

    def _attempt(self, events: list[AlertEvent]) -> float | None:
        """One POST. ``None`` = delivered; a number = retry after that many
        seconds (-1 = use backoff). Raises ``PermanentDeliveryError``."""
        ids = [e.alert_id for e in events]
        try:
            resp = self._post(self.url, self.payload(events))
        except httpx.HTTPError as exc:  # timeouts, connection refused, DNS...
            log.warning("webhook unreachable for alert(s) %s: %s", ids, exc)
            return -1
        if resp.is_success:
            return None
        if resp.status_code in (408, 429) or resp.status_code >= 500:
            log.warning("webhook returned %s for alert(s) %s, will retry", resp.status_code, ids)
            ra = _retry_after_s(resp)
            return -1 if ra is None else ra
        raise PermanentDeliveryError(f"HTTP {resp.status_code}")

    def _http_post(self, url: str, body: dict) -> httpx.Response:
        # One keep-alive client, only ever used from the sender thread.
        if self._client is None:
            self._client = httpx.Client(timeout=self.timeout_s)
        return self._client.post(url, json=body)


def make_notifier(webhook_url: str | None) -> Notifier:
    return WebhookNotifier(webhook_url) if webhook_url else NullNotifier()


def _severity_for(status: SiteStatus) -> AlertSeverity | None:
    return {
        SiteStatus.DEGRADED: AlertSeverity.WARNING,
        SiteStatus.OFFLINE: AlertSeverity.CRITICAL,
    }.get(status)


def process_transitions(db: Session, transitions: list[Transition], notifier: Notifier) -> list[AlertEvent]:
    events: list[AlertEvent] = []
    for t in transitions:
        site = db.get(Site, t.site_id)
        if site is None:
            continue
        reason = "; ".join(t.reasons)
        open_alert = db.scalars(
            select(Alert).where(Alert.site_id == t.site_id, Alert.state == AlertState.OPEN)
        ).first()
        severity = _severity_for(t.current)

        if severity is not None:
            if open_alert is None:
                open_alert = Alert(site_id=t.site_id, severity=severity, reason=reason,
                                   opened_at=t.at, updated_at=t.at)
                db.add(open_alert)
                db.flush()
                kind: EventKind = "opened"
            elif open_alert.severity != severity:
                kind = "escalated" if severity == AlertSeverity.CRITICAL else "deescalated"
                open_alert.severity = severity
                open_alert.reason = reason
                open_alert.updated_at = t.at
            else:
                continue
            events.append(AlertEvent(kind, open_alert.id, site.id, site.name, severity,
                                     t.current, reason, t.at))

        elif t.current == SiteStatus.HEALTHY and open_alert is not None:
            open_alert.state = AlertState.RESOLVED
            open_alert.resolved_at = t.at
            open_alert.updated_at = t.at
            events.append(AlertEvent("resolved", open_alert.id, site.id, site.name, open_alert.severity,
                                     t.current, open_alert.reason, t.at, duration=t.at - open_alert.opened_at))

    db.commit()
    for event in events:  # only notify once the state change is durable
        notifier.notify(event)
    return events
