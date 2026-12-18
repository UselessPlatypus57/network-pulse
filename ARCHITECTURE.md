# Architecture & design notes

## System overview

```mermaid
flowchart LR
    SIM[Simulator<br/>40 cell sites] -- "POST /api/v1/metrics<br/>(batched, every 5s)" --> API
    SIM -- "GET /api/v1/chaos" --> API
    subgraph API[FastAPI service]
        ING[Ingestion] --> DB[(PostgreSQL)]
        EVAL[Evaluator loop<br/>every 5s] --> DB
        EVAL --> ALERT[Alert lifecycle]
        ALERT --> DB
    end
    ALERT -- "webhook" --> SLACK[Slack / Discord]
    UI[React dashboard] -- "poll /api/v1/* every 3s" --> API
    PROM[Prometheus] -- "scrape /metrics" --> API
```

**Ingestion and evaluation are decoupled.** `POST /metrics` only validates and stores samples. It never decides health, so it stays fast and a slow evaluation can't back-pressure the collectors. The evaluator runs on its own 5 s clock, aggregates each site's recent window, and writes the result.

### Data model

| Table | Purpose |
|---|---|
| `sites` | The site registry **plus its current health** (status, since, reasons, window medians, hysteresis counters). Denormalized on purpose: the dashboard lists every site with one indexed query, and hysteresis state survives a restart. |
| `metric_samples` | Raw time series, indexed on `(site_id, ts)`. Pruned after 24 h, at most 50,000 rows per evaluation tick. |
| `alerts` | One row per incident: severity, state (open/resolved), reason, opened/resolved times. At most one open alert per site, **enforced by the database** with a partial unique index (`UNIQUE (site_id) WHERE state = 'open'`). |
| `status_events` | Append-only log of confirmed status transitions, written in the same transaction as the status change. One row per *transition*, not per sample, so it stays tiny. It's the history behind uptime and MTTR. |
| `chaos_faults` | Injected faults the simulator applies. The monitor never reads this table. |
| `evaluator_heartbeat` | One row, written each tick by whichever replica leads evaluation. Liveness has to live in the database: behind a load balancer, the replica answering `/health/summary` usually isn't the one evaluating. |

### Uptime and MTTR

`sites` holds the current state; `status_events` holds how it got there. Uptime is computed by [`app/uptime.py`](backend/app/uptime.py) (pure functions) as a **time-weighted integral** over that log: the time spent in each status between transitions. It deliberately doesn't count samples, because samples stop arriving during exactly the outages being measured.

- **Availability** is the share of observed time *not* OFFLINE (the service was usable). **Healthy** is the share of time HEALTHY.
- Time before a site's first status, and time UNKNOWN, isn't scored, so a site registered an hour ago isn't judged on 23 hours of nothing.
- An **incident** is a run of unhealthy statuses: DEGRADED → OFFLINE → HEALTHY counts as one incident, matching how alerts escalate rather than re-open. Incidents belong to the window they start in; **MTTR** is the mean duration of those that also recovered.
- Each report is built with two queries regardless of fleet size: the last transition before the window (the starting status) and all transitions inside it. The fleet figure weights every site by its observed time.

## How a status is decided

```mermaid
stateDiagram-v2
    [*] --> UNKNOWN
    UNKNOWN --> HEALTHY: first window with ≥ 3 samples
    HEALTHY --> DEGRADED: 3 consecutive bad checks
    DEGRADED --> OFFLINE: 3 consecutive worse checks
    HEALTHY --> OFFLINE: 3 bad checks, or heartbeat lost (immediate)
    DEGRADED --> HEALTHY: 4 consecutive good checks
    OFFLINE --> HEALTHY: 4 consecutive good checks
    OFFLINE --> DEGRADED: 4 consecutive better checks
    HEALTHY --> MAINTENANCE: window starts
    MAINTENANCE --> UNKNOWN: window ends, re-judged from scratch
```

Each 5 s evaluation:

1. **Window**: take the site's samples from the last 30 s.
2. **Evidence check**: fewer than 3 samples means "not enough evidence", so hold the current state.
3. **Strict-majority median**: `median_low` for latency and loss, `median_high` for availability. A breach only counts if more than half the samples show it.
4. **Classify** the medians against thresholds: HEALTHY, DEGRADED or OFFLINE, with reasons.
5. **Hysteresis**: a different verdict must repeat on consecutive checks (3 to get worse, 4 to get better) before the status changes. Consecutive "worse" verdicts accumulate even if they differ (DEGRADED then OFFLINE).
6. **Heartbeat**: no data for 30 s means OFFLINE immediately. The silence has already lasted longer than the trip delay.
7. **Transitions** drive alerts: open, escalate, de-escalate, resolve.

The classifier and the state machine (`backend/app/health.py`) are pure functions with no I/O, so every rule has a fast unit test.

---

## Interview questions

### 1. How do you distinguish a temporary fluctuation from an actual outage?

By requiring the evidence to be **widespread in time** (a majority of a window) and **persistent** (several consecutive checks), not just extreme at one moment. Five layers, each added because something got through without it:

| Layer | Stops | How I found it |
|---|---|---|
| Rolling window | judging one sample in isolation | design |
| **Median instead of mean** | a single 2000 ms spike pulling the window mean over 150 ms for 30 s | the test `test_transient_spike_raises_no_alert` failed against the first (mean-based) version |
| **Strict-majority median** | an even-sized window that is exactly half spikes averaging to ~470 ms | the simulator's `flap` fault raised an alert in the first end-to-end run |
| **Minimum samples** | a site whose *first ever* reading was a blip going straight to DEGRADED | the same end-to-end run |
| Hysteresis (3 to trip, 4 to clear) | short bursts (< 15 s) and flapping between states | design; `test_flapping_never_trips` |

**The trade-off is time-to-detect.** With these defaults a real degradation alerts after about 35 s: about 20 s for the problem to fill a majority of the window, plus 15 s of confirmation. A hard outage alerts at about 30 s. For a cell site that's a reasonable price for not paging on noise, and every knob (`WINDOW_S`, `TRIP_COUNT`, `CLEAR_COUNT`, `MIN_SAMPLES`, `STALE_AFTER_S`) is an env var, so it can be tuned per environment.

Clearing is deliberately slower than tripping (4 vs 3). The dangerous failure is an alert that resolves and re-opens every minute, so "all clear" should be harder to earn than "something's wrong".

**Next steps:** per-site baselines (alert on deviation from *this site's* normal, since 80 ms is fine for a rural LTE site and alarming downtown), multi-signal confirmation (a second independent probe), and spatial correlation (if neighbouring sites all degrade together, it's probably shared backhaul, so raise one grouped alert).

### 2. How would this system handle thousands of network sites?

**The load:** 10,000 sites reporting every 5 s is about 2,000 samples/s, and each evaluation reads about 60,000 rows (10k sites × 6 samples).

#### Measured at scale

I measured it rather than estimating it. The simulator's `SIM_EXTRA_SITES` mode adds synthetic sites, and [`scripts/benchmark.py`](scripts/benchmark.py) reads the service's own Prometheus metrics over 60 s of steady state. Final numbers, on Docker Desktop (Windows, WSL 2) with PostgreSQL 17 and the 5 s evaluation interval:

| Sites | Evaluation per tick | Ticks/min (target 12) | Ingest | `POST /metrics` | `GET /sites` (size) | `GET /health/uptime` | Deadlocks / failed ticks |
|---|---|---|---|---|---|---|---|
| 40 | 9 ms | 12 | 8 samples/s | 9 ms | 3 ms (14 KB) | 5 ms | 0 / 0 |
| 1,040 | 92 ms | 12 | 208 samples/s | 159 ms | 21 ms (380 KB) | 13 ms | 0 / 0 |
| 5,040 | 427 ms | 12 | 1,008 samples/s | 254 ms | 135 ms (1.8 MB) | 47 ms | 0 / 0 |
| 10,040 | 890 ms | 12 | 2,007 samples/s | 272 ms | 316 ms (3.7 MB) | 199 ms | 0 / 0 |

