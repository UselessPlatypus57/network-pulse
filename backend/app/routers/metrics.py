from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, status
from sqlalchemy import bindparam, case, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from app import observability as obs
from app.db import UTCDateTime, get_db, utcnow
from app.models import MetricSample, Site
from app.schemas import IngestResult, MetricBatch

router = APIRouter(prefix="/api/v1/metrics", tags=["metrics"])

_sites = Site.__table__
# Move last_seen_at forward only, in SQL: no read-modify-write race between
# concurrent batches, and an older (backfilled) sample can never move it back.
_bump_last_seen = (
    update(_sites)
    .where(_sites.c.id == bindparam("b_id"))
    .values(
        last_seen_at=case(
            (
                or_(_sites.c.last_seen_at.is_(None), _sites.c.last_seen_at < bindparam("b_ts", type_=UTCDateTime())),
                bindparam("b_ts", type_=UTCDateTime()),
            ),
            else_=_sites.c.last_seen_at,
        )
    )
)


#: How far ahead of the server clock a sample's timestamp may be before it's clamped.
MAX_CLOCK_SKEW = timedelta(seconds=5)


def _insert_ignoring_duplicates(db: Session, rows: list[dict]) -> int:
    """INSERT ... ON CONFLICT (site_id, ts) DO NOTHING; return how many rows were new.

    This is what makes ingestion idempotent: a collector that retries a batch
    (because the response, not the request, was lost) can't double-count
    readings. Duplicates matter here specifically -- the detector takes a
    majority of the window, so one spike stored twice could tip it.
    """
    insert = pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
    stmt = insert(MetricSample).on_conflict_do_nothing(index_elements=["site_id", "ts"]).returning(MetricSample.id)
    return len(db.execute(stmt, rows).all())


@router.post("", response_model=IngestResult, status_code=status.HTTP_202_ACCEPTED)
def ingest_metrics(batch: MetricBatch, db: Session = Depends(get_db)) -> IngestResult:
    """Accept a batch of health samples from probes/collectors.

    Samples for unregistered sites are rejected (and reported back) rather than
    failing the whole batch, so one bad collector config can't block the rest.
    Health is *not* evaluated here -- ingestion stays fast and the evaluator
    decides status on its own schedule.
    """
    now = utcnow()
    known = set(db.scalars(select(Site.id).where(Site.id.in_({s.site_id for s in batch.samples}))))

    unknown: set[str] = set()
    rows: dict[tuple[str, datetime], dict] = {}  # keyed by the idempotency key
    latest: dict[str, datetime] = {}
    for sample in batch.samples:
        if sample.site_id not in known:
            unknown.add(sample.site_id)
            continue
        ts = sample.ts or now
        # Clamp clocks running far ahead of ours (they'd keep a dead site looking
        # fresh), but tolerate small skew: clamping changes the timestamp, and with
        # it the idempotency key, so a retried sample would no longer dedupe.
        if ts > now + MAX_CLOCK_SKEW:
            ts = now
        rows.setdefault((sample.site_id, ts), {
            "site_id": sample.site_id,
            "ts": ts,
            "latency_ms": sample.latency_ms,
            "packet_loss_pct": sample.packet_loss_pct,
            "availability_pct": sample.availability_pct,
        })
        if sample.site_id not in latest or ts > latest[sample.site_id]:
            latest[sample.site_id] = ts

    if latest:
        # Ascending id order on purpose: the evaluator also locks `sites` rows in
        # id order, and a single global lock order is what makes deadlocks
        # impossible. (Unordered, they deadlocked under load at 10k sites.)
        db.execute(_bump_last_seen, [{"b_id": sid, "b_ts": ts} for sid, ts in sorted(latest.items())])
    stored = _insert_ignoring_duplicates(db, list(rows.values())) if rows else 0
    db.commit()

    accepted_or_dup = len(batch.samples) - sum(1 for s in batch.samples if s.site_id in unknown)
    duplicates = accepted_or_dup - stored
    obs.SAMPLES_INGESTED.inc(stored)
    obs.SAMPLES_DUPLICATE.inc(duplicates)
    obs.SAMPLES_REJECTED.inc(len(batch.samples) - accepted_or_dup)
    return IngestResult(
        accepted=stored,
        duplicates=duplicates,
        rejected=len(batch.samples) - accepted_or_dup,
        unknown_sites=sorted(unknown),
    )
