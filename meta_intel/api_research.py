"""Structured research API: research jobs, discovery, competitors and reports.

Every route is read-only except the documented POST actions. Responses share one
shape: ``{"ok": true, "items": [...], "total": n, "limit": l, "offset": o}``.
Secrets (proxy password, tokens) never appear in a response.
"""
from __future__ import annotations

from flask import Blueprint, Response, jsonify, render_template, request

from meta_intel import competitors, config as intel_config, discovery, jobs as job_store
from meta_intel import reliability, reports, store, verify
from meta_intel.api_v1 import _client, _guard, _payload, harvest_limiter, verification_limiter

research_bp = Blueprint("research", __name__)


def _int_arg(name: str, default: int, low: int = 0, high: int = 1_000_000) -> int:
    try:
        value = int(request.args.get(name, default))
    except (TypeError, ValueError):
        return default
    return max(low, min(high, value))


def _page(items, total: int, limit: int, offset: int, **extra):
    payload = {"ok": True, "items": items, "total": int(total), "limit": limit, "offset": offset}
    payload.update(extra)
    return jsonify(payload)


def _filters() -> dict:
    args = request.args
    return {
        "q": (args.get("q") or args.get("advertiser") or "").strip()[:160],
        "country": (args.get("country") or "").strip()[:2],
        "status": args.get("status") or "all",
        "lifecycle": args.get("lifecycle") or "all",
        "domain": (args.get("domain") or "").strip()[:120],
        "source": args.get("source") or "all",
        "date_from": args.get("date_from") or "",
        "date_to": args.get("date_to") or "",
        "sort": args.get("sort") or "ads",
    }


def _report_links(execution_id: str) -> dict:
    if not execution_id:
        return {}
    base = f"/api/reports/{execution_id}/export"
    return {"view": f"/reports/{execution_id}", "html": f"{base}?format=html",
            "csv": f"{base}?format=csv", "json": f"{base}?format=json"}


def _throughput() -> dict:
    from meta_intel import discovery as discovery_api

    return discovery_api.throughput()


def _stage_two(job: dict, execution_id: str) -> dict:
    """Live Stage 2 progress for a discovery or verification job."""
    params = job.get("params") if isinstance(job.get("params"), dict) else {}
    discovery_job = str(params.get("discovery_job_id") or "")
    if not discovery_job and str(job.get("kind") or "") == "discovery":
        discovery_job = str(job.get("id") or "")
    chosen = None
    if str(job.get("kind") or "") == "queue_verify":
        chosen = job
    elif execution_id or discovery_job:
        rows = job_store.list_jobs(kind="queue_verify", limit=60)["jobs"]
        for row in rows:
            row_params = row.get("params") if isinstance(row.get("params"), dict) else {}
            if ((execution_id and row_params.get("execution_id") == execution_id) or
                    (discovery_job and row_params.get("discovery_job_id") == discovery_job)):
                chosen = row
                break
    if not chosen:
        return {"status": "not_started", "done": 0, "total": 0,
                "label": "Stage 2: waiting for Stage 1 to finish"}
    total = int(chosen.get("progress_total") or 0)
    done = int(chosen.get("progress_done") or 0)
    status = str(chosen.get("status") or "queued")
    deferred = max(0, total - done) if status in ("completed", "failed") else 0
    if status not in ("completed", "failed", "cancelled"):
        label = f"Stage 2: Verifying {done} / {total} ads against Meta..."
    else:
        label = f"Stage 2 {status}: {done} / {total} ads checked against Meta"
        if deferred:
            label += f" · {deferred} deferred and queued"
    return {"job_id": chosen.get("id"), "status": status, "done": done, "total": total,
            "deferred": deferred,
            "running": status in ("running", "queued"), "label": label,
            "verified": int(chosen.get("records_verified") or 0),
            "failed": int(chosen.get("verification_failed") or 0),
            "message": chosen.get("message") or ""}


