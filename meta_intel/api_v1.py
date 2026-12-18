"""Versioned REST API for the Meta Ad Intelligence product.

All routes live under ``/api/v1/intel`` so the existing supported contracts
(``/api/meta-intel/*`` and the earlier ``/api/v1/*`` platform routes) keep
working unchanged. Responses share one envelope: ``{"ok": true, ...}`` or
``{"ok": false, "error": "..."}`` with a matching HTTP status.
"""
from __future__ import annotations

import os
import time
from collections import defaultdict, deque
from typing import Any, Optional

from flask import Blueprint, Response, jsonify, request

from meta_intel import discovery as discovery_api
from meta_intel import intel, jobs as job_store, schema_multi, store, verify
from meta_intel import config as intel_config
from meta_intel import security
from meta_intel.service import manager

intel_bp = Blueprint("intel", __name__)


# ------------------------------------------------------------------ guards
class _Limiter:
    def __init__(self, limit: int, window: float = 60.0) -> None:
        self.limit = limit
        self.window = window
        self.hits: dict[str, deque[float]] = defaultdict(deque)

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        bucket = self.hits[key]
        while bucket and now - bucket[0] > self.window:
            bucket.popleft()
        if len(bucket) >= self.limit:
            return False
        bucket.append(now)
        return True


harvest_limiter = _Limiter(6)
verification_limiter = _Limiter(12)


def _client() -> str:
    return (request.headers.get("X-Forwarded-For") or request.remote_addr or "local").split(",")[0].strip()


def _same_origin() -> bool:
    from urllib.parse import urlsplit

    origin = (request.headers.get("Origin") or "").strip()
    if origin:
        return origin.rstrip("/") == request.host_url.rstrip("/")
    referer = (request.headers.get("Referer") or "").strip()
    if referer:
        supplied, expected = urlsplit(referer), urlsplit(request.host_url)
        return (supplied.scheme, supplied.netloc) == (expected.scheme, expected.netloc)
    return True


def _guard():
    if not _same_origin():
        return jsonify(ok=False, error="Cross-origin request rejected."), 403
    if request.method not in ("GET", "HEAD", "OPTIONS") and not security.validate_csrf(request):
        return jsonify(ok=False, error="CSRF validation failed."), 403
    return None


def _payload() -> dict:
    data = request.get_json(silent=True)
    if isinstance(data, dict):
        return data
    return request.form.to_dict() or {}


def _int_arg(name: str, default: int, low: int = 0, high: int = 1_000_000) -> int:
    try:
        value = int(request.args.get(name, default))
    except (TypeError, ValueError):
        return default
    return max(low, min(high, value))


def _filters() -> dict:
    args = request.args
    return {
        "q": (args.get("q") or "").strip()[:160],
        "countries": args.get("countries") or args.get("country") or "",
        "window": args.get("window") or "all",
        "time_field": args.get("time_field") or "last_seen",
        "date_from": args.get("date_from") or "",
        "date_to": args.get("date_to") or "",
        "status": args.get("status") or "all",
        "verification": args.get("verification") or "all",
        "format": args.get("format") or "all",
        "page_id": args.get("page_id") or "",
        "page_name": args.get("page_name") or "",
        "domain": args.get("domain") or "",
        "platform": args.get("platform") or "all",
        "source": args.get("source") or "all",
        "verified_from": args.get("verified_from") or "",
        "verified_to": args.get("verified_to") or "",
        "lifecycle": args.get("lifecycle") or "all",
        "shopify": args.get("shopify") or "",
        "ids": args.get("ids") or "",
        "sort": args.get("sort") or "newest",
        "limit": _int_arg("limit", 24, 1, 200),
        "offset": _int_arg("offset", 0, 0, 1_000_000),
    }


def _job_payload(job: dict) -> dict:
    live = manager().state()
    job = dict(job)
    job["is_live"] = bool(live.get("running") and live.get("job") and live["job"].get("id") == job.get("id"))
    return job


# ------------------------------------------------------------------ dashboard
@intel_bp.get("/api/v1/intel/dashboard")
def dashboard():
    days = _int_arg("days", 30, 7, 180)
    data = intel.dashboard(days)
    live = manager().state()
    data["running"] = bool(live.get("running"))
    data["live_job"] = live.get("job") if live.get("running") else None
    data.update(discovery_api.dashboard_extra())
    data["workflow"] = discovery_api.service().state()
    data["ok"] = True
    return jsonify(data)


