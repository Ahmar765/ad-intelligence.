"""LangGraph workflows for discovery and Meta verification.

The graphs are real LangGraph ``StateGraph`` objects with typed state,
conditional edges, a SQLite checkpointer and per-node checkpoint mirroring in
``workflow_checkpoints``. The node functions are deterministic; a language model
is never consulted about a verification decision.

If LangGraph cannot be imported the same node functions run through a small
deterministic executor, so the product still works — the graph library improves
orchestration, it is not a hard runtime requirement for correctness.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Callable, Optional, TypedDict

from . import ai, matching, store
from . import jobs as job_store
from .sources import ConnectorError, SearchRequest, get_connector

try:  # LangGraph is installed in this build; the fallback keeps deployments safe.
    from langgraph.graph import END, START, StateGraph
    from langgraph.checkpoint.sqlite import SqliteSaver

    LANGGRAPH_AVAILABLE = True
except Exception:  # noqa: BLE001 - optional dependency
    END = "__end__"
    START = "__start__"
    StateGraph = None  # type: ignore[assignment]
    SqliteSaver = None  # type: ignore[assignment]
    LANGGRAPH_AVAILABLE = False


# ---------------------------------------------------------------- state
class DiscoveryState(TypedDict, total=False):
    job_id: str
    request: dict
    params: dict
    providers: list[str]
    connector_results: dict
    records: list[dict]
    stats: dict
    errors: list[str]
    stage: str
    message: str


class VerificationState(TypedDict, total=False):
    job_id: str
    candidate_id: str
    candidate: dict
    meta_rows: list[dict]
    match: dict
    identity: list[dict]
    creative: list[dict]
    status: str
    method: str
    response_status: str
    error: str
    note: str
    score: float
    stage: str
    skipped: bool


_SAVER_LOCK = threading.Lock()
_SAVER = None


def _checkpoint_path() -> Path:
    override = os.environ.get("INTEL_CHECKPOINT_DB", "").strip()
    if override:
        return Path(override)
    folder = Path(store.db_path()).parent
    folder.mkdir(parents=True, exist_ok=True)
    return folder / "langgraph_checkpoints.db"


def checkpointer():
    """A process-wide SQLite checkpointer (WAL, cross-thread safe)."""
    global _SAVER
    if not LANGGRAPH_AVAILABLE:
        return None
    with _SAVER_LOCK:
        if _SAVER is None:
            conn = sqlite3.connect(str(_checkpoint_path()), check_same_thread=False)
            conn.execute("PRAGMA journal_mode=WAL")
            saver = SqliteSaver(conn)
            saver.setup()
            _SAVER = saver
    return _SAVER


def backend_name() -> str:
    return "langgraph" if LANGGRAPH_AVAILABLE else "linear-fallback"


def _now() -> str:
    return dt.datetime.now().isoformat(timespec="seconds")


def record_checkpoint(thread_id: str, node: str, state: dict) -> None:
    """Durable, human-readable mirror of the graph's node state."""
    try:
        payload = json.dumps(_jsonable(state), ensure_ascii=False)
    except (TypeError, ValueError):
        payload = "{}"
    try:
        with store.session() as conn:
            seq = int(conn.execute(
                "SELECT COALESCE(MAX(seq), 0) FROM workflow_checkpoints WHERE thread_id=?",
                (thread_id,)).fetchone()[0] or 0) + 1
            conn.execute(
                "INSERT OR REPLACE INTO workflow_checkpoints (thread_id, seq, node, state, created_at) "
                "VALUES (?,?,?,?,?)", (thread_id, seq, node, payload, _now()))
            conn.commit()
    except Exception:
        pass


def checkpoints(thread_id: str, limit: int = 40) -> list[dict]:
    with store.session() as conn:
        rows = conn.execute(
            "SELECT node, state, created_at FROM workflow_checkpoints WHERE thread_id=? "
            "ORDER BY seq DESC LIMIT ?", (thread_id, max(1, int(limit)))).fetchall()
    out = []
    for row in rows:
        try:
            state = json.loads(row["state"])
        except (TypeError, ValueError):
            state = {}
        out.append({"node": row["node"], "state": state, "created_at": row["created_at"]})
    return out


