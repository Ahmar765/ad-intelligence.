"""Ad Intelligence — Meta Advertising Intelligence Platform.

Two capabilities, one focused product: collect advertisements from Meta's own
Ad Library, then verify those advertisements directly against Meta. Flask serves
the shell and the JSON API; SQLite (``data/meta_ad_intel.db``) holds every ad,
observation, job and verification record. No third-party ad-spy provider, no paid
API, no Facebook login.

Start:  python app.py     then open  http://127.0.0.1:3000/
"""
from __future__ import annotations

import hmac
import os
from pathlib import Path
from urllib.parse import urlencode

from flask import Flask, Response, abort, jsonify, render_template, request
from werkzeug.middleware.proxy_fix import ProxyFix

from meta_intel import config as intel_config
from meta_intel import competitors as competitor_engine
from meta_intel import discovery as discovery_api
from meta_intel import exporter, intel, jobs as job_store, reliability, reports as report_engine
from meta_intel import schema_multi, store
from meta_intel.api_research import research_bp
from meta_intel.api_v1 import intel_bp
from meta_intel.config import DIRECT_STATUS, ENDED_STATUS, SOURCE_LABEL
from meta_intel.service import manager, start_continuous_verifier
from meta_intel import security

APP_DIR = Path(__file__).resolve().parent
app = Flask(__name__, template_folder=str(APP_DIR / "templates"), static_folder=str(APP_DIR / "static"))
if os.environ.get("RAILWAY_ENVIRONMENT_ID"):
    # Railway terminates HTTPS at its edge proxy.
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)
app.register_blueprint(intel_bp)
app.register_blueprint(research_bp)
app.config["MAX_CONTENT_LENGTH"] = 512 * 1024
app.config["JSON_SORT_KEYS"] = False


@app.after_request
def _security_headers(response):
    if not request.cookies.get("csrf_token"):
        response.set_cookie("csrf_token", security.generate_csrf_token(), samesite="Lax",
                            secure=request.is_secure, max_age=14 * 24 * 3600)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    response.headers.setdefault("X-Robots-Tag", "noindex, nofollow")
    return response


store.init_db()
intel.init_intel_db()
schema_multi.init_multi_db()
report_engine.backfill_legacy()
job_store.mark_interrupted()
discovery_api.service().recover()


# ---------------------------------------------------------------- optional login
@app.before_request
def _auth():
    if request.endpoint == "health" and request.method in ("GET", "HEAD"):
        return None
    password = os.environ.get("META_INTEL_PASSWORD", "") or os.environ.get("WEB_PASSWORD", "")
    if not password:
        host = (os.environ.get("META_INTEL_HOST") or "127.0.0.1").strip().lower()
        if request.endpoint != "health" and host not in ("127.0.0.1", "localhost", "::1"):
            return Response("Set a strong META_INTEL_PASSWORD before exposing this service.", 503)
        return None
    given = request.authorization
    if given and hmac.compare_digest(str(given.password or ""), password):
        if request.method not in ("GET", "HEAD", "OPTIONS") and not security.validate_csrf(request):
            return jsonify(ok=False, error="CSRF validation failed."), 403
        return None
    return Response("Login required", 401, {"WWW-Authenticate": 'Basic realm="Meta Intel"'})


@app.context_processor
def _shell():
    stats = store.stats()
    return {
        "stats": stats,
        "source": SOURCE_LABEL,
        "mode": intel_config.proxy_mode_label(),
        "proxy_enabled": bool(intel_config.proxy_urls()),
        "auto_verify": intel_config.AUTO_VERIFY,
        "verify_interval": intel_config.VERIFY_INTERVAL_MINUTES,
        "active_nav": "",
        "page_kicker": "META AD INTELLIGENCE",
        "page_heading": "Dashboard",
        "running": bool(manager().running()),
        "discovery_state": discovery_api.service().state(),
        "queue_counts": discovery_api.queue_counts(),
    }


def _int(value, default=0, low=0, high=10_000_000):
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, number))


