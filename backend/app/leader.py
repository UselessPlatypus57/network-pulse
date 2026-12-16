"""Leader election for the evaluator, using a Postgres advisory lock.

Every API replica runs the evaluation loop, but only the replica holding the
lock actually evaluates; the rest serve the API and ingest data, and retry the
lock each tick.

The lock is *session-level*: it belongs to one database connection, which the
leader checks out and keeps for as long as it leads. If the leader process
dies -- crash, OOM kill, container killed -- its connection closes and Postgres
releases the lock by itself, so a follower takes over on its next tick. No
ZooKeeper/etcd needed: the database we already depend on is the arbiter.

SQLite (local dev, tests) is single-process, so there every instance leads.

**Fencing.** A lock alone doesn't stop a *stale* leader from writing. If the
leader's lock connection dies while a tick is running (DB failover, a network
blip, a long pause), Postgres frees the lock, a follower takes over, and the
old leader's in-flight tick still commits. Two evaluators then step each
site's state machine in the same period, so hysteresis counts twice as fast
(3 checks to trip become ~2) and status events are duplicated.

So every leadership term is also recorded in the heartbeat row (``claim_term``)
and every evaluator transaction starts with ``fence``: a ``SELECT ... FOR
UPDATE`` of that row that only matches while it still names *this* term. Both
go through the same row lock, so a takeover and an in-flight tick are
serialised: the tick either commits entirely before the new leader's claim,
or finds the row changed and rolls back. Correctness no longer depends on
timing. (This is the fencing-token pattern; the token is the
(leader, leader_since) pair, which is unique per term.)

The price is that a takeover waits for the old leader's open tick. So that a
*frozen* old leader (paused VM, stuck thread) can't hold the row forever, a
fenced transaction that sits idle for ``FENCE_IDLE_TIMEOUT_S`` is terminated
by Postgres itself, which releases the lock.
"""

from __future__ import annotations

import logging
import os
import socket
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select, text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.orm import Session

from app.models import EvaluatorHeartbeat

log = logging.getLogger("network_pulse.leader")

#: Identifies this process in logs, the API and the dashboard.
INSTANCE_ID = f"{socket.gethostname()}:{os.getpid()}"

#: Arbitrary application-wide key; every replica must use the same one.
LOCK_KEY = 726_354_011

#: A fenced transaction idle longer than this is killed by Postgres. A healthy
#: tick never pauses between statements for more than a fraction of a second.
FENCE_IDLE_TIMEOUT_S = 15


class LeaderLock:
    def __init__(self, engine: Engine, key: int = LOCK_KEY) -> None:
        self.engine = engine
        self.key = key
        self.enabled = engine.dialect.name == "postgresql"
        self._conn: Connection | None = None
        #: Whether the last ensure() reached the database (None: not checked, e.g. SQLite).
        #: A follower that can reach it is still "listening"; see MonitorState.
        self.reachable: bool | None = None

    @property
    def is_leader(self) -> bool:
        return not self.enabled or self._conn is not None

    def ensure(self) -> bool:
        """Return True if this process leads (acquiring the lock if it's free)."""
        if not self.enabled:
            return True
        if self._conn is not None:
            # Still leader only while the connection that holds the lock is alive.
            try:
                self._conn.execute(text("SELECT 1"))
                self._conn.commit()
                self.reachable = True
                return True
            except Exception:
                log.warning("lost the leader lock: its database connection failed")
                self._drop()
        conn: Connection | None = None
        try:
            conn = self.engine.connect()
            got = bool(conn.execute(text("SELECT pg_try_advisory_lock(:k)"), {"k": self.key}).scalar())
            conn.commit()  # don't sit "idle in transaction" while holding the lock
        except Exception:
            log.warning("could not reach the database to try the leader lock")
            if conn is not None:
                conn.invalidate()
                conn.close()
            self.reachable = False
            return False
        self.reachable = True
        if got:
            self._conn = conn
            return True
        conn.close()
        return False

    def release(self) -> None:
        """Hand leadership over cleanly (on shutdown) instead of waiting for a crash."""
        if self._conn is None:
            return
        try:
            self._conn.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": self.key})
            self._conn.commit()
            self._conn.close()
        except Exception:
            self._drop()
        self._conn = None

    def _drop(self) -> None:
        # A connection that may still hold the lock must never go back to the pool.
        if self._conn is not None:
            try:
                self._conn.invalidate()
                self._conn.close()
            except Exception:
                pass
        self._conn = None


class StaleLeaderError(RuntimeError):
    """Another replica has claimed leadership since this term began."""


@dataclass(frozen=True)
class Term:
    leader: str
    since: datetime


def claim_term(db: Session, since: datetime, leader: str = INSTANCE_ID) -> Term:
    """Record a new leadership term in the heartbeat row and commit.

    Call only while holding the leader lock. Locks the row first, so if the
    previous leader is mid-tick this waits for that tick to commit or roll back.
    """
    hb = db.get(EvaluatorHeartbeat, 1, with_for_update=True)
    if hb is None:
        hb = EvaluatorHeartbeat(id=1, last_run_at=since)
        db.add(hb)
    hb.leader, hb.leader_since = leader, since
    db.commit()
    return Term(leader, since)


def fence(db: Session, term: Term, idle_timeout_s: float = FENCE_IDLE_TIMEOUT_S) -> None:
    """Start the current transaction by proving this term is still current.

    Holds the heartbeat row lock until the transaction ends, so no takeover can
    happen between this check and the commit. Raises ``StaleLeaderError``.
    """
    if db.get_bind().dialect.name == "postgresql":
        # Transaction-scoped: a frozen holder can't block a takeover forever.
        db.execute(text(f"SET LOCAL idle_in_transaction_session_timeout = '{int(idle_timeout_s * 1000)}ms'"))
    held = db.scalar(
        select(EvaluatorHeartbeat.id)
        .where(
            EvaluatorHeartbeat.id == 1,
            EvaluatorHeartbeat.leader == term.leader,
            EvaluatorHeartbeat.leader_since == term.since,
        )
        .with_for_update()
    )
    if held is None:
        raise StaleLeaderError(f"{term.leader} (since {term.since.isoformat()}) is no longer the leader of record")