def _jsonable(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value[:200]]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value if not isinstance(value, str) or len(value) < 2000 else value[:2000]
    return str(value)


# ---------------------------------------------------------------- runner
def _run_graph(state_cls, order: list[str], nodes: dict[str, Callable[[dict], dict]],
               routes: dict[str, Callable[[dict], str]], initial: dict,
               thread_id: str, mapping: dict[str, str],
               terminals: tuple[str, ...] = ()) -> dict:
    """Execute one workflow, using LangGraph when available."""
    state: dict = dict(initial)
    state["job_id"] = state.get("job_id") or ""
    if LANGGRAPH_AVAILABLE:
        builder = StateGraph(state_cls)
        for name in order:
            def wrapped(payload, _name=name):
                update = nodes[_name](dict(payload)) or {}
                record_checkpoint(thread_id, _name, {**payload, **update})
                _progress({**payload, **update}, _name)
                return update

            builder.add_node(name, wrapped)
        builder.add_edge(START, order[0])
        for index, name in enumerate(order):
            if name in routes:
                builder.add_conditional_edges(name, routes[name], {**mapping, END: END})
            elif name in terminals:
                builder.add_edge(name, END)
            else:
                nxt = order[index + 1] if index + 1 < len(order) else END
                builder.add_edge(name, END if nxt in terminals else nxt)
        graph = builder.compile(checkpointer=checkpointer())
        config = {"configurable": {"thread_id": thread_id}, "recursion_limit": 40}
        for _event in graph.stream(initial, config, stream_mode="updates"):
            pass
        snapshot = graph.get_state(config)
        final = dict(snapshot.values) if snapshot and snapshot.values else state
        return final

    # Deterministic fallback: same nodes, same conditional routing.
    current = order[0]
    seen: set[str] = set()
    while current not in (None, END, "") and current not in seen:
        seen.add(current)
        update = nodes[current](dict(state)) or {}
        state.update(update)
        record_checkpoint(thread_id, current, state)
        _progress(state, current)
        if current in terminals:
            break
        if current in routes:
            current = routes[current](state)
        else:
            index = order.index(current)
            current = order[index + 1] if index + 1 < len(order) else END
    return state


def _progress(state: dict, node: str) -> None:
    job_id = str(state.get("job_id") or "")
    if job_id:
        try:
            job_store.progress(job_id, current=node)
        except Exception:
            pass


# ---------------------------------------------------------------- discovery
def validate_request(payload: dict) -> tuple[Optional[dict], list[str]]:
    from .discovery import validate_request as validator

    return validator(payload)


