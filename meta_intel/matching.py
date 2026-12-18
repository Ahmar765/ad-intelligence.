"""Deterministic matching and evidence scoring.

No language model can authorize ``META_VERIFIED``. A candidate reaches that
state only with an exact Meta identifier, or with a confirmed advertiser/page
identity plus at least two corroborating signals (copy, headline, destination,
creative) and a score above the configured threshold. Every component is stored
so a decision can be audited later.
"""
from __future__ import annotations

import difflib
import hashlib
import io
import ipaddress
import re
import socket
from typing import Any, Optional
from urllib.parse import urlparse

import requests

VERIFIED = "META_VERIFIED"
MATCH_CANDIDATE = "MATCH_CANDIDATE"
REVIEW_REQUIRED = "REVIEW_REQUIRED"
UNMATCHED = "UNMATCHED"
PENDING = "PENDING"
SOURCE_UNAVAILABLE = "SOURCE_UNAVAILABLE"
RATE_LIMITED = "RATE_LIMITED"
VERIFICATION_FAILED = "VERIFICATION_FAILED"
NEEDS_RE_VERIFICATION = "NEEDS_RE_VERIFICATION"

# Weights sum to 1.20 because not every signal is present for every pair; the
# score is the weighted sum of the signals that exist, capped at 1.0.
WEIGHTS = {
    "meta_ad_id": 1.00,
    "page_id": 0.30,
    "advertiser_exact": 0.26,
    "advertiser_fuzzy": 0.12,
    "text": 0.20,
    "headline": 0.08,
    "domain": 0.14,
    "creative": 0.15,
    "country": 0.02,
    "date": 0.03,
}

# Identity plus two independent corroborating signals clears this bar. A brand
# name on its own (0.26) can never reach it.
VERIFIED_MIN_SCORE = 0.58
MATCH_MIN_SCORE = 0.55
REVIEW_MIN_SCORE = 0.38

NOISE_DOMAINS = ("criteo.com", "doubleclick.net", "fbcdn.net", "facebook.com", "fb.com")


def normalize_text(value: Any) -> str:
    text = str(value or "")
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"\{\{[^}]+\}\}", " ", text)
    text = re.sub(r"https?://\S+", " ", text)
    text = re.sub(r"[^\w\s]", " ", text.lower())
    return re.sub(r"\s+", " ", text).strip()


