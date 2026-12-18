"""Direct Meta advertisement verification.

A verification is a fresh read of the stored ``ad_archive_id`` on Meta's own Ad
Library page, compared with the stored record. Every attempt is written to the
immutable ``verification_records`` ledger, including the attempts that could not
prove anything.

A failed request is never treated as proof that an advertisement is fake or was
deleted: only an explicit source confirmation changes the advertisement's
verification state to VERIFIED / ENDED. An unreadable page is recorded as
SOURCE_UNAVAILABLE and leaves the previous proof intact.
"""
from __future__ import annotations

import json
from typing import Any, Callable, Iterable, Optional

from . import intel, store
from .config import DIRECT_STATUS, ENDED_STATUS, SOURCE_LABEL
from .meta_verifier import MetaAdVerifier
from .parser import ad_library_url

CONFIRMED = intel.STATE_CONFIRMED
ENDED = intel.STATE_ENDED
PENDING = intel.STATE_PENDING
FAILED = intel.STATE_FAILED
UNAVAILABLE = intel.STATE_UNAVAILABLE
NOT_FOUND = intel.STATE_NOT_FOUND
STALE = intel.STATE_STALE

METHOD = "meta_ad_library_detail_page"


def _now() -> str:
    return intel._now()


def _response_status(exc: BaseException) -> str:
    text = f"{type(exc).__name__}: {exc}".lower()
    if "429" in text or "rate limit" in text or "throttle" in text:
        return "429"
    if "403" in text or "permission" in text or "forbidden" in text:
        return "403"
    if "timeout" in text:
        return "timeout"
    return "0"


def _safe_error(exc: BaseException) -> str:
    text = f"{type(exc).__name__}: {exc}"
    return text[:500]


def _fields(stored: dict, outcome: dict) -> dict:
    fields: dict[str, dict[str, Any]] = {}
    observed_days = outcome.get("days_active")
    if isinstance(observed_days, int):
        stored_days = int(stored.get("days_active") or 0)
        fields["days_active"] = {"stored": stored_days, "observed": observed_days,
                                 "changed": stored_days != observed_days}
    if outcome.get("page_name"):
        stored_name = str(stored.get("page_name") or "")
        observed_name = str(outcome["page_name"])
        fields["page_name"] = {"stored": stored_name, "observed": observed_name,
                               "changed": stored_name.strip() != observed_name.strip()}
    observed_status = outcome.get("status")
    if observed_status:
        stored_state = intel._state(stored)
        target = CONFIRMED if observed_status == DIRECT_STATUS else ENDED
        fields["verification_state"] = {"stored": stored_state, "observed": target,
                                        "changed": stored_state != target}
    return fields


def _write_record(ad_id: str, state: str, *, outcome: str, status: str,
                  response_meta: dict, comparison: dict, error: str = "", job_id: str = "") -> None:
    with store.session() as conn:
        conn.execute(
            "INSERT INTO verification_records (ad_archive_id, checked_at, state, method, source, "
            "request_outcome, response_status, response_meta, comparison, error, job_id) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (ad_id, _now(), state, METHOD, SOURCE_LABEL, outcome, status,
             json.dumps(response_meta)[:6000], json.dumps(comparison)[:6000], error[:800], job_id),
        )
        conn.commit()


def _set_state(ad_id: str, state: str, observed_days: Optional[int] = None) -> None:
    """Persist the derived state; legacy status columns stay truthful."""
    now = _now()
    fields = ["verification_state = ?", "updated_at = ?"]
    values: list[Any] = [state, now]
    if state in (CONFIRMED, ENDED):
        fields.extend(["verified_at = ?", "verification_status = ?"])
        values.extend([now, DIRECT_STATUS if state == CONFIRMED else ENDED_STATUS])
        if state == CONFIRMED:
            fields.append("last_seen_date = ?")
            values.append(now[:10])
        if isinstance(observed_days, int) and observed_days >= 0:
            fields.append("days_active = ?")
            values.append(observed_days)
    values.append(ad_id)
    with store.session() as conn:
        conn.execute(f"UPDATE ads SET {', '.join(fields)} WHERE ad_archive_id = ?", values)
        conn.commit()


