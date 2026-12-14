"""Upgrading a database created by an older version (app.schema.reconcile)."""

import threading
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, inspect, select, text

from app.db import SessionLocal, engine, utcnow
from app.main import app
from app.models import Alert, AlertSeverity, AlertState, MetricSample
from app.schema import SchemaDriftError, reconcile
from tests.conftest import add_site

postgres_only = pytest.mark.skipif(engine.dialect.name != "postgresql", reason="needs PostgreSQL")


def _indexes(table: str) -> set[str]:
    return {ix["name"] for ix in inspect(engine).get_indexes(table)}


def make_pre_idempotency_schema(db) -> None:
    """Recreate what a volume from before idempotent ingest looks like: the old
    non-unique (site_id, ts) index, no unique ones, and data the unique indexes
    would reject (a reading stored twice, two open alerts for one site)."""
    db.execute(text("DROP INDEX uq_metric_samples_site_ts"))
    db.execute(text("DROP INDEX uq_alerts_one_open_per_site"))
    db.execute(text("CREATE INDEX ix_metric_samples_site_ts ON metric_samples (site_id, ts)"))
    db.commit()
    site = add_site(db)
    ts = utcnow() - timedelta(minutes=5)
    for _ in range(2):
        db.add(MetricSample(site_id=site.id, ts=ts, latency_ms=40, packet_loss_pct=0, availability_pct=100))
        db.add(Alert(site_id=site.id, severity=AlertSeverity.WARNING, opened_at=ts, updated_at=ts))
    db.commit()


def _ingest(client, ts):
    body = {"samples": [{"site_id": "HOU-001", "latency_ms": 40, "packet_loss_pct": 0,
                         "availability_pct": 100, "ts": ts.isoformat()}]}
    return client.post("/api/v1/metrics", json=body)


def test_old_database_is_upgraded_and_ingest_works_again(db):
    make_pre_idempotency_schema(db)
    ts = utcnow() - timedelta(seconds=2)

    # The bug: without the unique index, ON CONFLICT (site_id, ts) has nothing to
    # match, so every batch fails. (No `with`: the app's startup doesn't run.)
    assert _ingest(TestClient(app, raise_server_exceptions=False), ts).status_code == 500

    with TestClient(app) as client:  # startup runs reconcile()
        first, again = _ingest(client, ts).json(), _ingest(client, ts).json()
    assert first["accepted"] == 1
    assert again["duplicates"] == 1  # idempotent again

    have = _indexes("metric_samples")
    assert "uq_metric_samples_site_ts" in have and "ix_metric_samples_site_ts" not in have
    assert "uq_alerts_one_open_per_site" in _indexes("alerts")
    db.expire_all()
    # Repairs: the doubled reading kept once, the duplicate open alert resolved.
    assert db.scalar(select(func.count()).select_from(MetricSample)) == 2
    states = sorted(a.state for a in db.scalars(select(Alert).order_by(Alert.id)))
    assert states == [AlertState.OPEN, AlertState.RESOLVED]
    assert db.scalars(select(Alert).where(Alert.state == AlertState.OPEN)).one().id == 1  # oldest kept


def test_reconcile_reports_what_it_changed_and_is_idempotent(db):
    assert reconcile(engine) == []  # a current database is left alone
    make_pre_idempotency_schema(db)
    actions = reconcile(engine)
    assert "created index uq_metric_samples_site_ts" in actions
    assert any(a.startswith("repaired 1 row(s) in metric_samples") for a in actions)
    assert any(a.startswith("dropped index ix_metric_samples_site_ts") for a in actions)
    assert reconcile(engine) == []


def test_missing_nullable_column_is_added(db, client):
    """An older database lacks sites.clock_offset_s. It's nullable with no
    constraint, so it can be added in place; ingest then works as before."""
    db.execute(text("ALTER TABLE sites DROP COLUMN clock_offset_s"))
    db.commit()
    assert reconcile(engine) == ["added column sites.clock_offset_s"]
    assert reconcile(engine) == []

    client.put("/api/v1/sites/HOU-001", json={"name": "x", "latitude": 29.7, "longitude": -95.3})
    sample = {"site_id": "HOU-001", "latency_ms": 40, "packet_loss_pct": 0, "availability_pct": 100}
    r = client.post("/api/v1/metrics", json={"samples": [sample], "sent_at": "2020-01-01T00:00:00Z"})
    assert r.status_code == 202
    assert client.get("/api/v1/sites/HOU-001").json()["clock_offset_s"] > 0


def test_missing_column_fails_fast_instead_of_on_every_request(db):
    db.execute(text("ALTER TABLE chaos_faults DROP COLUMN expires_at"))
    db.commit()
    with pytest.raises(SchemaDriftError, match="chaos_faults is missing column.*expires_at"):
        reconcile(engine)


@postgres_only
def test_replicas_starting_together_upgrade_once(db):
    """Two API replicas booting at once both run reconcile. The advisory lock
    serialises them: one upgrades, the other finds nothing to do."""
    make_pre_idempotency_schema(db)
    db.close()
    results, errors = [], []

    def boot():
        try:
            results.append(reconcile(engine))
        except Exception as exc:  # pragma: no cover - the failure being guarded against
            errors.append(exc)

    threads = [threading.Thread(target=boot) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert errors == []
    assert sorted(len(r) > 0 for r in results) == [False, False, False, True]
    with SessionLocal() as check:
        assert check.scalar(select(func.count()).select_from(MetricSample)) == 1