The first run didn't look like that. Load testing found two problems:

**1. The bottleneck wasn't where I expected.** The first version took **3.2 s per tick at 10,040 sites** and managed only 8 ticks a minute instead of 12, which stretches detection time by about 50%. I'd guessed the Python median calculation was the cost. Profiling one tick inside the API container showed otherwise:

| Phase (10,040 sites, original code) | Time | Share |
|---|---|---|
| Window query (60,240 rows) | 155 ms | 6.5% |
| Python grouping + medians | 80 ms | 3.4% |
| Load `Site` ORM objects | 155 ms | 6.5% |
| Classify + state machine | 110 ms | 4.7% |
| **ORM flush: 10,040 separate `UPDATE`s** | **1,875 ms** | **78.9%** |

The fix reads sites as plain rows and writes every change in **one bulk UPDATE** (a single executemany that psycopg 3 pipelines). Separately, the loop slept a full 5 s *after* each run, so the real period was 5 s plus the run time; it now sleeps only for the remainder of the interval.

**2. Faster writes exposed a deadlock.** With evaluations overlapping ingest more often, Postgres began reporting `DeadlockDetected`. Ingest updated `sites.last_seen_at` for each batch while the evaluator updated every site, and the two locked overlapping rows **in different orders**. Postgres aborted the ingest, the simulator's batches failed, and within 30 s every site went silent and was marked OFFLINE. The fix is a **single global lock order**: both writers update `sites` in ascending `id` order. Ingest also stopped doing a read-modify-write on `last_seen_at`; one SQL `UPDATE ... CASE` only ever moves it forward, which closes a concurrent-batch race as well.

Net result at 10,040 sites: **3,186 ms → 890 ms per tick (3.6× faster)**, a full 12 ticks per minute, and no deadlocks or lost batches.

**What the numbers say comes next:** the evaluator now uses under 20% of its 5 s budget at 10k sites. The next bottleneck is the **dashboard**: every viewer re-downloads the full 3.7 MB site list every 3 seconds. That's why the first two items below are where I'd go next.

**First step taken: gzip.** The site list is repetitive JSON, so the API now compresses responses over 1 KB for clients that accept gzip (every browser does). Measured at 10,040 sites: **3,917 KB → 238 KB per poll (16× smaller)**, for about 19 ms of extra server CPU per request at compression level 5. That treats the symptom (bytes); sending only *changes* (item 1) treats the cause.

What's already in place:
- Batched ingestion: one request and one transaction per collector tick, not per sample.
- Ingestion doesn't evaluate, so ingest throughput and evaluation cost scale independently.
- A composite `(site_id, ts)` index, 24 h retention, and a denormalized current-status row, so reads never scan history.
- **Retention is deleted in bounded batches.** It used to be one `DELETE` inside the evaluation tick every 60 ticks, including the first tick after every start, which is exactly when a backlog is due: everything that aged out during the downtime, or after `RETENTION_HOURS` is lowered. Measured on Postgres with 20M expired readings (under 3 hours of a 10k-site fleet): **that tick took 9.2 s**, linear in the backlog, so a day's outage at 10k sites would mean about 80 s with no evaluation and the evaluator reported down after 15 s. Now each tick deletes at most 50,000 (`PRUNE_BATCH`). **Same backlog: slowest tick 695 ms, drained in 400 ticks (33 min)**, ingest unaffected. The capacity is 10k rows/s, 5× what 10k sites write, so retention keeps up. `network_pulse_samples_pruned_total` shows it working. Partitioning (item 4) would make this a `DROP` instead.
- The dashboard's summary endpoint is a single `GROUP BY`.

