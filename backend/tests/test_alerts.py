"""End-to-end evaluation: samples in the DB -> status transitions -> alerts."""

import httpx
import pytest

from app.alerts import AlertEvent, WebhookNotifier, process_transitions
from app.evaluator import evaluate_all
from app.models import Alert, AlertSeverity, AlertState, Site, SiteStatus
from tests.conftest import T0, add_sample, add_site, tick


def evaluate(db, cfg, notifier, n):
    transitions = evaluate_all(db, cfg, now=tick(n))
    process_transitions(db, transitions, notifier)
    return transitions


def test_transient_spike_raises_no_alert(db, cfg, notifier):
    """Regression: one extreme sample used to skew the window *mean* above the
    threshold for long enough to trip the hysteresis and page someone."""
    site = add_site(db)
    for n in range(12):
        latency = 2000 if n == 5 else 40  # one terrible sample
        add_sample(db, site, tick(n), latency=latency)
        evaluate(db, cfg, notifier, n)

    db.refresh(site)
    assert site.status == SiteStatus.HEALTHY
    assert notifier.kinds == []


def test_short_burst_shorter_than_trip_delay_raises_no_alert(db, cfg, notifier):
    site = add_site(db)
    for n in range(20):
        latency = 600 if 5 <= n < 8 else 40  # 15s burst
        add_sample(db, site, tick(n), latency=latency)
        evaluate(db, cfg, notifier, n)
    assert notifier.kinds == []


def test_sustained_degradation_opens_single_warning(db, cfg, notifier):
    site = add_site(db)
    add_sample(db, site, tick(0))
    evaluate(db, cfg, notifier, 0)

    for n in range(1, 15):
        add_sample(db, site, tick(n), latency=600)
        evaluate(db, cfg, notifier, n)

    db.refresh(site)
    assert site.status == SiteStatus.DEGRADED
    assert notifier.kinds == ["opened"]
    alerts = db.query(Alert).all()
    assert len(alerts) == 1 and alerts[0].severity == AlertSeverity.WARNING
    assert "latency" in alerts[0].reason


def test_heartbeat_loss_escalates_then_recovery_resolves(db, cfg, notifier):
    site = add_site(db)
    for n in range(6):  # degraded for long enough to alert
        add_sample(db, site, tick(n), latency=600)
        evaluate(db, cfg, notifier, n)
    assert notifier.kinds == ["opened"]

    # Site goes silent: after 30s without data it is OFFLINE immediately.
    for n in range(6, 14):
        evaluate(db, cfg, notifier, n)
    db.refresh(site)
    assert site.status == SiteStatus.OFFLINE
    assert notifier.kinds == ["opened", "escalated"]

    # Comes back healthy: must stay healthy for clear_count evaluations.
    for n in range(14, 30):
        add_sample(db, site, tick(n))
        evaluate(db, cfg, notifier, n)
    db.refresh(site)
    assert site.status == SiteStatus.HEALTHY
    assert notifier.kinds[-1] == "resolved"

    alert = db.query(Alert).one()
    assert alert.state == AlertState.RESOLVED
    assert alert.severity == AlertSeverity.CRITICAL
    assert alert.resolved_at > alert.opened_at


def test_one_open_alert_per_site(db, cfg, notifier):
    site = add_site(db)
    for n in range(40):
        add_sample(db, site, tick(n), latency=600)
        evaluate(db, cfg, notifier, n)
    assert db.query(Alert).filter(Alert.state == AlertState.OPEN).count() == 1


def _event(kind="opened"):
    return AlertEvent(kind, 1, "HOU-001", "Montrose", AlertSeverity.CRITICAL, SiteStatus.OFFLINE,
                      "no data for 40s (heartbeat lost)", T0)


def test_webhook_payload_shapes():
    assert set(WebhookNotifier("https://discord.com/api/webhooks/1/x").payload(_event())) == {"content"}
    assert set(WebhookNotifier("https://hooks.slack.com/services/x").payload(_event())) == {"text"}
    generic = WebhookNotifier("https://example.test/hook").payload(_event())
    assert generic["event"]["site_id"] == "HOU-001"
    assert "OFFLINE" in generic["text"]


class FakeWebhook:
    """Scripted endpoint: each POST pops the next response (int status or exception)."""

    def __init__(self, *script):
        self.script = list(script)
        self.calls: list[str] = []

    def __call__(self, url, body):
        self.calls.append(body["event"]["kind"])
        step = self.script.pop(0) if self.script else 200
        if isinstance(step, Exception):
            raise step
        status, headers = step if isinstance(step, tuple) else (step, {})
        return httpx.Response(status, headers=headers, request=httpx.Request("POST", url))


