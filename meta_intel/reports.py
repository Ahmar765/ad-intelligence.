"""Immutable research executions and evidence-based competitor reports.

An execution is created once per discovery job. When its report is first opened
or exported, the metrics and competitor rows are frozen in
``report_snapshots``. Later scans cannot change that report: a new execution
gets a new ID and its own snapshot.
"""
from __future__ import annotations

import csv
import datetime as dt
import html as html_lib
import io
import json
from typing import Any, Optional
from urllib.parse import urlencode

from . import competitors as competitor_engine
from . import config as intel_config
from . import jobs as job_store, schema_research, store

COMPLETE = "COMPLETE"
INCOMPLETE = "INCOMPLETE"
PARTIAL = "PARTIAL VERIFICATION"
FAILED = "FAILED"
CANCELLED = "CANCELLED"
RUNNING = "RUNNING"

REPORT_STATUS_TONES = {
    COMPLETE: "ok",
    INCOMPLETE: "warn",
    PARTIAL: "warn",
    FAILED: "bad",
    CANCELLED: "neutral",
    RUNNING: "warn",
}

VERIFIED_SET = ("META_VERIFIED",)
FAILED_SET = ("VERIFICATION_FAILED", "SOURCE_UNAVAILABLE", "RATE_LIMITED")
PENDING_SET = ("PENDING", "PROCESSING", "NEEDS_RE_VERIFICATION")

METRIC_DEFS = (
    ("competitors_listed", "Competitors listed", "Unique deduplicated competitor entities", ""),
    ("verified_competitors", "Verified competitors", "Competitors with at least one Meta-verified ad", ""),
    ("verified_active_ads", "Verified active ads", "Meta-verified ads that Meta reports active right now", ""),
    ("verification_progress", "Verification progress", "Candidates checked ÷ candidates scraped (100% = Stage 2 finished)", "%"),
    ("shopify_verified_stores", "Shopify verified stores", "Exact host match: the advertiser host answered /products.json with a Shopify product list", ""),
    ("inactive_ads", "Inactive / ended ads", "Ads Meta reports as no longer active", ""),
    ("inactive_pages", "Inactive pages", "Competitors whose verified ads are all ended", ""),
    ("unverified_pages", "Unverified pages", "Competitors with no Meta-verified ad yet", ""),
    ("stale_pages", "Stale pages", "Competitors whose newest check is older than the freshness limit", ""),
    ("verification_failures", "Verification failures", "Candidates whose verification operation failed", ""),
    ("pages_scanned", "Pages scanned", "Unique advertiser pages processed", ""),
    ("duplicate_records_merged", "Duplicate records merged", "Duplicate source records reconciled", ""),
    ("records_without_id", "Records without an ID", "Records with no reliable source identifier", ""),
    ("raw_records_scanned", "Raw records scanned", "All source records processed", ""),
    ("unique_ads_scanned", "Unique ads scanned", "Unique canonical advertisements processed", ""),
    ("discovery_success_rate", "Discovery success rate", "Unique ads retained ÷ source records examined", "%"),
    ("verification_success_rate", "Verification success rate", "Verified ÷ candidates checked", "%"),
    ("processing_seconds", "Processing duration", "Discovery stage wall-clock duration", "s"),
    ("average_verification_latency", "Average verification latency", "Mean time per candidate check", "s"),
    ("queue_backlog", "Queue backlog", "Candidates still waiting for a check", ""),
    ("estimated_remaining", "Estimated remaining work", "Backlog × measured average latency", "s"),
)


def _now() -> str:
    return schema_research.now()


def _loads(value: Any) -> Any:
    return schema_research.jload(value)


def _pct(part: int, whole: int) -> Optional[float]:
    if not whole:
        return None
    return round(part * 100.0 / whole, 1)


# ---------------------------------------------------------------- executions
def create_execution(job_id: str, params: dict, path=None) -> str:
    schema_research.init_research_db(path)
    execution_id = schema_research.new_execution_id()
    params = params or {}
    label = f"{params.get('query') or 'Advertiser research'} · " \
            f"{', '.join(params.get('countries') or []) or 'US'}"
    stamp = _now()
    with store.session(path) as conn:
        conn.execute(
            "INSERT INTO research_executions (id, label, status, discovery_job_id, query, countries, "
            " sources, params, started, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (execution_id, label[:200], RUNNING, job_id, str(params.get("query") or "")[:160],
             schema_research.jdump(params.get("countries") or []),
             schema_research.jdump(params.get("sources") or []),
             schema_research.jdump(params), stamp, stamp))
        row = conn.execute("SELECT params FROM jobs WHERE id=?", (job_id,)).fetchone()
        if row:
            stored = _loads(row["params"])
            if isinstance(stored, dict):
                stored["execution_id"] = execution_id
                conn.execute("UPDATE jobs SET params=? WHERE id=?", (schema_research.jdump(stored), job_id))
        conn.commit()
    return execution_id


def finalize_execution(execution_id: str, job_status: str, stats: Optional[dict] = None,
                       errors: Optional[list[str]] = None, path=None) -> None:
    if not execution_id:
        return
    schema_research.init_research_db(path)
    stats = {key: int(value or 0) for key, value in (stats or {}).items()
             if isinstance(value, (int, float)) and key != "ids"}
    metrics = {"stats": stats, "errors": [str(item)[:300] for item in (errors or [])[:20]]}
    notes = "; ".join(str(item)[:200] for item in (errors or [])[:4])
    # A report is only complete once Stage 2 has checked every scraped candidate.
    if str(job_status).lower() == "completed" and not (errors or []):
        try:
            execution_row = get_execution(execution_id, path=path) or {}
            candidate_ids = _execution_candidate_ids(execution_row, path=path)
            candidate_stats = _candidate_stats(candidate_ids, path=path)
            if int(candidate_stats.get("total") or 0) > 0 and int(candidate_stats.get("pending") or 0) > 0:
                job_status = "partial"
        except Exception:
            pass
    status = {
        "completed": INCOMPLETE if errors else COMPLETE,
        "failed": FAILED,
        "cancelled": CANCELLED,
        "partial": PARTIAL,
    }.get(str(job_status), INCOMPLETE)
    with store.session(path) as conn:
        conn.execute(
            "UPDATE research_executions SET status=?, finished=?, metrics=?, notes=? WHERE id=?",
            (status, _now(), schema_research.jdump(metrics), notes[:500], execution_id))
        conn.commit()


def list_executions(limit: int = 25, offset: int = 0, path=None) -> dict:
    schema_research.init_research_db(path)
    with store.session(path) as conn:
        total = int(conn.execute("SELECT COUNT(*) FROM research_executions").fetchone()[0] or 0)
        rows = [dict(row) for row in conn.execute(
            "SELECT e.*, (SELECT COUNT(*) FROM report_snapshots s WHERE s.execution_id = e.id) AS snapshots "
            "FROM research_executions e ORDER BY e.started DESC, e.id DESC LIMIT ? OFFSET ?",
            (max(1, min(100, limit)), max(0, offset))).fetchall()]
    for row in rows:
        row["countries"] = _loads(row.get("countries")) or []
        row["sources"] = _loads(row.get("sources")) or []
        row["params"] = _loads(row.get("params")) or {}
        row["metrics_payload"] = _loads(row.get("metrics")) or {}
        row["report_url"] = f"/reports/{row['id']}"
        row["has_snapshot"] = bool(row.get("snapshots"))
    return {"executions": rows, "total": total, "limit": limit, "offset": offset}