def verify_ads(ad_ids: Iterable[str], job_id: str = "",
               log: Optional[Callable[[str], None]] = None,
               chunk_size: int = 15, max_seconds_each: float = 25.0) -> dict:
    """Verify each stored ad against Meta; returns per-ad results and counts."""
    intel.init_intel_db()
    log = log or (lambda _message: None)
    identifiers: list[str] = []
    for value in ad_ids:
        ad_id = "".join(ch for ch in str(value or "") if ch.isdigit())
        if ad_id and ad_id not in identifiers:
            identifiers.append(ad_id)

    ads: list[dict] = []
    unknown: list[str] = []
    for ad_id in identifiers:
        ad = store.get_ad(ad_id)
        if ad:
            ads.append(ad)
        else:
            unknown.append(ad_id)

    results: list[dict] = []
    counts = {"checked": 0, "confirmed": 0, "ended": 0, "failed": 0, "unavailable": 0,
              "not_found": 0, "unknown": len(unknown), "changed": 0}
    if not ads:
        return {"results": results, "counts": counts, "unknown": unknown}

    verifier = MetaAdVerifier(log=log)
    for start in range(0, len(ads), max(1, chunk_size)):
        chunk = ads[start:start + max(1, chunk_size)]
        log(f"Verifying {len(chunk)} ad(s) directly on the Meta Ad Library.")
        outcomes: dict[str, dict] = {}
        failure: Optional[BaseException] = None
        try:
            for outcome in verifier.verify_ads(chunk, max_seconds_each=max_seconds_each):
                outcomes[str(outcome.get("ad_archive_id") or "")] = outcome
        except Exception as exc:  # noqa: BLE001 - recorded as evidence, never hidden
            failure = exc
            log(f"Verification session failed: {type(exc).__name__}: {exc}")

        for ad in chunk:
            ad_id = str(ad["ad_archive_id"])
            counts["checked"] += 1
            outcome = outcomes.get(ad_id)
            source_status = _response_status(failure) if failure else "200"

            if outcome and outcome.get("status") in (DIRECT_STATUS, ENDED_STATUS, NOT_FOUND):
                observed = outcome.get("status")
                if observed == DIRECT_STATUS:
                    state = CONFIRMED
                    counts["confirmed"] += 1
                elif observed == ENDED_STATUS:
                    state = ENDED
                    counts["ended"] += 1
                else:
                    state = NOT_FOUND
                    counts["not_found"] += 1
                fields = _fields(ad, outcome)
                comparison = {"fields": fields,
                              "note": "Compared with the stored record at verification time."}
                _set_state(ad_id, state, outcome.get("days_active"))
                _write_record(ad_id, state,
                              outcome="confirmed" if observed != NOT_FOUND else "no_matching_result",
                              status=source_status,
                              response_meta={"url": ad_library_url(ad_id), "response": observed,
                                             "page_name": outcome.get("page_name") or "",
                                             "observed_days_active": outcome.get("days_active")},
                              comparison=comparison, job_id=job_id)
                counts["changed"] += 1 if any(item.get("changed") for item in fields.values()) else 0
                results.append({"ad_archive_id": ad_id, "state": state,
                                "label": intel.STATE_LABELS.get(state, state),
                                "status": "confirmed" if observed != NOT_FOUND else "not_found",
                                "comparison": fields})
            elif failure is not None:
                counts["unavailable"] += 1
                _set_state(ad_id, UNAVAILABLE)
                _write_record(ad_id, UNAVAILABLE, outcome="request_failed",
                              status=source_status,
                              response_meta={"url": ad_library_url(ad_id)},
                              comparison={"fields": {}, "note": "The source could not be read; previous proof retained."},
                              error=_safe_error(failure), job_id=job_id)
                results.append({"ad_archive_id": ad_id, "state": UNAVAILABLE,
                                "label": intel.STATE_LABELS[UNAVAILABLE],
                                "status": "unavailable", "error": _safe_error(failure)})
            else:
                counts["unavailable"] += 1
                message = ("Meta returned no definite native status for this ad "
                           "(page blocked, empty or rate limited). Previous proof retained.")
                _set_state(ad_id, UNAVAILABLE)
                _write_record(ad_id, UNAVAILABLE, outcome="no_native_status",
                              status="200",
                              response_meta={"url": ad_library_url(ad_id)},
                              comparison={"fields": {}, "note": message},
                              error=message, job_id=job_id)
                results.append({"ad_archive_id": ad_id, "state": UNAVAILABLE,
                                "label": intel.STATE_LABELS[UNAVAILABLE],
                                "status": "unavailable", "error": message})

    if counts["confirmed"] or counts["ended"]:
        store.rescore_all()
    return {"results": results, "counts": counts, "unknown": unknown}


def pending_ids(limit: int = 25, max_age_hours: float = 24) -> list[str]:
    intel.init_intel_db()
    return [row["ad_archive_id"] for row in
            store.pending_verification(limit=limit, max_age_hours=max_age_hours)]


def history(ad_id: str = "", state: str = "", limit: int = 50, offset: int = 0) -> dict:
    intel.init_intel_db()
    where, params = ["1=1"], []
    if ad_id:
        where.append("v.ad_archive_id = ?")
        params.append("".join(ch for ch in str(ad_id) if ch.isdigit()))
    if state and state != "all":
        if state == "verified":
            where.append("v.state IN (?, ?)")
            params.extend([CONFIRMED, ENDED])
        elif state == "failed":
            where.append("v.state IN (?, ?, ?)")
            params.extend([FAILED, NOT_FOUND, UNAVAILABLE])
        else:
            where.append("v.state = ?")
            params.append(str(state).upper())
    clause = " AND ".join(where)
    with store.session() as conn:
        total = int(conn.execute(
            f"SELECT COUNT(*) FROM verification_records v WHERE {clause}", params).fetchone()[0] or 0)
        rows = [dict(row) for row in conn.execute(
            "SELECT v.*, a.page_name, a.country FROM verification_records v "
            "LEFT JOIN ads a ON a.ad_archive_id = v.ad_archive_id "
            f"WHERE {clause} ORDER BY v.checked_at DESC, v.id DESC LIMIT ? OFFSET ?",
            (*params, max(1, min(200, int(limit))), max(0, int(offset)))).fetchall()]
        counts = {row["state"]: int(row["n"] or 0) for row in conn.execute(
            "SELECT state, COUNT(*) n FROM verification_records GROUP BY state")}
        pending = int(conn.execute(
            "SELECT COUNT(*) FROM ads WHERE verification_state IN (?, ?) OR verified_at = ''",
            (PENDING, STALE)).fetchone()[0] or 0)
    for row in rows:
        row["label"] = intel.STATE_LABELS.get(row.get("state"), row.get("state"))
        row["tone"] = intel.STATE_TONES.get(row.get("state"), "warn")
    return {"records": rows, "total": total, "counts": counts, "pending": pending}
