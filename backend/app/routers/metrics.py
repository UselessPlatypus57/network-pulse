import logging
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
log = logging.getLogger("network_pulse.ingest")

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

_set_clock_offset = update(_sites).where(_sites.c.id == bindparam("b_id")).values(clock_offset_s=bindparam("b_off"))

#: Clock error we accept without correcting it, and how far ahead of the server
#: clock an uncorrected sample's timestamp may be before it's clamped.
MAX_CLOCK_SKEW = timedelta(seconds=5)


def clock_correction(estimate: float, stored: float | None) -> float:
    """Seconds to add to a site's sample timestamps, given this batch's estimate.

    Sample times come from the collector's clock, but liveness and the rolling
    window are judged on ours. A collector 30 s slow makes a healthy site look
    silent for 30 s, which is a false OFFLINE page, and leaves its window empty.
    So each batch carries ``sent_at`` (the collector's clock at send time) and
    ``now - sent_at`` estimates how far off that clock is.

    The estimate is never applied as measured. It includes network transit, so
    it jitters by milliseconds from one request to the next, and the corrected
    timestamp is the idempotency key: a retried batch corrected by a slightly
    different amount would no longer match the original and would be stored
    twice. Instead the correction is kept per site and only replaced when a new
    estimate disagrees with it by more than ``MAX_CLOCK_SKEW``, i.e. when the
    clock really moved. A clock that is within ``MAX_CLOCK_SKEW`` of ours is
    left uncorrected, so a well-synced collector's timestamps are stored exactly
    as sent, as before.
    """
    tolerance = MAX_CLOCK_SKEW.total_seconds()
    if stored is not None and abs(estimate - stored) <= tolerance:
        return stored
    return 0.0 if abs(estimate) <= tolerance else estimate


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
    # Locked now, in id order (see below), so concurrent batches for a site agree
    # on its clock correction. The last_seen_at bump would lock these rows anyway.
    stored = dict(db.execute(
        select(Site.id, Site.clock_offset_s)
        .where(Site.id.in_({s.site_id for s in batch.samples}))
        .order_by(Site.id)
        .with_for_update()
    ).all())
    known = stored.keys()

    correction: dict[str, float] = {}
    if batch.sent_at is not None:
        estimate = (now - batch.sent_at).total_seconds()
        correction = {sid: clock_correction(estimate, old) for sid, old in stored.items()}
        changed = sorted((sid, off) for sid, off in correction.items() if off != stored[sid])
        if changed:
            db.execute(_set_clock_offset, [{"b_id": sid, "b_off": off} for sid, off in changed])
            skewed = [off for _, off in changed if off]
            if skewed:
                log.warning("collector clock is %.1fs %s ours for %d site(s); correcting their timestamps",
                            abs(skewed[0]), "behind" if skewed[0] > 0 else "ahead of", len(skewed))

    unknown: set[str] = set()
    rows: dict[tuple[str, datetime], dict] = {}  # keyed by the idempotency key
    latest: dict[str, datetime] = {}
    for sample in batch.samples:
        if sample.site_id not in known:
            unknown.add(sample.site_id)
            continue
        ts = sample.ts + timedelta(seconds=correction.get(sample.site_id, 0.0)) if sample.ts else now
        # Clamp clocks running far ahead of ours (they'd keep a dead site looking
        # fresh), but tolerate small skew: clamping changes the timestamp, and with
        # it the idempotency key, so a retried sample would no longer dedupe.
        # With sent_at this can't trigger for an honest collector: a corrected
        # sample lands at most MAX_CLOCK_SKEW past the time its batch arrived.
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