class FakeTime:
    def __init__(self):
        self.now = 0.0
        self.sleeps: list[float] = []

    def clock(self):
        return self.now

    def sleep(self, s):
        self.sleeps.append(s)
        self.now += s


def _notifier(hook, clock=None, **kw):
    clock = clock or FakeTime()
    return WebhookNotifier("https://example.test/hook", post=hook, sleep=clock.sleep, clock=clock.clock,
                           jitter=lambda lo, hi: hi, **kw)


def test_webhook_retries_transient_failures_with_backoff():
    hook = FakeWebhook(httpx.ConnectError("refused"), 502, 503)
    clock = FakeTime()
    assert _notifier(hook, clock).deliver(_event()) is True
    assert len(hook.calls) == 4
    assert clock.sleeps == [1.0, 2.0, 4.0]  # exponential (jitter pinned to the cap)


def test_webhook_honours_retry_after_on_429():
    hook = FakeWebhook((429, {"Retry-After": "7"}))
    clock = FakeTime()
    assert _notifier(hook, clock).deliver(_event()) is True
    assert clock.sleeps == [7.0]


def test_webhook_does_not_retry_permanent_rejection():
    hook = FakeWebhook(404)
    assert _notifier(hook).deliver(_event()) is False
    assert len(hook.calls) == 1


def test_webhook_gives_up_after_max_age():
    hook = FakeWebhook(*[503] * 100)
    clock = FakeTime()
    assert _notifier(hook, clock, max_age_s=60).deliver(_event()) is False
    assert clock.now <= 60 and len(hook.calls) < 10


def test_webhook_delivers_in_order_through_a_rate_limit():
    """An incident's events must arrive opened -> escalated -> resolved even
    when the endpoint rate-limits mid-way (the old 2-thread pool could reorder
    them and dropped every 429)."""
    hook = FakeWebhook(200, (429, {"Retry-After": "0"}), 200, 200)
    notifier = WebhookNotifier("https://example.test/hook", post=hook)
    for kind in ("opened", "escalated", "resolved"):
        notifier.notify(_event(kind))
    notifier.close(timeout_s=5)
    assert hook.calls == ["opened", "escalated", "escalated", "resolved"]


def test_webhook_queue_is_bounded():
    gate = __import__("threading").Event()

    def slow(url, body):
        gate.wait(5)
        return httpx.Response(200, request=httpx.Request("POST", url))

    notifier = WebhookNotifier("https://example.test/hook", post=slow, max_queue=2)
    for _ in range(10):  # never blocks the caller, whatever the endpoint does
        notifier.notify(_event())
    assert notifier._queue.qsize() <= 2
    gate.set()
    notifier.close(timeout_s=5)


def test_window_uses_strict_majority_median(db):
    """Regression: an even-sized window that is exactly half spikes used to
    average the two middle values (~470ms) and read as a breach. Found by the
    simulator's `flap` fault."""
    from app.evaluator import window_stats

    site = add_site(db)
    for n, (lat, avail) in enumerate([(40, 100), (900, 10), (40, 100), (900, 10)]):
        add_sample(db, site, tick(n), latency=lat, avail=avail)

    stats = window_stats(db, since=tick(0))[site.id]
    assert stats.samples == 4
    assert stats.latency_ms == 40  # not (40 + 900) / 2
    assert stats.availability_pct == 100


def test_flapping_site_never_alerts(db, cfg, notifier):
    site = add_site(db)
    for n in range(40):
        latency = 1000 if n % 3 == 0 else 40  # spike on every third sample
        add_sample(db, site, tick(n), latency=latency)
        evaluate(db, cfg, notifier, n)
    assert notifier.kinds == []


def test_first_reading_blip_is_not_adopted(db, cfg, notifier):
    """Regression: a site whose very first sample was a blip went straight
    from UNKNOWN to DEGRADED, because first observations skip hysteresis."""
    site = add_site(db)
    for n in range(8):
        add_sample(db, site, tick(n), latency=2200 if n == 0 else 40)
        evaluate(db, cfg, notifier, n)
    db.refresh(site)
    assert site.status == SiteStatus.HEALTHY
    assert notifier.kinds == []


