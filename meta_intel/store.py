"""SQLite storage for directly-ingested Meta Ad Library records.

Database: ``data/meta_ad_intel.db``. One row per native Meta ``ad_archive_id``.
The verification columns are written at ingestion time, because the payload the
row came from *is* the proof (the official Meta Ad Library response).
"""
from __future__ import annotations

import datetime as dt
import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterable, Optional

from .config import DATA_DIR, DB_PATH, DIRECT_STATUS, ENDED_STATUS, INGEST_SOURCE, SOURCE_LABEL
from .parser import ad_library_search_url, ad_library_url, domain_of, is_noise_domain

SCHEMA = """
CREATE TABLE IF NOT EXISTS ads (
    ad_archive_id        TEXT PRIMARY KEY,
    page_id              TEXT NOT NULL DEFAULT '',
    page_name            TEXT NOT NULL DEFAULT '',
    country              TEXT NOT NULL DEFAULT '',
    meta_ad_library_url  TEXT NOT NULL,
    start_date           TEXT NOT NULL DEFAULT '',
    last_seen_date       TEXT NOT NULL DEFAULT '',
    days_active          INTEGER,
    publisher_platforms  TEXT NOT NULL DEFAULT '[]',
    ad_body              TEXT NOT NULL DEFAULT '',
    ad_title             TEXT NOT NULL DEFAULT '',
    cta_text             TEXT NOT NULL DEFAULT '',
    landing_url          TEXT NOT NULL DEFAULT '',
    display_format       TEXT NOT NULL DEFAULT '',
    snapshot_url         TEXT NOT NULL DEFAULT '',
    media_url            TEXT NOT NULL DEFAULT '',
    media_type           TEXT NOT NULL DEFAULT '',
    duplicate_count      INTEGER NOT NULL DEFAULT 1,
    verification_status  TEXT NOT NULL,
    verification_state   TEXT NOT NULL DEFAULT '',
    verified_at          TEXT NOT NULL,
    ingested_at          TEXT NOT NULL,
    updated_at           TEXT NOT NULL,
    source               TEXT NOT NULL DEFAULT 'meta_ad_library_graphql',
    shopify_domain       TEXT NOT NULL DEFAULT '',
    shopify_detected     INTEGER NOT NULL DEFAULT 0,
    ad_scale_score       INTEGER NOT NULL DEFAULT 0,
    raw_json             TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS ads_page ON ads(page_id);
CREATE INDEX IF NOT EXISTS ads_country ON ads(country);
CREATE INDEX IF NOT EXISTS ads_status ON ads(verification_status);
CREATE INDEX IF NOT EXISTS ads_days ON ads(days_active);
CREATE INDEX IF NOT EXISTS ads_verified ON ads(verified_at);

CREATE TABLE IF NOT EXISTS harvest_runs (
    id              TEXT PRIMARY KEY,
    kind            TEXT NOT NULL DEFAULT 'harvest',
    status          TEXT NOT NULL DEFAULT 'running',
    started         TEXT NOT NULL,
    ended           TEXT NOT NULL DEFAULT '',
    countries       TEXT NOT NULL DEFAULT '[]',
    query           TEXT NOT NULL DEFAULT '',
    min_days        INTEGER NOT NULL DEFAULT 0,
    ads_ingested    INTEGER NOT NULL DEFAULT 0,
    ads_updated     INTEGER NOT NULL DEFAULT 0,
    ads_verified    INTEGER NOT NULL DEFAULT 0,
    error           TEXT NOT NULL DEFAULT ''
);
"""

COLUMNS = (
    "ad_archive_id", "page_id", "page_name", "country", "meta_ad_library_url",
    "start_date", "last_seen_date", "days_active", "publisher_platforms",
    "ad_body", "ad_title", "cta_text", "landing_url", "display_format",
    "snapshot_url", "duplicate_count", "verification_status", "verified_at",
    "source", "shopify_domain",     "shopify_detected", "ad_scale_score", "raw_json",
    "media_url", "media_type", "verification_state",
)

