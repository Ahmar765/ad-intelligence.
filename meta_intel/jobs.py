"""Durable harvest / verification jobs.

The in-memory manager still drives execution, but every job is written to the
``jobs`` table so progress and history survive a page reload and a restart.
Statuses use the product vocabulary: queued, running, completed, failed,
cancelled.
"""
from __future__ import annotations

import datetime as dt
import json
from typing import Any, Optional

from . import store
from .intel import init_intel_db


def _now() -> str:
    return dt.datetime.now().isoformat(timespec="seconds")


STATUS_MAP = {
    "queued": "queued",
    "starting": "running",
    "running": "running",
    "finished": "completed",
    "completed": "completed",
    "stopped": "cancelled",
    "cancelled": "cancelled",
    "failed": "failed",
}

COUNT_FIELDS = (
    "records_queried", "records_returned", "new_ads", "existing_ads", "invalid_records",
    "failed_records", "records_verified", "verification_failed", "progress_done",
    "progress_total",
)


def _ready(path=None) -> None:
    init_intel_db(path)


def create(kind: str, params: Optional[dict] = None, job_id: str = "", path=None) -> str:
    _ready(path)
    from .intel import new_job_id

    job_id = job_id or new_job_id()
    with store.session(path) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO jobs (id, kind, status, params, started, progress_total, progress_current) "
            "VALUES (?,?,?,?,?,?,?)",
            (job_id, str(kind)[:20], "queued", json.dumps(params or {})[:4000], _now(),
             int((params or {}).get("limit") or 0), ""),
        )
        conn.commit()
    return job_id


def log(job_id: str, text: str, level: str = "info", path=None) -> None:
    if not job_id:
        return
    with store.session(path) as conn:
        conn.execute("INSERT INTO job_logs (job_id, at, level, text) VALUES (?,?,?,?)",
                     (job_id, _now(), str(level)[:12], str(text)[:800]))
        conn.commit()


def progress(job_id: str, path=None, **fields: Any) -> None:
    if not job_id:
        return
    updates, values = [], []
    for key, value in fields.items():
        if key in COUNT_FIELDS:
            updates.append(f"{key} = ?")
            values.append(int(value or 0))
        elif key == "current":
            updates.append("progress_current = ?")
            values.append(str(value)[:200])
        elif key == "status":
            updates.append("status = ?")
            values.append(STATUS_MAP.get(str(value), str(value)))
    if not updates:
        return
    values.append(job_id)
    with store.session(path) as conn:
        conn.execute(f"UPDATE jobs SET {', '.join(updates)} WHERE id = ?", values)
        conn.commit()


def update_params(job_id: str, updates: dict, path=None) -> None:
    """Merge checkpoint fields into a job's stored parameters."""
    if not job_id or not isinstance(updates, dict):
        return
    job = get(job_id, path=path)
    if not job:
        return
    params = dict(job.get("params") or {})
    params.update(updates)
    with store.session(path) as conn:
        conn.execute("UPDATE jobs SET params=? WHERE id=?",
                     (json.dumps(params)[:20000], job_id))
        conn.commit()


def finish(job_id: str, status: str, message: str = "", error: str = "", path=None, **counts: Any) -> None:
    if not job_id:
        return
    updates = ["status = ?", "ended = ?", "message = ?", "error = ?"]
    values: list[Any] = [STATUS_MAP.get(str(status), str(status)), _now(), str(message)[:500], str(error)[:1000]]
    for key, value in counts.items():
        if key in COUNT_FIELDS:
            updates.append(f"{key} = ?")
            values.append(int(value or 0))
    values.append(job_id)
    with store.session(path) as conn:
        conn.execute(f"UPDATE jobs SET {', '.join(updates)} WHERE id = ?", values)
        conn.commit()