What I'd change, roughly in order (re-ordered by what the measurements showed):
1. **Dashboard**: push status *changes* over SSE or WebSocket, or at least use `ETag`s so an unchanged poll costs a `304`, instead of re-sending the whole site list (238 KB compressed, 3.7 MB raw) every 3 s. Add server-side filtering and pagination, and marker clustering on the map.
2. **Write less per tick**: the evaluator rewrites every site's window medians on every tick. Writing only rows whose *status* changed, and serving live medians from the window query or a cache, would cut the bulk write to a handful of rows.
3. **Shard the evaluator** by `hash(site_id) % N`, with each worker owning a slice of sites. Today the API already runs as several replicas with **exactly one elected evaluator** (see Q3); sharding would let evaluation itself scale past one leader.
4. **Time-series storage**: TimescaleDB hypertables (or native partitioning by day), so retention is `DROP PARTITION` instead of `DELETE`. A continuous aggregate can pre-compute per-window stats.
5. **Queue in front of ingestion** (Kafka or Kinesis), so collectors never block on the database and the system can absorb bursts and replay.

### 3. What happens if the monitoring service itself goes down?

The worst failure for a monitor is **silently showing "all green" while it's dead**. Here's what's handled:

| Failure | Behaviour |
|---|---|
| **Evaluating replica dies** | Run with `--scale api=2`. Every replica runs the evaluation loop, but only the holder of a **session-level Postgres advisory lock** evaluates. The lock belongs to the leader's database connection, so if the process dies, Postgres releases it and a follower takes over on its next tick. No ZooKeeper or etcd: the database we already depend on is the arbiter. **Measured: after `docker kill` on the leader, the follower took over in 6.4 s, all 40 sites stayed healthy and no alert fired.** The killed replica rejoined as a follower. |
| A stale leader keeps writing after losing the lock (its lock connection dies mid-tick: DB failover, network blip, long pause) | **Fencing token.** A lock alone can't stop this: Postgres frees the lock, a follower takes over, and the old leader's in-flight tick still commits. Two evaluators then step every site's state machine in the same period, so hysteresis counts twice as fast (3 checks to trip become about 2, i.e. false alerts) and status events are duplicated. So each new leader records its term in the heartbeat row, and every evaluator transaction begins with `SELECT ... FOR UPDATE` on that row, matching only while it still names its own term. Takeover and in-flight tick go through the same row lock, so they're serialised: the stale tick either commits entirely before the takeover or is rejected and rolled back (`network_pulse_evaluation_fenced_total`). Correctness no longer depends on timing. The cost is that a takeover waits for the old tick, so a fenced transaction left idle for 15 s is killed by Postgres (`idle_in_transaction_session_timeout`, scoped to that transaction), and a *frozen* old leader can't block failover forever. Tested against Postgres with both races (takeover during a tick, frozen leader); removing the `FOR UPDATE` makes both tests fail. Measured failover after a hard kill with fencing on: 5.3 s, no false alerts. As a last line of defence, the partial unique index still rejects a second open alert for a site. |
| Every API replica dies | Docker `restart: unless-stopped` and a `/readyz` healthcheck restart them. The dashboard shows a red **"Monitoring API unreachable"** banner and keeps the last data visible, labelled as stale. |
| Evaluator loop stalls or errors (API still up) | `/api/v1/health/summary` reports `evaluator.running = false` and the last error, read from the shared `evaluator_heartbeat` row, so *any* replica gives the same answer. The dashboard shows **"Health evaluator is not running — statuses are frozen."** |
| Need to page someone even if the UI isn't open | `/metrics` exposes `network_pulse_evaluation_last_success_timestamp_seconds`. An external Prometheus alerts on `time() - that > 30` or `absent(up{job="network-pulse"})`, a dead man's switch that doesn't depend on this service. |
| Restart loses state? | No. Status, hysteresis counters and open alerts live in Postgres, so a restart picks up mid-incident without re-alerting. |
| **Restart after a long outage** | Initially, every site's `last_seen_at` was stale on restart, so the first evaluation marked the **whole fleet OFFLINE**: an alert storm caused by the monitor's own downtime. Fixed: silence is measured from `max(last_seen_at, evaluator_start)`, so sites are only blamed for silence we were actually listening for (`test_monitor_restart_does_not_mark_every_site_offline`). That covered a *restart* but not a **database outage with the API still running**: ingest and evaluation both stopped, and the first tick after recovery saw every site silent for the whole outage. **Measured with two replicas and the database stopped for 60 s: all 40 healthy sites were paged, then resolved once the collectors caught up.** Now "listening" means being in contact with the database (a committed tick, or a follower's lock check, since ingest works on every replica), and silence is counted from the start of the current unbroken stretch of contact. A gap of up to half of `stale_after_s` (two failed ticks) doesn't restart it, so an evaluator that fails now and then can't keep postponing the detection of a site that really died. **After, same outage: 0 false pages, collectors redelivered 23 s after recovery, and a real congestion incident that began during the outage was still flagged once its buffered readings arrived.** The trade-off: a site that dies during an outage is reported up to `stale_after_s` after recovery rather than at once. |
| Database down, or the API restarting / failing over | `/readyz` returns 503 and the evaluator records the error and keeps retrying. **Collectors don't lose data:** failed batches wait in a bounded buffer and are retried with exponential backoff and full jitter, oldest first. Measured by killing the API for 16.5 s with 40 sites reporting every second: **before, 40 of ~640 readings survived and each site had a 13 s hole; after, 640 of 640, largest gap 1.2 s, 0 duplicates, no false alerts.** |
| A retry delivers a batch the API already stored (the *response* was lost) | Ingest is **idempotent**: `UNIQUE (site_id, ts)` plus `INSERT ... ON CONFLICT DO NOTHING`, so repeats are ignored and reported as `duplicates`. This matters more than usual here: the detector takes a strict majority of the window, so a latency spike stored twice could tip a site to DEGRADED. Retries alone give at-least-once delivery; retries plus an idempotent receiver give **effectively-once**. |
| A collector's clock is off | Sample times come from the collector, but liveness and the rolling window are judged on the server's clock. **Reproduced with the simulator's clock 60 s slow (`SIM_CLOCK_SKEW_S=-60`): all 40 healthy sites went OFFLINE and 40 critical alerts opened**, because every site looked silent for 60 s. (A clock more than 5 s *fast* was clamped to "now", so a batch's readings collapsed onto one timestamp and all but one were dropped.) Fixed: each request carries `sent_at`, the collector's clock when it was sent (stamped again on every retry), and `now - sent_at` measures that clock's error. The subtle part is that the corrected timestamp is the idempotency key, and the measurement jitters by the request's transit time, so applying it raw would make a retried batch land a few milliseconds off and be stored twice. So the correction is stored per site (`clock_offset_s`, also in the API) and only replaced when a new measurement disagrees by more than 5 s, i.e. when the clock really moved. A clock within 5 s of ours is left alone, so in-sync collectors are stored exactly as before. **After: same skew, all 40 healthy, 0 alerts, offset measured at 60.002 s**; a buffered backlog delivered after a 13 s API outage landed at the times its readings were taken, with no gaps or duplicates. Liveness deliberately stays tied to when a reading was *taken*, not when it arrived, so a late backlog can't make a dead site look alive. Collectors that don't send `sent_at` behave as before. |
| Webhook endpoint down, slow or rate-limiting | `notify` only enqueues, so evaluation never waits on the webhook. **One** sender thread drains the queue in order, so an incident's opened, escalated and resolved messages can't arrive out of order. Transport errors, 408, 429 and 5xx are retried with exponential backoff and full jitter, and `Retry-After` is honoured; other 4xx are dropped at once. The queue is bounded (1,000 events) and an event is abandoned after 10 minutes; every give-up is counted (`network_pulse_alert_notifications_total{result="dropped"}`, backlog in `network_pulse_alert_notification_queue`). On shutdown the queue gets 5 s to drain. **Why one thread, not a pool:** a webhook URL is a single rate-limited resource (Slack allows about one message per second). Measured with 20 sites going offline together (40 events) against an endpoint that allows 1 msg/s: **before (2-thread pool, no retries), 1 of 40 delivered; after, 40 of 40, in order**, paced by the endpoint's limit (39 s). **Coalescing (chat webhooks only):** 39 s is too long for the last page of an outage, so when events are already waiting, Slack/Discord get them as one message (up to 25 events, within Discord's 2,000-character / Slack's ~4,000 limit). This is natural batching: the sender never waits to fill a batch, so a lone alert is as fast as before, and batches only form, and grow, while the endpoint is the bottleneck. Generic JSON webhooks stay one event per request, because a machine receiver (an incident tool deduplicating on `alert_id`) expects that shape. Same storm: **last page 39.3 s → 1.1 s, 40 requests → 2, 39 rate-limit rejections → 1**, first page still 0.1 s, order kept. |