STATE_MAP = {DIRECT_STATUS: "DIRECT_META_VERIFIED", ENDED_STATUS: "ENDED"}


def db_path(path: Optional[str | Path] = None) -> Path:
    return Path(path or DB_PATH)


def connect(path: Optional[str | Path] = None) -> sqlite3.Connection:
    target = db_path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(target), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=15000")
    return conn


@contextmanager
def session(path: Optional[str | Path] = None):
    """A short-lived connection that always closes and commits."""
    conn = connect(path)
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db(path: Optional[str | Path] = None) -> Path:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with session(path) as conn:
        conn.executescript(SCHEMA)
        _migrate(conn)
        _backfill_media(conn)
        _sanitize_landing_urls(conn)
        _sanitize_creative_text(conn)
    return db_path(path)


def _sanitize_creative_text(conn: sqlite3.Connection) -> None:
    """Clear dynamic catalog macros stored before the ingestion sanitizer."""
    from .parser import clean_creative

    rows = conn.execute("SELECT ad_archive_id, page_name, ad_title, ad_body FROM ads").fetchall()
    updates: list[tuple[str, str, str]] = []
    for row in rows:
        title = clean_creative(row["ad_title"])
        body = clean_creative(row["ad_body"])
        if not body:
            body = title or (f"Sponsored creative from {row['page_name']}" if row["page_name"]
                             else "Creative captured directly from the Meta Ad Library.")
        if not title:
            title = body if len(body) <= 90 else ""
        if title != (row["ad_title"] or "") or body != (row["ad_body"] or ""):
            updates.append((title[:300], body[:4000], row["ad_archive_id"]))
    if updates:
        conn.executemany("UPDATE ads SET ad_title=?, ad_body=? WHERE ad_archive_id=?", updates)
        conn.commit()


def _sanitize_landing_urls(conn: sqlite3.Connection) -> None:
    """Drop ad-network redirect URLs stored before the ingestion filter existed."""
    rows = conn.execute("SELECT ad_archive_id, landing_url FROM ads WHERE landing_url != ''").fetchall()
    stale = [row["ad_archive_id"] for row in rows
             if is_noise_domain(domain_of(row["landing_url"]))]
    if not stale:
        return
    conn.executemany(
        "UPDATE ads SET landing_url='', shopify_domain='', shopify_detected=0 WHERE ad_archive_id=?",
        [(ad_id,) for ad_id in stale],
    )
    conn.commit()


def _backup_before_migration(conn: sqlite3.Connection) -> Optional[str]:
    """A verified copy of the live database, taken before a schema change."""
    try:
        row = conn.execute("PRAGMA database_list").fetchone()
        source = str(row[2] or "") if row else ""
        if not source or not Path(source).exists():
            return None
        folder = Path(source).parent / "backups"
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / (Path(source).stem + "-" +
                           dt.datetime.now().strftime("%Y%m%d-%H%M%S") + ".db")
        conn.commit()
        destination = sqlite3.connect(str(target))
        try:
            conn.backup(destination)
            integrity = destination.execute("PRAGMA integrity_check").fetchone()[0]
            copied = destination.execute("SELECT COUNT(*) FROM ads").fetchone()[0]
        finally:
            destination.close()
        original = conn.execute("SELECT COUNT(*) FROM ads").fetchone()[0]
        if integrity == "ok" and int(copied) == int(original):
            return str(target)
    except Exception:
        return None
    return None