def _filters_from_request():
    return {
        "country": (request.args.get("country") or "").strip().upper(),
        "min_days": _int(request.args.get("days"), 0, 0, 3650),
        "max_days": _int(request.args.get("max_days"), 0, 0, 3650),
        "q": (request.args.get("q") or "").strip()[:120],
        "status": (request.args.get("status") or "all").strip().lower(),
        "page_id": (request.args.get("page_id") or "").strip(),
        "shopify_only": (request.args.get("shopify") or "").strip().lower() in ("1", "true", "yes", "on"),
    }


def _page_context(**extra):
    context = {
        "active_nav": "dashboard",
        "page_kicker": "META AD INTELLIGENCE",
        "page_heading": "Dashboard",
    }
    context.update(extra)
    return context


# ---------------------------------------------------------------- pages
@app.route("/")
@app.route("/dashboard")
def dashboard_page():
    data = intel.dashboard(days=_int(request.args.get("days"), 30, 7, 180))
    data.update(discovery_api.dashboard_extra())
    data.pop("workflow", None)
    data.pop("throughput", None)
    data.pop("providers", None)
    data["competitor_totals"] = competitor_engine.totals()
    recent_reports = report_engine.list_executions(limit=3)
    data["executions"] = recent_reports["total"]
    return render_template(
        "dashboard.html",
        **_page_context(
            initial=data,
            recent_reports=recent_reports["executions"],
            active_nav="dashboard",
            page_kicker="OVERVIEW",
            page_heading="Dashboard",
            page_title="Dashboard",
        ),
    )


@app.route("/admin")
def admin_page():
    """Hidden technical area. Not linked from the client navigation."""
    data = discovery_api.providers()
    history = __import__("meta_intel.verify", fromlist=["history"]).history(limit=1)
    return render_template(
        "admin.html",
        **_page_context(
            providers=data["providers"],
            backend=data["backend"],
            ai=data["ai"],
            health=reliability.provider_health(),
            queue=discovery_api.queue_counts(),
            proxy=intel_config.proxy_public(),
            mode=intel_config.proxy_mode_label(),
            auto_verify=intel_config.AUTO_VERIFY,
            verify_interval=intel_config.VERIFY_INTERVAL_MINUTES,
            verify_counts=history["counts"],
            database=str(intel_config.DB_PATH),
            active_nav="admin",
            page_kicker="ADMINISTRATOR",
            page_heading="Admin",
            page_title="Admin",
        ),
    )


@app.route("/ad-vault")
def ad_vault():
    filters = {
        "q": (request.args.get("q") or "").strip()[:160],
        "countries": request.args.get("countries") or "",
        "window": request.args.get("window") or "all",
        "status": request.args.get("status") or "all",
        "verification": request.args.get("verification") or "all",
        "format": request.args.get("format") or "all",
        "sort": request.args.get("sort") or "newest",
        "limit": _int(request.args.get("limit"), 24, 1, 96),
    }
    page = discovery_api.verified_library(filters)
    verified_total = page["total"]
    page["facets"]["verification"] = {"DIRECT_META_VERIFIED": verified_total}
    return render_template(
        "ad_vault.html",
        **_page_context(
            initial=page,
            initial_filters=filters,
            active_nav="verified",
            page_kicker="VERIFIED AD LIBRARY",
            page_heading="Verified Ad Library",
            page_title="Verified Ad Library",
            verified_total=verified_total,
            today=__import__("datetime").date.today().isoformat(),
        ),
    )


@app.route("/ad-vault/<ad_id>")
def ad_detail_page(ad_id):
    ad = intel.ad_detail(ad_id)
    if not ad:
        abort(404)
    return render_template(
        "ad_detail.html",
        **_page_context(
            ad=ad,
            active_nav="library",
            page_kicker="AD LIBRARY / DETAIL",
            page_heading=ad["page_name"] or "Advertisement",
            page_title=ad["ad_archive_id"],
        ),
    )


@app.route("/research")
def research_page():
    return discover_page()


@app.route("/discover")
def discover_page():
    providers = discovery_api.providers()
    recent = job_store.list_jobs(kind="discovery", limit=6)
    return render_template(
        "discover.html",
        **_page_context(
            settings=intel.get_settings(),
            providers=providers["providers"],
            workflow_backend=providers["backend"],
            ai=providers["ai"],
            recent=recent["jobs"],
            live=discovery_api.service().state(),
            active_nav="discover",
            page_kicker="NEW RESEARCH",
            page_heading="New Research",
            page_title="New Research",
        ),
    )


