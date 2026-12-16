"""Collector clocks that are off.

Sample timestamps come from the collector's clock, but the evaluator judges
liveness and the rolling window on the server's. Before the correction a
collector 60 s slow made every one of its healthy sites look silent for 60 s:
OFFLINE, and a critical page, for a site that was fine.
"""

from datetime import timedelta

import pytest

from app.evaluator import evaluate_all
from app.models import MetricSample, Site, SiteStatus
from app.routers import metrics
from app.routers.metrics import clock_correction
from tests.conftest import tick

SITE_FIELDS = {"name": "Montrose", "region": "Inner Houston", "latitude": 29.745, "longitude": -95.391}
SLOW = timedelta(seconds=-60)  # collector clock reads a minute behind ours
FAST = timedelta(seconds=60)


def reading(site_id="HOU-001", ts=None):
    s = {"site_id": site_id, "latency_ms": 40, "packet_loss_pct": 0.1, "availability_pct": 100}
    return {**s, "ts": ts.isoformat()} if ts else s


@pytest.fixture
def server(monkeypatch):
    """Controls the API's clock: server["now"] is what ingest sees as now."""
    clock = {"now": tick(0)}
    monkeypatch.setattr(metrics, "utcnow", lambda: clock["now"])
    return clock


@pytest.fixture
def site(client):
    client.put("/api/v1/sites/HOU-001", json=SITE_FIELDS)
    return "HOU-001"


def send(client, server, at, samples, *, skew, transit=timedelta(0), sent_at=True):
    """A collector whose clock reads (server time + skew) sends `samples`; the
    request reaches the API `transit` later."""
    server["now"] = at + transit
    body = {"samples": samples}
    if sent_at:
        body["sent_at"] = (at + skew).isoformat()
    return client.post("/api/v1/metrics", json=body).json()


@pytest.mark.parametrize("sent_at, expected", [(True, SiteStatus.HEALTHY), (False, SiteStatus.OFFLINE)])
def test_slow_collector_clock_does_not_page(client, db, cfg, server, site, sent_at, expected):
    """The bug, and its fix. Without sent_at (an old collector) behaviour is
    unchanged, which is also what made the false page."""
    for n in range(8):
        send(client, server, tick(n), [reading(ts=tick(n) + SLOW)], skew=SLOW, sent_at=sent_at)
        evaluate_all(db, cfg, now=tick(n))
    db.expire_all()
    assert db.get(Site, site).status == expected
    if sent_at:
        body = client.get(f"/api/v1/sites/{site}").json()
        assert body["clock_offset_s"] == 60.0
        assert body["last_seen_at"].startswith(tick(7).isoformat()[:19])  # our time, not the collector's


def test_retry_dedupes_although_its_estimate_differs(client, db, server, site):
    """A retry carries a fresh sent_at and a different transit time, so its
    measured offset differs by a little. The stored correction is reused, so
    the sample lands on the same timestamp and is recognised as a duplicate."""
    batch = [reading(ts=tick(0) + SLOW)]
    first = send(client, server, tick(0), batch, skew=SLOW, transit=timedelta(milliseconds=40))
    retry = send(client, server, tick(0) + timedelta(seconds=2), batch, skew=SLOW, transit=timedelta(milliseconds=900))
    assert (first["accepted"], retry["duplicates"]) == (1, 1)
    assert db.query(MetricSample).count() == 1
    assert db.get(Site, site).clock_offset_s == pytest.approx(60.04)


def test_synced_clock_is_stored_exactly_as_sent(client, db, server, site):
    ts = tick(0) - timedelta(milliseconds=250)
    send(client, server, tick(0), [reading(ts=ts)], skew=timedelta(0), transit=timedelta(milliseconds=120))
    assert db.query(MetricSample).one().ts == ts
    assert db.get(Site, site).clock_offset_s == 0.0