def _migrate(conn: sqlite3.Connection) -> None:
    """Add columns introduced after a workspace database already exists."""
    existing = {row["name"] for row in conn.execute("PRAGMA table_info(ads)")}
    missing = [(name, ddl) for name, ddl in (
        ("media_url", "TEXT NOT NULL DEFAULT ''"),
        ("media_type", "TEXT NOT NULL DEFAULT ''"),
        ("verification_state", "TEXT NOT NULL DEFAULT ''"),
    ) if name not in existing]
    if not missing:
        return
    try:
        rows = int(conn.execute("SELECT COUNT(*) FROM ads").fetchone()[0] or 0)
    except sqlite3.Error:
        rows = 0
    if rows:
        _backup_before_migration(conn)
    for name, ddl in missing:
        conn.execute(f"ALTER TABLE ads ADD COLUMN {name} {ddl}")
    conn.execute(
        "UPDATE ads SET verification_state = CASE "
        " WHEN verification_status = ? THEN 'DIRECT_META_VERIFIED' "
        " WHEN verification_status = ? THEN 'ENDED' ELSE 'PENDING' END "
        "WHERE verification_state = ''",
        (DIRECT_STATUS, ENDED_STATUS),
    )


def _backfill_media(conn: sqlite3.Connection) -> None:
    """Give already-stored rows their creative thumbnail from the saved payload."""
    from .parser import media_from_node

    rows = conn.execute(
        "SELECT ad_archive_id, raw_json FROM ads WHERE media_url = '' AND raw_json NOT IN ('', '{}') LIMIT 500"
    ).fetchall()
    if not rows:
        return
    updates: list[tuple[str, str, str]] = []
    for row in rows:
        try:
            node = json.loads(row["raw_json"])
        except (TypeError, ValueError):
            continue
        url, kind = media_from_node(node)
        if url:
            updates.append((url, kind, row["ad_archive_id"]))
    if updates:
        conn.executemany("UPDATE ads SET media_url=?, media_type=? WHERE ad_archive_id=?", updates)
        conn.commit()


def _now() -> str:
    return dt.datetime.now().isoformat(timespec="seconds")


def upsert_ads(records: Iterable[dict], path: Optional[str | Path] = None) -> dict[str, int]:
    """Insert or refresh records; returns {"inserted", "updated"}.

    ``ingested_at`` is the first-seen proof time and is never overwritten.
    """
    init_db(path)
    inserted = updated = 0
    now = _now()
    rows = list(records)
    if not rows:
        return {"inserted": 0, "updated": 0}
    placeholders = ",".join("?" for _ in COLUMNS)
    updates = ", ".join(f"{name}=excluded.{name}" for name in COLUMNS
                       if name not in ("ad_archive_id", "verification_state"))
    sql = (f"INSERT INTO ads ({','.join(COLUMNS)}, ingested_at, updated_at) "
           f"VALUES ({placeholders}, ?, ?) ON CONFLICT(ad_archive_id) DO UPDATE SET {updates}, updated_at=excluded.updated_at")
    with session(path) as conn:
        for record in rows:
            ad_id = str(record.get("ad_archive_id") or "").strip()
            if not ad_id:
                continue
            exists = conn.execute("SELECT 1 FROM ads WHERE ad_archive_id=?", (ad_id,)).fetchone()
            values = [
                ad_id,
                str(record.get("page_id") or ""),
                str(record.get("page_name") or ""),
                str(record.get("country") or ""),
                str(record.get("meta_ad_library_url") or ad_library_url(ad_id)),
                str(record.get("start_date") or ""),
                str(record.get("last_seen_date") or dt.date.today().isoformat()),
                record.get("days_active"),
                str(record.get("publisher_platforms") or "[]"),
                str(record.get("ad_body") or ""),
                str(record.get("ad_title") or ""),
                str(record.get("cta_text") or ""),
                str(record.get("landing_url") or ""),
                str(record.get("display_format") or ""),
                str(record.get("snapshot_url") or ""),
                int(record.get("duplicate_count") or 1),
                str(record.get("verification_status") or DIRECT_STATUS),
                str(record.get("verified_at") or now),
                str(record.get("source") or INGEST_SOURCE),
                str(record.get("shopify_domain") or ""),
                int(record.get("shopify_detected") or 0),
                int(record.get("ad_scale_score") or 0),
                str(record.get("raw_json") or "{}"),
                str(record.get("media_url") or ""),
                str(record.get("media_type") or ""),
                str(record.get("verification_state")
                    or STATE_MAP.get(str(record.get("verification_status") or ""), "PENDING")),
            ]
            conn.execute(sql, (*values, now, now))
            if exists:
                updated += 1
            else:
                inserted += 1
        conn.commit()
    rescore_all(path)
    return {"inserted": inserted, "updated": updated}