@app.route("/inbox")
def inbox_page():
    filters = {
        "q": (request.args.get("q") or "").strip()[:160],
        "source": request.args.get("source") or "all",
        "status": request.args.get("status") or "all",
        "country": request.args.get("country") or "",
        "window": request.args.get("window") or "all",
        "sort": request.args.get("sort") or "newest",
        "limit": _int(request.args.get("limit"), 24, 1, 96),
        "offset": _int(request.args.get("offset"), 0, 0, 100000),
    }
    page = discovery_api.list_candidates(filters)
    return render_template(
        "inbox.html",
        **_page_context(
            candidates=page["candidates"],
            total=page["total"],
            facets=page["facets"],
            filters=filters,
            active_nav="inbox",
            page_kicker="STAGE 1 / INBOX",
            page_heading="Discovery Inbox",
            page_title="Discovery Inbox",
        ),
    )


@app.route("/queue")
def queue_page():
    tab = (request.args.get("tab") or "pending").strip().lower()
    q = (request.args.get("q") or "").strip()[:160]
    page = discovery_api.queue_list(tab=tab, limit=24, offset=_int(request.args.get("offset"), 0, 0, 100000), q=q)
    return render_template(
        "queue.html",
        **_page_context(
            rows=page["rows"],
            total=page["total"],
            counts=page["counts"],
            summary=discovery_api.queue_counts(),
            tab=tab,
            q=q,
            active_nav="queue",
            page_kicker="STAGE 2 / VERIFICATION",
            page_heading="Verification Queue",
            page_title="Verification Queue",
        ),
    )


@app.route("/discovery/<candidate_id>")
def discovery_detail_page(candidate_id):
    candidate = discovery_api.candidate_detail(candidate_id)
    if not candidate:
        abort(404)
    return render_template(
        "discovery_detail.html",
        **_page_context(
            candidate=candidate,
            active_nav="inbox",
            page_kicker="DISCOVERY / DETAIL",
            page_heading=candidate.get("advertiser") or "Candidate",
            page_title=candidate.get("source_ad_id") or candidate.get("id"),
        ),
    )


@app.route("/harvest")
def harvest_page():
    recent = job_store.list_jobs(kind="harvest", limit=6)
    running = manager().state()
    return render_template(
        "harvest.html",
        **_page_context(
            settings=intel.get_settings(),
            recent=recent,
            live=running,
            active_nav="harvest",
            page_kicker="COLLECTION",
            page_heading="Harvest",
            page_title="Harvest",
        ),
    )


@app.route("/verification")
def verification_page():
    state = (request.args.get("tab") or "all").strip().lower()
    filters = {
        "verification": state if state != "all" else "all",
        "sort": "last_seen",
        "limit": 24,
    }
    page = intel.search_ads(filters)
    history = __import__("meta_intel.verify", fromlist=["history"]).history(state=state, limit=12)
    return render_template(
        "verification.html",
        **_page_context(
            ads=page["ads"],
            total=page["total"],
            facets=page["facets"],
            records=history["records"],
            counts=history["counts"],
            pending=history["pending"],
            tab=state,
            active_nav="verification",
            page_kicker="PROOF",
            page_heading="Verification",
            page_title="Verification",
        ),
    )


@app.route("/history")
def history_page():
    kind = (request.args.get("kind") or "all").strip().lower()
    status = (request.args.get("status") or "all").strip().lower()
    page = job_store.list_jobs(kind=kind, status=status,
                               date_from=(request.args.get("from") or ""),
                               date_to=(request.args.get("to") or ""),
                               country=(request.args.get("country") or ""),
                               limit=_int(request.args.get("limit"), 40, 1, 100))
    return render_template(
        "history.html",
        **_page_context(
            jobs=page["jobs"],
            total=page["total"],
            summary=page["summary"],
            kind=kind,
            status=status,
            country=(request.args.get("country") or ""),
            date_from=(request.args.get("from") or ""),
            date_to=(request.args.get("to") or ""),
            active_nav="history",
            page_kicker="OPERATIONS",
            page_heading="History",
            page_title="History",
        ),
    )