# ------------------------------------------------------------------ library
@intel_bp.get("/api/v1/intel/ads")
def ads():
    data = intel.search_ads(_filters())
    data["ok"] = True
    return jsonify(data)


@intel_bp.get("/api/v1/intel/ads/<ad_id>")
def ad_detail(ad_id: str):
    data = intel.ad_detail(ad_id)
    if not data:
        return jsonify(ok=False, error="Advertisement not found in this workspace."), 404
    data["ok"] = True
    return jsonify(data)


@intel_bp.get("/api/v1/intel/verification")
def verification_history():
    return jsonify(ok=True, **verify.history(
        ad_id=(request.args.get("ad_id") or ""),
        state=(request.args.get("state") or "all"),
        limit=_int_arg("limit", 50, 1, 200),
        offset=_int_arg("offset", 0),
    ))


@intel_bp.get("/api/v1/intel/ads/<ad_id>/verification")
def ad_verification(ad_id: str):
    ad = store.get_ad(ad_id)
    if not ad:
        return jsonify(ok=False, error="Advertisement not found in this workspace."), 404
    return jsonify(ok=True, ad_archive_id=ad["ad_archive_id"], **verify.history(ad_id=ad_id, limit=60))


# ------------------------------------------------------------------ harvest
@intel_bp.post("/api/v1/intel/harvest")
def start_harvest():
    denied = _guard()
    if denied:
        return denied
    if not harvest_limiter.allow(_client()):
        return jsonify(ok=False, error="Too many harvest requests. Wait a minute and try again."), 429
    payload = _payload()
    job_id, error = manager().start_harvest(payload)
    if error:
        return jsonify(ok=False, error=error), 400 if "already running" not in error else 409
    return jsonify(ok=True, job_id=job_id, job=job_store.get(job_id)), 202


# ------------------------------------------------------------------ verification
@intel_bp.post("/api/v1/intel/verify")
def start_verification():
    denied = _guard()
    if denied:
        return denied
    if not verification_limiter.allow(_client()):
        return jsonify(ok=False, error="Too many verification requests. Wait a minute and try again."), 429
    payload = _payload()
    ad_ids: list[str] = []
    selection_sent = "ad_ids" in payload
    raw_ids = payload.get("ad_ids")
    if isinstance(raw_ids, str):
        raw_ids = [item for item in raw_ids.replace(",", " ").split() if item]
    if isinstance(raw_ids, (list, tuple)):
        for item in raw_ids:
            ad_id = "".join(ch for ch in str(item) if ch.isdigit())
            if ad_id and ad_id not in ad_ids:
                ad_ids.append(ad_id)
    if len(ad_ids) > 50:
        return jsonify(ok=False, error="Verify at most 50 advertisements per request."), 400
    scope = str(payload.get("scope") or ("selected" if selection_sent else "pending"))
    if scope == "selected" and not ad_ids:
        return jsonify(ok=False, error="Select at least one advertisement to verify."), 400
    job_id, error = manager().start_verification({"ad_ids": ad_ids, "limit": payload.get("limit") or 25,
                                                  "scope": scope})
    if error:
        return jsonify(ok=False, error=error), 409 if "already running" in error else 400
    return jsonify(ok=True, job_id=job_id, job=job_store.get(job_id), scope=scope), 202


@intel_bp.post("/api/v1/intel/verify/one")
def verify_one():
    """Synchronous single-ad check used by the ad card and detail page."""
    denied = _guard()
    if denied:
        return denied
    if not verification_limiter.allow(_client()):
        return jsonify(ok=False, error="Too many verification requests. Wait a minute and try again."), 429
    payload = _payload()
    ad_id = "".join(ch for ch in str(payload.get("ad_archive_id") or "") if ch.isdigit())
    if not ad_id:
        return jsonify(ok=False, error="An ad_archive_id is required."), 400
    ad = store.get_ad(ad_id)
    if not ad:
        return jsonify(ok=False, error="That ad is not stored in this workspace."), 404
    job_id = job_store.create("verify", {"ad_archive_id": ad_id, "scope": "single"})
    job_store.progress(job_id, status="running", current=ad_id)
    result = verify.verify_ads([ad_id], job_id=job_id, log=lambda text: job_store.log(job_id, text))
    counts = result["counts"]
    job_store.finish(job_id, "finished" if not counts["unavailable"] else "finished",
                     message=f"Checked {ad_id}: {counts['confirmed']} confirmed, {counts['not_found']} not found, "
                             f"{counts['unavailable']} unavailable.",
                     records_verified=counts["confirmed"] + counts["ended"],
                     verification_failed=counts["failed"] + counts["unavailable"] + counts["not_found"])
    return jsonify(ok=True, job_id=job_id, result=result["results"][0] if result["results"] else None,
                   counts=counts, ad=intel.ad_detail(ad_id))