def _row_to_ad(row: sqlite3.Row | dict) -> dict:
    data = dict(row)
    try:
        data["publisher_platforms"] = json.loads(data.get("publisher_platforms") or "[]")
    except (TypeError, ValueError):
        data["publisher_platforms"] = []
    data.pop("raw_json", None)
    data["meta_ad_library_url"] = data.get("meta_ad_library_url") or ad_library_url(data.get("ad_archive_id", ""))
    # Never surface an ad-tech redirect as an advertiser's storefront.
    if is_noise_domain(domain_of(data.get("landing_url") or "")):
        data["landing_url"] = ""
        data["shopify_domain"] = ""
        data["shopify_detected"] = 0
    return data


# ------------------------------------------------------------------ queries
SORTS = {
    "score": "ad_scale_score DESC, days_active DESC",
    "days": "COALESCE(days_active, 0) DESC, ad_scale_score DESC",
    "newest": "start_date DESC, ad_scale_score DESC",
    "recent": "last_seen_date DESC, ad_scale_score DESC",
}


def _filters(country="", min_days=0, max_days=0, q="", status="all", page_id="",
             shopify_only=False) -> tuple[str, list[Any]]:
    where, args = ["1=1"], []
    if country and str(country).upper() not in ("ALL", "*"):
        codes = [code for code in (part.strip().upper() for part in str(country).split(","))
                 if code and code not in ("ALL", "*")]
        if codes:
            where.append(f"country IN ({','.join('?' for _ in codes)})")
            args.extend(codes)
    if page_id:
        where.append("page_id = ?")
        args.append(str(page_id))
    try:
        days = int(min_days or 0)
    except (TypeError, ValueError):
        days = 0
    if days > 0:
        where.append("COALESCE(days_active, 0) >= ?")
        args.append(days)
    try:
        cap = int(max_days or 0)
    except (TypeError, ValueError):
        cap = 0
    if cap > 0:
        where.append("COALESCE(days_active, 0) <= ?")
        args.append(cap)
    state = str(status or "all").lower()
    if state in ("verified", "active", "direct_meta_verified"):
        where.append("verification_status = ?")
        args.append(DIRECT_STATUS)
    elif state in ("ended", "inactive"):
        where.append("verification_status = ?")
        args.append(ENDED_STATUS)
    term = str(q or "").strip()[:120]
    if term:
        like = f"%{term}%"
        where.append("(page_name LIKE ? OR ad_body LIKE ? OR ad_title LIKE ? OR page_id LIKE ? OR landing_url LIKE ?)")
        args.extend([like, like, like, like, like])
    if shopify_only:
        where.append("shopify_detected = 1")
    return " AND ".join(where), args


def query_ads(country="", min_days=0, max_days=0, q="", status="all", page_id="",
              sort="score", limit=60, offset=0, shopify_only=False, path=None) -> dict:
    where, args = _filters(country, min_days, max_days, q, status, page_id, shopify_only)
    order = SORTS.get(str(sort or "score").lower(), SORTS["score"])
    limit = max(1, min(500, int(limit or 60)))
    offset = max(0, int(offset or 0))
    with session(path) as conn:
        total = conn.execute(f"SELECT COUNT(*) FROM ads WHERE {where}", args).fetchone()[0]
        rows = conn.execute(
            "SELECT ads.*, "
            "(SELECT COUNT(*) FROM ads peer WHERE peer.page_id = ads.page_id AND peer.page_id != '' "
            " AND peer.verification_status = ?) AS page_active_ads "
            f"FROM ads WHERE {where} ORDER BY {order} LIMIT ? OFFSET ?",
            (DIRECT_STATUS, *args, limit, offset),
        ).fetchall()
    return {"ads": [_row_to_ad(row) for row in rows], "total": total, "limit": limit, "offset": offset}


