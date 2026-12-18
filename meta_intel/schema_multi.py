"""Additive multi-source schema and legacy backfill.

The existing ``ads`` table remains the Meta-native record store. Discovery
candidates live in ``discovered_ads`` with their source provenance, and the
verification queue/evidence tables track Stage 2 independently. Every legacy ad
is represented once, so the verified library is complete without duplicating
anything.
"""
from __future__ import annotations

import datetime as dt
import json
import uuid
from typing import Optional

from . import intel, store
from .sources import catalog

PENDING = "PENDING"
META_VERIFIED = "META_VERIFIED"
UNMATCHED = "UNMATCHED"
REVIEW_REQUIRED = "REVIEW_REQUIRED"
MATCH_CANDIDATE = "MATCH_CANDIDATE"
SOURCE_UNAVAILABLE = "SOURCE_UNAVAILABLE"
RATE_LIMITED = "RATE_LIMITED"
VERIFICATION_FAILED = "VERIFICATION_FAILED"
NEEDS_RE_VERIFICATION = "NEEDS_RE_VERIFICATION"
PROCESSING = "PROCESSING"

QUEUE_ACTIVE = (PENDING, NEEDS_RE_VERIFICATION, PROCESSING)
QUEUE_REVIEW = (MATCH_CANDIDATE, REVIEW_REQUIRED)