# ------------------------------------------------------------------ jobs
@intel_bp.get("/api/v1/intel/jobs")
def list_jobs():
    data = job_store.list_jobs(
        kind=(request.args.get("kind") or ""),
        status=(request.args.get("status") or ""),
        date_from=(request.args.get("date_from") or ""),
        date_to=(request.args.get("date_to") or ""),
        country=(request.args.get("country") or ""),
        limit=_int_arg("limit", 50, 1, 200),
        offset=_int_arg("offset", 0),
    )
    data["jobs"] = [_job_payload(job) for job in data["jobs"]]
    data["running"] = bool(manager().running())
    data["ok"] = True
    return jsonify(data)


@intel_bp.get("/api/v1/intel/jobs/<job_id>")
def get_job(job_id: str):
    job = job_store.get(job_id)
    if not job:
        return jsonify(ok=False, error="Job not found."), 404
    data = _job_payload(job)
    live = manager().state()
    if data["is_live"]:
        data["progress"] = live["job"].get("progress")
        data["errors"] = live["job"].get("errors")
    return jsonify(ok=True, job=data)


@intel_bp.get("/api/v1/intel/jobs/<job_id>/logs")
def get_job_logs(job_id: str):
    job = job_store.get(job_id)
    if not job:
        return jsonify(ok=False, error="Job not found."), 404
    return jsonify(ok=True, job_id=job_id, status=job["status"],
                   logs=job_store.logs(job_id, after_id=_int_arg("after", 0)))


@intel_bp.post("/api/v1/intel/jobs/<job_id>/cancel")
def cancel_job(job_id: str):
    denied = _guard()
    if denied:
        return denied
    job = job_store.get(job_id)
    if not job:
        return jsonify(ok=False, error="Job not found."), 404
    service_state = discovery_api.service().state()
    if service_state.get("discovery_job") == job_id:
        discovery_api.service().stop("discovery")
        return jsonify(ok=True, job_id=job_id, status="cancelling", stage="discovery")
    if service_state.get("verification_job") == job_id:
        discovery_api.service().stop("verification")
        return jsonify(ok=True, job_id=job_id, status="cancelling", stage="verification")
    live = manager().state()
    if not (live.get("running") and live.get("job") and live["job"].get("id") == job_id):
        return jsonify(ok=False, error="That job is not running."), 409
    manager().stop()
    return jsonify(ok=True, job_id=job_id, status="cancelling")


# ------------------------------------------------------------------ multi-source discovery
@intel_bp.get("/api/v1/intel/providers")
def providers_catalog():
    return jsonify(ok=True, **discovery_api.providers())


@intel_bp.post("/api/v1/intel/discovery")
def start_discovery():
    denied = _guard()
    if denied:
        return denied
    if not harvest_limiter.allow(_client()):
        return jsonify(ok=False, error="Too many discovery requests. Wait a minute and try again."), 429
    job_id, error = discovery_api.service().start_discovery(_payload())
    if error:
        status = 409 if "already running" in error else 400
        return jsonify(ok=False, error=error), status
    return jsonify(ok=True, job_id=job_id, job=job_store.get(job_id)), 202


@intel_bp.get("/api/v1/intel/discovered")
def discovered_ads():
    filters = {
        "q": (request.args.get("q") or "").strip()[:160],
        "source": request.args.get("source") or "all",
        "status": request.args.get("status") or "all",
        "country": request.args.get("country") or "",
        "window": request.args.get("window") or "all",
        "sort": request.args.get("sort") or "newest",
        "ids": request.args.get("ids") or "",
        "limit": _int_arg("limit", 24, 1, 200),
        "offset": _int_arg("offset", 0),
    }
    data = discovery_api.list_candidates(filters)
    data["ok"] = True
    return jsonify(data)


@intel_bp.get("/api/v1/intel/discovered/<candidate_id>")
def discovered_detail(candidate_id: str):
    data = discovery_api.candidate_detail(candidate_id)
    if not data:
        return jsonify(ok=False, error="Discovery candidate not found."), 404
    data["ok"] = True
    return jsonify(data)