@app.route("/settings")
def settings_page():
    data = intel.get_settings()
    history = __import__("meta_intel.verify", fromlist=["history"]).history(limit=1)
    return render_template(
        "settings.html",
        **_page_context(
            config=data,
            verify_counts=history["counts"],
            database=str(intel_config.DB_PATH),
            password_set=bool(os.environ.get("META_INTEL_PASSWORD") or os.environ.get("WEB_PASSWORD")),
            delay_min=intel_config.DELAY_MIN,
            delay_max=intel_config.DELAY_MAX,
            verify_max_age=intel_config.VERIFY_MAX_AGE_HOURS,
            proxy_count=len(intel_config.proxy_urls()),
            providers=discovery_api.providers()["providers"],
            workflow_backend=discovery_api.providers()["backend"],
            ai_status=discovery_api.providers()["ai"],
            queue_summary=discovery_api.queue_counts(),
            active_nav="settings",
            page_kicker="SYSTEM",
            page_heading="Settings",
            page_title="Settings",
        ),
    )


@app.route("/competitors")
def competitors_page():
    filters = {
        "q": (request.args.get("q") or "").strip()[:160],
        "country": (request.args.get("country") or "").strip().upper()[:2],
        "status": request.args.get("status") or "all",
        "sort": request.args.get("sort") or "scaling",
        "limit": _int(request.args.get("limit"), 25, 5, 100),
        "offset": _int(request.args.get("offset"), 0, 0, 100000),
    }
    page = competitor_engine.list_competitors(filters)
    totals = competitor_engine.totals()
    return render_template(
        "competitors.html",
        **_page_context(
            data=page,
            totals=totals,
            total=page["total"],
            filters=filters,
            active_nav="competitors",
            page_kicker="COMPETITOR INTELLIGENCE",
            page_heading="Competitors",
            page_title="Competitors",
        ),
    )


@app.route("/competitors/<path:competitor_key>")
def competitor_page(competitor_key):
    competitor = competitor_engine.competitor_detail(str(competitor_key)[:200])
    if not competitor:
        abort(404)
    return render_template(
        "competitor_detail.html",
        **_page_context(
            competitor=competitor,
            active_nav="competitors",
            page_kicker="COMPETITOR / DETAIL",
            page_heading=competitor["advertiser"] or "Competitor",
            page_title=competitor["advertiser"] or "Competitor",
        ),
    )


@app.route("/reports")
def reports_page():
    limit = _int(request.args.get("limit"), 25, 5, 100)
    offset = _int(request.args.get("offset"), 0, 0, 100000)
    data = report_engine.list_executions(limit=limit, offset=offset)
    comparison = None
    raw_compare = (request.args.get("compare") or "").strip()
    parts = [part.strip() for part in raw_compare.split(",") if part.strip()]
    if len(parts) == 2:
        comparison = report_engine.compare(parts[0], parts[1])
    return render_template(
        "reports.html",
        **_page_context(
            executions=data["executions"],
            total=data["total"],
            limit=limit,
            offset=offset,
            comparison=comparison,
            active_nav="reports",
            page_kicker="RESEARCH REPORTS",
            page_heading="Reports",
            page_title="Reports",
        ),
    )


def _report_filters():
    return {
        "q": (request.args.get("q") or "").strip()[:160],
        "country": (request.args.get("country") or "").strip().upper()[:2],
        "status": request.args.get("status") or "all",
        "lifecycle": request.args.get("lifecycle") or "all",
        "domain": (request.args.get("domain") or "").strip()[:120],
        "date_from": request.args.get("date_from") or "",
        "date_to": request.args.get("date_to") or "",
    }


@app.route("/reports/competitors_week_<week>.html")
def weekly_report(week):
    execution = report_engine.latest_execution_for(week)
    if not execution:
        abort(404)
    return report_page(execution["id"])


@app.route("/reports/<execution_id>")
def report_page(execution_id):
    filters = _report_filters()
    snapshot = report_engine.snapshot_filtered(execution_id, filters)
    execution = report_engine.get_execution(execution_id)
    if not snapshot or not execution:
        abort(404)
    previous = None
    for item in report_engine.list_executions(limit=50)["executions"]:
        if item["id"] == execution_id:
            break
        previous = item
    comparison = report_engine.compare(previous["id"], execution_id) if previous else None
    query_suffix = urlencode({key: value for key, value in filters.items()
                              if value not in ("", "all", None)})
    return render_template(
        "report.html",
        **_page_context(
            snapshot=snapshot,
            execution=execution,
            metrics=snapshot["metrics"],
            filters=filters,
            comparison=comparison,
            prev_execution=previous,
            query_suffix=query_suffix,
            download=False,
            active_nav="reports",
            page_kicker="REPORT / " + execution_id,
            page_heading="Competitor report",
            page_title=execution_id,
        ),
    )


