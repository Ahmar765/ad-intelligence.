"""Asynchronous Shopify storefront detection.

A storefront is confirmed only when the advertiser's own domain answers
``/products.json`` with a Shopify-shaped product list. This runs in a small
thread pool after ingestion so the HTTP round-trips never block the harvest.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from typing import Iterable, Optional
from urllib.parse import quote, urlparse

import requests

from .parser import domain_of, is_noise_domain

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/127.0.0.0 Safari/537.36"
)
TIMEOUT = 7


def _probe(domain: str) -> Optional[bool]:
    if not domain:
        return None
    if is_noise_domain(domain):
        return False
    if domain.endswith("myshopify.com"):
        return True
    for scheme in ("https", "http"):
        try:
            response = requests.get(
                f"{scheme}://{domain}/products.json?limit=1",
                timeout=TIMEOUT,
                headers={"User-Agent": UA, "Accept": "application/json"},
                allow_redirects=True,
            )
        except requests.RequestException:
            continue
        if response.status_code != 200:
            continue
        try:
            payload = response.json()
        except ValueError:
            continue
        if isinstance(payload, dict) and isinstance(payload.get("products"), list):
            return True
    return False


def detect_domain(domain: str) -> bool:
    return bool(_probe(domain))


def detect_landing_url(url: str) -> tuple[str, bool]:
    domain = domain_of(url)
    if not domain or is_noise_domain(domain):
        return domain, False
    return domain, detect_domain(domain)


def detect_domains(domains: Iterable[str], workers: int = 8) -> dict[str, bool]:
    unique = []
    for item in domains:
        host = domain_of(item) or str(item or "").strip().lower()
        if host and not is_noise_domain(host) and host not in unique:
            unique.append(host)
    if not unique:
        return {}
    results: dict[str, bool] = {}
    with ThreadPoolExecutor(max_workers=max(1, min(16, workers))) as pool:
        for host, found in zip(unique, pool.map(detect_domain, unique)):
            results[host] = bool(found)
    return results


def storefront_url(url: str) -> str:
    """A clickable storefront root for an ad's landing URL."""
    text = str(url or "").strip()
    if not text:
        return ""
    if "://" not in text:
        text = "https://" + text
    parsed = urlparse(text)
    if not parsed.hostname:
        return ""
    return f"{parsed.scheme}://{parsed.hostname}/"