**Next steps:** spill the collector buffer to disk, so readings also survive a *collector* restart (today it's in memory, bounded at 50,000 samples); and treat "most of the fleet went stale at once" as a *pipeline* incident (one alert) rather than N site outages.

### 4. How would you reduce false-positive alerts?

What the system already does:
- Everything in Q1: median, strict majority, minimum samples, asymmetric hysteresis.
- **Alerts fire on confirmed state transitions, never on raw samples**, and there is at most one open alert per site. DEGRADED → OFFLINE escalates the same alert instead of opening a second.
- **Restart suppression** (Q3) prevents the monitor's own downtime from becoming N false outages.
- **Testing false positives is first-class**: the `flap` chaos fault is a one-click live demo that a noisy site *doesn't* alert, and each false positive found during development has a regression test.

Next steps:
- **Per-site, time-of-day baselines**: thresholds as "N× this site's p95 for this hour" rather than a global 150 ms.
- **Alert grouping and correlation**: one alert for "West Houston: 6 sites degraded" instead of six, and suppress downstream sites when their upstream aggregation point is down.
- **Maintenance windows** (built): planned work doesn't page. The evaluator holds the site in MAINTENANCE, so nothing trips; uptime excludes the window, as an SLA would; and when the window ends the site is judged from scratch, so a botched upgrade still pages immediately. Only the API writes `maintenance_until` and the evaluator never does, so its bulk UPDATE can't overwrite a window started mid-tick.
- **Silences**: muting a known, already-paged incident is the next step after maintenance windows.
- **Measure it**: track alert precision (alerts that needed action ÷ all alerts) and time-to-detect as SLOs, and tune the knobs against both, since they trade off directly.

---

## Other trade-offs and known gaps

- **Schema migrations**: `create_all` only creates *missing tables*; it never changes one that exists. That caused a real bug: idempotent ingest replaced the plain `(site_id, ts)` index with a UNIQUE one, a database volume from before that change never got it, and every ingest failed with HTTP 500 (`ON CONFLICT` had no unique index to match) while the map showed all 40 sites offline. Startup now runs `app/schema.py`: it creates missing tables and indexes, first repairing rows a new UNIQUE index would reject (a reading stored twice is kept once; a second open alert for a site is resolved), drops indexes a newer one replaced, adds missing columns that are nullable and unconstrained (existing rows get NULL; Postgres does this without rewriting the table), and refuses to start if any other column is missing. It all runs in one transaction under an advisory lock: Postgres DDL is transactional, so a failure leaves the old schema intact, and replicas booting together don't race. Without the lock, 3 of 4 replicas booting at once crashed (deadlock or "already exists") in 5 of 5 runs. The affected volume upgraded in place on the next start with no data lost. The trade-offs: index builds aren't `CONCURRENTLY` (that can't run in a transaction), so a very large `metric_samples` briefly blocks ingest during the upgrade, and anything beyond additive changes (renames, type changes, data migrations) would need Alembic.
- **Auth**: ingestion and chaos endpoints are open. Production would need collector API keys, and the chaos API would be disabled or restricted by role.
- **Polling vs push**: the dashboard polls every 3 s. That's simple and robust for ~100 sites; at fleet scale, SSE deltas (see Q2).
- **Simulated data**: the simulator models jitter, blips, congestion and interference, not real RAN KPIs (RSRP, call drops, handover failures). The ingestion schema is the extension point for those.