@intel_bp.post("/api/v1/intel/discovered/<candidate_id>/verify")
def verify_candidate(candidate_id: str):
    denied = _guard()
    if denied:
        return denied
    if not verification_limiter.allow(_client()):
        return jsonify(ok=False, error="Too many verification requests. Wait a minute and try again."), 429
    if not discovery_api.get_candidate(candidate_id):
        return jsonify(ok=False, error="Discovery candidate not found."), 404
    job_id, error = discovery_api.service().start_queue_verification(ids=[candidate_id], limit=1)
    if error:
        return jsonify(ok=False, error=error), 409
    return jsonify(ok=True, job_id=job_id, job=job_store.get(job_id)), 202


@intel_bp.get("/api/v1/intel/queue")
def verification_queue():
    data = discovery_api.queue_list(
        tab=(request.args.get("tab") or "pending"),
        limit=_int_arg("limit", 24, 1, 200),
        offset=_int_arg("offset", 0),
        q=(request.args.get("q") or "").strip()[:160],
    )
    data["summary"] = discovery_api.queue_counts()
    data["ok"] = True
    return jsonify(data)


@intel_bp.post("/api/v1/intel/queue/verify")
def verify_queue():
    denied = _guard()
    if denied:
        return denied
    if not verification_limiter.allow(_client()):
        return jsonify(ok=False, error="Too many verification requests. Wait a minute and try again."), 429
    payload = _payload()
    raw_ids = payload.get("ids") or payload.get("candidate_ids") or []
    if isinstance(raw_ids, str):
        raw_ids = [item for item in raw_ids.replace(",", " ").split() if item]
    ids: list[str] = []
    for item in raw_ids if isinstance(raw_ids, (list, tuple)) else []:
        value = str(item).strip()
        if value and value not in ids:
            ids.append(value)
    if len(ids) > 50:
        return jsonify(ok=False, error="Verify at most 50 candidates per request."), 400
    try:
        limit = max(1, min(25, int(payload.get("limit") or 10)))
    except (TypeError, ValueError):
        return jsonify(ok=False, error="Batch size must be a number."), 400
    job_id, error = discovery_api.service().start_queue_verification(ids=ids or None, limit=limit)
    if error:
        return jsonify(ok=False, error=error), 409 if "already running" in error else 400
    return jsonify(ok=True, job_id=job_id, job=job_store.get(job_id), selected=len(ids)), 202


@intel_bp.post("/api/v1/intel/queue/retry")
def retry_queue():
    denied = _guard()
    if denied:
        return denied
    payload = _payload()
    scope = str(payload.get("scope") or "failed")
    tab = "failed" if scope == "failed" else "pending"
    data = discovery_api.queue_list(tab=tab, limit=25)
    ids = [row["id"] for row in data["rows"]]
    if not ids:
        return jsonify(ok=False, error="Nothing in that queue state to retry."), 400
    job_id, error = discovery_api.service().start_queue_verification(ids=ids, limit=len(ids))
    if error:
        return jsonify(ok=False, error=error), 409 if "already running" in error else 400
    return jsonify(ok=True, job_id=job_id, selected=len(ids)), 202


@intel_bp.get("/api/v1/intel/verified")
def verified_ads():
    data = discovery_api.verified_library(_filters())
    data["ok"] = True
    return jsonify(data)


