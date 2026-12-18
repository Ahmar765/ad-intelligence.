"""Additive schema for research executions, competitors, reports and health.

Nothing here alters an existing table. ``competitors`` is a materialized
projection rebuilt from ``discovered_ads``; ``report_snapshots`` freezes the
numbers a report was generated from, so a later scan cannot change history.
"""
from __future__ import annotations

import datetime as dt
import json
import uuid

from . import store

RESEARCH_SCHEMA = """
CREATE TABLE IF NOT EXISTS research_executions (
    id                TEXT PRIMARY KEY,
    label             TEXT NOT NULL DEFAULT '',
    status            TEXT NOT NULL DEFAULT 'RUNNING',
    discovery_job_id  TEXT NOT NULL DEFAULT '',
    verification_job_id TEXT NOT NULL DEFAULT '',
    query             TEXT NOT NULL DEFAULT '',
    countries         TEXT NOT NULL DEFAULT '[]',
    sources           TEXT NOT NULL DEFAULT '[]',
    params            TEXT NOT NULL DEFAULT '{}',
    started           TEXT NOT NULL DEFAULT '',
    finished          TEXT NOT NULL DEFAULT '',
    metrics           TEXT NOT NULL DEFAULT '{}',
    notes             TEXT NOT NULL DEFAULT '',
    created_at        TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS competitors (
    competitor_key  TEXT PRIMARY KEY,
    advertiser      TEXT NOT NULL DEFAULT '',
    page_id         TEXT NOT NULL DEFAULT '',
    domain          TEXT NOT NULL DEFAULT '',
    country         TEXT NOT NULL DEFAULT '',
    shopify_detected INTEGER NOT NULL DEFAULT 0,
    first_seen      TEXT NOT NULL DEFAULT '',
    last_seen       TEXT NOT NULL DEFAULT '',
    ads_discovered  INTEGER NOT NULL DEFAULT 0,
    ads_verified    INTEGER NOT NULL DEFAULT 0,
    ads_active      INTEGER NOT NULL DEFAULT 0,
    ads_inactive    INTEGER NOT NULL DEFAULT 0,
    ads_unverified  INTEGER NOT NULL DEFAULT 0,
    latest_launch   TEXT NOT NULL DEFAULT '',
    earliest_launch TEXT NOT NULL DEFAULT '',
    updated_at      TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS report_snapshots (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    execution_id TEXT NOT NULL UNIQUE,
    generated_at TEXT NOT NULL,
    filters      TEXT NOT NULL DEFAULT '{}',
    metrics      TEXT NOT NULL DEFAULT '{}',
    competitors  TEXT NOT NULL DEFAULT '[]',
    evidence     TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS report_exports (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    execution_id TEXT NOT NULL,
    format       TEXT NOT NULL DEFAULT 'csv',
    rows         INTEGER NOT NULL DEFAULT 0,
    created_at   TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS provider_health (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    provider_id        TEXT NOT NULL,
    at                 TEXT NOT NULL,
    status             TEXT NOT NULL DEFAULT '',
    latency_ms         INTEGER NOT NULL DEFAULT 0,
    records            INTEGER NOT NULL DEFAULT 0,
    failures           INTEGER NOT NULL DEFAULT 0,
    open_until         TEXT NOT NULL DEFAULT '',
    error              TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS source_jobs (
    id           TEXT PRIMARY KEY,
    execution_id TEXT NOT NULL DEFAULT '',
    provider_id  TEXT NOT NULL,
    status       TEXT NOT NULL DEFAULT 'QUEUED',
    attempted    INTEGER NOT NULL DEFAULT 0,
    records      INTEGER NOT NULL DEFAULT 0,
    cursor       TEXT NOT NULL DEFAULT '',
    last_error   TEXT NOT NULL DEFAULT '',
    started      TEXT NOT NULL DEFAULT '',
    finished     TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS executions_started ON research_executions(started DESC);
CREATE INDEX IF NOT EXISTS executions_status ON research_executions(status);
CREATE INDEX IF NOT EXISTS competitors_domain ON competitors(domain);
CREATE INDEX IF NOT EXISTS competitors_page ON competitors(page_id);
CREATE INDEX IF NOT EXISTS health_provider ON provider_health(provider_id, at DESC);
CREATE INDEX IF NOT EXISTS source_jobs_execution ON source_jobs(execution_id, provider_id);
"""

_INITIALIZED: set[str] = set()


def now() -> str:
    return dt.datetime.now().isoformat(timespec="seconds")


def init_research_db(path=None) -> str:
    target = str(store.db_path(path))
    if target in _INITIALIZED:
        return target
    with store.session(path) as conn:
        conn.executescript(RESEARCH_SCHEMA)
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(verification_evidence)")}
        if columns and "latency_ms" not in columns:
            conn.execute("ALTER TABLE verification_evidence ADD COLUMN latency_ms INTEGER NOT NULL DEFAULT 0")
        conn.commit()
    _INITIALIZED.add(target)
    return target


def new_execution_id() -> str:
    return f"R-{dt.datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"


def jdump(value, limit: int = 60000) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, default=str)[:limit]
    except (TypeError, ValueError):
        return "{}"


def jload(value, fallback=None):
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value or "")
    except (TypeError, ValueError):
        return {} if fallback is None else fallback