def get_execution(execution_id: str, path=None) -> Optional[dict]:
    schema_research.init_research_db(path)
    with store.session(path) as conn:
        row = conn.execute("SELECT * FROM research_executions WHERE id=?", (str(execution_id),)).fetchone()
    if not row:
        return None
    data = dict(row)
    data["countries"] = _loads(data.get("countries")) or []
    data["sources"] = _loads(data.get("sources")) or []
    data["params"] = _loads(data.get("params")) or {}
    data["metrics_payload"] = _loads(data.get("metrics")) or {}
    data["job"] = job_store.get(data.get("discovery_job_id")) or {}
    data["report_url"] = f"/reports/{data['id']}"
    return data


def backfill_legacy(path=None) -> int:
    """Give every existing discovery job one execution record.

    Historical jobs are real jobs with real parameters; this only adds the
    report wrapper that was introduced later. It never invents a scan.
    """
    schema_research.init_research_db(path)
    created = 0
    with store.session(path) as conn:
        jobs = conn.execute(
            "SELECT j.id, j.status, j.params, j.started, j.ended FROM jobs j WHERE j.kind='discovery' "
            "AND NOT EXISTS (SELECT 1 FROM research_executions e WHERE e.discovery_job_id = j.id) "
            "ORDER BY j.started ASC").fetchall()
    for job in jobs:
        params = _loads(job["params"])
        params = params if isinstance(params, dict) else {}
        execution_id = schema_research.new_execution_id()
        status = {"completed": COMPLETE, "failed": FAILED, "cancelled": CANCELLED}.get(
            str(job["status"]), INCOMPLETE)
        label = f"{params.get('query') or 'Advertiser research'} · " \
                f"{', '.join(params.get('countries') or []) or 'US'}"
        with store.session(path) as conn:
            conn.execute(
                "INSERT INTO research_executions (id, label, status, discovery_job_id, query, countries, "
                " sources, params, started, finished, metrics, notes, created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (execution_id, label[:200], status, job["id"], str(params.get("query") or "")[:160],
                 schema_research.jdump(params.get("countries") or []),
                 schema_research.jdump(params.get("sources") or []),
                 schema_research.jdump(params), job["started"] or _now(), job["ended"] or "",
                 schema_research.jdump({"stats": {}, "backfilled": True}),
                 "Execution record created for an existing discovery job.", _now()))
            conn.commit()
        created += 1
    return created


def latest_execution_for(date_text: str = "", path=None) -> Optional[dict]:
    schema_research.init_research_db(path)
    with store.session(path) as conn:
        if date_text:
            row = conn.execute(
                "SELECT id FROM research_executions WHERE substr(started,1,10) <= ? "
                "ORDER BY started DESC, id DESC LIMIT 1", (str(date_text)[:10],)).fetchone()
        else:
            row = conn.execute(
                "SELECT id FROM research_executions ORDER BY started DESC, id DESC LIMIT 1").fetchone()
    return get_execution(str(row["id"]), path=path) if row else None


# ---------------------------------------------------------------- metrics
def _execution_candidate_ids(execution: dict, path=None) -> list[str]:
    job_id = str(execution.get("discovery_job_id") or "")
    with store.session(path) as conn:
        rows = conn.execute(
            "SELECT DISTINCT discovered_id FROM ad_source_observations WHERE job_id=? "
            "UNION SELECT id FROM discovered_ads WHERE job_id=?", (job_id, job_id)).fetchall()
    return [str(row[0]) for row in rows if row[0]]


def _candidate_stats(ids: list[str], path=None) -> dict:
    if not ids:
        return {"total": 0, "verified": 0, "pending": 0, "failed": 0, "review": 0,
                "ended": 0, "unmatched": 0, "stale": 0, "latency_ms": None, "checked": 0}
    placeholders = ",".join("?" for _ in ids[:20000])
    ids = ids[:20000]
    cutoff_hours = float(intel_config.VERIFY_MAX_AGE_HOURS or 24)
    cutoff = (dt.datetime.now() - dt.timedelta(hours=cutoff_hours)).isoformat(timespec="seconds")
    with store.session(path) as conn:
        row = conn.execute(
            f"SELECT COUNT(*) total, "
            f" SUM(CASE WHEN verification_status='META_VERIFIED' THEN 1 ELSE 0 END) verified, "
            f" SUM(CASE WHEN verification_status IN ({','.join('?' for _ in PENDING_SET)}) THEN 1 ELSE 0 END) pending, "
            f" SUM(CASE WHEN verification_status IN ({','.join('?' for _ in FAILED_SET)}) THEN 1 ELSE 0 END) failed, "
            f" SUM(CASE WHEN verification_status IN ('MATCH_CANDIDATE','REVIEW_REQUIRED') THEN 1 ELSE 0 END) review, "
            f" SUM(CASE WHEN verification_status='META_ENDED' THEN 1 ELSE 0 END) ended, "
            f" SUM(CASE WHEN verification_status='UNMATCHED' THEN 1 ELSE 0 END) unmatched, "
            f" SUM(CASE WHEN verified_at <> '' AND verified_at < ? THEN 1 ELSE 0 END) stale "
            f"FROM discovered_ads WHERE id IN ({placeholders})",
            (*PENDING_SET, *FAILED_SET, cutoff, *ids)).fetchone()
        latency = conn.execute(
            f"SELECT AVG(latency_ms) FROM verification_evidence WHERE latency_ms > 0 "
            f"AND discovered_id IN ({placeholders})", ids).fetchone()[0]
        checked = int(conn.execute(
            f"SELECT COUNT(DISTINCT discovered_id) FROM verification_evidence "
            f"WHERE discovered_id IN ({placeholders})", ids).fetchone()[0] or 0)
    data = dict(row)
    return {
        "total": int(data.get("total") or 0),
        "verified": int(data.get("verified") or 0),
        "pending": int(data.get("pending") or 0),
        "failed": int(data.get("failed") or 0),
        "review": int(data.get("review") or 0),
        "ended": int(data.get("ended") or 0),
        "unmatched": int(data.get("unmatched") or 0),
        "stale": int(data.get("stale") or 0),
        "latency_ms": float(latency) if latency else None,
        "checked": checked,
    }


def _queue_backlog(path=None) -> int:
    with store.session(path) as conn:
        row = conn.execute(
            "SELECT COUNT(*) n FROM verification_queue WHERE status IN "
            "('PENDING','PROCESSING','NEEDS_RE_VERIFICATION')").fetchone()
    return int(row["n"] or 0)