def get_ad(ad_archive_id: str, path=None) -> Optional[dict]:
    with session(path) as conn:
        row = conn.execute("SELECT * FROM ads WHERE ad_archive_id=?", (str(ad_archive_id),)).fetchone()
    return _row_to_ad(row) if row else None


def export_ads(country="", min_days=0, max_days=0, q="", status="all", page_id="",
               shopify_only=False, path=None) -> list[dict]:
    where, args = _filters(country, min_days, max_days, q, status, page_id, shopify_only)
    with session(path) as conn:
        rows = conn.execute(
            f"SELECT * FROM ads WHERE {where} ORDER BY ad_scale_score DESC, COALESCE(days_active,0) DESC",
            args,
        ).fetchall()
    return [_row_to_ad(row) for row in rows]


def brand_groups(country="", min_days=0, q="", limit=60, shopify_only=False, path=None) -> dict:
    """Brand duplication grouping: one advertiser -> its active ad count."""
    where, args = _filters(country, min_days, 0, q, "verified", shopify_only=shopify_only)
    where += " AND page_id != ''"
    sql = f"""
        SELECT page_id,
               MAX(page_name) AS page_name,
               COUNT(*) AS active_ads,
               MIN(COALESCE(days_active, 0)) AS min_days,
               MAX(COALESCE(days_active, 0)) AS max_days,
               AVG(COALESCE(days_active, 0)) AS avg_days,
               MAX(ad_scale_score) AS top_score,
               AVG(ad_scale_score) AS avg_score,
               MAX(last_seen_date) AS last_seen_date,
               MAX(shopify_detected) AS shopify_detected,
               MAX(shopify_domain) AS shopify_domain
        FROM ads WHERE {where}
        GROUP BY page_id
        ORDER BY active_ads DESC, top_score DESC
        LIMIT ?
    """
    limit = max(1, min(500, int(limit or 60)))
    with session(path) as conn:
        groups = conn.execute(sql, (*args, limit)).fetchall()
        total = conn.execute(f"SELECT COUNT(DISTINCT page_id) FROM ads WHERE {where}", args).fetchone()[0]
        out = []
        for group in groups:
            data = dict(group)
            platforms = conn.execute(
                "SELECT publisher_platforms FROM ads WHERE page_id=? AND verification_status=? LIMIT 40",
                (data["page_id"], DIRECT_STATUS),
            ).fetchall()
            found: list[str] = []
            for item in platforms:
                try:
                    for name in json.loads(item["publisher_platforms"] or "[]"):
                        if name not in found:
                            found.append(name)
                except (TypeError, ValueError):
                    continue
            data["platforms"] = found
            data["avg_days"] = round(float(data.get("avg_days") or 0), 1)
            data["avg_score"] = round(float(data.get("avg_score") or 0), 1)
            data["ad_library_url"] = ad_library_search_url(country or "ALL", page_id=data["page_id"])
            out.append(data)
    return {"brands": out, "total": total}


def _product_label(url: str, title: str, page_name: str) -> str:
    """A readable product name: stored ad title, else the landing URL slug."""
    if title:
        return title
    path = ""
    try:
        from urllib.parse import unquote, urlparse

        path = unquote(urlparse(url).path or "")
    except ValueError:
        path = ""
    slug = path.rstrip("/").rsplit("/", 1)[-1]
    slug = slug.replace("-", " ").replace("_", " ").strip()
    if slug and not slug.isdigit() and len(slug) > 2:
        return slug[:1].upper() + slug[1:]
    return page_name or domain_of(url) or url