def run_discovery(job_id: str, payload: dict,
                  connectors: Optional[dict] = None,
                  creative_lookup: Optional[Callable] = None) -> dict:
    """Stage 1: validate → select providers → collect → normalize → persist → enqueue."""
    from . import discovery

    params, errors = discovery.validate_request(payload)
    failures = list(errors)

    def node_validate(state: dict) -> dict:
        if errors:
            return {"errors": failures, "stage": "invalid"}
        return {"params": params or {}, "request": payload, "stage": "validated"}

    def node_select(state: dict) -> dict:
        chosen = (state.get("params") or {}).get("sources") or []
        available = []
        notes = list(state.get("errors") or [])
        for provider_id in chosen:
            connector = (connectors or {}).get(provider_id) or get_connector(provider_id)
            if connector is None:
                notes.append(f"{provider_id}: unknown provider")
                continue
            if not connector.is_available():
                notes.append(f"{connector.name}: {connector.status_note()}")
                continue
            available.append(provider_id)
        return {"providers": available, "errors": notes, "stage": "providers_selected"}

    def node_collect(state: dict) -> dict:
        provider_ids = list(state.get("providers") or [])
        request_params = state.get("params") or {}
        results: dict = {}
        records: list[dict] = []
        log = lambda text: job_store.log(job_id, text)
        if not provider_ids:
            return {"connector_results": {}, "records": [], "stage": "collected",
                    "errors": [*(state.get("errors") or []), "No selected source is currently available."]}

        checkpoint_lock = threading.Lock()
        completed = list(request_params.get("completed_targets") or [])

        def checkpoint(key: str) -> None:
            with checkpoint_lock:
                if key in completed:
                    return
                completed.append(key)
                job_store.update_params(job_id, {"completed_targets": completed[-400:]})
                job_store.log(job_id, f"Checkpoint saved: {key}")

        def collect_one(provider_id: str) -> tuple[str, dict]:
            connector = (connectors or {}).get(provider_id) or get_connector(provider_id)
            request = SearchRequest(
                query=request_params.get("query") or "",
                queries=tuple(request_params.get("queries") or ()),
                countries=request_params.get("countries") or ["US"],
                limit=int(request_params.get("limit") or 40),
                page_ids=request_params.get("page_ids") or [],
                date_from=request_params.get("date_from") or "",
                date_to=request_params.get("date_to") or "",
                log=log,
                completed=tuple(completed),
                checkpoint=checkpoint,
            )
            try:
                from . import reliability

                outcome = reliability.call_provider(provider_id, lambda: connector.search(request), log=log)
                return provider_id, {
                    "records": outcome.records,
                    "queried": outcome.queried,
                    "invalid": outcome.invalid,
                    "errors": outcome.errors,
                    "response_status": outcome.response_status,
                    "note": outcome.note,
                }
            except ConnectorError as exc:
                return provider_id, {"records": [], "queried": 0, "invalid": 0,
                                     "errors": [str(exc)], "response_status": exc.response_status,
                                     "code": exc.code, "note": ""}
            except Exception as exc:  # noqa: BLE001 - reported, never hidden
                return provider_id, {"records": [], "queried": 0, "invalid": 0,
                                     "errors": [f"{type(exc).__name__}: {exc}"],
                                     "response_status": "0", "note": ""}

        queried_total = 0
        invalid_total = 0
        with ThreadPoolExecutor(max_workers=min(3, max(1, len(provider_ids)))) as pool:
            futures = [pool.submit(collect_one, provider_id) for provider_id in provider_ids]
            for future in as_completed(futures):
                provider_id, result = future.result()
                results[provider_id] = result
                records.extend(result["records"])
                queried_total += int(result.get("queried") or 0)
                invalid_total += int(result.get("invalid") or 0)
                for error in result["errors"]:
                    failures.append(f"{provider_id}: {error}")
                    job_store.log(job_id, f"{provider_id}: {error}", "error")
                job_store.log(job_id, f"{provider_id}: {len(result['records'])} record(s), "
                                       f"{result['queried']} queried.")
                # Per-country live progress for the run monitor.
                try:
                    by_country = {}
                    for rec in records:
                        code = str(rec.get("scan_country") or rec.get("country") or "").upper()[:2]
                        if not code:
                            continue
                        by_country.setdefault(code, {"done": 0, "total": 0, "verified": 0})
                        by_country[code]["total"] += 1
                    job_store.update_params(job_id, {"by_country": by_country,
                                                    "countries": request_params.get("countries") or []})
                except Exception:
                    pass
        merged_stats = dict(state.get("stats") or {})
        merged_stats["queried"] = int(merged_stats.get("queried") or 0) + queried_total
        merged_stats["invalid"] = int(merged_stats.get("invalid") or 0) + invalid_total
        return {"connector_results": results, "records": records, "stage": "collected",
                "stats": merged_stats, "errors": failures}

    def node_normalize(state: dict) -> dict:
        cleaned: list[dict] = []
        invalid = 0
        seen: set[str] = set()
        for record in state.get("records") or []:
            provider_id = str(record.get("source") or "")
            connector = (connectors or {}).get(provider_id) or get_connector(provider_id)
            # Connectors return unified records from ``search``; only re-normalize
            # a raw payload that has not been through ``normalize_record`` yet.
            if isinstance(record, dict) and record.get("source_ad_id"):
                normalized = record
            elif connector is not None:
                normalized = connector.normalize_record(record)
            else:
                normalized = record
            if not normalized and isinstance(record, dict):
                normalized = record if record.get("source_ad_id") else None
            if not normalized:
                invalid += 1
                continue
            if not str(normalized.get("source_ad_id") or "").strip():
                invalid += 1
                continue
            key = f"{normalized.get('source')}|{normalized.get('source_ad_id')}"
            if key in seen:
                continue
            seen.add(key)
            if not normalized.get("advertiser") and normalized.get("raw"):
                extracted = ai.extract_fields(normalized["raw"] if isinstance(normalized["raw"], dict) else {})
                fields = extracted.get("fields") or {}
                for field in ("advertiser", "headline", "ad_text", "cta", "landing_url", "country"):
                    normalized[field] = normalized.get(field) or fields.get(field) or ""
            cleaned.append(normalized)
        return {"records": cleaned, "stage": "normalized",
                "stats": {"invalid": invalid, **(state.get("stats") or {})}}

    def node_persist(state: dict) -> dict:
        stats, ids = discovery.persist_candidates(state.get("records") or [], job_id=job_id)
        job_store.log(job_id, f"Persisted {stats['inserted']} new, {stats['updated']} refreshed, "
                              f"{stats['duplicate']} duplicate(s).")
        merged = dict(state.get("stats") or {})
        for key, value in stats.items():
            merged[key] = int(merged.get(key) or 0) + int(value or 0) if key != "ids" else value
        merged["ids"] = ids
        return {"stats": merged, "stage": "persisted"}

    def node_enqueue(state: dict) -> dict:
        ids = (state.get("stats") or {}).get("ids") or []
        queued = discovery.enqueue_candidates(ids)
        merged = dict(state.get("stats") or {})
        merged["queued"] = queued
        job_store.log(job_id, f"{queued} candidate(s) added to the Meta verification queue.")
        return {"stats": merged, "stage": "queued"}

    def node_finalize(state: dict) -> dict:
        stats = state.get("stats") or {}
        errors_now = [error for error in (state.get("errors") or []) if error]
        collected = int(stats.get("inserted") or 0) + int(stats.get("updated") or 0)
        if not state.get("providers"):
            status = "failed"
            message = errors_now[-1] if errors_now else "No discovery provider is available."
        elif collected == 0 and errors_now:
            status = "failed"
            message = "No candidate was collected. " + " ".join(errors_now[:2])
        elif collected == 0 and int(stats.get("duplicate") or 0):
            status = "completed"
            message = (f"No new candidate; {int(stats.get('duplicate') or 0)} duplicate record(s) "
                       f"reconciled with existing ads.")
        elif errors_now:
            status = "completed"
            message = f"{collected} candidate(s) collected; {len(errors_now)} provider/target issue(s)."
        else:
            status = "completed"
            message = f"{collected} candidate(s) collected from {', '.join(state.get('providers') or [])}."
        job_store.finish(job_id, status, message=message,
                         records_queried=int(stats.get("queried") or 0),
                         records_returned=collected,
                         new_ads=int(stats.get("inserted") or 0),
                         existing_ads=int(stats.get("updated") or 0),
                         invalid_records=int(stats.get("invalid") or 0),
                         failed_records=len(errors_now),
                         progress_done=1, progress_total=1)
        # Freeze the execution outcome for the report ledger; never block on it.
        try:
            from . import reports

            execution_id = str((state.get("params") or {}).get("execution_id") or "")
            if not execution_id:
                row = job_store.get(job_id) or {}
                execution_id = str((row.get("params") or {}).get("execution_id") or "")
            if execution_id:
                reports.finalize_execution(execution_id, status, stats, errors_now)
        except Exception as exc:  # noqa: BLE001 - reporting must not fail the job
            job_store.log(job_id, f"Report finalize skipped: {type(exc).__name__}: {exc}", "warn")
        return {"stage": "finished", "message": message,
                "errors": errors_now}

    nodes = {
        "validate": node_validate,
        "select": node_select,
        "collect": node_collect,
        "normalize": node_normalize,
        "persist": node_persist,
        "enqueue": node_enqueue,
        "finalize": node_finalize,
    }
    order = ["validate", "select", "collect", "normalize", "persist", "enqueue", "finalize"]
    routes = {
        "validate": lambda state: "select" if state.get("params") else "finalize",
        "select": lambda state: "collect" if state.get("providers") else "finalize",
    }
    mapping = {name: name for name in order}
    return _run_graph(DiscoveryState, order, nodes, routes,
                      {"job_id": job_id, "request": payload, "errors": []},
                      thread_id=f"discovery:{job_id}", mapping=mapping)