def build_metrics(execution_id: str, path=None) -> Optional[dict]:
    execution = get_execution(execution_id, path=path)
    if not execution:
        return None
    job = execution.get("job") or {}
    ids = _execution_candidate_ids(execution, path=path)
    stats = _candidate_stats(ids, path=path)
    report = competitor_engine.build_report({"execution_id": execution_id}, path=path)
    totals = report["totals"]
    groups = report["competitors"]
    params = execution.get("params") or {}
    stored = execution.get("metrics_payload") or {}
    discovery_stats = stored.get("stats") if isinstance(stored.get("stats"), dict) else {}
    raw_records = int(job.get("records_queried") or discovery_stats.get("queried") or 0)
    unique_ads = max(len(ids), int(totals.get("ads") or 0))
    duplicates = int(discovery_stats.get("duplicate") or 0) if discovery_stats else None
    without_id = int(discovery_stats.get("invalid") or 0) if discovery_stats else None
    pending = stats["pending"]
    checked = stats["checked"] or (stats["total"] - pending)
    latency_s = round(stats["latency_ms"] / 1000.0, 2) if stats["latency_ms"] else None
    backlog = _queue_backlog(path=path)
    duration = None
    if job.get("started") and job.get("ended"):
        try:
            duration = int((dt.datetime.fromisoformat(job["ended"]) -
                            dt.datetime.fromisoformat(job["started"])).total_seconds())
        except ValueError:
            duration = None

    inactive_pages = sum(1 for group in groups if group["ads_verified"] and not group["ads_active"])
    unverified_pages = sum(1 for group in groups if not group["ads_verified"])
    stale_pages = stats["stale"]

    verified_active = sum(1 for group in groups for ad in group["ads"]
                          if ad.get("verification_status") == "META_VERIFIED" and ad.get("active") is True)
    checked = max(0, stats["total"] - stats["pending"])
    values = {
        "competitors_listed": len(groups),
        "verified_competitors": totals.get("verified_competitors", 0),
        "verified_active_ads": verified_active,
        "verification_progress": _pct(checked, stats["total"]),
        "shopify_verified_stores": totals.get("shopify_stores", 0),
        "inactive_ads": stats["ended"],
        "inactive_pages": inactive_pages,
        "unverified_pages": unverified_pages,
        "stale_pages": stale_pages,
        "verification_failures": stats["failed"],
        "pages_scanned": len({competitor_engine.competitor_key(ad) for group in groups for ad in group["ads"]}),
        "duplicate_records_merged": duplicates,
        "records_without_id": without_id,
        "raw_records_scanned": raw_records,
        "unique_ads_scanned": unique_ads,
        "discovery_success_rate": _pct(unique_ads, raw_records),
        "verification_success_rate": _pct(stats["verified"], checked),
        "processing_seconds": duration,
        "average_verification_latency": latency_s,
        "queue_backlog": backlog,
        "estimated_remaining": round(backlog * latency_s) if (latency_s and backlog) else None,
    }
    lines = []
    for key, label, definition, unit in METRIC_DEFS:
        value = values.get(key)
        lines.append({"key": key, "label": label, "definition": definition, "unit": unit,
                      "value": value, "recorded": value is not None})
    report_status = execution.get("status") or RUNNING
    if report_status == COMPLETE and stats["pending"]:
        report_status = PARTIAL
    if report_status == RUNNING and not job.get("ended"):
        report_status = PARTIAL if stats["checked"] else INCOMPLETE
    return {
        "execution": {key: execution.get(key) for key in
                      ("id", "label", "status", "query", "countries", "sources", "started",
                       "finished", "notes", "discovery_job_id")},
        "execution_status": execution.get("status"),
        "report_status": report_status,
        "report_status_tone": REPORT_STATUS_TONES.get(report_status, "warn"),
        "job": {key: job.get(key) for key in
                ("id", "status", "started", "ended", "message", "error", "records_queried",
                 "new_ads", "existing_ads", "invalid_records", "failed_records")},
        "counts": {"raw_records": raw_records, "unique_ads": unique_ads, "candidates": stats["total"],
                   "checked": checked, "evidence_rows": stats["checked"], "pending": stats["pending"],
                   "verified": stats["verified"], "verified_active": verified_active,
                   "ended": stats["ended"], "unmatched": stats["unmatched"],
                   "failed": stats["failed"], "review": stats["review"],
                   "shopify_stores": totals.get("shopify_stores", 0)},
        "totals": totals,
        "lifecycle": competitor_engine.lifecycle_breakdown(groups),
        "metrics": lines,
        "sources": _source_totals(execution_id, path=path),
        "interpretation": {
            "discovery_source": ", ".join(execution.get("sources") or []) or "not recorded",
            "verification_source": "Meta Ad Library (direct read)",
            "counts": "Exact: read from this workspace's own database. No provider total is quoted.",
            "limits": ("Meta verification is independent of discovery. Candidates not yet checked stay "
                       "outside the verified library and are listed as pending."),
        },
        "generated_at": _now(),
    }


def _source_totals(execution_id: str, path=None) -> list[dict]:
    execution = get_execution(execution_id, path=path) or {}
    job_id = str(execution.get("discovery_job_id") or "")
    with store.session(path) as conn:
        rows = conn.execute(
            "SELECT d.source, COUNT(*) n, "
            " SUM(CASE WHEN d.verification_status='META_VERIFIED' THEN 1 ELSE 0 END) verified "
            "FROM discovered_ads d WHERE d.job_id=? OR d.id IN "
            " (SELECT discovered_id FROM ad_source_observations WHERE job_id=?) "
            "GROUP BY 1 ORDER BY n DESC", (job_id, job_id)).fetchall()
    return [{"provider": row["source"], "records": int(row["n"] or 0),
             "verified": int(row["verified"] or 0)} for row in rows]


# ---------------------------------------------------------------- snapshots
def ensure_snapshot(execution_id: str, path=None) -> Optional[dict]:
    schema_research.init_research_db(path)
    with store.session(path) as conn:
        row = conn.execute("SELECT * FROM report_snapshots WHERE execution_id=?",
                           (str(execution_id),)).fetchone()
    if row:
        return {"generated_at": row["generated_at"], "metrics": _loads(row["metrics"]),
                "competitors": _loads(row["competitors"]), "evidence": _loads(row["evidence"]),
                "frozen": True}
    metrics = build_metrics(execution_id, path=path)
    if metrics is None:
        return None
    report = competitor_engine.build_report({"execution_id": execution_id}, path=path)
    groups = report["competitors"]
    stamp = _now()
    with store.session(path) as conn:
        conn.execute(
            "INSERT OR IGNORE INTO report_snapshots (execution_id, generated_at, filters, metrics, "
            " competitors, evidence) VALUES (?,?,?,?,?,?)",
            (str(execution_id), stamp, "{}", schema_research.jdump(metrics),
             schema_research.jdump(groups, limit=20_000_000),
             schema_research.jdump({"version": 1, "rows": len(groups)})))
        conn.commit()
    return {"generated_at": stamp, "metrics": metrics, "competitors": groups,
            "evidence": {"version": 1, "rows": len(groups)}, "frozen": True}


# ---------------------------------------------------------------- filtering
def _matches(ad: dict, filters: dict) -> bool:
    term = str(filters.get("q") or filters.get("advertiser") or "").strip().lower()
    if term:
        haystack = " ".join(str(ad.get(key) or "") for key in
                            ("advertiser", "domain", "ad_text", "headline", "landing_url", "page_id")).lower()
        if term not in haystack:
            return False
    country = str(filters.get("country") or "").strip().upper()[:2]
    if country and str(ad.get("country") or "").upper() != country:
        return False
    domain = str(filters.get("domain") or "").strip().lower()
    if domain and domain not in str(ad.get("domain") or "").lower():
        return False
    status = str(filters.get("status") or "all").upper()
    if status not in ("", "ALL"):
        if status == "VERIFIED" and ad.get("verification_status") != "META_VERIFIED":
            return False
        if status == "UNVERIFIED" and ad.get("verification_status") == "META_VERIFIED":
            return False
        if status == "ACTIVE" and ad.get("active") is not True:
            return False
        if status == "INACTIVE" and ad.get("active") is not False:
            return False
        if status not in ("VERIFIED", "UNVERIFIED", "ACTIVE", "INACTIVE") \
                and str(ad.get("verification_status")) != status:
            return False
    lifecycle = str(filters.get("lifecycle") or "all").lower()
    if lifecycle not in ("", "all") and (ad.get("lifecycle") or {}).get("key") != lifecycle:
        return False
    if filters.get("date_from") and str(ad.get("launch_date") or "") < str(filters["date_from"])[:10]:
        return False
    if filters.get("date_to") and str(ad.get("launch_date") or "") > str(filters["date_to"])[:10]:
        return False
    return True


