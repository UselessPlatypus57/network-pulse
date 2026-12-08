"""Leader election and the shared evaluator heartbeat."""

import threading
import time

import pytest
from sqlalchemy.exc import DBAPIError

from app import observability as obs
from app.db import SessionLocal, engine, utcnow
from app.evaluator import monitor_state, run_once
from app.leader import INSTANCE_ID, LeaderLock, StaleLeaderError, claim_term, fence
from app.models import EvaluatorHeartbeat, Site
from tests.conftest import add_site

postgres_only = pytest.mark.skipif(
    engine.dialect.name != "postgresql", reason="advisory locks need PostgreSQL (runs in CI's postgres job)"
)


def test_sqlite_instance_always_leads():
    if engine.dialect.name == "postgresql":
        pytest.skip("SQLite behaviour")
    lock = LeaderLock(engine)
    assert lock.ensure() and lock.is_leader


def test_heartbeat_is_shared_through_the_database(client):
    """/health/summary must report liveness from the heartbeat row, so any
    replica can answer it, not just the one that's evaluating."""
    before = client.get("/api/v1/health/summary").json()["evaluator"]
    assert before["running"] is False and before["leader"] is None

    run_once()
    ev = client.get("/api/v1/health/summary").json()["evaluator"]
    assert ev["running"] is True
    assert ev["leader"] == INSTANCE_ID
    assert ev["last_run_at"] is not None
    assert ev["served_by"] == INSTANCE_ID


@postgres_only
def test_only_one_leader_at_a_time_and_clean_handover():
    a, b = LeaderLock(engine, key=11), LeaderLock(engine, key=11)
    try:
        assert a.ensure() is True
        assert b.ensure() is False  # follower while a leads
        assert a.ensure() is True  # leader keeps the lock across ticks
        a.release()  # graceful shutdown
        assert b.ensure() is True  # follower takes over on its next tick
    finally:
        a.release()
        b.release()


@postgres_only
def test_follower_takes_over_when_leader_dies():
    a, b = LeaderLock(engine, key=12), LeaderLock(engine, key=12)
    try:
        assert a.ensure() is True and b.ensure() is False
        # Simulate the leader process dying: its connection drops without unlocking.
        a._conn.invalidate()
        a._conn = None
        assert b.ensure() is True  # Postgres released the dead session's lock
    finally:
        a.release()
        b.release()


def test_stale_leader_tick_is_discarded(db, cfg, monkeypatch):
    """A replica that lost leadership mid-term must not write. Here another
    replica has claimed a term since; the old leader's tick touches nothing."""
    add_site(db)
    run_once(cfg)  # claims a term and evaluates normally
    old_term = monitor_state.term
    assert old_term is not None and old_term.leader == INSTANCE_ID

    with SessionLocal() as other:  # another replica takes over
        claim_term(other, utcnow(), leader="replica-b:1")
    hb_before = db.get(EvaluatorHeartbeat, 1).last_run_at
    db.rollback()
    fenced = obs.EVALUATION_FENCED._value.get()
    evaluated = []
    monkeypatch.setattr("app.evaluator.evaluate_all", lambda *a, **kw: evaluated.append(1) or [])

    assert run_once(cfg) == []
    assert evaluated == []  # rejected before any site state was read or written
    assert obs.EVALUATION_FENCED._value.get() == fenced + 1
    hb = db.get(EvaluatorHeartbeat, 1)
    assert hb.leader == "replica-b:1" and hb.last_run_at == hb_before  # heartbeat not overwritten
    assert monitor_state.term is None  # re-claims only if it leads again
    db.rollback()
    with pytest.raises(StaleLeaderError):
        fence(db, old_term)


def test_each_claim_is_a_new_token(db):
    a = claim_term(db, utcnow())
    b = claim_term(db, utcnow())
    assert a != b
    fence(db, b)
    db.rollback()
    with pytest.raises(StaleLeaderError):
        fence(db, a)


@postgres_only
def test_takeover_waits_for_the_in_flight_tick():
    """The race fencing closes: the old leader is mid-tick when a follower takes
    over. The claim must block until that tick commits, and the old leader's
    *next* transaction must then be rejected. Never both writing at once."""
    with SessionLocal() as a, SessionLocal() as b:
        term_a = claim_term(a, utcnow(), leader="replica-a:1")
        fence(a, term_a)  # tick in progress, holding the fence

        done = threading.Event()

        def take_over():
            claim_term(b, utcnow(), leader="replica-b:1")
            done.set()

        t = threading.Thread(target=take_over)
        t.start()
        assert not done.wait(0.5), "takeover must wait for the in-flight tick"
        a.get(Site, "HOU-X")  # ...the tick finishes its work
        a.commit()
        assert done.wait(5), "takeover proceeds once the tick commits"
        t.join()

        with pytest.raises(StaleLeaderError):
            fence(a, term_a)  # the old leader's next tick is refused
        a.rollback()
        assert a.get(EvaluatorHeartbeat, 1).leader == "replica-b:1"


@postgres_only
def test_frozen_leader_cannot_block_takeover_forever():
    """Fencing makes a takeover wait for the old leader's open transaction.
    If the old leader freezes mid-tick, Postgres kills its idle transaction
    and the takeover proceeds."""
    with SessionLocal() as a, SessionLocal() as b:
        term_a = claim_term(a, utcnow(), leader="replica-a:1")
        fence(a, term_a, idle_timeout_s=1)  # ...and then the process freezes

        started = time.monotonic()
        claim_term(b, utcnow(), leader="replica-b:1")  # blocks until Postgres kills a's tx
        assert 0.5 < time.monotonic() - started < 5
        # The frozen leader's tick can't commit. (psycopg surfaces the server's kill as
        # InternalError on Linux, OperationalError on Windows: both are DBAPIErrors.)
        with pytest.raises(DBAPIError):
            a.get(Site, "HOU-X")
            a.commit()
