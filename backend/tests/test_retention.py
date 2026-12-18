"""Retention: readings past RETENTION_HOURS are deleted, a bounded number per tick."""

from dataclasses import replace
from datetime import timedelta

from app import observability as obs
from app.evaluator import prune_old_samples
from app.models import MetricSample
from tests.conftest import T0, add_sample, add_site

DAY = timedelta(hours=24)


def _samples(db) -> list:
    return sorted(ts for (ts,) in db.query(MetricSample.ts))


def test_only_readings_past_retention_are_deleted(db, cfg):
    site = add_site(db)
    for ts in (T0 - DAY - timedelta(seconds=1), T0 - DAY, T0 - timedelta(hours=1), T0):
        add_sample(db, site, ts)
    assert prune_old_samples(db, cfg, now=T0) == 1
    assert _samples(db) == [T0 - DAY, T0 - timedelta(hours=1), T0]  # the cutoff itself is kept


def test_a_backlog_is_deleted_a_bounded_batch_at_a_time(db, cfg):
    """Regression: one unbounded DELETE ran inside the evaluation tick, so after
    downtime the whole backlog was deleted in one go (20M readings: a 9.2 s
    tick on Postgres). Each call now deletes at most prune_batch readings."""
    cfg = replace(cfg, prune_batch=3)
    site = add_site(db)
    for i in range(10):
        add_sample(db, site, T0 - 2 * DAY - timedelta(seconds=5 * i))
    add_sample(db, site, T0)

    before = obs.SAMPLES_PRUNED._value.get()
    assert [prune_old_samples(db, cfg, now=T0) for _ in range(5)] == [3, 3, 3, 1, 0]
    assert _samples(db) == [T0]
    assert obs.SAMPLES_PRUNED._value.get() - before == 10


def test_every_tick_prunes_so_a_backlog_drains(db, cfg, notifier):
    """Each evaluation tick takes one batch: five expired readings with a batch of
    two are gone after three ticks, and recent ones are kept."""
    from app.db import utcnow
    from app.evaluator import run_once

    cfg = replace(cfg, prune_batch=2)
    site = add_site(db)
    now = utcnow()
    for i in range(5):
        add_sample(db, site, now - 3 * DAY - timedelta(seconds=i))
    for i in range(3):
        add_sample(db, site, now - timedelta(seconds=5 * i))

    left = []
    for _ in range(3):
        run_once(cfg, notifier)
        left.append(sum(1 for ts in _samples(db) if ts < now - DAY))
    assert left == [3, 1, 0]
    assert len(_samples(db)) == 3
