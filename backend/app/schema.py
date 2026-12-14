"""Bring an existing database up to the schema the models declare.

``create_all()`` only creates tables that don't exist; it never touches one
that does. So a database created by an older version keeps that version's
indexes for good. That bit us once: idempotent ingest replaced the plain
``(site_id, ts)`` index with a UNIQUE one, which ``INSERT ... ON CONFLICT``
needs. A volume created before that change never got it, and every ingest
failed with HTTP 500 while the dashboard showed all sites offline.

``reconcile`` runs at startup and handles the changes this project actually
makes, which are additive:

1. create missing tables;
2. add missing columns that are nullable and have no constraints. Existing
   rows get NULL, which the model already allows, and Postgres does this
   without rewriting the table;
3. create every index the models declare that the database lacks. Before a
   UNIQUE index is built, rows that would violate it are repaired (see
   ``UNIQUE_REPAIRS``), otherwise the build fails on old data;
4. drop indexes that a newer one replaced (``RETIRED_INDEXES``). An index
   nobody uses still costs a write on every insert into a hot table;
5. refuse to start if any other model column is missing (NOT NULL, keyed,
   unique). That can't be fixed without knowing what to put in it, and
   failing loudly at boot beats failing on every request.

All of it runs in one transaction (Postgres DDL is transactional, so a
failure leaves the old schema untouched) under an advisory lock, so API
replicas starting together don't race to build the same index.

This is not a migration framework: renames, type changes and data migrations
would need Alembic. It keeps "the models are the schema" true for the kind
of change made here, without a migration history to maintain.
"""

from __future__ import annotations

import logging
from collections.abc import Callable

from sqlalchemy import Column, inspect, text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.schema import CreateColumn

from app.db import Base

log = logging.getLogger("network_pulse.schema")

#: Serialises schema changes across replicas (any constant shared by all of them).
SCHEMA_LOCK_KEY = 726_354_012


class SchemaDriftError(RuntimeError):
    """The database differs from the models in a way that can't be fixed safely."""


def _dedupe_samples(conn: Connection) -> int:
    # Same site, same instant = the same reading delivered twice. Keep the first.
    return conn.execute(text(
        "DELETE FROM metric_samples WHERE id NOT IN "
        "(SELECT MIN(id) FROM metric_samples GROUP BY site_id, ts)"
    )).rowcount or 0


def _resolve_extra_open_alerts(conn: Connection) -> int:
    # Keep each site's oldest open alert (when the incident started) and resolve
    # the rest, which are duplicates of the same incident.
    return conn.execute(text(
        "UPDATE alerts SET state = 'resolved', resolved_at = updated_at "
        "WHERE state = 'open' AND id NOT IN "
        "(SELECT MIN(id) FROM alerts WHERE state = 'open' GROUP BY site_id)"
    )).rowcount or 0


#: Run before building a UNIQUE index on an existing table: makes the data fit it.
UNIQUE_REPAIRS: dict[str, Callable[[Connection], int]] = {
    "uq_metric_samples_site_ts": _dedupe_samples,
    "uq_alerts_one_open_per_site": _resolve_extra_open_alerts,
}

#: Indexes an older version created that a newer one replaced -> why.
RETIRED_INDEXES: dict[str, str] = {
    "ix_metric_samples_site_ts": "superseded by uq_metric_samples_site_ts (same columns, unique)",
}


def _addable(column: Column) -> bool:
    """Can this column be added to a table that already has rows, with no data decision?"""
    return (
        column.nullable is True
        and column.server_default is None
        and not column.primary_key
        and not column.unique
        and not column.foreign_keys
    )


def reconcile(engine: Engine) -> list[str]:
    """Make the database match the models. Idempotent; returns what it changed."""
    from app import models  # noqa: F401  (register tables)

    actions: list[str] = []
    with engine.begin() as conn:
        if conn.dialect.name == "postgresql":
            # Transaction-scoped: released at commit/rollback, even if we crash.
            conn.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": SCHEMA_LOCK_KEY})

        existing_tables = set(inspect(conn).get_table_names())
        Base.metadata.create_all(conn)
        actions += [f"created table {t}" for t in Base.metadata.tables if t not in existing_tables]

        insp = inspect(conn)
        for table in Base.metadata.sorted_tables:
            if table.name not in existing_tables:
                continue  # just created, complete by definition
            columns = {c["name"] for c in insp.get_columns(table.name)}
            missing = [c for c in table.columns if c.name not in columns]
            blocked = [c.name for c in missing if not _addable(c)]
            if blocked:
                raise SchemaDriftError(
                    f"table {table.name} is missing column(s) {', '.join(blocked)}. "
                    "This needs a real migration; for local data, `docker compose down -v` recreates it."
                )
            for column in missing:
                ddl = CreateColumn(column).compile(dialect=conn.dialect)
                conn.execute(text(f"ALTER TABLE {table.name} ADD COLUMN {ddl}"))
                actions.append(f"added column {table.name}.{column.name}")

            have = {ix["name"] for ix in insp.get_indexes(table.name)}
            for index in sorted(table.indexes, key=lambda ix: ix.name or ""):
                if index.name in have:
                    continue
                if index.unique and index.name in UNIQUE_REPAIRS:
                    fixed = UNIQUE_REPAIRS[index.name](conn)
                    if fixed:
                        actions.append(f"repaired {fixed} row(s) in {table.name} for {index.name}")
                index.create(conn)
                actions.append(f"created index {index.name}")

            for name in sorted(have & RETIRED_INDEXES.keys()):
                conn.execute(text(f"DROP INDEX IF EXISTS {name}"))
                actions.append(f"dropped index {name} ({RETIRED_INDEXES[name]})")

    for action in actions:
        log.info("schema: %s", action)
    return actions