def _execution_payload(job: dict) -> dict:
    job = dict(job)
    params = job.get("params") if isinstance(job.get("params"), dict) else {}
    job["execution_id"] = params.get("execution_id") or ""
    if job["execution_id"]:
        job["report_url"] = f"/reports/{job['execution_id']}"
        job["report_links"] = _report_links(job["execution_id"])
    job["stage2"] = _stage_two(job, job["execution_id"])
    return job


# ---------------------------------------------------------------- research
@research_bp.post("/api/research/start")
def research_start():
    denied = _guard()
    if denied:
        return denied
    if not harvest_limiter.allow(_client()):
        return jsonify(ok=False, error="Too many discovery requests. Wait a minute and try again."), 429
    job_id, error = discovery.service().start_discovery(_payload())
    if error:
        return jsonify(ok=False, error=error), 409 if "already running" in error else 400
    job = _execution_payload(job_store.get(job_id) or {})
    return jsonify(ok=True, job_id=job_id, job=job, execution_id=job.get("execution_id"),
                   report_url=job.get("report_url")), 202


@research_bp.post("/api/research/jobs/<job_id>/resume")
def research_resume(job_id: str):
    """Resume a multi-target discovery run from its saved checkpoint."""
    denied = _guard()
    if denied:
        return denied
    job = job_store.get(job_id)
    if not job:
        return jsonify(ok=False, error="Job not found."), 404
    if str(job.get("kind") or "") != "discovery":
        return jsonify(ok=False, error="Only a discovery job has a resume checkpoint."), 400
    params = dict(job.get("params") or {})
    params["resume"] = True
    params["completed_targets"] = params.get("completed_targets") or []
    new_job, error = discovery.service().start_discovery(params)
    if error:
        return jsonify(ok=False, error=error), 409 if "already running" in error else 400
    data = _execution_payload(job_store.get(new_job) or {})
    return jsonify(ok=True, job_id=new_job, execution_id=data.get("execution_id"),
                   report_url=data.get("report_url"), resumed_from=job_id), 202


@research_bp.get("/api/research/jobs")
def research_jobs():
    limit = _int_arg("limit", 25, 1, 200)
    offset = _int_arg("offset", 0, 0)
    data = job_store.list_jobs(kind=(request.args.get("kind") or ""), status=(request.args.get("status") or ""),
                               limit=limit, offset=offset)
    items = [_execution_payload(job) for job in data["jobs"]]
    return _page(items, data["total"], limit, offset, summary=data.get("summary", {}))


@research_bp.get("/api/research/jobs/<job_id>")
def research_job(job_id: str):
    job = job_store.get(job_id)
    if not job:
        return jsonify(ok=False, error="Job not found."), 404
    data = _execution_payload(job)
    execution_id = data.get("execution_id") or ""
    data["execution"] = reports.get_execution(execution_id) if execution_id else None
    return jsonify(ok=True, job=data, execution_id=execution_id)


@research_bp.post("/api/research/jobs/<job_id>/cancel")
def research_cancel(job_id: str):
    denied = _guard()
    if denied:
        return denied
    job = job_store.get(job_id)
    if not job:
        return jsonify(ok=False, error="Job not found."), 404
    state = discovery.service().state()
    stage = ""
    if state.get("discovery_job") == job_id:
        discovery.service().stop("discovery")
        stage = "discovery"
    elif state.get("verification_job") == job_id:
        discovery.service().stop("verification")
        stage = "verification"
    if not stage:
        return jsonify(ok=False, error="That job is not running."), 409
    return jsonify(ok=True, job_id=job_id, status="cancelling", stage=stage)


# ---------------------------------------------------------------- records
@research_bp.get("/api/discovery/ads")
def discovery_ads():
    limit = _int_arg("limit", 24, 1, 200)
    offset = _int_arg("offset", 0, 0)
    filters = {**_filters(), "source": request.args.get("source") or "all",
               "ids": request.args.get("ids") or "", "window": request.args.get("window") or "all",
               "limit": limit, "offset": offset}
    data = discovery.list_candidates(filters)
    return _page(data["candidates"], data["total"], limit, offset, facets=data["facets"])