def test_fast_clock_keeps_every_sample(client, db, server, site):
    """Before, a clock more than 5 s fast was clamped to 'now', so a batch of
    several readings collapsed onto one timestamp and all but one were lost."""
    readings = [reading(ts=tick(n) + FAST) for n in range(3)]
    result = send(client, server, tick(2), readings, skew=FAST)
    assert result["accepted"] == 3
    assert [s.ts for s in db.query(MetricSample).order_by(MetricSample.ts)] == [tick(0), tick(1), tick(2)]


def test_backlog_does_not_make_a_dead_site_look_alive(client, db, server, site):
    """Liveness stays tied to when readings were taken, not when they arrived:
    a buffered backlog delivered late must not refresh last_seen_at to now."""
    old = tick(0)
    send(client, server, tick(60), [reading(ts=old)], skew=timedelta(0))  # 5 minutes late
    db.expire_all()
    assert db.get(Site, site).last_seen_at == old


def test_correction_follows_a_clock_that_gets_fixed(client, db, server, site):
    send(client, server, tick(0), [reading(ts=tick(0) + SLOW)], skew=SLOW)
    send(client, server, tick(1), [reading(ts=tick(1))], skew=timedelta(0))  # NTP stepped it
    db.expire_all()
    assert db.get(Site, site).clock_offset_s == 0.0
    assert [s.ts for s in db.query(MetricSample).order_by(MetricSample.ts)] == [tick(0), tick(1)]


@pytest.mark.parametrize("estimate, stored, expected", [
    (0.03, None, 0.0),      # in sync: never corrected
    (4.9, None, 0.0),       # within tolerance
    (60.04, None, 60.04),   # first measurement of a slow clock
    (60.9, 60.04, 60.04),   # jitter: keep, so retries dedupe
    (-60.0, None, -60.0),   # fast clock
    (0.01, 60.04, 0.0),     # clock fixed
    (75.0, 60.04, 75.0),    # clock drifted further
])
def test_clock_correction(estimate, stored, expected):
    assert clock_correction(estimate, stored) == expected


def test_correction_does_not_flap_at_the_tolerance_edge():
    """A clock about 5 s off measures just under, then just over, the tolerance.
    Snapping each measurement to 0 or not would flip the correction every batch."""
    stored = None
    seen = []
    for estimate in [5.01, 4.99, 5.02, 4.98, 5.0]:
        stored = clock_correction(estimate, stored)
        seen.append(stored)
    assert seen == [5.01] * 5


def test_timestamp_without_timezone_is_read_as_utc(client, db, server, site):
    """Regression: a naive ts raised TypeError comparing with our aware clock,
    so the batch got HTTP 500. Collectors retry 5xx in order, so that one
    reading blocked all of the collector's data behind it."""
    naive = tick(0).replace(tzinfo=None).isoformat()  # "2026-01-01T12:00:00", no Z
    r = client.post("/api/v1/metrics", json={"samples": [{**reading(), "ts": naive}], "sent_at": naive})
    assert r.status_code == 202 and r.json()["accepted"] == 1
    # Same instant as the explicit-UTC form, so that form is recognised as a duplicate.
    again = client.post("/api/v1/metrics", json={"samples": [reading(ts=tick(0))]}).json()
    assert again["duplicates"] == 1
    assert db.query(MetricSample).one().ts == tick(0)


def test_collector_on_local_time_without_offsets_is_corrected(client, db, server, site):
    """A collector writing Houston wall-clock time with no offset reads as UTC
    six hours behind. sent_at is written the same way, so the clock correction
    measures the six hours and removes them."""
    local = timedelta(hours=-6)
    server["now"] = tick(1)
    stamp = (tick(1) + local).replace(tzinfo=None).isoformat()
    body = {"samples": [{**reading(), "ts": stamp}], "sent_at": stamp}
    assert client.post("/api/v1/metrics", json=body).status_code == 202
    assert db.query(MetricSample).one().ts == tick(1)
    assert db.get(Site, site).clock_offset_s == 6 * 3600