def filtered_groups(groups: list[dict], filters: Optional[dict] = None) -> list[dict]:
    filters = filters or {}
    if not any(str(filters.get(key) or "") not in ("", "all", "ALL") for key in
               ("q", "advertiser", "country", "domain", "status", "lifecycle", "date_from", "date_to")):
        return groups
    ads = [ad for group in groups for ad in group.get("ads") or [] if _matches(ad, filters)]
    return competitor_engine._group(ads)


def set_execution_status(execution_id: str, status: str, path=None) -> bool:
    if not execution_id:
        return False
    schema_research.init_research_db(path)
    with store.session(path) as conn:
        cursor = conn.execute("UPDATE research_executions SET status=?, finished=COALESCE(finished, ?) "
                              "WHERE id=?", (str(status), _now(), str(execution_id)))
        conn.commit()
        return bool(cursor.rowcount)


def invalidate_snapshot(execution_id: str, path=None) -> bool:
    """Drop a provisional snapshot taken while Stage 2 still had pending work."""
    if not execution_id:
        return False
    schema_research.init_research_db(path)
    with store.session(path) as conn:
        cursor = conn.execute("DELETE FROM report_snapshots WHERE execution_id=?",
                              (str(execution_id),))
        conn.commit()
        return bool(cursor.rowcount)


def snapshot_filtered(execution_id: str, filters: Optional[dict] = None, path=None) -> Optional[dict]:
    snapshot = ensure_snapshot(execution_id, path=path)
    if snapshot is None:
        return None
    groups = filtered_groups(snapshot.get("competitors") or [], filters)
    snapshot["filtered"] = groups
    all_groups = snapshot.get("competitors") or []
    totals = snapshot.get("metrics", {}).get("counts") or {}
    snapshot["filtered_totals"] = {
        "competitors": len(groups),
        "ads": sum(group["ads_discovered"] for group in groups),
        "verified": sum(group["ads_verified"] for group in groups),
        "verified_active": sum(group["ads_active"] for group in groups),
        "inactive": sum(group["ads_inactive"] for group in groups),
        "unverified": sum(group["ads_unverified"] for group in groups),
        "shopify": len({group["domain"] for group in groups
                        if group.get("shopify_detected") and group.get("domain")}),
        "scraped": int(totals.get("candidates") or 0),
        "checked": int(totals.get("checked") or 0),
        "failed": int(totals.get("failed") or 0),
        "progress": _pct(int(totals.get("checked") or 0), int(totals.get("candidates") or 0)),
        "scope_competitors": len(all_groups),
    }
    scope_groups = filtered_groups(all_groups, {**filters, "lifecycle": "all"}) \
        if filters else all_groups
    snapshot["lifecycle"] = competitor_engine.lifecycle_breakdown(groups)
    snapshot["tabs"] = tab_links(execution_id, filters, competitor_engine.lifecycle_breakdown(scope_groups))
    return snapshot


LIFECYCLE_TABS = (
    ("all", "All ads"),
    ("new", "New Tests · 1-4 d"),
    ("winning", "Winning Trajectory · 5-12 d"),
    ("scaling", "Scaling / Old · >12 d"),
)


def tab_links(execution_id: str, filters: Optional[dict], breakdown: list[dict]) -> list[dict]:
    """The four lifecycle tabs, each with its own exact count and link."""
    counts = {bucket["key"]: int(bucket.get("count") or 0) for bucket in breakdown}
    totals = sum(counts.values())
    out = []
    for key, label in LIFECYCLE_TABS:
        params = {name: value for name, value in (filters or {}).items()
                  if value not in ("", None, "all") and name != "lifecycle"}
        params["lifecycle"] = key
        out.append({"key": key, "label": label,
                    "count": totals if key == "all" else counts.get(key, 0),
                    "url": f"/reports/{execution_id}?{urlencode(params)}"})
    return out


# ---------------------------------------------------------------- comparison
def compare(execution_a: str, execution_b: str, path=None) -> dict:
    first = (get_execution(execution_a, path=path) or {})
    second = (get_execution(execution_b, path=path) or {})
    a_metrics = ensure_snapshot(execution_a, path=path) or {}
    b_metrics = ensure_snapshot(execution_b, path=path) or {}
    a_map = {item["key"]: item["value"] for item in (a_metrics.get("metrics") or {}).get("metrics", [])}
    b_map = {item["key"]: item["value"] for item in (b_metrics.get("metrics") or {}).get("metrics", [])}
    rows = []
    for key, label, _definition, unit in METRIC_DEFS:
        left, right = a_map.get(key), b_map.get(key)
        delta = None
        if isinstance(left, (int, float)) and isinstance(right, (int, float)):
            delta = round(right - left, 2)
        rows.append({"key": key, "label": label, "unit": unit, "a": left, "b": right, "delta": delta})
    return {"a": {"id": execution_a, "label": first.get("label"), "started": first.get("started")},
            "b": {"id": execution_b, "label": second.get("label"), "started": second.get("started")},
            "rows": rows}


# ---------------------------------------------------------------- exports
DISCOVERY_SOURCE_LABELS = {
    "meta": "meta_ad_library",
    "meta_ad_library": "meta_ad_library",
    "google_ads": "google_ads_transparency",
    "google_ads_transparency": "google_ads_transparency",
    "tiktok": "tiktok_public_ads",
    "tiktok_public_ads": "tiktok_public_ads",
    "pinterest": "pinterest_public_ads",
    "pinterest_public_ads": "pinterest_public_ads",
}

EXPORT_COLUMNS = (
    ("competitor", "Competitor"), ("competitor_key", "Competitor Key"), ("page_id", "Page ID"),
    ("domain", "Website"), ("country", "Country"), ("meta_ad_id", "Meta Ad ID"),
    ("source", "Discovery Source"), ("source_ad_id", "Source Ad ID"), ("verification_status", "Verification Status"),
    ("active", "Meta Active"), ("launch_date", "Launched"), ("launch_source", "Launch Date Source"),
    ("days_live", "Days Live"), ("lifecycle", "Lifecycle"), ("headline", "Headline"), ("ad_text", "Ad Copy"),
    ("landing_url", "Landing URL"), ("media_url", "Creative Preview"),
    ("meta_url", "Verify on Meta"), ("source_url", "Original Source URL"),
    ("shopify", "Shopify Store"), ("evidence_method", "Verification Method"),
    ("evidence_checked_at", "Verification Checked At"),
    ("confidence", "Match Confidence"), ("verified_at", "Meta Verified At"),
)


