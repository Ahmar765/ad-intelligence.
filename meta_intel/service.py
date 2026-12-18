"""Job orchestration: direct harvesting, Shopify enrichment, re-verification."""
from __future__ import annotations

import datetime as dt
import re
import threading
import time
import uuid
from collections import deque
from typing import Any, Optional

from . import intel, store
from . import jobs as job_store
from . import verify as verify_service
from .config import (
    AUTO_VERIFY,
    DIRECT_STATUS,
    ENDED_STATUS,
    VERIFY_INTERVAL_MINUTES,
    VERIFY_MAX_AGE_HOURS,
    proxy_mode_label,
)
from .meta_ingestor import IngestionError, MetaAdLibraryIngestor, ProxyPool
from .parser import domain_of
from .shopify import detect_domains

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
MAX_COUNTRIES = 12


def normalize_countries(value: Any) -> list[str]:
    """'US, fr' / ['US','FR'] / letter-split input -> ['US','FR']."""
    if isinstance(value, (list, tuple, set)):
        value = ",".join(str(item) for item in value)
    tokens = [token for token in re.split(r"[\s,;|]+", str(value or "").upper()) if token]
    if tokens and all(len(token) == 1 for token in tokens):
        joined = "".join(tokens)
        tokens = [joined[i:i + 2] for i in range(0, len(joined), 2)]
    out: list[str] = []
    for token in tokens:
        token = re.sub(r"[^A-Z]", "", token)
        if len(token) == 2 and token not in out:
            out.append(token)
    return out


def normalize_page_ids(value: Any) -> list[str]:
    if isinstance(value, (list, tuple, set)):
        items = list(value)
    else:
        items = re.split(r"[\s,;|]+", str(value or ""))
    out = []
    for item in items:
        digits = re.sub(r"\D", "", str(item))
        if digits and digits not in out:
            out.append(digits)
    return out[:25]


def validate_harvest(payload: dict) -> tuple[Optional[dict], str]:
    countries = normalize_countries(payload.get("countries") or "US")
    if not countries:
        return None, "Give at least one two-letter country code (for example US, FR, DE)."
    if len(countries) > MAX_COUNTRIES:
        return None, f"Choose no more than {MAX_COUNTRIES} countries per harvest."
    query = str(payload.get("query") or "").strip()[:120]
    page_ids = normalize_page_ids(payload.get("page_ids"))
    try:
        limit = int(payload.get("limit") or 60)
    except (TypeError, ValueError):
        return None, "Ads per country must be a number."
    if not (1 <= limit <= 500):
        return None, "Ads per country must be between 1 and 500."
    try:
        min_days = int(payload.get("min_days") or 0)
    except (TypeError, ValueError):
        return None, "Active days must be a number."
    if not (0 <= min_days <= 3650):
        return None, "Active days must be between 0 and 3650."
    if not query and not page_ids:
        return None, "Enter a keyword to search, or one or more advertiser page IDs."
    return {
        "countries": countries,
        "query": query,
        "page_ids": page_ids,
        "limit": limit,
        "min_days": min_days,
    }, ""


def _now() -> str:
    return dt.datetime.now().isoformat(timespec="seconds")


