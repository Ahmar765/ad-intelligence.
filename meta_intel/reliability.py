"""Provider reliability: retry, backoff, circuit breaker, proxy test and health.

No evasion. A rate limit pauses that provider only, the restriction is written
to the database, other providers keep working, and partial results are kept.

The proxy is a transport, never a way around access rules. Credentials are
never returned by these helpers; only host/port and booleans are exposed.
"""
from __future__ import annotations

import datetime as dt
import os
import time
from typing import Any, Callable, Optional

from . import config as intel_config
from . import schema_research, store
from .sources import ConnectorError

TRANSIENT_CODES = ("NETWORK", "PROVIDER_ERROR", "0", "")
RATE_CODES = ("RATE_LIMITED",)
APPROVAL_CODES = ("NOT_CONFIGURED", "APPROVAL_REQUIRED", "NOT_IMPLEMENTED")


def _now() -> str:
    return schema_research.now()


def _int_env(name: str, default: int) -> int:
    try:
        return max(0, int(os.environ.get(name) or default))
    except ValueError:
        return default


def cooldown_minutes() -> int:
    return _int_env("INTEL_PROVIDER_COOLDOWN_MINUTES", 15)


def max_attempts() -> int:
    return max(1, _int_env("INTEL_PROVIDER_ATTEMPTS", 2))


def base_delay() -> float:
    try:
        return max(0.0, float(os.environ.get("INTEL_RETRY_BASE_DELAY") or 0.5))
    except ValueError:
        return 0.5


def record_health(provider_id: str, status: str, latency_ms: int = 0, records: int = 0,
                  failures: int = 0, error: str = "", open_until: str = "", path=None) -> None:
    schema_research.init_research_db(path)
    with store.session(path) as conn:
        conn.execute(
            "INSERT INTO provider_health (provider_id, at, status, latency_ms, records, failures, "
            " open_until, error) VALUES (?,?,?,?,?,?,?,?)",
            (str(provider_id)[:60], _now(), str(status)[:40], int(latency_ms or 0), int(records or 0),
             int(failures or 0), str(open_until or ""), intel_config.redact(str(error or ""))[:500]))
        conn.commit()


def circuit(provider_id: str, path=None) -> dict:
    """A provider is paused after repeated failures inside the cooldown window."""
    schema_research.init_research_db(path)
    with store.session(path) as conn:
        rows = [dict(row) for row in conn.execute(
            "SELECT * FROM provider_health WHERE provider_id=? ORDER BY id DESC LIMIT 5",
            (str(provider_id),)).fetchall()]
    latest = rows[0] if rows else {}
    open_until = str(latest.get("open_until") or "")
    paused = False
    if open_until:
        try:
            paused = dt.datetime.fromisoformat(open_until) > dt.datetime.now()
        except ValueError:
            paused = False
    failures = sum(1 for row in rows[:3] if int(row.get("failures") or 0) > 0)
    return {
        "provider_id": provider_id,
        "state": "OPEN" if paused else "CLOSED",
        "open_until": open_until if paused else "",
        "recent_failures": failures,
        "last_status": latest.get("status") or "",
        "last_error": latest.get("error") or "",
        "last_checked": latest.get("at") or "",
        "last_latency_ms": int(latest.get("latency_ms") or 0),
    }


def pause_provider(provider_id: str, reason: str, path=None) -> str:
    until = (dt.datetime.now() + dt.timedelta(minutes=cooldown_minutes())).isoformat(timespec="seconds")
    record_health(provider_id, "RATE_LIMITED", failures=1,
                  error=reason, open_until=until, path=path)
    schema_research.init_research_db(path)
    with store.session(path) as conn:
        conn.execute("INSERT INTO system_events (at, kind, message, payload) VALUES (?,?,?,?)",
                     (schema_research.now(), "provider_paused",
                      f"{provider_id} paused until {until}",
                      schema_research.jdump({"provider": provider_id, "reason": reason[:300]})))
        conn.commit()
    return until