def product_groups(country="", min_days=0, q="", limit=24, shopify_only=False, path=None) -> dict:
    """Product discoveries: active ads grouped by their landing product URL."""
    where, args = _filters(country, min_days, 0, q, "verified", shopify_only=shopify_only)
    where += " AND landing_url != ''"
    sql = f"""
        SELECT landing_url,
               MAX(page_name) AS page_name,
               MAX(page_id) AS page_id,
               MAX(ad_archive_id) AS ad_archive_id,
               MAX(ad_title) AS ad_title,
               COUNT(*) AS active_ads,
               MAX(ad_scale_score) AS top_score,
               AVG(COALESCE(days_active, 0)) AS avg_days,
               MAX(shopify_detected) AS shopify_detected,
               MAX(shopify_domain) AS shopify_domain
        FROM ads WHERE {where}
        GROUP BY landing_url
        ORDER BY top_score DESC, active_ads DESC, page_name ASC
        LIMIT ?
    """
    limit = max(1, min(200, int(limit or 24)))
    with session(path) as conn:
        rows = conn.execute(sql, (*args, limit)).fetchall()
        total = conn.execute(
            f"SELECT COUNT(DISTINCT landing_url) FROM ads WHERE {where}", args
        ).fetchone()[0]
    out = []
    for row in rows:
        data = dict(row)
        data["product_name"] = _product_label(
            data.get("landing_url") or "", data.get("ad_title") or "", data.get("page_name") or ""
        )
        data["avg_days"] = round(float(data.get("avg_days") or 0), 1)
        data["shopify_detected"] = int(data.get("shopify_detected") or 0)
        data["meta_ad_library_url"] = ad_library_url(data.get("ad_archive_id") or "")
        out.append(data)
    return {"products": out, "total": int(total or 0)}


def storefront_groups(country="", min_days=0, q="", limit=24, shopify_only=False, path=None) -> dict:
    """Storefronts: verified merchant domains with their active-ad footprint."""
    rows = export_ads(country=country, min_days=min_days, q=q, status="verified",
                      shopify_only=shopify_only, path=path)
    groups: dict[str, dict] = {}
    for ad in rows:
        host = ad.get("shopify_domain") or domain_of(ad.get("landing_url") or "")
        if not host or is_noise_domain(host):
            continue
        group = groups.setdefault(host, {
            "domain": host, "merchants": set(), "ads": 0, "top_score": 0,
            "days": [], "shopify_detected": 0, "page_name": "",
        })
        if ad.get("page_id"):
            group["merchants"].add(ad["page_id"])
        group["ads"] += 1
        group["top_score"] = max(group["top_score"], int(ad.get("ad_scale_score") or 0))
        group["days"].append(int(ad.get("days_active") or 0))
        group["shopify_detected"] = max(group["shopify_detected"], int(ad.get("shopify_detected") or 0))
        if not group["page_name"]:
            group["page_name"] = ad.get("page_name") or ""
    out = []
    for group in groups.values():
        days = group.pop("days")
        merchants = group.pop("merchants")
        group["merchants"] = len(merchants)
        group["avg_days"] = round(sum(days) / len(days), 1) if days else 0.0
        group["shopify_detected"] = int(group["shopify_detected"])
        out.append(group)
    out.sort(key=lambda item: (-item["ads"], -item["top_score"], item["domain"]))
    return {"stores": out[: max(1, min(200, int(limit or 24)))], "total": len(out)}


def evidence_rows(country="", min_days=0, q="", limit=60, shopify_only=False, path=None) -> dict:
    """Native proof rows: the exact Meta identifiers and verification timestamps."""
    rows = export_ads(country=country, min_days=min_days, q=q, shopify_only=shopify_only, path=path)
    out = [{
        "ad_archive_id": ad.get("ad_archive_id") or "",
        "page_id": ad.get("page_id") or "",
        "page_name": ad.get("page_name") or "",
        "country": ad.get("country") or "",
        "verification_status": ad.get("verification_status") or "",
        "verified_at": ad.get("verified_at") or "",
        "source": ad.get("source") or "",
        "meta_ad_library_url": ad.get("meta_ad_library_url") or "",
    } for ad in rows]
    out.sort(key=lambda item: item["verified_at"], reverse=True)
    return {"evidence": out[: max(1, min(500, int(limit or 60)))], "total": len(out)}


