"""Runtime configuration for the Meta Ad Library intelligence system.

The default build is the $0 mode: a direct outbound connection from this
host, anonymous Playwright contexts, and no paid API of any kind. Supplying
``PROXY_URLS`` switches session routing to those residential endpoints.
"""
from __future__ import annotations

import os
from pathlib import Path
from urllib.parse import quote

ROOT = Path(__file__).resolve().parent.parent


def _load_env_file() -> None:
    """Read ROOT/.env without overriding variables already in the environment.

    The file is optional and is never logged. Values are kept in the process
    environment only; nothing is written back to disk.
    """
    env_path = ROOT / ".env"
    try:
        lines = env_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for line in lines:
        text = line.strip()
        if not text or text.startswith("#") or "=" not in text:
            continue
        key, _, value = text.partition("=")
        key = key.strip()
        if not key or key in os.environ:
            continue
        os.environ[key] = value.strip().strip('"').strip("'")


_load_env_file()
DATA_DIR = Path(os.environ.get("META_INTEL_DATA_DIR") or (ROOT / "data")).resolve()
DB_PATH = Path(os.environ.get("META_INTEL_DB") or (DATA_DIR / "meta_ad_intel.db")).resolve()

# Meta is the single primary source. The base URL is overridable so the full
# Playwright + GraphQL pipeline can be exercised against a local fixture host.
META_BASE_URL = (os.environ.get("META_INTEL_BASE_URL") or "https://www.facebook.com").rstrip("/")

DIRECT_STATUS = "DIRECT_META_VERIFIED"
ENDED_STATUS = "ENDED"
SOURCE_LABEL = "Meta Ad Library"
INGEST_SOURCE = "meta_ad_library_graphql"

# Randomized humanized delays between scroll steps (seconds).
DELAY_MIN = float(os.environ.get("META_INTEL_DELAY_MIN") or 2.0)
DELAY_MAX = float(os.environ.get("META_INTEL_DELAY_MAX") or 3.8)
HEADLESS = (os.environ.get("META_INTEL_HEADLESS") or "1") not in ("0", "false", "False")
NAV_TIMEOUT_MS = int(os.environ.get("META_INTEL_NAV_TIMEOUT_MS") or 60000)

VERIFY_MAX_AGE_HOURS = float(os.environ.get("META_INTEL_VERIFY_MAX_AGE_HOURS") or 24)
# Stage 2 reads ad detail pages in parallel, bounded to this many pages at once.
VERIFY_CONCURRENCY = max(1, min(20, int(
    os.environ.get("META_VERIFY_CONCURRENCY")
    or os.environ.get("META_INTEL_VERIFY_CONCURRENCY") or 20)))
# Stage 2 writes in batches; one commit per this many candidates at most.
VERIFY_BATCH_SIZE = max(1, min(500, int(os.environ.get("META_VERIFY_BATCH_SIZE") or 25)))
VERIFY_INTERVAL_MINUTES = int(os.environ.get("META_INTEL_VERIFY_INTERVAL_MINUTES") or 360)
AUTO_VERIFY = (os.environ.get("META_INTEL_AUTO_VERIFY") or "1") not in ("0", "false", "False")


def _truthy(name: str) -> bool:
    return (os.environ.get(name) or "").strip().lower() in ("1", "true", "yes", "on")


def _truthy_on(name: str) -> bool:
    """Enabled unless explicitly turned off. Production transport defaults on."""
    raw = (os.environ.get(name) or "").strip().lower()
    return raw not in ("0", "false", "no", "off")


def proxy_config() -> dict:
    """Explicit, environment-only proxy settings. Credentials stay in memory.

    ``PROXY_ENABLED`` defaults to true for production bulk runs. When no host
    is configured the transport still falls back to a direct connection.
    """
    try:
        port = int((os.environ.get("PROXY_PORT") or "0").strip() or 0)
    except ValueError:
        port = 0
    try:
        budget = float((os.environ.get("PROXY_DATA_BUDGET_MB") or "0").strip() or 0)
    except ValueError:
        budget = 0.0
    return {
        "enabled": _truthy_on("PROXY_ENABLED"),
        "host": (os.environ.get("PROXY_HOST") or "").strip(),
        "port": port,
        "username": (os.environ.get("PROXY_USERNAME") or "").strip(),
        "password": (os.environ.get("PROXY_PASSWORD") or "").strip(),
        "budget_mb": max(0.0, budget),
    }


def proxy_url() -> str:
    """Build one proxy URL from the discrete settings, or '' when disabled."""
    cfg = proxy_config()
    if not cfg["enabled"] or not cfg["host"]:
        return ""
    auth = ""
    if cfg["username"]:
        auth = quote(cfg["username"], safe="") + ":" + quote(cfg["password"], safe="") + "@"
    port = f":{cfg['port']}" if cfg["port"] else ""
    return f"http://{auth}{cfg['host']}{port}"


def proxy_urls() -> list[str]:
    """Explicit PROXY_URLS wins; otherwise the discrete settings build one entry."""
    raw = os.environ.get("PROXY_URLS") or ""
    pool = [part.strip() for part in raw.split(",") if part.strip()]
    if pool:
        return pool
    single = proxy_url()
    return [single] if single else []


def proxy_public() -> dict:
    """A credential-free view used by pages, APIs and health checks."""
    cfg = proxy_config()
    return {
        "enabled": cfg["enabled"],
        "configured": bool(cfg["host"] and cfg["port"]),
        "host": cfg["host"],
        "port": cfg["port"],
        "username_set": bool(cfg["username"]),
        "password_set": bool(cfg["password"]),
        "endpoints": len(proxy_urls()),
        "budget_mb": cfg["budget_mb"],
    }


def redact(text: str) -> str:
    """Remove proxy credentials from text before it reaches a log or a page."""
    cleaned = str(text or "")
    cfg = proxy_config()
    for secret in (cfg["password"], cfg["username"]):
        if secret:
            cleaned = cleaned.replace(secret, "***")
    return cleaned


def proxy_mode_label() -> str:
    pool = proxy_urls()
    if not pool:
        return "$0 direct mode · host IP"
    cfg = proxy_config()
    endpoint = f"{cfg['host']}:{cfg['port']}" if cfg["host"] else f"{len(pool)} endpoint(s)"
    return "Residential Proxy Active • Country-Routed"


def ensure_dirs() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