@intel_bp.get("/api/v1/intel/export/<dataset>")
def export_dataset(dataset: str):
    dataset = str(dataset or "").lower()
    if dataset not in ("verified", "candidates", "evidence", "jobs"):
        return jsonify(ok=False, error="Unknown export dataset."), 404
    fmt = (request.args.get("format") or "csv").strip().lower()
    filters = _filters()
    # ``format`` selects the file type here; the creative-format filter is
    # ``ad_format``. Exports are complete datasets, never a single page.
    filters.pop("format", None)
    if request.args.get("ad_format"):
        filters["format"] = request.args.get("ad_format")
    filters["limit"] = 5000
    filters["offset"] = 0
    filename = discovery_api.export_filename(dataset, "json" if fmt == "json" else "csv")
    if fmt == "json":
        body = discovery_api.export_json(dataset, filters)
        return Response(body, mimetype="application/json",
                        headers={"Content-Disposition": f"attachment; filename={filename}"})
    body = discovery_api.export_csv(dataset, filters)
    return Response(body, mimetype="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f"attachment; filename={filename}"})


# ------------------------------------------------------------------ exports
@intel_bp.get("/api/v1/intel/export")
def export():
    fmt = (request.args.get("format") or "csv").strip().lower()
    filters = _filters()
    rows = intel.export_ads(filters)
    if fmt == "json":
        body = intel.to_json(rows, filters)
        return Response(body, mimetype="application/json", headers={
            "Content-Disposition": f"attachment; filename={intel.export_filename('json')}"})
    body = intel.to_csv(rows)
    return Response(body, mimetype="text/csv; charset=utf-8", headers={
        "Content-Disposition": f"attachment; filename={intel.export_filename('csv')}"})


# ------------------------------------------------------------------ settings / health
@intel_bp.get("/api/v1/intel/settings")
def read_settings():
    playwright = False
    try:
        import playwright  # noqa: F401

        playwright = True
    except ImportError:
        playwright = False
    counts = store.stats()
    return jsonify(
        ok=True,
        settings=intel.get_settings(),
        environment={
            "source": intel_config.SOURCE_LABEL,
            "mode": intel_config.proxy_mode_label(),
            "proxies": len(intel_config.proxy_urls()),
            "auto_verify": intel_config.AUTO_VERIFY,
            "verify_interval_minutes": intel_config.VERIFY_INTERVAL_MINUTES,
            "verify_max_age_hours": intel_config.VERIFY_MAX_AGE_HOURS,
            "delay_min": intel_config.DELAY_MIN,
            "delay_max": intel_config.DELAY_MAX,
            "database": str(intel_config.DB_PATH),
            "password_set": bool(os.environ.get("META_INTEL_PASSWORD") or os.environ.get("WEB_PASSWORD")),
            "playwright": playwright,
        },
        database={"ads": counts["total"], "advertisers": counts["brands"],
                  "countries": counts["countries"], "last_verified": counts["last_verified"]},
    )


@intel_bp.post("/api/v1/intel/settings")
def write_settings():
    denied = _guard()
    if denied:
        return denied
    payload = _payload()
    allowed = {
        "harvest_countries": (str, 40),
        "harvest_limit": (int, 500),
        "harvest_min_days": (int, 3650),
        "verify_batch_size": (int, 200),
        "verify_max_age_hours": (int, 8760),
        "request_delay_min": (str, 8),
        "request_delay_max": (str, 8),
        "export_format": (str, 4),
    }
    values: dict[str, Any] = {}
    for key, (kind, cap) in allowed.items():
        if key not in payload:
            continue
        raw = payload.get(key)
        try:
            value = int(raw) if kind is int else str(raw or "").strip()[:cap]
        except (TypeError, ValueError):
            return jsonify(ok=False, error=f"{key.replace('_', ' ').capitalize()} must be a number."), 400
        if kind is int and not (0 <= value <= cap):
            return jsonify(ok=False, error=f"{key.replace('_', ' ').capitalize()} must be between 0 and {cap}."), 400
        values[key] = value
    if "request_delay_min" in values:
        try:
            if float(values["request_delay_min"]) < 0.5:
                return jsonify(ok=False, error="The minimum pause must be at least 0.5 seconds."), 400
        except ValueError:
            return jsonify(ok=False, error="The minimum pause must be a number."), 400
    if "harvest_limit" in values and values["harvest_limit"] < 1:
        return jsonify(ok=False, error="Ads per harvest must be at least 1."), 400
    return jsonify(ok=True, settings=intel.save_settings(values))


@intel_bp.post("/api/v1/intel/backup")
def backup():
    denied = _guard()
    if denied:
        return denied
    result = intel.backup_database()
    return jsonify(ok=result["ok"], backup=result,
                   error="" if result["ok"] else "The backup copy did not verify."), (200 if result["ok"] else 500)


@intel_bp.get("/api/v1/intel/health")
def health():
    from . import schema_multi

    schema_multi.init_multi_db()
    counts = store.stats()
    queue = discovery_api.queue_counts()
    with store.session() as conn:
        discovered_total = int(conn.execute("SELECT COUNT(*) FROM discovered_ads").fetchone()[0] or 0)
    return jsonify(ok=True, source=intel_config.SOURCE_LABEL,
                   running=bool(manager().running()),
                   discovery=discovery_api.service().state(),
                   workflow=discovery_api.providers()["backend"],
                   database=str(intel_config.DB_PATH),
                   ads=counts["total"], verified=counts["verified"], ended=counts["ended"],
                   discovered=discovered_total, queue=queue,
                   mode=intel_config.proxy_mode_label())