# ---------------------------------------------------------------- verification
def _native_outcome(candidate: dict, job_id: str) -> dict:
    """Fresh read of a Meta-native candidate's detail page."""
    from .meta_verifier import MetaAdVerifier

    ad_id = str(candidate.get("meta_ad_id") or "").strip()
    if not ad_id:
        return {"status": "UNMATCHED", "method": "none", "error": "No native Meta identifier.",
                "rows": []}
    try:
        outcomes = MetaAdVerifier(log=lambda text: job_store.log(job_id, text)).verify_ads(
            [{"ad_archive_id": ad_id, "start_date": candidate.get("published_at") or ""}])
    except Exception as exc:  # noqa: BLE001
        text = f"{type(exc).__name__}: {exc}"
        status = "RATE_LIMITED" if "429" in text.lower() or "rate" in text.lower() else "SOURCE_UNAVAILABLE"
        return {"status": status, "method": "meta_ad_library_detail_page", "error": text[:500],
                "response_status": "429" if status == "RATE_LIMITED" else "0", "rows": []}
    outcome = outcomes[0] if outcomes else None
    if not outcome:
        return {"status": "SOURCE_UNAVAILABLE", "method": "meta_ad_library_detail_page",
                "error": "Meta returned no definite native status; previous evidence retained.",
                "response_status": "200", "rows": []}
    observed = str(outcome.get("status") or "")
    if observed == "DIRECT_META_VERIFIED":
        local = store.get_ad(ad_id) or {}
        row = _meta_row_from_local(local, candidate)
        return {"status": "META_VERIFIED", "method": "meta_ad_library_detail_page",
                "error": "", "response_status": "200", "rows": [row],
                "note": "Meta reports the advertisement active."}
    if observed == "ENDED":
        return {"status": "UNMATCHED", "method": "meta_ad_library_detail_page",
                "error": "", "response_status": "200", "rows": [],
                "note": "Meta reports the advertisement ended; it is not verified in the library."}
    if observed == "NOT_FOUND_IN_SOURCE":
        return {"status": "UNMATCHED", "method": "meta_ad_library_detail_page",
                "error": "", "response_status": "200", "rows": [],
                "note": "Meta returned no matching advertisement. This is not proof of deletion."}
    return {"status": "SOURCE_UNAVAILABLE", "method": "meta_ad_library_detail_page",
            "error": f"Unclassified Meta outcome: {observed}", "response_status": "200", "rows": []}