def get(job_id: str, path=None) -> Optional[dict]:
    _ready(path)
    with store.session(path) as conn:
        row = conn.execute("SELECT * FROM jobs WHERE id = ?", (str(job_id),)).fetchone()
        if not row:
            return None
        data = dict(row)
        data["params"] = _json(data.get("params"))
        data["logs"] = [
            dict(item) for item in conn.execute(
                "SELECT id, at, level, text FROM job_logs WHERE job_id = ? ORDER BY id ASC LIMIT 400",
                (str(job_id),)).fetchall()
        ]
    return data


def logs(job_id: str, after_id: int = 0, path=None) -> list[dict]:
    with store.session(path) as conn:
        return [dict(row) for row in conn.execute(
            "SELECT id, at, level, text FROM job_logs WHERE job_id = ? AND id > ? "
            "ORDER BY id ASC LIMIT 500", (str(job_id), int(after_id or 0))).fetchall()]


def list_jobs(kind: str = "", status: str = "", date_from: str = "", date_to: str = "",
              country: str = "", limit: int = 50, offset: int = 0, path=None) -> dict:
    _ready(path)
    where, params = ["1=1"], []
    if kind and kind != "all":
        where.append("kind = ?")
        params.append(str(kind))
    if status and status != "all":
        where.append("status = ?")
        params.append(STATUS_MAP.get(str(status), str(status)))
    if date_from:
        where.append("substr(started, 1, 10) >= ?")
        params.append(str(date_from)[:10])
    if date_to:
        where.append("substr(started, 1, 10) <= ?")
        params.append(str(date_to)[:10])
    if country:
        where.append("params LIKE ?")
        params.append(f"%{str(country).upper()[:3]}%")
    clause = " AND ".join(where)
    with store.session(path) as conn:
        total = int(conn.execute(f"SELECT COUNT(*) FROM jobs WHERE {clause}", params).fetchone()[0] or 0)
        rows = [dict(row) for row in conn.execute(
            f"SELECT * FROM jobs WHERE {clause} ORDER BY started DESC, id DESC LIMIT ? OFFSET ?",
            (*params, max(1, min(200, int(limit))), max(0, int(offset)))).fetchall()]
        stats = conn.execute(
            "SELECT COUNT(*) total, "
            " SUM(CASE WHEN kind='harvest' THEN 1 ELSE 0 END) harvest, "
            " SUM(CASE WHEN kind='verify' THEN 1 ELSE 0 END) verification, "
            " SUM(CASE WHEN kind='discovery' THEN 1 ELSE 0 END) discovery, "
            " SUM(CASE WHEN kind='queue_verify' THEN 1 ELSE 0 END) queue_verification, "
            " SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END) failed, "
            " COALESCE(SUM(records_queried),0) queried, "
            " COALESCE(SUM(records_verified),0) verified "
            "FROM jobs").fetchone()
    for row in rows:
        row["params"] = _json(row.get("params"))
    return {
        "jobs": rows,
        "total": total,
        "summary": {
            "total": int(stats["total"] or 0),
            "harvest": int(stats["harvest"] or 0),
            "verification": int(stats["verification"] or 0),
            "discovery": int(stats["discovery"] or 0),
            "queue_verification": int(stats["queue_verification"] or 0),
            "failed": int(stats["failed"] or 0),
            "queried": int(stats["queried"] or 0),
            "verified": int(stats["verified"] or 0),
        },
    }


def _json(value: Any) -> dict:
    if isinstance(value, dict):
        return value
    try:
        data = json.loads(value or "{}")
        return data if isinstance(data, dict) else {}
    except (TypeError, ValueError):
        return {}


def mark_interrupted(path=None) -> int:
    """A restart must not leave a job claiming to be running forever."""
    _ready(path)
    with store.session(path) as conn:
        cursor = conn.execute(
            "UPDATE jobs SET status='failed', ended=?, error='Interrupted by server restart' "
            "WHERE status IN ('running','queued')", (_now(),))
        conn.commit()
        return max(0, cursor.rowcount)