@research_bp.get("/api/verification/queue")
def verification_queue():
    limit = _int_arg("limit", 24, 1, 200)
    offset = _int_arg("offset", 0, 0)
    data = discovery.queue_list(tab=request.args.get("tab") or "pending", limit=limit, offset=offset,
                                q=(request.args.get("q") or "").strip()[:160])
    return _page(data["rows"], data["total"], limit, offset, counts=data["counts"],
                 summary=discovery.queue_counts())


@research_bp.post("/api/verification/retry")
def verification_retry():
    denied = _guard()
    if denied:
        return denied
    if not verification_limiter.allow(_client()):
        return jsonify(ok=False, error="Too many verification requests. Wait a minute and try again."), 429
    payload = _payload()
    scope = str(payload.get("scope") or "failed").lower()
    ids = payload.get("ids") or payload.get("candidate_ids") or []
    if isinstance(ids, str):
        ids = [item for item in ids.replace(",", " ").split() if item]
    ids = [str(item).strip() for item in ids if str(item).strip()][:50] if isinstance(ids, (list, tuple)) else []
    if not ids:
        tab = "failed" if scope == "failed" else "pending"
        rows = discovery.queue_list(tab=tab, limit=25)["rows"]
        ids = [row["id"] for row in rows]
    if not ids:
        return jsonify(ok=False, error="Nothing in that queue state to retry."), 400
    job_id, error = discovery.service().start_queue_verification(ids=ids, limit=len(ids))
    if error:
        return jsonify(ok=False, error=error), 409 if "already running" in error else 400
    return jsonify(ok=True, job_id=job_id, selected=len(ids)), 202


# ---------------------------------------------------------------- competitors
@research_bp.get("/api/competitors")
def competitor_list():
    limit = _int_arg("limit", 25, 1, 100)
    offset = _int_arg("offset", 0, 0)
    data = competitors.list_competitors({**_filters(), "limit": limit, "offset": offset})
    for item in data["competitors"]:
        item.pop("ads", None)
    return _page(data["competitors"], data["total"], limit, offset,
                 countries=data.get("countries", []), totals=competitors.totals())


@research_bp.get("/api/competitors/<path:competitor_key>")
def competitor_one(competitor_key: str):
    data = competitors.competitor_detail(competitor_key[:200])
    if not data:
        return jsonify(ok=False, error="Competitor not found."), 404
    return jsonify(ok=True, competitor=data)


# ---------------------------------------------------------------- reports
@research_bp.get("/api/reports")
def report_list():
    limit = _int_arg("limit", 25, 1, 100)
    offset = _int_arg("offset", 0, 0)
    data = reports.list_executions(limit=limit, offset=offset)
    return _page(data["executions"], data["total"], limit, offset)


@research_bp.get("/api/reports/<execution_id>")
def report_one(execution_id: str):
    snapshot = reports.snapshot_filtered(execution_id, _filters())
    if not snapshot:
        return jsonify(ok=False, error="Report not found."), 404
    metrics = snapshot.get("metrics") or {}
    return jsonify(ok=True, execution=metrics.get("execution"), report_status=metrics.get("report_status"),
                   generated_at=snapshot.get("generated_at"),
                   metrics={item["key"]: item["value"] for item in metrics.get("metrics", [])},
                   metric_lines=metrics.get("metrics", []),
                   totals=snapshot.get("filtered_totals"),
                   lifecycle=snapshot.get("lifecycle"),
                   competitors=snapshot.get("filtered"))


@research_bp.post("/api/reports/<execution_id>/verify")
def report_verify(execution_id: str):
    """Re-run Stage 2 for an execution's unverified candidates."""
    denied = _guard()
    if denied:
        return denied
    execution = reports.get_execution(execution_id)
    if not execution:
        return jsonify(ok=False, error="Report not found."), 404
    ids = discovery.unverified_ids(discovery.candidate_ids_for_job(
        str(execution.get("discovery_job_id") or "")))
    if not ids:
        return jsonify(ok=False, error="Every candidate of this execution is already verified."), 400
    job_id, error = discovery.service().start_queue_verification(
        ids=ids, limit=len(ids), execution_id=execution_id,
        discovery_job_id=str(execution.get("discovery_job_id") or ""))
    if error:
        return jsonify(ok=False, error=error), 409 if "already running" in error else 400
    return jsonify(ok=True, job_id=job_id, selected=len(ids),
                   report_url=f"/reports/{execution_id}"), 202