def _meta_row_from_local(local: dict, candidate: dict) -> dict:
    if local:
        return {
            "source": "meta", "source_ad_id": str(local.get("ad_archive_id") or ""),
            "meta_ad_id": str(local.get("ad_archive_id") or ""),
            "advertiser": local.get("page_name") or candidate.get("advertiser") or "",
            "page_id": local.get("page_id") or "", "brand": local.get("page_name") or "",
            "country": local.get("country") or candidate.get("country") or "",
            "ad_text": local.get("ad_body") or "", "headline": local.get("ad_title") or "",
            "cta": local.get("cta_text") or "", "landing_url": local.get("landing_url") or "",
            "domain": matching.domain_of(local.get("landing_url") or ""),
            "format": local.get("display_format") or local.get("media_type") or "",
            "media_url": local.get("media_url") or "", "published_at": local.get("start_date") or "",
            "raw": {},
        }
    return {**candidate, "source": "meta", "source_ad_id": str(candidate.get("meta_ad_id") or ""),
            "meta_ad_id": str(candidate.get("meta_ad_id") or "")}


def run_verification(candidate_id: str, job_id: str = "", verifier: Optional[Callable] = None,
                     connectors: Optional[dict] = None,
                     creative_lookup: Optional[Callable] = None) -> dict:
    """Stage 2: load → availability → Meta lookup → matching → evidence."""
    from . import discovery

    started_at = time.monotonic()

    def node_load(state: dict) -> dict:
        candidate = discovery.get_candidate(candidate_id)
        if not candidate:
            return {"status": "VERIFICATION_FAILED", "error": "Candidate not found.", "skipped": True}
        return {"candidate": candidate, "stage": "loaded"}

    def node_check(state: dict) -> dict:
        if state.get("skipped"):
            return {"status": state.get("status") or "VERIFICATION_FAILED", "skipped": True}
        connector = (connectors or {}).get("meta") or get_connector("meta")
        if connector is None or not connector.is_available():
            return {"status": "SOURCE_UNAVAILABLE", "skipped": True,
                    "method": "meta_source_availability",
                    "error": (connector.status_note() if connector else "Meta connector missing.")}
        return {"stage": "source_available"}

    def node_search(state: dict) -> dict:
        candidate = state.get("candidate") or {}
        if verifier is not None and str(candidate.get("source") or "") == "meta":
            outcome = verifier(candidate, job_id)
        elif str(candidate.get("source") or "") == "meta" and candidate.get("meta_ad_id"):
            outcome = _native_outcome(candidate, job_id)
        else:
            connector = (connectors or {}).get("meta") or get_connector("meta")
            advertiser = str(candidate.get("advertiser") or "").strip()
            if not advertiser:
                return {"status": "UNMATCHED", "error": "",
                        "method": "meta_ad_library_keyword_match",
                        "note": "No advertiser identity is available for a Meta lookup.",
                        "meta_rows": []}
            try:
                result = connector.search(SearchRequest(
                    query=advertiser, countries=[candidate.get("country") or "US"], limit=15,
                    log=lambda text: job_store.log(job_id, text)))
            except ConnectorError as exc:
                status = "RATE_LIMITED" if exc.code == "RATE_LIMITED" else "SOURCE_UNAVAILABLE"
                return {"status": status, "method": "meta_ad_library_keyword_match",
                        "error": str(exc)[:500], "response_status": exc.response_status,
                        "meta_rows": []}
            except Exception as exc:  # noqa: BLE001
                return {"status": "SOURCE_UNAVAILABLE", "method": "meta_ad_library_keyword_match",
                        "error": f"{type(exc).__name__}: {exc}"[:500], "meta_rows": []}
            outcome = {"status": "", "method": "meta_ad_library_keyword_match",
                       "rows": result.records, "error": "; ".join(result.errors)[:500],
                       "response_status": result.response_status}
        rows = outcome.get("rows") or []
        if not rows and outcome.get("status") == "META_VERIFIED" and candidate.get("meta_ad_id"):
            rows = [_meta_row_from_local(store.get_ad(candidate["meta_ad_id"]) or {}, candidate)]
        update = {
            "meta_rows": rows,
            "status": outcome.get("status") or "",
            "method": outcome.get("method") or "",
            "error": outcome.get("error") or "",
            "response_status": str(outcome.get("response_status") or "200"),
            "stage": "meta_results",
        }
        if outcome.get("note"):
            update["note"] = outcome["note"]
        if not rows and not update["status"]:
            update["status"] = "UNMATCHED"
        return update

    def node_normalize_meta(state: dict) -> dict:
        rows = []
        for row in state.get("meta_rows") or []:
            normalized = dict(row)
            normalized["meta_ad_id"] = str(normalized.get("meta_ad_id") or normalized.get("source_ad_id") or "")
            normalized["domain"] = normalized.get("domain") or matching.domain_of(
                normalized.get("landing_url") or "")
            if normalized.get("meta_ad_id"):
                rows.append(normalized)
        return {"meta_rows": rows, "stage": "meta_normalized"}

    def node_identity(state: dict) -> dict:
        candidate = state.get("candidate") or {}
        rows = state.get("meta_rows") or []
        identity = []
        for row in rows[:40]:
            identity.append({
                "meta_ad_id": row.get("meta_ad_id"),
                "same_page_id": bool(candidate.get("page_id") and candidate.get("page_id") == row.get("page_id")),
                "advertiser_similarity": matching.similarity(candidate.get("advertiser"), row.get("advertiser")),
                "country_match": str(candidate.get("country") or "").upper() == str(row.get("country") or "").upper(),
            })
        return {"identity": identity, "stage": "identity_matched"}

    def node_creative(state: dict) -> dict:
        candidate = state.get("candidate") or {}
        rows = state.get("meta_rows") or []
        lookup = creative_lookup or matching.image_similarity
        sims = []
        for row in rows[:3]:
            try:
                value = lookup(candidate, row)
            except Exception:
                value = 0.0
            sims.append({"meta_ad_id": row.get("meta_ad_id"), "similarity": float(value or 0.0)})
        return {"creative": sims, "stage": "creative_matched"}

    def node_confidence(state: dict) -> dict:
        candidate = state.get("candidate") or {}
        if state.get("status") in ("SOURCE_UNAVAILABLE", "RATE_LIMITED", "UNMATCHED"):
            return {"match": {"decision": state["status"], "score": 0.0, "signals": [],
                              "reasons": [state.get("note") or state.get("error") or "No Meta match."],
                              "meta": None, "corroboration": 0, "identity": ""},
                    "stage": "decided"}
        if creative_lookup is not None:
            lookup = creative_lookup
        else:
            cache: dict[str, float] = {}

            def lookup(cand, row):
                key = str(row.get("meta_ad_id") or "")
                if key not in cache and len(cache) < 3:
                    cache[key] = matching.image_similarity(cand, row)
                return cache.get(key, 0.0)

        result = matching.best_match(candidate, state.get("meta_rows") or [], lookup)
        decision = result["decision"]
        if result.get("meta") is None or not result.get("meta", {}).get("meta_ad_id"):
            decision = "UNMATCHED"
        return {"match": {**result, "decision": decision}, "status": decision, "stage": "decided"}

    def _persist(state: dict, verified: bool) -> dict:
        match = state.get("match") or {}
        candidate = state.get("candidate") or {}
        meta_row = match.get("meta") or {}
        discovery.apply_verification(
            candidate_id,
            status="META_VERIFIED" if verified else (state.get("status") or match.get("decision") or "UNMATCHED"),
            score=float(match.get("score") or 0.0),
            signals=match.get("signals") or [],
            reasons=match.get("reasons") or [],
            meta_row=meta_row if verified else None,
            meta_ad_id=str(meta_row.get("meta_ad_id") or "") if verified else "",
            method=state.get("method") or "meta_matching",
            response_status=str(state.get("response_status") or "200"),
            error=str(state.get("error") or ""),
            job_id=job_id,
            candidate=candidate,
            latency_ms=int((time.monotonic() - started_at) * 1000),
        )
        job_store.log(job_id, f"{candidate_id}: {state.get('status') or match.get('decision')} "
                              f"(score {float(match.get('score') or 0):.2f})")
        return {"stage": "verified" if verified else "saved_unverified"}

    def node_verified(state: dict) -> dict:
        return _persist(state, True)

    def node_unverified(state: dict) -> dict:
        return _persist(state, False)

    nodes = {
        "load": node_load,
        "check_source": node_check,
        "search_meta": node_search,
        "normalize_meta": node_normalize_meta,
        "identity": node_identity,
        "creative": node_creative,
        "confidence": node_confidence,
        "persist_verified": node_verified,
        "save_unverified": node_unverified,
    }
    order = ["load", "check_source", "search_meta", "normalize_meta", "identity",
             "creative", "confidence", "persist_verified", "save_unverified"]
    routes = {
        "load": lambda s: "save_unverified" if s.get("skipped") else "check_source",
        "check_source": lambda s: "save_unverified" if s.get("skipped") else "search_meta",
        "search_meta": lambda s: ("save_unverified" if s.get("status") in
                                  ("SOURCE_UNAVAILABLE", "RATE_LIMITED", "UNMATCHED")
                                  else "normalize_meta"),
        "confidence": lambda s: ("persist_verified"
                                 if (s.get("match") or {}).get("decision") == "META_VERIFIED"
                                 else "save_unverified"),
    }
    mapping = {name: name for name in order}
    return _run_graph(VerificationState, order, nodes, routes,
                      {"job_id": job_id, "candidate_id": candidate_id},
                      thread_id=f"verify:{job_id or ''}:{candidate_id}", mapping=mapping,
                      terminals=("persist_verified", "save_unverified"))


def workflow_summary(thread_id: str) -> dict:
    return {"backend": backend_name(), "checkpoints": checkpoints(thread_id)}