@app.route("/sources")
def sources_page():
    data = discovery_api.providers()
    return render_template(
        "sources.html",
        **_page_context(
            providers=data["providers"],
            backend=data["backend"],
            ai=data["ai"],
            health=reliability.provider_health(),
            proxy=reliability.proxy_status(),
            queue=discovery_api.queue_counts(),
            throughput=discovery_api.throughput(),
            active_nav="sources",
            page_kicker="DATA SOURCES",
            page_heading="Sources",
            page_title="Sources",
        ),
    )


@app.errorhandler(404)
def not_found(_error):
    return render_template("not_found.html", **_page_context(
        active_nav="library", page_kicker="NOT FOUND", page_heading="Not found",
        page_title="Not found")), 404


# ---------------------------------------------------------------- legacy API (kept compatible)
@app.route("/api/meta-intel/stats")
def api_stats():
    stats = store.stats()
    stats["running"] = manager().running()
    stats["mode"] = intel_config.proxy_mode_label()
    stats["auto_verify"] = intel_config.AUTO_VERIFY
    return jsonify(stats)


@app.route("/api/meta-intel/ads")
def api_ads():
    filters = _filters_from_request()
    limit = _int(request.args.get("limit"), 48, 1, 200)
    offset = _int(request.args.get("offset"), 0, 0, 1_000_000)
    sort = (request.args.get("sort") or "score").strip().lower()
    payload = store.query_ads(**filters, sort=sort, limit=limit, offset=offset)
    payload["source"] = SOURCE_LABEL
    return jsonify(payload)


@app.route("/api/meta-intel/brands")
def api_brands():
    filters = _filters_from_request()
    limit = _int(request.args.get("limit"), 50, 1, 200)
    payload = store.brand_groups(country=filters["country"], min_days=filters["min_days"],
                                 q=filters["q"], limit=limit,
                                 shopify_only=filters["shopify_only"])
    from meta_intel.scoring import brand_scale_score

    for brand in payload["brands"]:
        brand["scale_score"] = brand_scale_score(brand)
    return jsonify(payload)


@app.route("/api/meta-intel/products")
def api_products():
    filters = _filters_from_request()
    return jsonify(store.product_groups(country=filters["country"], min_days=filters["min_days"],
                                       q=filters["q"], shopify_only=filters["shopify_only"]))


@app.route("/api/meta-intel/stores")
def api_stores():
    filters = _filters_from_request()
    return jsonify(store.storefront_groups(country=filters["country"], min_days=filters["min_days"],
                                           q=filters["q"], shopify_only=filters["shopify_only"]))


@app.route("/api/meta-intel/evidence")
def api_evidence():
    filters = _filters_from_request()
    return jsonify(store.evidence_rows(country=filters["country"], min_days=filters["min_days"],
                                       q=filters["q"], shopify_only=filters["shopify_only"]))


@app.route("/api/meta-intel/job")
def api_job():
    return jsonify(manager().state())


@app.route("/api/meta-intel/harvest", methods=["POST"])
def api_harvest():
    payload = request.get_json(silent=True) or request.form.to_dict() or {}
    job_id, error = manager().start_harvest(payload)
    if error:
        return jsonify(ok=False, error=error), 400
    return jsonify(ok=True, job_id=job_id)


@app.route("/api/meta-intel/verify", methods=["POST"])
def api_verify():
    payload = request.get_json(silent=True) or request.form.to_dict() or {}
    job_id, error = manager().start_verification(payload)
    if error:
        return jsonify(ok=False, error=error), 409
    return jsonify(ok=True, job_id=job_id)