def export_rows(execution_id: str, filters: Optional[dict] = None, path=None,
                verified_only: bool = False) -> list[dict]:
    """Rows behind the report table. ``verified_only`` matches what the page shows."""
    snapshot = snapshot_filtered(execution_id, filters, path=path)
    if snapshot is None:
        return []
    rows = []
    for group in snapshot["filtered"]:
        for ad in group.get("ads") or []:
            if verified_only and ad.get("verification_status") != "META_VERIFIED":
                continue
            rows.append({
                "competitor": group["advertiser"], "competitor_key": group["key"],
                "page_id": group["page_id"], "domain": group["domain"] or ad.get("domain"),
                "country": ad.get("country"), "meta_ad_id": ad.get("meta_ad_id") or "",
                "source": DISCOVERY_SOURCE_LABELS.get(str(ad.get("source") or "").lower(),
                                                     ad.get("source")),
                "source_ad_id": ad.get("source_ad_id"),
                "verification_status": ad.get("verification_status"),
                "active": "yes" if ad.get("active") is True else "no" if ad.get("active") is False else "",
                "launch_date": ad.get("launch_date"), "launch_source": ad.get("launch_source"),
                "days_live": ad.get("days_live"), "lifecycle": (ad.get("lifecycle") or {}).get("label"),
                "headline": ad.get("headline"), "ad_text": ad.get("ad_text"),
                "landing_url": ad.get("landing_url"), "media_url": ad.get("media_url"),
                "meta_url": ad.get("meta_url"), "source_url": ad.get("source_url"),
                "shopify": "yes" if group.get("shopify_detected") else "no",
                "evidence_method": (ad.get("evidence") or {}).get("method", ""),
                "evidence_checked_at": (ad.get("evidence") or {}).get("checked_at", ""),
                "confidence": ad.get("confidence"),
                "verified_at": ad.get("verified_at"),
            })
    return rows


def export_csv(execution_id: str, filters: Optional[dict] = None, path=None,
               verified_only: bool = False) -> str:
    rows = export_rows(execution_id, filters, path=path, verified_only=verified_only)
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow([label for _key, label in EXPORT_COLUMNS])
    for row in rows:
        writer.writerow(["" if row.get(key) is None else str(row.get(key)) for key, _label in EXPORT_COLUMNS])
    return buffer.getvalue()


def export_json(execution_id: str, filters: Optional[dict] = None, path=None,
                verified_only: bool = False) -> str:
    snapshot = snapshot_filtered(execution_id, filters, path=path)
    if snapshot is None:
        return json.dumps({"ok": False, "error": "Report not found."})
    rows = export_rows(execution_id, filters, path=path, verified_only=verified_only)
    payload = {
        "generated_at": snapshot.get("generated_at"),
        "dataset": "competitor_report",
        "verified_only": bool(verified_only),
        "notice": "Only META_VERIFIED rows may appear in the verified library; unverified rows are research candidates.",
        "execution": (snapshot.get("metrics") or {}).get("execution"),
        "report_status": (snapshot.get("metrics") or {}).get("report_status"),
        "metrics": {item["key"]: item["value"] for item in (snapshot.get("metrics") or {}).get("metrics", [])},
        "filters": {key: value for key, value in (filters or {}).items() if value not in ("", None, "all")},
        "total": len(rows),
        "totals": snapshot.get("filtered_totals") or {},
        "lifecycle": snapshot.get("lifecycle") or [],
        "rows": rows,
    }
    return json.dumps(payload, indent=2, ensure_ascii=False, default=str)


# ---------------------------------------------------------------- offline HTML
_HTML_CSS = """
:root{
  --bg:#070a11;--bg-elevated:#0a0e17;--surface:#0e131e;--surface-2:#121927;--surface-3:#172031;
  --border:#1c2436;--border-strong:#27324a;--text:#e9eef8;--text-soft:#c3cddf;--muted:#8f9db6;
  --faint:#64718a;--accent:#4d8dff;--accent-soft:rgba(77,141,255,.13);--ok:#3ddc97;
  --ok-soft:rgba(61,220,151,.12);--warn:#f2b64c;--warn-soft:rgba(242,182,76,.12);
  --bad:#f87171;--bad-soft:rgba(248,113,113,.12);--neutral-soft:rgba(143,157,182,.1);
  --radius:14px;--radius-sm:10px;--font-sans:"Segoe UI",system-ui,-apple-system,Arial,sans-serif;
  --font-mono:"Cascadia Code",Consolas,ui-monospace,monospace;
}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);font-family:var(--font-sans);font-size:14px;line-height:1.5}
a{color:var(--accent);text-decoration:none}
a:hover{text-decoration:underline}
.wrap{max-width:1440px;margin:0 auto;padding:28px 24px 48px}
.hero{display:flex;justify-content:space-between;gap:18px;flex-wrap:wrap;align-items:flex-end;margin-bottom:20px}
.hero h1{margin:0 0 4px;font-size:26px;letter-spacing:-.02em}
.hero p{margin:0;color:var(--muted);font-size:13px}
.kpis{display:grid;grid-template-columns:repeat(6,minmax(0,1fr));gap:10px;margin-bottom:18px}
.kpi{background:var(--surface);border:1px solid var(--border);border-radius:var(--radius);padding:14px 16px;display:flex;flex-direction:column;gap:4px}
.kpi b{font-size:24px;line-height:1.15}
.kpi small{color:var(--muted);font-size:11.5px}
.kpi.ok b{color:var(--ok)}.kpi.warn b{color:var(--warn)}
.panel{background:var(--surface);border:1px solid var(--border);border-radius:var(--radius);margin-bottom:18px;overflow:hidden}
.panel-head{display:flex;justify-content:space-between;gap:12px;align-items:flex-start;padding:14px 16px;border-bottom:1px solid var(--border)}
.panel-head h2{margin:0;font-size:15px}
.panel-head p{margin:2px 0 0;color:var(--muted);font-size:12px}
.panel-body{padding:14px 16px}
.badge{display:inline-flex;align-items:center;gap:5px;padding:2px 8px;border-radius:999px;font-size:11px;font-weight:650;letter-spacing:.02em;border:1px solid var(--border-strong);background:var(--neutral-soft);color:var(--text-soft)}
.badge.ok{background:var(--ok-soft);color:var(--ok);border-color:rgba(61,220,151,.3)}
.badge.warn{background:var(--warn-soft);color:var(--warn);border-color:rgba(242,182,76,.3)}
.badge.bad{background:var(--bad-soft);color:var(--bad);border-color:rgba(248,113,113,.3)}
.tabs{display:flex;gap:4px;flex-wrap:wrap;padding:12px 16px;border-bottom:1px solid var(--border);background:var(--bg-elevated)}
.tab{padding:6px 10px;border:1px solid var(--border-strong);border-radius:8px;font-size:11px;color:var(--text-soft);letter-spacing:.02em}
.tab b{color:var(--text);margin-left:5px}
.tab.on{border-color:var(--accent);background:var(--accent-soft);color:var(--text)}
.table-wrap{overflow-x:auto}
table{width:100%;border-collapse:collapse;min-width:1080px}
th,td{text-align:left;padding:10px 9px;border-bottom:1px solid var(--border);vertical-align:middle}
th{font-size:10.5px;text-transform:uppercase;letter-spacing:.055em;color:var(--muted);font-weight:600;white-space:normal;line-height:1.25;vertical-align:bottom}
td{font-size:12.5px}
tr.comp:hover td{background:var(--surface-2)}
.mono{font-family:var(--font-mono);font-size:11.5px}
.muted{color:var(--muted)}.num{text-align:right}
.thumb{position:relative;display:grid;place-items:center;width:56px;height:56px;border-radius:8px;overflow:hidden;background:var(--surface-3);border:1px solid var(--border);color:var(--faint)}
.thumb img{position:absolute;inset:0;width:100%;height:100%;object-fit:cover;background:var(--surface-3)}
.count{display:inline-grid;place-items:center;min-width:26px;height:22px;padding:0 7px;border-radius:999px;background:var(--ok-soft);color:var(--ok);font-weight:700;font-size:12px}
.detail-cell{padding:0;background:var(--bg-elevated);border-top:0}
details.acc{margin:0}
details.acc>summary{cursor:pointer;padding:8px 16px;color:var(--muted);font-size:12px;list-style:none;display:flex;align-items:center;gap:8px}
details.acc>summary::-webkit-details-marker{display:none}
details.acc>summary::before{content:"";width:7px;height:7px;border-right:1.6px solid currentColor;border-bottom:1.6px solid currentColor;transform:rotate(-45deg);transition:transform .15s}
details.acc[open]>summary::before{transform:rotate(45deg)}
details.acc[open]>summary{border-bottom:1px solid var(--border);color:var(--text-soft)}
.drawer{padding:14px 16px 18px}
.drawer-head{display:flex;justify-content:space-between;gap:12px;flex-wrap:wrap;align-items:flex-start;margin-bottom:10px}
.kicker{margin:0;color:var(--muted);font-size:10.5px;text-transform:uppercase;letter-spacing:.07em}
.ads{display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:12px}
.ad{display:flex;gap:12px;background:var(--surface-2);border:1px solid var(--border);border-radius:var(--radius-sm);padding:12px;align-items:flex-start}
.ad .media{flex:none;width:120px;border-radius:8px;overflow:hidden;background:var(--surface-3);border:1px solid var(--border);display:grid;place-items:center;color:var(--faint)}
.ad .media img{display:block;width:100%;max-height:140px;object-fit:cover}
.ad-body{min-width:0;flex:1}
.ad-body h4{margin:0 0 4px;font-size:13px;overflow-wrap:anywhere}
.ad-body p{margin:0 0 6px;color:var(--muted);font-size:12px;display:-webkit-box;-webkit-line-clamp:3;-webkit-box-orient:vertical;overflow:hidden}
.meta{color:var(--muted);font-size:11.5px}
.link-verify{font-size:12px;font-weight:600;white-space:nowrap}
.facts{display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:8px;margin-top:12px}
.facts div{background:var(--surface-2);border:1px solid var(--border);border-radius:8px;padding:8px 10px}
.facts span{display:block;color:var(--muted);font-size:10px;text-transform:uppercase;letter-spacing:.05em}
.facts b{font-size:12px;font-weight:560;overflow-wrap:anywhere}
.mini{width:100%;min-width:0}
.mini th,.mini td{padding:7px 8px;font-size:11.5px}
.foot{color:var(--faint);font-size:11px;text-align:center;margin-top:22px}
.filterbar{display:flex;gap:10px;flex-wrap:wrap;align-items:center;padding:12px 16px;border-bottom:1px solid var(--border);background:var(--bg-elevated)}
.search-input{flex:1;min-width:200px;padding:7px 10px;border:1px solid var(--border-strong);border-radius:8px;background:var(--surface);color:var(--text);font-size:12.5px}
.cpills{display:flex;gap:6px;flex-wrap:wrap}
.cpill{padding:4px 10px;border:1px solid var(--border-strong);border-radius:999px;font-size:11px;color:var(--text-soft);background:var(--surface);cursor:pointer}
.cpill.on{border-color:var(--accent);background:var(--accent-soft);color:var(--text)}
.rowcounter{padding:8px 16px;font-size:12px;color:var(--muted);border-bottom:1px solid var(--border)}
.days-num{font-weight:700;margin-right:6px}
.badge-lifecycle{display:inline-block;margin-left:4px;padding:2px 9px;border-radius:999px;font-size:11px;font-weight:700}
.badge-lifecycle.new{background:rgba(61,220,151,.12);color:var(--ok)}
.badge-lifecycle.winning{background:rgba(77,141,255,.13);color:var(--accent)}
.badge-lifecycle.scaling{background:rgba(248,113,113,.12);color:var(--bad)}
@media(max-width:1180px){.kpis{grid-template-columns:repeat(3,minmax(0,1fr))}}
@media(max-width:720px){.kpis{grid-template-columns:repeat(2,minmax(0,1fr))}.wrap{padding:18px 14px 32px}.ad{flex-direction:column}.ad .media{width:100%}}
@media print{body{background:#fff;color:#111}.panel,.kpi{background:#fff;border-color:#ccc}th,td{color:#111;border-color:#ddd}.tab{border-color:#ccc;color:#111}.muted,.panel-head p,.kpi small{color:#444}a{color:#111;text-decoration:underline}}
"""



