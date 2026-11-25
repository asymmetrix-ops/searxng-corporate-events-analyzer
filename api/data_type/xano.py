"""
xano.py — Xano access for the Data Type card generator (card_key data_type_product_selling).

- GET  {candidates group}/data_type/candidates   companies that still need a Data type card
- POST {scan group}/profile_card_drafts          saves the generated card as a draft
- (no profile_card_attempts calls: standalone, not part of the daily scanner)

Auth is the same service-login used by the other generators (XANO_EMAIL / XANO_PASSWORD),
cached and refreshed once on 401. Drafts are never published here; a human reviews them.
"""

from __future__ import annotations

import json
import os
import threading
import time
from typing import Any, Dict, List, Optional

import requests

from api.auth import xano_client

_BASE = os.getenv("XANO_BASE_URL", "https://xdil-abvj-o7rq.e2.xano.io").rstrip("/")
_AUTH_PATH = os.getenv("XANO_AUTH_PATH", "/api:vnXelut6/auth/service-login")
_CANDIDATES_GROUP = os.getenv("XANO_DATA_TYPE_GROUP", "/api:ZOgNudGF")
_SCAN_GROUP = os.getenv("XANO_SCAN_GROUP", "/api:VP2Spm80")

CARD_KEY = "data_type_product_selling"
PROMPT_VERSION = os.getenv("DATA_TYPE_PROMPT_VERSION", "data_type_product_selling@v1")
_TIMEOUT = 60
_RETRIES = 3

def _call(method: str, url: str, **kwargs) -> requests.Response:
    """Bearer-auth call: one re-login on 401, retries on 5xx/429/network errors."""
    kwargs.setdefault("timeout", _TIMEOUT)
    relogged = False
    last: Optional[Exception] = None
    for attempt in range(1, _RETRIES + 1):
        try:
            r = xano_client.request(method, url, **kwargs)
            if r.status_code == 429 or r.status_code >= 500:
                raise requests.HTTPError(f"{r.status_code} {r.text[:200]}", response=r)
            return r
        except requests.RequestException as exc:
            last = exc
            time.sleep(2 ** attempt)
    raise last  # type: ignore[misc]


def get_candidates(limit: int = 20) -> List[Dict[str, Any]]:
    """GET /data_type/candidates. limit=0 returns every candidate (Xano semantics)."""
    r = _call(
        "GET",
        f"{_BASE}{_CANDIDATES_GROUP}/data_type/candidates",
        params={"limit": limit},
        timeout=120,
    )
    r.raise_for_status()
    data = r.json()
    items = data.get("items") if isinstance(data, dict) else data
    return [i for i in (items or []) if isinstance(i, dict)]


def save_draft(company_id: int, payload: Dict[str, Any], trigger_source: str = "data_type_api") -> str:
    """POST /profile_card_drafts. Returns 'saved' or 'duplicate'; raises on failure."""
    r = _call(
        "POST",
        f"{_BASE}{_SCAN_GROUP}/profile_card_drafts",
        json={
            "company_id": company_id,
            "card_key": CARD_KEY,
            "payload": payload,
            "prompt_version": PROMPT_VERSION,
            "trigger_source": trigger_source,
        },
    )
    if r.status_code == 409:
        return "duplicate"
    if not r.ok:
        raise RuntimeError(f"save draft: {r.status_code} {r.text[:300]}")
    try:
        created = r.json().get("created", True)
    except ValueError:
        return "saved"
    return "saved" if created else "duplicate"