MULTI_SCHEMA = """
CREATE TABLE IF NOT EXISTS source_providers (
    provider_id    TEXT PRIMARY KEY,
    name           TEXT NOT NULL DEFAULT '',
    kind           TEXT NOT NULL DEFAULT 'ads',
    access_method  TEXT NOT NULL DEFAULT '',
    status         TEXT NOT NULL DEFAULT 'UNAVAILABLE',
    notes          TEXT NOT NULL DEFAULT '',
    capabilities   TEXT NOT NULL DEFAULT '[]',
    countries      TEXT NOT NULL DEFAULT '',
    docs_url       TEXT NOT NULL DEFAULT '',
    last_success   TEXT NOT NULL DEFAULT '',
    last_error     TEXT NOT NULL DEFAULT '',
    updated_at     TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS discovered_ads (
    id                  TEXT PRIMARY KEY,
    source              TEXT NOT NULL,
    source_ad_id        TEXT NOT NULL,
    source_url          TEXT NOT NULL DEFAULT '',
    advertiser          TEXT NOT NULL DEFAULT '',
    page_id             TEXT NOT NULL DEFAULT '',
    brand               TEXT NOT NULL DEFAULT '',
    country             TEXT NOT NULL DEFAULT '',
    ad_text             TEXT NOT NULL DEFAULT '',
    headline            TEXT NOT NULL DEFAULT '',
    cta                 TEXT NOT NULL DEFAULT '',
    landing_url         TEXT NOT NULL DEFAULT '',
    domain              TEXT NOT NULL DEFAULT '',
    format              TEXT NOT NULL DEFAULT '',
    media_url           TEXT NOT NULL DEFAULT '',
    publisher_platforms TEXT NOT NULL DEFAULT '[]',
    published_at        TEXT NOT NULL DEFAULT '',
    collected_at        TEXT NOT NULL DEFAULT '',
    job_id              TEXT NOT NULL DEFAULT '',
    fingerprint         TEXT NOT NULL DEFAULT '',
    raw_json            TEXT NOT NULL DEFAULT '{}',
    meta_ad_id          TEXT NOT NULL DEFAULT '',
    verification_status TEXT NOT NULL DEFAULT 'PENDING',
    confidence          REAL NOT NULL DEFAULT 0,
    verified_at         TEXT NOT NULL DEFAULT '',
    match_summary       TEXT NOT NULL DEFAULT '{}',
    updated_at          TEXT NOT NULL DEFAULT '',
    UNIQUE(source, source_ad_id)
);

CREATE TABLE IF NOT EXISTS ad_source_observations (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    discovered_id TEXT NOT NULL,
    observed_at   TEXT NOT NULL,
    job_id        TEXT NOT NULL DEFAULT '',
    payload       TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS ad_fingerprints (
    discovered_id TEXT PRIMARY KEY,
    fingerprint   TEXT NOT NULL,
    creative_hash TEXT NOT NULL DEFAULT '',
    text_hash     TEXT NOT NULL DEFAULT '',
    created_at    TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS verification_queue (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    discovered_id TEXT NOT NULL UNIQUE,
    status        TEXT NOT NULL DEFAULT 'PENDING',
    priority      INTEGER NOT NULL DEFAULT 0,
    attempts      INTEGER NOT NULL DEFAULT 0,
    last_error    TEXT NOT NULL DEFAULT '',
    available_at  TEXT NOT NULL DEFAULT '',
    claimed_at    TEXT NOT NULL DEFAULT '',
    finished_at   TEXT NOT NULL DEFAULT '',
    created_at    TEXT NOT NULL DEFAULT '',
    updated_at    TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS meta_matches (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    discovered_id TEXT NOT NULL,
    meta_ad_id    TEXT NOT NULL DEFAULT '',
    score         REAL NOT NULL DEFAULT 0,
    decision      TEXT NOT NULL DEFAULT '',
    signals       TEXT NOT NULL DEFAULT '[]',
    created_at    TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS verification_evidence (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    discovered_id   TEXT NOT NULL,
    meta_ad_id      TEXT NOT NULL DEFAULT '',
    checked_at      TEXT NOT NULL,
    status          TEXT NOT NULL,
    method          TEXT NOT NULL DEFAULT '',
    response_status TEXT NOT NULL DEFAULT '',
    signals         TEXT NOT NULL DEFAULT '[]',
    comparison      TEXT NOT NULL DEFAULT '{}',
    error           TEXT NOT NULL DEFAULT '',
    job_id          TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS workflow_checkpoints (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    thread_id  TEXT NOT NULL,
    seq        INTEGER NOT NULL,
    node       TEXT NOT NULL,
    state      TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL DEFAULT '',
    UNIQUE(thread_id, seq)
);

CREATE TABLE IF NOT EXISTS system_events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    at         TEXT NOT NULL,
    kind       TEXT NOT NULL,
    message    TEXT NOT NULL DEFAULT '',
    payload    TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS discovered_status ON discovered_ads(verification_status, collected_at);
CREATE INDEX IF NOT EXISTS discovered_source ON discovered_ads(source, collected_at);
CREATE INDEX IF NOT EXISTS discovered_country ON discovered_ads(country);
CREATE INDEX IF NOT EXISTS discovered_meta ON discovered_ads(meta_ad_id);
CREATE INDEX IF NOT EXISTS discovered_fp ON discovered_ads(fingerprint);
CREATE INDEX IF NOT EXISTS queue_status ON verification_queue(status, priority, id);
CREATE INDEX IF NOT EXISTS matches_candidate ON meta_matches(discovered_id, created_at);
CREATE INDEX IF NOT EXISTS evidence_candidate ON verification_evidence(discovered_id, checked_at);
CREATE INDEX IF NOT EXISTS checkpoints_thread ON workflow_checkpoints(thread_id, seq);
CREATE INDEX IF NOT EXISTS events_kind ON system_events(kind, at);

CREATE VIEW IF NOT EXISTS discovery_jobs AS
    SELECT * FROM jobs WHERE kind = 'discovery';
CREATE VIEW IF NOT EXISTS verification_jobs AS
    SELECT * FROM jobs WHERE kind IN ('verify', 'queue_verify');
"""

_INITIALIZED: set[str] = set()


def _now() -> str:
    return dt.datetime.now().isoformat(timespec="seconds")


def now_iso() -> str:
    return _now()


def candidate_id(source: str, source_ad_id: str) -> str:
    return uuid.uuid5(uuid.NAMESPACE_URL, f"adintelligence/{source}/{source_ad_id}").hex


def init_multi_db(path=None) -> str:
    target = str(store.db_path(path))
    intel.init_intel_db(path)
    if target in _INITIALIZED:
        sync_meta_ads(path)
        return target
    with store.session(path) as conn:
        conn.executescript(MULTI_SCHEMA)
        conn.commit()
    from . import schema_research

    schema_research.init_research_db(path)
    seed_providers(path)
    sync_meta_ads(path)
    _INITIALIZED.add(target)
    return target


def seed_providers(path=None) -> None:
    stamp = _now()
    with store.session(path) as conn:
        for connector in catalog.registry().values():
            info = connector.info()
            conn.execute(
                "INSERT INTO source_providers (provider_id, name, kind, access_method, status, notes, "
                " capabilities, countries, docs_url, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(provider_id) DO UPDATE SET name=excluded.name, kind=excluded.kind, "
                " access_method=excluded.access_method, status=excluded.status, notes=excluded.notes, "
                " capabilities=excluded.capabilities, countries=excluded.countries, "
                " docs_url=excluded.docs_url, updated_at=excluded.updated_at",
                (info.provider_id, info.name, info.kind, info.access_method, info.status, info.notes,
                 json.dumps(list(info.capabilities)), info.countries, info.docs_url, stamp),
            )
        conn.commit()