def _esc(value: Any) -> str:
    return html_lib.escape("" if value is None else str(value), quote=True)



def _svg(width: int = 18, height: int = 18) -> str:
    return (f'<svg width="{width}" height="{height}" viewBox="0 0 24 24" fill="none" '
            'stroke="currentColor" stroke-width="1.8" stroke-linecap="round" '
            'stroke-linejoin="round" aria-hidden="true"><rect x="3" y="4.5" width="18" '
            'height="15" rx="2.4"/><circle cx="8.6" cy="9.6" r="1.5"/><path d="M4 17 9 12l4.2 '
            '4.2 2.6-2.4L20 18"/></svg>')



def _metric(metrics: dict, key: str) -> Any:
    for item in (metrics.get("metrics") or []):
        if item.get("key") == key:
            return item.get("value")
    return None



def export_html(execution_id: str, filters: Optional[dict] = None, path=None,
                verified_only: bool = False) -> str:
    """A fully offline report: every style inline, no external JS or CSS."""
    snapshot = snapshot_filtered(execution_id, filters, path=path)
    if snapshot is None:
        return "<!doctype html><html><body><p>Report not found.</p></body></html>"
    metrics = snapshot.get("metrics") or {}
    execution = metrics.get("execution") or {}
    totals = snapshot.get("filtered_totals") or {}
    groups = snapshot.get("filtered") or []
    counts = metrics.get("counts") or {}
    stamp = str(snapshot.get("generated_at") or "").replace("T", " ")

    def number(value: Any) -> str:
        try:
            return f"{int(value or 0):,}"
        except (TypeError, ValueError):
            return "0"

    progress = totals.get("progress")
    kpis = [
        ("Competitors listed", number(totals.get("competitors")),
         f"{number(counts.get('verified'))} with a Meta-verified ad", ""),
        ("Verified active ads", number(totals.get("verified_active")), "VERIFIED and active on Meta now", "ok"),
        ("Verification progress", (f"{progress}%" if progress is not None else "—"),
         f"{number(totals.get('checked'))} checked ÷ {number(totals.get('scraped'))} scraped",
         "ok" if progress == 100 else "warn"),
        ("Shopify verified stores", number(totals.get("shopify")), "Exact host answered /products.json", ""),
        ("Duplicate records merged", number(_metric(metrics, "duplicate_records_merged")), "Source records reconciled", ""),
        ("Inactive / failed", number((totals.get("inactive") or 0) + (counts.get("failed") or 0)),
         f"{number(totals.get('inactive'))} ended · {number(counts.get('failed'))} failed checks",
         "bad" if (totals.get("inactive") or counts.get("failed")) else ""),
    ]
    kpi_html = "".join(
        f'<div class="kpi {tone}"><small>{_esc(label)}</small><b>{_esc(value)}</b>'
        f'<small>{_esc(sub)}</small></div>' for label, value, sub, tone in kpis)

    _lc = {str(b.get("key")): b for b in (snapshot.get("lifecycle") or [])}
    _tabs = [
        ("all", "All ads", int(totals.get("verified_active") or 0)),
        ("new", "New Tests · 1-4 d", int((_lc.get("new") or {}).get("count") or 0)),
        ("win", "Winning Trajectory · 5-12 d", int((_lc.get("winning") or {}).get("count") or 0)),
        ("old", "Scaling / Old · >12 d", int((_lc.get("scaling") or {}).get("count") or 0)),
    ]
    _countries = sorted({str(g.get("country") or "").strip().upper() for g in groups if str(g.get("country") or "").strip()})
    country_pills = "".join(
        f'<button type="button" class="cpill" data-country="{c}">{_esc(c)}</button>' for c in _countries)
    tabs = "".join(
        f'<button type="button" class="tab {"on" if key == "all" else ""}" '
        f'data-filter="{key}">{_esc(label)} <b>{number(count)}</b></button>'
        for key, label, count in _tabs)

    rows = []
    drawers = []
    for index, group in enumerate(groups, start=1):
        ads = group.get("ads") or []
        if verified_only:
            ads = [ad for ad in ads if ad.get("verification_status") == "META_VERIFIED"]
        preview = next((ad.get("media_url") for ad in ads if ad.get("media_url")), "")
        if group.get("ads_verified"):
            status_badge = '<span class="badge ok">VERIFIED</span>'
        elif group.get("ads_inactive"):
            status_badge = '<span class="badge">ENDED</span>'
        else:
            status_badge = '<span class="badge warn">UNVERIFIED</span>'
        thumb = (f'<span class="thumb">{_svg()}<img src="{_esc(preview)}" alt="" loading="lazy" '
                 f'referrerpolicy="no-referrer" onerror="this.remove()"></span>') \
            if preview else f'<span class="thumb">{_svg()}</span>'
        advertiser = _esc(group.get("advertiser"))
        page_label = _esc(group.get("page_id") or group.get("key"))
        domain = _esc(group.get("domain") or "—")
        active_count = number(group.get("ads_active"))
        _buckets = []
        for _ad in ads:
            if _ad.get("verification_status") == "META_VERIFIED" and _ad.get("active") is True:
                _d = _ad.get("days_live")
                if _d is None:
                    pass
                elif _d <= 4:
                    _buckets.append("new")
                elif _d <= 12:
                    _buckets.append("win")
                else:
                    _buckets.append("old")
        _buckets = list(dict.fromkeys(_buckets))
        _country = str(group.get("country") or "").upper()
        _text = (str(group.get("advertiser") or "") + " " + str(group.get("domain") or "")).lower()
        ad_url = ""
        for _ad in ads:
            if _ad.get("meta_url"):
                ad_url = _ad.get("meta_url")
                break
        if not ad_url:
            pid = group.get("page_id") or ""
            ad_url = (f"https://www.facebook.com/ads/library/?active_status=active&ad_type=all&country=ALL"
                      f"&is_targeted_country=false&media_type=all&search_type=page&view_all_page_id={pid}") if pid else "#"
        rows.append(
            f'<tr class="comp" data-k="{_esc(group.get("key"))}" '
            f'data-buckets="{",".join(_buckets)}" data-country="{_esc(_country)}" '
            f'data-text="{_esc(_text)}"><td><div style="display:flex;gap:14px;align-items:center;">{thumb}'
            f'<div><a class="brand-title" target="_blank" href="{_esc(ad_url)}">Ads Library</a>'
            f'<div class="brand-sub">{advertiser}</div><div class="mono muted">{page_label}</div></div></div></td>'
            f'<td>{domain}</td>'
            f'<td class="num"><span class="count">{active_count}</span></td></tr>')
        ad_rows = []
        for ad in ads:
            media = ad.get("media_url") or ""
            media_html = (f'<img src="{_esc(media)}" alt="" loading="lazy" '
                          f'referrerpolicy="no-referrer" onerror="this.remove()" '
                          f'style="width:56px;height:56px;object-fit:cover;border-radius:8px;">') \
                if media else f'{_svg(22, 22)}'
            meta_url = ad.get("meta_url") or ""
            if meta_url:
                ad_link = (f'<a class="lib-link" target="_blank" '
                           f'href="{_esc(meta_url)}">Library ID {_esc(ad.get("meta_ad_id"))}</a>')
            else:
                ad_link = '<span class="nolink">Library ID not provided</span>'
            landing_url = ad.get("landing_url") or ""
            landing_name = _esc(ad.get("domain") or "landing page")
            if landing_url:
                page_url = (f'<a class="lib-link" target="_blank" '
                            f'href="{_esc(landing_url)}">{landing_name}</a>')
            else:
                page_url = '<span class="nolink">(no link read)</span>'
            launch = _esc(ad.get("launch_date") or "—")
            days = ad.get("days_live")
            if days is None:
                days_pill = "—"
                _ad_bucket = ""
                _badge_class = ""
            else:
                _ad_bucket = "new" if days <= 4 else "win" if days <= 12 else "old"
                if _ad_bucket == "new":
                    _badge_class = "new"
                    _badge_label = "New test"
                elif _ad_bucket == "win":
                    _badge_class = "winning"
                    _badge_label = "Winning"
                else:
                    _badge_class = "scaling"
                    _badge_label = "Scaling"
                days_pill = (f'<span class="days-num">{days} d</span> '
                             f'<span class="badge-lifecycle {_badge_class}">{_badge_label}</span>')
            ad_rows.append(
                f'<tr data-bucket="{_ad_bucket}" data-country="{_esc(str(ad.get("country") or "").upper())}" data-text="{_esc((ad.get("advertiser") or "") + " " + (ad.get("domain") or ""))}"><td>{media_html}</td><td>{ad_link}</td><td>{page_url}</td>'
                f'<td>{launch}</td><td>{days_pill}</td></tr>')
        if not ad_rows:
            ad_rows.append('<tr><td colspan="5" class="muted">No Meta-verified ad for this competitor yet.</td></tr>')
        verified_n = _esc(group.get("ads_verified"))
        active_n = _esc(group.get("ads_active"))
        discovered_n = _esc(group.get("ads_discovered"))
        group_key = _esc(group.get("key"))
        drawers.append(
            f'<tr class="detail-row"><td colspan="3" class="detail-cell">'
            f'<details class="acc"><summary>Open details · {advertiser} '
            f'({len(ads)} ad record(s))</summary><div class="drawer">'
            f'<div class="drawer-head"><div><p class="kicker">Verified ads</p>'
            f'<div class="muted">{verified_n} verified · '
            f'{active_n} active · {discovered_n} scraped record(s)</div></div>'
            f'<span class="badge mono">{group_key}</span></div>'
            f'<div class="table-wrap"><table class="ads-table"><thead><tr>'
            f'<th>Ad preview</th><th>Ad link</th><th>Page URL</th><th>Launched</th><th>Days live</th>'
            f'</tr></thead><tbody>{"".join(ad_rows)}</tbody></table></div></div></details></td></tr>')

    lifecycle_rows = "".join(
        f'<tr><td>{_esc(bucket.get("label"))}</td><td class="num mono">{number(bucket.get("competitors"))}</td>'
        f'<td class="num mono">{number(bucket.get("count"))}</td>'
        f'<td class="num mono">{number(bucket.get("verified"))}</td></tr>'
        for bucket in (snapshot.get("lifecycle") or []))

    _job = metrics.get("job") or {}
    meta_facts = [
        ("Execution ID", execution.get("id")),
        ("Scanned", f"{(execution.get('started') or '')[:10] or '—'} → {(execution.get('finished') or execution.get('started') or '')[:10] or '—'} · {', '.join(execution.get('countries') or []) or 'US'}"),
        ("Scraped at", (_job.get("started") or execution.get("started") or "").replace("T", " ") or "not recorded"),
        ("Verified at", (_job.get("ended") or execution.get("finished") or "").replace("T", " ") or "not recorded"),
        ("Source", ", ".join(execution.get("sources") or []) or "Meta Ad Library"),
        ("Count interpretation", (metrics.get("interpretation") or {}).get("counts")),
        ("Report generated", stamp),
        ("Stage 1 scraped", f"{number(totals.get('scraped'))} ad(s)"),
        ("Stage 2 checked", f"{number(totals.get('checked'))} candidate(s)"),
    ]
    for item in (metrics.get("metrics") or []):
        val = item.get("value")
        if item.get("unit") == "%" and val is not None:
            val = f"{val}%"
        elif item.get("unit") == "s" and val is not None:
            val = f"{val} s"
        meta_facts.append((item.get("label"), val if val is not None else "NOT RECORDED"))
    facts_html = "".join(f'<div><span>{_esc(label)}</span><b>{_esc(value or "—")}</b></div>'
                         for label, value in meta_facts)

    table_html = ""
    if groups:
        body = []
        for row, drawer in zip(rows, drawers):
            body.append(row)
            body.append(drawer)
        table_html = (
            '<div class="table-wrap"><table><thead><tr>'
            '<th>Ads Library</th><th>Site</th><th>Active Ads</th>'
            f'</tr></thead><tbody>{"".join(body)}</tbody></table></div>')
    else:
        table_html = '<div class="panel-body muted">No competitor matches these filters.</div>'

    return f"""<!doctype html>
<html lang="en" data-theme="dark">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex,nofollow">
<title>Competitor report {_esc(execution.get("id") or execution_id)}</title>
<style>{_HTML_CSS}</style>
</head>
<body>
<div class="wrap">
  <header class="hero">
    <div>
      <p class="kicker">Meta Ad Intelligence · frozen report</p>
      <h1>Competitor report</h1>
      <p>{_esc(execution.get("id") or execution_id)} · {_esc(execution.get("query") or "advertiser research")} ·
      {_esc(", ".join(execution.get("countries") or []) or "US")} · {_esc(stamp)}</p>
    </div>
    <span class="badge {_esc(metrics.get("report_status_tone") or "warn")}">{_esc(metrics.get("report_status") or "INCOMPLETE")}</span>
  </header>
  <section class="kpis">{kpi_html}</section>
  <section class="panel">
    <div class="panel-head"><div><h2>A. Competitor table</h2>
      <p>Only Meta-verified ads count. Open a competitor to see every ad, its Meta ID and the proof link.</p></div></div>
    <div class="filterbar">
      <input type="search" id="report-search" class="search-input" placeholder="Search brand or domain…" aria-label="Search brand or domain">
      <div class="cpills" id="report-countries">{country_pills}<button type="button" class="cpill on" data-country="">All countries</button></div>
    </div>
    <div class="tabs" id="report-tabs">{tabs}</div>
    <div class="rowcounter" id="report-counter">0 competitors</div>
    {table_html}
  </section>
  <section class="panel">
    <div class="panel-head"><div><h2>B. Execution summary</h2>
      <p>One immutable execution record. Counts are this workspace's own exact rows.</p></div></div>
    <div class="panel-body"><div class="facts">{facts_html}</div></div>
  </section>
  <section class="panel">
    <div class="panel-head"><div><h2>C. Lifecycle breakdown</h2>
      <p>Days live come from the Meta launch date. No launch date means no bucket.</p></div></div>
    <div class="table-wrap"><table class="mini"><thead><tr><th>Lifecycle category</th>
      <th class="num">Competitors</th><th class="num">Ads</th><th class="num">Verified</th></tr></thead>
      <tbody>{lifecycle_rows}</tbody></table></div>
  </section>
  <p class="foot">Offline HTML report · all styles are embedded · generated by Ad Intelligence</p>
</div>
""" + """<script>
(function(){
  'use strict';
  var dayFilter='all';
  var countryFilter='';
  var search='';
  function norm(s){return (s||'').toString().toLowerCase();}
  function parentRows(){return Array.prototype.slice.call(document.querySelectorAll('tr.comp'));}
  function adRows(p){var n=p.nextElementSibling; if(!n||!n.classList.contains('detail-row')) return []; return Array.prototype.slice.call(n.querySelectorAll('tr[data-bucket]'));}
  function matchesParent(p){
    var buckets=(p.getAttribute('data-buckets')||'').split(',').filter(Boolean);
    if(dayFilter!=='all' && buckets.indexOf(dayFilter)===-1) return false;
    if(countryFilter && (p.getAttribute('data-country')||'')!==countryFilter) return false;
    if(search){
      var t=norm(p.getAttribute('data-text')||'');
      if(t.indexOf(search)===-1) return false;
    }
    return true;
  }
  function matchesAd(ad){
    if(dayFilter!=='all' && (ad.getAttribute('data-bucket')||'')!==dayFilter) return false;
    if(countryFilter && (ad.getAttribute('data-country')||'')!==countryFilter) return false;
    if(search){
      var t=norm(ad.getAttribute('data-text')||'');
      if(t.indexOf(search)===-1) return false;
    }
    return true;
  }
  function render(){
    var parents=parentRows();
    var visible=0;
    parents.forEach(function(p){
      var show=matchesParent(p);
      p.style.display=show?'':'none';
      var detail=p.nextElementSibling;
      if(detail && detail.classList.contains('detail-row')){
        if(show){
          detail.style.display='';
          var ads=adRows(p);
          var any=false;
          ads.forEach(function(a){
            var ashow=matchesAd(a);
            a.style.display=ashow?'':'none';
            if(ashow) any=true;
          });
          if(!any && ads.length){ /* keep drawer visible but no rows */ }
        } else {
          detail.style.display='none';
        }
      }
      if(show) visible++;
    });
    var counter=document.getElementById('report-counter');
    if(counter) counter.textContent=visible+' competitors in this tab';
    // tabs active state
    Array.prototype.forEach.call(document.querySelectorAll('#report-tabs .tab'),function(t){
      t.classList.toggle('on', t.getAttribute('data-filter')===dayFilter);
    });
    // country pills active state
    Array.prototype.forEach.call(document.querySelectorAll('#report-countries .cpill'),function(c){
      c.classList.toggle('on', (c.getAttribute('data-country')||'')===countryFilter);
    });
  }
  var tabsEl=document.getElementById('report-tabs');
  if(tabsEl) tabsEl.addEventListener('click',function(e){
    var b=e.target.closest('.tab'); if(!b) return;
    dayFilter=b.getAttribute('data-filter')||'all';
    render();
  });
  var cEl=document.getElementById('report-countries');
  if(cEl) cEl.addEventListener('click',function(e){
    var b=e.target.closest('.cpill'); if(!b) return;
    countryFilter=b.getAttribute('data-country')||'';
    render();
  });
  var s=document.getElementById('report-search');
  if(s) s.addEventListener('input',function(){ search=norm(s.value); render(); });
  render();
})();
</script>
</body>
</html>"""


def record_export(execution_id: str, fmt: str, rows: int, path=None) -> None:
    with store.session(path) as conn:
        conn.execute("INSERT INTO report_exports (execution_id, format, rows, created_at) VALUES (?,?,?,?)",
                     (str(execution_id), str(fmt)[:12], int(rows), _now()))
        conn.commit()


def export_filename(execution_id: str, fmt: str) -> str:
    return f"competitor-report-{execution_id}.{fmt}"