def test_monitor_restart_does_not_mark_every_site_offline(db, cfg, notifier):
    """Regression: after the whole monitor was down for longer than
    stale_after_s, every site's last_seen_at was stale on restart and the first
    evaluation marked the entire fleet OFFLINE -- an alert storm caused by the
    monitor's own outage."""
    from datetime import timedelta

    sites = [add_site(db, f"S-{i}", f"Site {i}") for i in range(5)]
    for site in sites:
        for n in range(4):
            add_sample(db, site, tick(n))
    evaluate_all(db, cfg, now=tick(4))  # all healthy

    # Monitor is down for 10 minutes, then restarts.
    restart = tick(4) + timedelta(minutes=10)
    transitions = evaluate_all(db, cfg, now=restart + timedelta(seconds=5), listening_since=restart)
    process_transitions(db, transitions, notifier)
    assert transitions == [] and notifier.kinds == []

    # Collectors resume for four of the sites; S-4 really is dead.
    for k in range(1, 9):
        now = restart + timedelta(seconds=5 * k)
        for site in sites[:4]:
            add_sample(db, site, now)
        process_transitions(db, evaluate_all(db, cfg, now=now, listening_since=restart), notifier)

    statuses = {s.id: s.status for s in db.query(Site)}
    assert statuses["S-4"] == SiteStatus.OFFLINE  # caught once we'd listened long enough
    assert [st for sid, st in statuses.items() if sid != "S-4"] == [SiteStatus.HEALTHY] * 4
    assert notifier.kinds == ["opened"]


def test_database_rejects_a_second_open_alert_for_a_site(db):
    """The one-open-alert invariant is a partial unique index, not just app logic."""
    from sqlalchemy.exc import IntegrityError

    site = add_site(db)
    db.add(Alert(site_id=site.id, severity=AlertSeverity.WARNING, state=AlertState.RESOLVED, opened_at=T0))
    db.add(Alert(site_id=site.id, severity=AlertSeverity.WARNING, state=AlertState.RESOLVED, opened_at=T0))
    db.add(Alert(site_id=site.id, severity=AlertSeverity.WARNING, state=AlertState.OPEN, opened_at=T0))
    db.commit()  # any number of resolved alerts, plus one open: fine

    db.add(Alert(site_id=site.id, severity=AlertSeverity.CRITICAL, state=AlertState.OPEN, opened_at=T0))
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()


class ChatHook:
    """Records each chat message posted to it."""

    def __init__(self):
        self.texts: list[str] = []

    def __call__(self, url, body):
        self.texts.append(body.get("text") or body.get("content"))
        return httpx.Response(200, request=httpx.Request("POST", url))

    def sites(self) -> list[str]:
        return [line.split("] ")[1].split(" ")[0] for t in self.texts for line in t.splitlines() if "] " in line]


def _storm(url, n=40, reason="no data for 40s (heartbeat lost)", **kw):
    """Queue a whole storm *before* the sender starts (as happens while it waits
    out a 429), so the batches don't depend on thread timing."""
    hook = ChatHook()
    notifier = WebhookNotifier(url, post=hook, **kw)
    start_sender = notifier._ensure_sender
    notifier._ensure_sender = lambda: None
    for i in range(n):
        notifier.notify(AlertEvent("opened", i, f"HOU-{i:03d}", "Montrose", AlertSeverity.CRITICAL,
                                   SiteStatus.OFFLINE, reason, T0))
    start_sender()
    notifier.close(timeout_s=5)
    return hook


def test_chat_webhook_coalesces_a_storm_into_few_messages_in_order():
    hook = _storm("https://hooks.slack.com/services/x")
    assert len(hook.texts) == 2  # 25 + 15 (max_batch=25), instead of 40 posts
    assert hook.texts[0].startswith("25 alert updates:") and hook.texts[1].startswith("15 alert updates:")
    assert hook.sites() == [f"HOU-{i:03d}" for i in range(40)]  # nothing lost or reordered


def test_discord_batches_respect_its_2000_character_limit():
    hook = _storm("https://discord.com/api/webhooks/1/x", reason="latency 412ms > 150ms; " * 4)
    assert all(len(t) <= 2000 for t in hook.texts)
    assert len(hook.texts) > 2  # the size limit, not max_batch, split these
    assert hook.sites() == [f"HOU-{i:03d}" for i in range(40)]


def test_lone_alert_is_sent_as_before():
    hook = _storm("https://hooks.slack.com/services/x", n=1)
    assert len(hook.texts) == 1 and "alert updates" not in hook.texts[0]


def test_generic_webhook_is_never_coalesced():
    """Machine receivers expect one event per request (e.g. keyed on alert_id)."""
    seen = []

    def post(url, body):
        seen.append(body["event"]["alert_id"])
        return httpx.Response(200, request=httpx.Request("POST", url))

    notifier = WebhookNotifier("https://example.test/hook", post=post)
    for i in range(10):
        notifier.notify(AlertEvent("opened", i, "HOU-001", "Montrose", AlertSeverity.WARNING,
                                   SiteStatus.DEGRADED, "x", T0))
    notifier.close(timeout_s=5)
    assert seen == list(range(10))