def stats(country="", path=None) -> dict:
    where, args = _filters(country)
    with session(path) as conn:
        row = conn.execute(
            f"""SELECT COUNT(*) AS total,
                       SUM(CASE WHEN verification_status=? THEN 1 ELSE 0 END) AS verified,
                       SUM(CASE WHEN verification_status=? THEN 1 ELSE 0 END) AS ended,
                       COUNT(DISTINCT CASE WHEN page_id!='' THEN page_id END) AS brands,
                       COUNT(DISTINCT country) AS countries,
                       AVG(COALESCE(days_active,0)) AS avg_days,
                       MAX(verified_at) AS last_verified,
                       SUM(shopify_detected) AS shopify_ads,
                       MAX(ad_scale_score) AS top_score,
                       COUNT(DISTINCT CASE WHEN landing_url!='' THEN landing_url END) AS products,
                       COUNT(DISTINCT CASE WHEN shopify_detected=1 THEN shopify_domain END) AS stores
                FROM ads WHERE {where}""",
            (DIRECT_STATUS, ENDED_STATUS, *args),
        ).fetchone()
        runs = conn.execute("SELECT * FROM harvest_runs ORDER BY started DESC LIMIT 8").fetchall()
        run_totals = conn.execute(
            "SELECT COUNT(*) AS queries, COALESCE(SUM(ads_ingested + ads_updated), 0) AS queried "
            "FROM harvest_runs"
        ).fetchone()
        country_rows = conn.execute(
            f"SELECT country, COUNT(*) AS ads FROM ads WHERE {where} AND country != '' "
            "GROUP BY country ORDER BY ads DESC, country ASC LIMIT 24",
            args,
        ).fetchall()
    data = dict(row)
    data["avg_days"] = round(float(data.get("avg_days") or 0), 1)
    for key in ("total", "verified", "ended", "brands", "countries", "shopify_ads",
                "top_score", "products", "stores"):
        data[key] = int(data.get(key) or 0)
    data["queries"] = int(run_totals["queries"] or 0)
    data["queried"] = int(run_totals["queried"] or 0)
    data["source"] = SOURCE_LABEL
    data["country_counts"] = [dict(item) for item in country_rows]
    data["runs"] = [dict(item) for item in runs]
    return data


def pending_verification(limit=25, max_age_hours=24, path=None) -> list[dict]:
    cutoff = (dt.datetime.now() - dt.timedelta(hours=float(max_age_hours or 24))).isoformat(timespec="seconds")
    with session(path) as conn:
        rows = conn.execute(
            "SELECT ad_archive_id, page_id, page_name, country, days_active FROM ads "
            "WHERE verified_at < ? ORDER BY verified_at ASC LIMIT ?",
            (cutoff, max(1, int(limit or 25))),
        ).fetchall()
    return [dict(row) for row in rows]


def apply_verification(results: Iterable[dict], path=None) -> int:
    """Write back native re-verification outcomes.

    ``results`` items: {ad_archive_id, status, days_active?, page_name?, country?}
    Unknown outcomes are skipped: no proof means no change.
    """
    changed = 0
    today = dt.date.today().isoformat()
    now = _now()
    with session(path) as conn:
        for item in results:
            ad_id = str(item.get("ad_archive_id") or "").strip()
            status = str(item.get("status") or "")
            if not ad_id or status not in (DIRECT_STATUS, ENDED_STATUS):
                continue
            fields = ["verification_status=?", "verified_at=?", "updated_at=?"]
            args: list[Any] = [status, now, now]
            if status == DIRECT_STATUS:
                fields.append("last_seen_date=?")
                args.append(today)
            days = item.get("days_active")
            if isinstance(days, int) and days >= 0:
                fields.append("days_active=?")
                args.append(days)
            if item.get("page_name"):
                fields.append("page_name=?")
                args.append(str(item["page_name"])[:200])
            args.append(ad_id)
            cursor = conn.execute(f"UPDATE ads SET {', '.join(fields)} WHERE ad_archive_id=?", args)
            changed += max(0, cursor.rowcount)
        conn.commit()
    if changed:
        rescore_all(path)
    return changed