class IntelManager:
    """One job at a time, in a worker thread; state is polled by the UI."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.thread: Optional[threading.Thread] = None
        self.job: Optional[dict] = None
        self.stop_event = threading.Event()
        self.logs: deque[dict] = deque(maxlen=800)
        self.last_verified_at = ""

    # ------------------------------------------------------------ state
    def running(self) -> bool:
        return bool(self.thread and self.thread.is_alive())

    def state(self) -> dict:
        return {
            "running": self.running(),
            "job": self.job,
            "log": list(self.logs)[-200:],
            "mode": proxy_mode_label(),
        }

    def log(self, text: str) -> None:
        entry = {"at": dt.datetime.now().strftime("%H:%M:%S"), "text": str(text)[:600]}
        self.logs.append(entry)
        if self.job is not None:
            self.job.setdefault("log", []).append(entry)
            del self.job["log"][:-200]
            try:
                job_store.log(self.job["id"], text)
            except Exception:
                pass

    def stop(self) -> bool:
        if not self.running():
            return False
        self.stop_event.set()
        self.log("Stop requested; the active Meta session finishes its current step.")
        return True

    # ------------------------------------------------------------ start
    def _claim(self, kind: str, params: dict) -> tuple[Optional[dict], str]:
        with self.lock:
            if self.running():
                return None, "A job is already running. This request was not queued."
            self.stop_event.clear()
            job = {
                "id": dt.datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6],
                "kind": kind,
                "status": "running",
                "started": _now(),
                "ended": "",
                "message": "",
                "params": params,
                "progress": {"phase": "starting", "ads": 0, "countries_done": 0,
                             "countries_total": len(params.get("countries") or []), "current": ""},
                "errors": [],
                "log": [],
            }
            self.job = job
            try:
                job_store.create(kind, params, job_id=job["id"])
                job_store.progress(job["id"], status="running", current="starting",
                                   progress_total=int(params.get("limit") or 0))
            except Exception:
                pass
        return job, ""

    def start_harvest(self, payload: dict) -> tuple[Optional[str], str]:
        params, error = validate_harvest(payload)
        if error or params is None:
            return None, error
        job, error = self._claim("harvest", params)
        if error or job is None:
            return None, error
        self.thread = threading.Thread(target=self._run_harvest, args=(job, params), daemon=True)
        self.thread.start()
        return job["id"], ""

    def start_verification(self, payload: Optional[dict] = None) -> tuple[Optional[str], str]:
        payload = payload or {}
        raw_ids = payload.get("ad_ids") or []
        if isinstance(raw_ids, str):
            raw_ids = re.split(r"[\s,;|]+", raw_ids)
        ad_ids = []
        for item in raw_ids:
            ad_id = "".join(ch for ch in str(item) if ch.isdigit())
            if ad_id and ad_id not in ad_ids:
                ad_ids.append(ad_id)
            if len(ad_ids) >= 50:
                break
        if ad_ids:
            params = {"ad_ids": ad_ids, "scope": payload.get("scope") or "selected",
                      "max_age_hours": VERIFY_MAX_AGE_HOURS, "limit": len(ad_ids)}
            job, error = self._claim("verify", params)
            if error or job is None:
                return None, error
            self.thread = threading.Thread(target=self._run_verify_ids, args=(job, params), daemon=True)
            self.thread.start()
            return job["id"], ""
        try:
            limit = int(payload.get("limit") or 25)
        except (TypeError, ValueError):
            return None, "Verification batch size must be a number."
        if not (1 <= limit <= 200):
            return None, "Verification batch size must be between 1 and 200."
        params = {"limit": limit, "max_age_hours": VERIFY_MAX_AGE_HOURS, "scope": "pending"}
        job, error = self._claim("verify", params)
        if error or job is None:
            return None, error
        self.thread = threading.Thread(target=self._run_verify, args=(job, params), daemon=True)
        self.thread.start()
        return job["id"], ""

    # ------------------------------------------------------------ harvest worker
    def _finish(self, job: dict, status: str, message: str = "", counts: Optional[dict] = None) -> None:
        job["status"] = status
        job["ended"] = _now()
        job["message"] = message
        job["progress"]["phase"] = status
        try:
            job_store.finish(job["id"], status, message=message, **(counts or {}))
        except Exception:
            pass
        self.log(f"Job {job['id']} {status}. {message}".strip())

    def _enrich(self, records: list[dict]) -> int:
        domains = [domain_of(record.get("landing_url") or "") for record in records]
        domains = [domain for domain in domains if domain]
        if not domains:
            return 0
        try:
            results = detect_domains(domains)
        except Exception as exc:
            self.log(f"Shopify detection unavailable ({type(exc).__name__}).")
            return 0
        for domain, found in results.items():
            store.save_shopify(domain, found)
        shopify = sum(1 for found in results.values() if found)
        if results:
            self.log(f"Storefront check: {shopify} Shopify shop(s) of {len(results)} domain(s).")
        return shopify

    def _run_harvest(self, job: dict, params: dict) -> None:
        run_id = store.start_run("harvest", params["countries"], params["query"], params["min_days"])
        inserted = updated = shopify = queried = invalid = failed = 0
        errors: list[str] = job["errors"]
        ingestor = MetaAdLibraryIngestor(log=self.log, pool=ProxyPool())
        if not ingestor.pool.enabled:
            self.log("$0 mode: harvesting from Meta on this host's direct IP, no paid API.")
        else:
            self.log(f"Residential proxy rotation enabled ({len(ingestor.pool.servers)} endpoint(s)).")
        try:
            targets: list[tuple[str, str, str]] = []
            if params["page_ids"]:
                for country in params["countries"]:
                    for page_id in params["page_ids"]:
                        targets.append((country, "", page_id))
            else:
                targets = [(country, params["query"], "") for country in params["countries"]]

            for index, (country, query, page_id) in enumerate(targets, start=1):
                if self.stop_event.is_set():
                    break
                label = f"{country}" + (f" · page {page_id}" if page_id else f" · '{query}'")
                job["progress"].update(phase="harvesting", current=label,
                                       countries_done=index - 1)
                self.log(f"Harvesting {label} directly from Meta Ad Library.")
                try:
                    outcome = ingestor.harvest(
                        country,
                        query=query,
                        page_id=page_id,
                        limit=params["limit"],
                        max_seconds=min(600.0, 60.0 + params["limit"] * 1.6),
                    )
                except IngestionError as exc:
                    failed += 1
                    message = f"{label}: {exc}"
                    errors.append(message)
                    self.log(message)
                    self._progress(job, queried, inserted, updated, invalid, failed, index, label)
                    continue
                except Exception as exc:
                    failed += 1
                    message = f"{label}: {type(exc).__name__}: {exc}"
                    errors.append(message)
                    self.log(message)
                    self._progress(job, queried, inserted, updated, invalid, failed, index, label)
                    continue

                records = outcome.records
                queried += len(records)
                if params["min_days"]:
                    kept = [record for record in records
                            if (record.get("days_active") or 0) >= params["min_days"]]
                    invalid += len(records) - len(kept)
                    records = kept
                result = store.upsert_ads(records)
                inserted += result["inserted"]
                updated += result["updated"]
                for record in records[:200]:
                    try:
                        intel.record_observation(record["ad_archive_id"], job_id=job["id"], payload={
                            "page_id": record.get("page_id"), "page_name": record.get("page_name"),
                            "status": record.get("verification_status"),
                            "days_active": record.get("days_active")})
                    except Exception:
                        pass
                job["progress"].update(ads=inserted + updated, countries_done=index)
                self._progress(job, queried, inserted, updated, invalid, failed, index, label)
                self.log(f"{label}: {len(records)} ad(s) stored from Meta's own GraphQL payload "
                         f"({result['inserted']} new, {result['updated']} refreshed).")
                shopify += self._enrich(records)

            status = "stopped" if self.stop_event.is_set() else "finished"
            store.finish_run(run_id, status, inserted, updated, 0, "; ".join(errors)[:500])
            store.rescore_all()
            message = f"{inserted + updated} ad(s) directly from Meta; {shopify} Shopify storefront(s)."
            if errors:
                message += f" {len(errors)} target(s) could not be read."
            self._finish(job, status, message, counts={
                "records_queried": queried, "records_returned": queried,
                "new_ads": inserted, "existing_ads": updated,
                "invalid_records": invalid, "failed_records": failed,
                "progress_done": len(params["countries"]),
                "progress_total": len(params["countries"]),
            })
        except Exception as exc:
            store.finish_run(run_id, "failed", inserted, updated, 0, f"{type(exc).__name__}: {exc}")
            self.log(f"Harvest failed: {type(exc).__name__}: {exc}")
            self._finish(job, "failed", f"{type(exc).__name__}: {exc}", counts={
                "records_queried": queried, "new_ads": inserted, "existing_ads": updated,
                "invalid_records": invalid, "failed_records": failed + 1,
            })

    def _progress(self, job: dict, queried: int, inserted: int, updated: int,
                  invalid: int, failed: int, done: int, label: str) -> None:
        try:
            job_store.progress(job["id"], records_queried=queried, records_returned=queried,
                               new_ads=inserted, existing_ads=updated, invalid_records=invalid,
                               failed_records=failed, progress_done=done, current=label)
        except Exception:
            pass

    # ------------------------------------------------------------ verify worker
    def _run_verify(self, job: dict, params: dict) -> None:
        run_id = store.start_run("verify", [], "", 0)
        job["progress"]["phase"] = "verifying"
        self.log("Re-checking stored ad_archive_id records directly on Meta Ad Library.")
        try:
            ids = verify_service.pending_ids(limit=params["limit"],
                                             max_age_hours=params["max_age_hours"])
            if not ids:
                store.finish_run(run_id, "finished", 0, 0, 0)
                self._finish(job, "finished", "No stored ad is old enough to need a re-check.")
                return
            job["progress"].update(total=len(ids), done=0)
        except Exception as exc:
            store.finish_run(run_id, "failed", 0, 0, 0, f"{type(exc).__name__}: {exc}")
            self.log(f"Verification failed: {type(exc).__name__}: {exc}")
            self._finish(job, "failed", f"{type(exc).__name__}: {exc}")
            return
        self._verify_ids(job, ids, run_id)

    def _run_verify_ids(self, job: dict, params: dict) -> None:
        ids = params.get("ad_ids") or []
        run_id = store.start_run("verify", [], "", 0)
        job["progress"].update(phase="verifying", total=len(ids), done=0)
        self.log(f"Verifying {len(ids)} selected ad(s) directly on Meta Ad Library.")
        self._verify_ids(job, ids, run_id)

    def _verify_ids(self, job: dict, ids: list[str], run_id: str = "") -> None:
        try:
            outcome = verify_service.verify_ads(ids, job_id=job["id"], log=self.log)
            counts = outcome["counts"]
            confirmed = counts["confirmed"] + counts["ended"]
            job["progress"].update(done=counts["checked"], total=len(ids),
                                   confirmed=counts["confirmed"], unavailable=counts["unavailable"])
            self.last_verified_at = _now()
            if run_id:
                store.finish_run(run_id, "finished", 0, 0, confirmed,
                                 "" if counts["checked"] else "No ad was eligible for verification.")
            message = (f"{counts['checked']} ad(s) checked on Meta: {counts['confirmed']} active, "
                       f"{counts['ended']} ended, {counts['not_found']} not found, "
                       f"{counts['unavailable']} source unavailable.")
            status = "failed" if counts["checked"] and not (counts["confirmed"] or counts["ended"]
                                                            or counts["not_found"]) else "finished"
            self._finish(job, status, message, counts={
                "records_verified": confirmed,
                "verification_failed": counts["failed"] + counts["unavailable"] + counts["not_found"],
                "progress_done": counts["checked"], "progress_total": len(ids)})
        except Exception as exc:
            if run_id:
                store.finish_run(run_id, "failed", 0, 0, 0, f"{type(exc).__name__}: {exc}")
            self.log(f"Verification failed: {type(exc).__name__}: {exc}")
            self._finish(job, "failed", f"{type(exc).__name__}: {exc}")


class ContinuousVerifier(threading.Thread):
    """Periodic worker: keeps stored proofs current and marks ended ads."""

    def __init__(self, manager_instance: IntelManager, interval_minutes: int = VERIFY_INTERVAL_MINUTES,
                 max_age_hours: float = VERIFY_MAX_AGE_HOURS):
        super().__init__(name="meta-intel-verifier", daemon=True)
        self.manager = manager_instance
        self.interval = max(5, int(interval_minutes)) * 60
        self.max_age_hours = max_age_hours
        self.stopped = threading.Event()
        self.last_pass = 0.0

    def run(self) -> None:
        # Give the web server a moment, then check once an hour whether proofs are stale.
        self.stopped.wait(45)
        while not self.stopped.is_set():
            try:
                if time.time() - self.last_pass >= self.interval and not self.manager.running():
                    pending = store.pending_verification(limit=1, max_age_hours=self.max_age_hours)
                    if pending:
                        self.manager.start_verification({"limit": 25})
                        self.last_pass = time.time()
            except Exception:
                pass
            self.stopped.wait(60)

    def stop(self) -> None:
        self.stopped.set()


MANAGER: Optional[IntelManager] = None
WORKER: Optional[ContinuousVerifier] = None


def manager() -> IntelManager:
    global MANAGER
    if MANAGER is None:
        MANAGER = IntelManager()
    return MANAGER


def start_continuous_verifier() -> Optional[ContinuousVerifier]:
    global WORKER
    if not AUTO_VERIFY:
        return None
    if WORKER and WORKER.is_alive():
        return WORKER
    WORKER = ContinuousVerifier(manager())
    WORKER.start()
    return WORKER