def sync_meta_ads(path=None) -> int:
    """Represent every legacy Meta ad once as a discovered candidate.

    Ads that were directly verified keep that state; everything else enters the
    queue as PENDING. Nothing is deleted, relabelled as verified, or duplicated.
    """
    stamp = _now()
    inserted = 0
    with store.session(path) as conn:
        # A Meta-native candidate's own ad id is direct evidence, never inferred.
        conn.execute(
            "UPDATE discovered_ads SET meta_ad_id=source_ad_id "
            "WHERE source='meta' AND COALESCE(meta_ad_id,'')='' AND source_ad_id<>''")
        ads = conn.execute("SELECT * FROM ads ORDER BY ingested_at ASC").fetchall()
        for ad in ads:
            row = dict(ad)
            ad_id = str(row.get("ad_archive_id") or "")
            if not ad_id:
                continue
            existing = conn.execute(
                "SELECT id FROM discovered_ads WHERE (source='meta' AND source_ad_id=?)"
                " OR meta_ad_id=?", (ad_id, ad_id)
            ).fetchone()
            if existing:
                continue
            cid = candidate_id("meta", ad_id)
            verified = str(row.get("verification_state") or "") == intel.STATE_CONFIRMED
            status = META_VERIFIED if verified else PENDING
            platforms = row.get("publisher_platforms") or "[]"
            try:
                platforms_list = json.loads(platforms) if isinstance(platforms, str) else platforms
            except (TypeError, ValueError):
                platforms_list = []
            summary = {
                "decision": "meta_native_identity" if verified else "pending_direct_verification",
                "score": 1.0 if verified else 0.0,
                "signals": ([{"name": "meta_ad_id", "value": ad_id, "weight": 1.0,
                              "note": "Stored directly from Meta's Ad Library payload."}]
                            if verified else []),
                "note": "Legacy Meta record represented in the discovery dataset.",
            }
            conn.execute(
                "INSERT OR IGNORE INTO discovered_ads (id, source, source_ad_id, source_url, advertiser, "
                " page_id, brand, country, ad_text, headline, cta, landing_url, domain, format, media_url, "
                " publisher_platforms, published_at, collected_at, job_id, fingerprint, raw_json, meta_ad_id, "
                " verification_status, confidence, verified_at, match_summary, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (cid, "meta", ad_id, row.get("meta_ad_library_url") or "", row.get("page_name") or "",
                 row.get("page_id") or "", row.get("page_name") or "", row.get("country") or "",
                 row.get("ad_body") or "", row.get("ad_title") or "", row.get("cta_text") or "",
                 row.get("landing_url") or "", intel._domain(row), intel._format(row),
                 row.get("media_url") or "", json.dumps(platforms_list), row.get("start_date") or "",
                 row.get("ingested_at") or stamp, "", "", row.get("raw_json") or "{}", ad_id,
                 status, 1.0 if verified else 0.0, row.get("verified_at") or "" if verified else "",
                 json.dumps(summary), stamp),
            )
            if not verified:
                conn.execute(
                    "INSERT OR IGNORE INTO verification_queue (discovered_id, status, priority, attempts, "
                    " created_at, updated_at) VALUES (?,?,?,?,?,?)",
                    (cid, PENDING, 0, 0, stamp, stamp),
                )
            else:
                conn.execute(
                    "INSERT OR IGNORE INTO ad_fingerprints (discovered_id, fingerprint, created_at) "
                    "VALUES (?,?,?)",
                    (cid, row.get("raw_json") and __import__("hashlib").sha256(
                        f"meta|{ad_id}".encode()).hexdigest() or "", stamp),
                )
            inserted += 1
        conn.commit()
    return inserted


def event(kind: str, message: str, payload: Optional[dict] = None, path=None) -> None:
    with store.session(path) as conn:
        conn.execute("INSERT INTO system_events (at, kind, message, payload) VALUES (?,?,?,?)",
                     (_now(), str(kind)[:40], str(message)[:500], json.dumps(payload or {})[:4000]))
        conn.commit()