@research_bp.get("/api/reports/<execution_id>/export")
def report_export(execution_id: str):
    fmt = (request.args.get("format") or "csv").strip().lower()
    filters = _filters()
    execution = reports.get_execution(execution_id)
    if not execution:
        return jsonify(ok=False, error="Report not found."), 404
    if fmt == "html":
        snapshot = reports.snapshot_filtered(execution_id, filters)
        if snapshot is None:
            return jsonify(ok=False, error="Report not found."), 404
        html = reports.export_html(execution_id, filters, verified_only=True)
        reports.record_export(execution_id, "html",
                              int((snapshot.get("filtered_totals") or {}).get("verified") or 0))
        return Response(html, mimetype="text/html", headers={
            "Content-Disposition": f"attachment; filename={reports.export_filename(execution_id, 'html')}"})
    if fmt == "json":
        body = reports.export_json(execution_id, filters, verified_only=True)
        payload = __import__("json").loads(body)
        if not payload.get("ok", True):
            return jsonify(ok=False, error="Report not found."), 404
        reports.record_export(execution_id, "json", int(payload.get("total") or 0))
        return Response(body, mimetype="application/json", headers={
            "Content-Disposition": f"attachment; filename={reports.export_filename(execution_id, 'json')}"})
    if fmt != "csv":
        return jsonify(ok=False, error="Use format=csv, json or html."), 400
    body = reports.export_csv(execution_id, filters, verified_only=True)
    reports.record_export(execution_id, "csv", max(0, body.count("\n") - 1))
    return Response(body, mimetype="text/csv; charset=utf-8", headers={
        "Content-Disposition": f"attachment; filename={reports.export_filename(execution_id, 'csv')}"})


# ---------------------------------------------------------------- providers / health
@research_bp.get("/api/providers")
def provider_list():
    data = discovery.providers()
    return jsonify(ok=True, items=data["providers"], total=len(data["providers"]),
                   backend=data["backend"], ai=data["ai"])


@research_bp.get("/api/providers/health")
def provider_health():
    return jsonify(ok=True, items=reliability.provider_health(), proxy=reliability.proxy_status())


@research_bp.post("/api/providers/proxy-test")
def proxy_test():
    denied = _guard()
    if denied:
        return denied
    if not harvest_limiter.allow(_client()):
        return jsonify(ok=False, error="Too many proxy checks. Wait a minute and try again."), 429
    result = reliability.test_proxy()
    return jsonify(ok=bool(result.get("ok")), result=result,
                   error="" if result.get("ok") else result.get("reason") or result.get("error") or "Proxy check failed.")


@research_bp.get("/api/system/health")
def system_health():
    counts = store.stats()
    queue = discovery.queue_counts()
    with store.session() as conn:
        discovered = int(conn.execute("SELECT COUNT(*) FROM discovered_ads").fetchone()[0] or 0)
        executions = int(conn.execute("SELECT COUNT(*) FROM research_executions").fetchone()[0] or 0)
        snapshots = int(conn.execute("SELECT COUNT(*) FROM report_snapshots").fetchone()[0] or 0)
        last_event = conn.execute("SELECT at, kind, message FROM system_events ORDER BY id DESC LIMIT 1").fetchone()
    return jsonify(ok=True, database=str(intel_config.DB_PATH), meta_ads=counts["total"],
                   verified=counts["verified"], discovered=discovered, queue=queue,
                   executions=executions, snapshots=snapshots,
                   workflow=discovery.providers()["backend"],
                   running=bool(discovery.service().state().get("discovery_running")),
                   discovery=discovery.service().state(),
                   proxy=reliability.proxy_status(),
                   throughput=_throughput(),
                   providers=reliability.provider_health(),
                   last_event=dict(last_event) if last_event else None,
                   mode=intel_config.proxy_mode_label())