@app.route("/api/meta-intel/verify-now", methods=["POST"])
def api_verify_now():
    """Synchronous single-ad proof check, used by the card's Verify action."""
    from meta_intel import verify as verify_service

    payload = request.get_json(silent=True) or request.form.to_dict() or {}
    ad_id = "".join(ch for ch in str(payload.get("ad_archive_id") or "") if ch.isdigit())
    if not ad_id:
        return jsonify(ok=False, error="An ad_archive_id is required."), 400
    ad = store.get_ad(ad_id)
    if not ad:
        return jsonify(ok=False, error="That ad is not stored in this workspace."), 404
    job_id = job_store.create("verify", {"ad_archive_id": ad_id, "scope": "single"})
    result = verify_service.verify_ads([ad_id], job_id=job_id, log=lambda text: job_store.log(job_id, text))
    counts = result["counts"]
    job_store.finish(job_id, "finished",
                     message=f"Checked {ad_id}: {counts['confirmed']} confirmed, "
                             f"{counts['unavailable']} unavailable.",
                     records_verified=counts["confirmed"] + counts["ended"],
                     verification_failed=counts["failed"] + counts["unavailable"] + counts["not_found"])
    return jsonify(ok=True, updated=bool(counts["confirmed"] or counts["ended"]),
                   result=result["results"][0] if result["results"] else None, ad=intel.ad_detail(ad_id))


@app.route("/api/meta-intel/job/stop", methods=["POST"])
def api_stop():
    return jsonify(ok=manager().stop())


@app.route("/api/meta-intel/export")
def api_export():
    fmt = (request.args.get("format") or "csv").strip().lower()
    filters = _filters_from_request()
    rows = exporter.fetch(**filters)
    if fmt == "json":
        body = exporter.to_json(rows)
        return Response(body, mimetype="application/json",
                        headers={"Content-Disposition": f"attachment; filename={exporter.filename('json')}"})
    body = exporter.to_csv(rows)
    return Response(body, mimetype="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f"attachment; filename={exporter.filename('csv')}"})


@app.route("/api/meta-intel/proof/<ad_archive_id>")
def api_proof(ad_archive_id):
    ad_id = "".join(ch for ch in str(ad_archive_id) if ch.isdigit())
    if not ad_id:
        abort(404)
    rows = [row for row in store.export_ads() if row["ad_archive_id"] == ad_id]
    if not rows:
        abort(404)
    row = rows[0]
    return jsonify(ok=True, ad_archive_id=ad_id, meta_ad_library_url=row["meta_ad_library_url"],
                   verification_status=row["verification_status"], verified_at=row["verified_at"],
                   page_id=row["page_id"], page_name=row["page_name"], source=row["source"])


@app.route("/api/meta-intel/status")
def api_status():
    return jsonify(ok=True, source=SOURCE_LABEL,
                   direct_status=DIRECT_STATUS, ended_status=ENDED_STATUS,
                   mode=intel_config.proxy_mode_label(), running=manager().running(),
                   database=str(intel_config.DB_PATH), ads=store.stats()["total"])


@app.route("/health")
def health():
    return jsonify(ok=True, source=SOURCE_LABEL)


def _port() -> int:
    """An explicit usable port wins; a runtime that exports PORT=0 falls back to 3000."""
    for name in ("META_INTEL_PORT", "PORT"):
        raw = os.environ.get(name)
        if not raw:
            continue
        try:
            value = int(str(raw).strip())
        except ValueError:
            continue
        if 1024 <= value <= 65535:
            return value
    return 3000


if __name__ == "__main__":
    host = os.environ.get("META_INTEL_HOST", "127.0.0.1")
    port = _port()
    start_continuous_verifier()
    print(f"\n  Ad Intelligence — Meta Advertising Intelligence Platform\n"
          f"  App: http://localhost:{port}/   Library: http://localhost:{port}/ad-vault\n"
          f"  Database: {intel_config.DB_PATH}\n"
          f"  Mode: {intel_config.proxy_mode_label()}\n", flush=True)
    try:
        import waitress

        # Railway terminates HTTPS before Waitress, which clears proxy headers.
        # Set the external scheme here so origin checks and Secure cookies agree.
        waitress.serve(app, host=host, port=port, threads=8,
                       url_scheme="https" if os.environ.get("RAILWAY_ENVIRONMENT_ID") else "http")
    except ImportError:
        app.run(host=host, port=port, threaded=True)