def call_provider(provider_id: str, call: Callable[[], Any], log: Optional[Callable[[str], None]] = None,
                  path=None) -> Any:
    """Run one provider call with a circuit check, retries and honest health rows."""
    state = circuit(provider_id, path=path)
    if state["state"] == "OPEN":
        raise ConnectorError(
            f"{provider_id} is paused until {state['open_until']} after a rate limit or repeated failure.",
            "PROVIDER_PAUSED", "429")
    attempts = max_attempts()
    last_error: Optional[Exception] = None
    for attempt in range(1, attempts + 1):
        started = time.monotonic()
        try:
            result = call()
        except ConnectorError as exc:
            elapsed = int((time.monotonic() - started) * 1000)
            last_error = exc
            if exc.code in RATE_CODES:
                until = pause_provider(provider_id, str(exc), path=path)
                if log:
                    log(f"{provider_id}: rate limited. Paused until {until}.")
                raise
            record_health(provider_id, "FAILED", latency_ms=elapsed,
                          failures=1, error=str(exc), path=path)
            if exc.code in APPROVAL_CODES or attempt >= attempts:
                raise
            time.sleep(base_delay() * attempt)
        except Exception as exc:  # noqa: BLE001 - reported, never hidden
            elapsed = int((time.monotonic() - started) * 1000)
            last_error = exc
            record_health(provider_id, "FAILED", latency_ms=elapsed, failures=1,
                          error=f"{type(exc).__name__}: {exc}", path=path)
            if attempt >= attempts:
                raise
            if log:
                log(f"{provider_id}: attempt {attempt} failed; retrying.")
            time.sleep(base_delay() * attempt)
        else:
            elapsed = int((time.monotonic() - started) * 1000)
            records = len(getattr(result, "records", []) or [])
            errors = list(getattr(result, "errors", []) or [])
            status = "DEGRADED" if errors else "OK"
            record_health(provider_id, status, latency_ms=elapsed, records=records,
                          failures=1 if errors else 0, error="; ".join(errors[:2]), path=path)
            return result
    raise ConnectorError(f"{provider_id} failed after {attempts} attempt(s): {last_error}", "PROVIDER_ERROR", "0")


def provider_health(path=None) -> list[dict]:
    schema_research.init_research_db(path)
    with store.session(path) as conn:
        rows = [dict(row) for row in conn.execute(
            "SELECT provider_id, MAX(at) last_at FROM provider_health GROUP BY provider_id").fetchall()]
    out = []
    for row in rows:
        item = circuit(row["provider_id"], path=path)
        item["last_checked"] = row["last_at"]
        out.append(item)
    return out


# ---------------------------------------------------------------- proxy
def proxy_status() -> dict:
    public = intel_config.proxy_public()
    public["mode"] = intel_config.proxy_mode_label()
    public["budget_note"] = ("A transfer budget is enforced only for requests this app measures; "
                             "the provider's own bandwidth dashboard is authoritative.")
    return public


def test_proxy(timeout: float = 20.0, path=None) -> dict:
    """One bounded request through the configured proxy. No credential is returned."""
    public = intel_config.proxy_public()
    url = intel_config.proxy_url()
    if not public["enabled"]:
        return {"ok": False, "configured": public["configured"],
                "reason": "Proxy is disabled. Set PROXY_ENABLED=true to route through it."}
    if not url:
        return {"ok": False, "configured": False,
                "reason": "PROXY_HOST and PROXY_PORT are required when the proxy is enabled."}
    try:
        import requests
    except ImportError:
        return {"ok": False, "reason": "The requests package is not installed."}
    started = time.monotonic()
    try:
        response = requests.get("https://example.com/", proxies={"http": url, "https": url},
                                timeout=timeout, stream=True,
                                headers={"User-Agent": "AdIntelligence/1.0 proxy-check"})
        chunk = next(response.iter_content(2048), b"")
        response.close()
        elapsed = int((time.monotonic() - started) * 1000)
    except Exception as exc:  # noqa: BLE001 - the failure is the result
        elapsed = int((time.monotonic() - started) * 1000)
        message = intel_config.redact(f"{type(exc).__name__}: {exc}")[:300]
        record_health("proxy", "FAILED", latency_ms=elapsed, failures=1, error=message, path=path)
        return {"ok": False, "configured": True, "latency_ms": elapsed, "error": message,
                "host": public["host"], "port": public["port"]}
    ok = response.status_code < 400 and bool(chunk)
    record_health("proxy", "OK" if ok else "FAILED", latency_ms=elapsed, failures=0 if ok else 1,
                  error="" if ok else f"HTTP {response.status_code}", path=path)
    return {"ok": ok, "configured": True, "status": response.status_code, "latency_ms": elapsed,
            "bytes": len(chunk), "host": public["host"], "port": public["port"]}


def budget_exhausted(used_mb: float) -> bool:
    budget = intel_config.proxy_config()["budget_mb"]
    if budget <= 0:
        return False
    return float(used_mb or 0) >= budget