def normalize_advertiser(value: Any) -> str:
    text = normalize_text(value)
    for suffix in ("official", "shop", "store", "global", "inc", "ltd", "llc"):
        text = re.sub(rf"\b{suffix}\b", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def similarity(a: Any, b: Any) -> float:
    left, right = normalize_text(a), normalize_text(b)
    if not left or not right:
        return 0.0
    return round(difflib.SequenceMatcher(None, left, right).ratio(), 4)


def domain_of(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    if "://" not in text:
        text = "https://" + text
    try:
        host = urlparse(text).hostname or ""
    except ValueError:
        return ""
    host = host.lower().lstrip("www.")
    return "" if host in NOISE_DOMAINS else host


def fingerprint(source: str, source_ad_id: str, advertiser: str, text: str,
                domain: str, media_url: str = "") -> str:
    if source_ad_id:
        key = f"{source}|{source_ad_id}"
    else:
        key = "|".join((source, normalize_advertiser(advertiser), normalize_text(text), domain, media_url))
    return hashlib.sha256(key.encode("utf-8", "ignore")).hexdigest()


def score_pair(candidate: dict, meta: dict, creative_similarity: Optional[float] = None) -> dict:
    """Compare one candidate against one normalized Meta record."""
    signals: list[dict] = []
    score = 0.0
    reasons: list[str] = []

    candidate_meta_id = str(candidate.get("meta_ad_id") or "").strip()
    meta_id = str(meta.get("meta_ad_id") or meta.get("source_ad_id") or "").strip()
    if candidate_meta_id and meta_id and candidate_meta_id == meta_id:
        signals.append({"name": "meta_ad_id", "value": "exact", "weight": WEIGHTS["meta_ad_id"],
                        "note": "Same native Meta ad identifier."})
        return {
            "score": 1.0,
            "decision": VERIFIED,
            "signals": signals,
            "identity": "meta_ad_id",
            "corroboration": 3,
            "reasons": ["Exact Meta ad identifier confirmed against the source."],
            "meta": meta,
        }

    page_left = str(candidate.get("page_id") or "").strip()
    page_right = str(meta.get("page_id") or "").strip()
    page_exact = bool(page_left and page_right and page_left == page_right)
    if page_exact:
        score += WEIGHTS["page_id"]
        signals.append({"name": "page_id", "value": page_left, "weight": WEIGHTS["page_id"],
                        "note": "Same Facebook Page ID."})
        reasons.append("Facebook Page ID matches exactly.")

    left_adv = normalize_advertiser(candidate.get("advertiser") or candidate.get("brand"))
    right_adv = normalize_advertiser(meta.get("advertiser") or meta.get("brand"))
    adv_sim = similarity(left_adv, right_adv)
    adv_exact = bool(left_adv and right_adv and left_adv == right_adv)
    if adv_exact:
        score += WEIGHTS["advertiser_exact"]
        signals.append({"name": "advertiser", "value": "exact", "weight": WEIGHTS["advertiser_exact"],
                        "note": left_adv})
        reasons.append("Advertiser name matches after normalization.")
    elif adv_sim >= 0.8:
        weight = round(WEIGHTS["advertiser_fuzzy"] * adv_sim, 4)
        score += weight
        signals.append({"name": "advertiser", "value": f"{adv_sim:.2f} similar", "weight": weight,
                        "note": f"{left_adv or '—'} vs {right_adv or '—'}"})

    text_sim = similarity(candidate.get("ad_text"), meta.get("ad_text"))
    if text_sim > 0:
        weight = round(WEIGHTS["text"] * text_sim, 4)
        score += weight
        signals.append({"name": "text", "value": f"{text_sim:.2f}", "weight": weight,
                        "note": "Primary copy similarity."})
    headline_sim = similarity(candidate.get("headline"), meta.get("headline"))
    if headline_sim > 0:
        weight = round(WEIGHTS["headline"] * headline_sim, 4)
        score += weight
        signals.append({"name": "headline", "value": f"{headline_sim:.2f}", "weight": weight,
                        "note": "Headline similarity."})

    left_domain = candidate.get("domain") or domain_of(candidate.get("landing_url"))
    right_domain = meta.get("domain") or domain_of(meta.get("landing_url"))
    domain_match = bool(left_domain and right_domain and left_domain == right_domain)
    if domain_match:
        score += WEIGHTS["domain"]
        signals.append({"name": "domain", "value": left_domain, "weight": WEIGHTS["domain"],
                        "note": "Same landing domain."})
        reasons.append("Landing domain matches.")

    creative = creative_similarity
    if creative is None:
        creative = 0.0
    if creative > 0:
        weight = round(WEIGHTS["creative"] * creative, 4)
        score += weight
        signals.append({"name": "creative", "value": f"{creative:.2f}", "weight": weight,
                        "note": "Perceptual image similarity."})

    if str(candidate.get("country") or "").upper() == str(meta.get("country") or "").upper() != "":
        score += WEIGHTS["country"]
        signals.append({"name": "country", "value": candidate.get("country"), "weight": WEIGHTS["country"],
                        "note": "Same market."})

    date_sim = _date_proximity(candidate.get("published_at"), meta.get("published_at"))
    if date_sim > 0:
        weight = round(WEIGHTS["date"] * date_sim, 4)
        score += weight
        signals.append({"name": "date", "value": f"{date_sim:.2f}", "weight": weight,
                        "note": "Publication dates are close."})

    score = round(min(1.0, score), 4)
    identity = "page_id" if page_exact else ("advertiser" if adv_exact else
                                             ("advertiser_fuzzy" if adv_sim >= 0.92 else ""))
    corroboration = sum((text_sim >= 0.55, headline_sim >= 0.6, domain_match, creative >= 0.8))

    if identity and corroboration >= 2 and score >= VERIFIED_MIN_SCORE and identity in ("page_id", "advertiser"):
        decision = VERIFIED
        reasons.append(f"{corroboration} corroborating signals scored {score:.2f}.")
    elif identity and score >= MATCH_MIN_SCORE:
        decision = MATCH_CANDIDATE
        reasons.append("Identity matches, but corroboration is not strong enough for verification.")
    elif score >= REVIEW_MIN_SCORE:
        decision = REVIEW_REQUIRED
        reasons.append("Some similarity exists; a human should review it.")
    else:
        decision = UNMATCHED
        reasons.append("No sufficient identity or creative evidence.")
    return {
        "score": score,
        "decision": decision,
        "signals": signals,
        "identity": identity,
        "corroboration": corroboration,
        "reasons": reasons,
        "meta": meta,
        "creative_similarity": creative,
        "text_similarity": text_sim,
    }


def _date_proximity(left: Any, right: Any) -> float:
    import datetime as dt

    try:
        a = dt.date.fromisoformat(str(left)[:10])
        b = dt.date.fromisoformat(str(right)[:10])
    except (TypeError, ValueError):
        return 0.0
    gap = abs((a - b).days)
    if gap <= 3:
        return 1.0
    if gap <= 14:
        return 0.7
    if gap <= 45:
        return 0.4
    return 0.0


def best_match(candidate: dict, meta_records: list[dict],
               creative_lookup=None) -> dict:
    """Score every Meta row, return the strongest traceable decision."""
    best: Optional[dict] = None
    for meta in meta_records[:40]:
        creative = None
        if creative_lookup:
            try:
                creative = creative_lookup(candidate, meta)
            except Exception:
                creative = None
        result = score_pair(candidate, meta, creative)
        if best is None or result["score"] > best["score"]:
            best = result
    if best is None:
        return {
            "score": 0.0, "decision": UNMATCHED, "signals": [], "identity": "",
            "corroboration": 0, "reasons": ["Meta returned no comparable advertisement."],
            "meta": None, "creative_similarity": 0.0, "text_similarity": 0.0,
        }
    return best


# ------------------------------------------------------------------ images
def _safe_public_url(url: str) -> bool:
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False
    try:
        infos = socket.getaddrinfo(parsed.hostname, None)
    except socket.gaierror:
        return False
    for info in infos:
        try:
            address = ipaddress.ip_address(info[4][0])
        except ValueError:
            return False
        if address.is_private or address.is_loopback or address.is_link_local or address.is_reserved:
            return False
    return True


def dhash_url(url: str, timeout: float = 8.0) -> Optional[str]:
    """64-bit difference hash of a public image; None when unavailable."""
    if not url or not _safe_public_url(url):
        return None
    try:
        from PIL import Image
    except ImportError:
        return None
    try:
        with requests.get(url, stream=True, timeout=timeout,
                          headers={"User-Agent": "AdIntelligence/1.0"}) as response:
            if response.status_code != 200:
                return None
            if not str(response.headers.get("Content-Type") or "").startswith("image/"):
                return None
            if not _safe_public_url(response.url):
                return None
            buffer = io.BytesIO()
            size = 0
            for chunk in response.iter_content(64 * 1024):
                size += len(chunk)
                if size > 3 * 1024 * 1024:
                    return None
                buffer.write(chunk)
        image = Image.open(buffer).convert("L").resize((9, 8), Image.Resampling.LANCZOS)
        bits = 0
        for row in range(8):
            for col in range(8):
                bits = (bits << 1) | (image.getpixel((col, row)) > image.getpixel((col + 1, row)))
        return f"{bits:016x}"
    except Exception:
        return None


def hamming_similarity(left: str, right: str) -> float:
    try:
        distance = bin(int(left, 16) ^ int(right, 16)).count("1")
    except (TypeError, ValueError):
        return 0.0
    return round(1.0 - distance / 64.0, 4)


def image_similarity(candidate: dict, meta: dict) -> float:
    left = dhash_url(str(candidate.get("media_url") or ""))
    right = dhash_url(str(meta.get("media_url") or ""))
    if not left or not right:
        return 0.0
    return hamming_similarity(left, right)