def rescore_all(path=None) -> None:
    """Recompute the Ad Scale Score after new ads or verification changes."""
    from .scoring import ad_scale_score

    with session(path) as conn:
        rows = conn.execute(
            "SELECT ad_archive_id, page_id, days_active, last_seen_date, start_date, publisher_platforms, "
            "ad_body, ad_title, cta_text, landing_url, shopify_detected, verification_status FROM ads"
        ).fetchall()
        counts: dict[str, int] = {}
        for row in rows:
            counts[row["page_id"]] = counts.get(row["page_id"], 0) + 1
        updates = []
        for row in rows:
            data = dict(row)
            try:
                data["publisher_platforms"] = json.loads(data.get("publisher_platforms") or "[]")
            except (TypeError, ValueError):
                data["publisher_platforms"] = []
            score = ad_scale_score(data, sibling_count=counts.get(row["page_id"], 1))
            updates.append((score, row["ad_archive_id"]))
        conn.executemany("UPDATE ads SET ad_scale_score=? WHERE ad_archive_id=?", updates)
        conn.commit()


# ------------------------------------------------------------------ runs
def start_run(kind, countries, query="", min_days=0, path=None) -> str:
    import uuid

    run_id = dt.datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
    with session(path) as conn:
        conn.execute(
            "INSERT INTO harvest_runs (id, kind, status, started, countries, query, min_days) VALUES (?,?,?,?,?,?,?)",
            (run_id, kind, "running", _now(), json.dumps(list(countries)), str(query)[:160], int(min_days or 0)),
        )
        conn.commit()
    return run_id


def finish_run(run_id, status, ads_ingested=0, ads_updated=0, ads_verified=0, error="", path=None) -> None:
    with session(path) as conn:
        conn.execute(
            "UPDATE harvest_runs SET status=?, ended=?, ads_ingested=?, ads_updated=?, ads_verified=?, error=? WHERE id=?",
            (status, _now(), int(ads_ingested), int(ads_updated), int(ads_verified), str(error)[:500], run_id),
        )
        conn.commit()


def shopify_targets(limit=40, path=None) -> list[str]:
    """Merchant hosts that are not yet classified (ad-tech redirects excluded)."""
    from .parser import is_noise_domain

    with session(path) as conn:
        rows = conn.execute(
            "SELECT landing_url FROM ads WHERE landing_url != '' AND shopify_domain = '' "
            "GROUP BY landing_url LIMIT ?",
            (max(1, int(limit or 40)) * 4,),
        ).fetchall()
    hosts: list[str] = []
    for row in rows:
        host = domain_of(row["landing_url"])
        if host and not is_noise_domain(host) and host not in hosts:
            hosts.append(host)
        if len(hosts) >= max(1, int(limit or 40)):
            break
    return hosts


def save_shopify(domain: str, detected: bool, path=None) -> None:
    """Tag ads whose landing URL resolves to this exact host.

    Matching happens on the parsed hostname, never on a ``LIKE %domain%``
    substring: ``shop.example`` must not tag ``shop.example.evil.test``.
    """
    host = str(domain or "").strip().lower()
    if host.startswith("www."):
        host = host[4:]
    if not host:
        return
    now = _now()
    with session(path) as conn:
        rows = conn.execute("SELECT ad_archive_id, landing_url FROM ads WHERE landing_url != ''").fetchall()
        matches = [row["ad_archive_id"] for row in rows if domain_of(row["landing_url"]) == host]
        if not matches:
            return
        conn.executemany(
            "UPDATE ads SET shopify_domain=?, shopify_detected=?, updated_at=? WHERE ad_archive_id=?",
            [(host, 1 if detected else 0, now, ad_id) for ad_id in matches],
        )
        conn.commit()
