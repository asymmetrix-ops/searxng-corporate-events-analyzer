"""
xano.py — read-only Xano calls for /ce_check.

Unlike the helpers in server.py these RAISE on failure: the matcher must never
treat "Xano timed out" as "the company has no events", or every AI event would
be reported as missing.
"""

from __future__ import annotations

import json
import os
import re
from typing import Any, Dict, List, Optional

import requests

from api.auth import xano_client

_BASE = os.getenv("XANO_BASE_URL", "https://xdil-abvj-o7rq.e2.xano.io").rstrip("/")
_TIMEOUT = 30

_NAME_SUFFIX_RE = re.compile(
    r",?\s*(Inc\.?|Incorporated|Corp\.?|Corporation|Ltd\.?|Limited|LLC|LLP|PLC|Co\.?|Company|S\.A\.?|SA|N\.V\.?|NV|GmbH|AG|SE|B\.V\.?|BV)$",
    re.I,
)


_PROFILE_GROUP = "/api:GYQcK4au"  # Get_new_company lives here and needs a bearer token (the old 8Bv5PK4I path returns 404)
_PREFERRED_CURRENCY_ID = 15


def _get(path: str, params: Optional[Dict[str, Any]] = None, timeout: float = _TIMEOUT, auth: bool = False) -> Any:
    if auth:
        resp = xano_client.request("GET", f"{_BASE}{path}", params=params or {}, timeout=timeout)
    else:
        resp = requests.get(f"{_BASE}{path}", params=params or {}, timeout=timeout)
    resp.raise_for_status()
    return resp.json()


def fetch_company(company_id: int) -> Dict[str, Any]:
    """Company profile: name, website, sectors, management roles (current and past)."""
    data = _get(f"{_PROFILE_GROUP}/Get_new_company/{company_id}", {"preferred_currency_id": _PREFERRED_CURRENCY_ID}, auth=True)
    return data if isinstance(data, dict) else {}


def fetch_events(company_id: int) -> List[dict]:
    """All corporate events of a company, with counterparties (company_events)."""
    data = _get("/api:8Bv5PK4I/company_events", {"company_id": company_id})
    if isinstance(data, dict):  # tolerate wrapped responses
        data = data.get("New_Events_Wits_Advisors") or data.get("items") or data.get("events") or []
    if not isinstance(data, list):
        raise ValueError(f"company_events returned unexpected payload: {type(data).__name__}")
    return data


def lookup_company_id(name: str) -> Optional[int]:
    """Name → Xano company id through check_counterpaty (company_name only). None if not found."""
    raw = (name or "").strip()
    if not raw:
        return None
    candidates = [raw]
    cleaned = _NAME_SUFFIX_RE.sub("", raw).strip()
    if cleaned and cleaned.lower() != raw.lower():
        candidates.append(cleaned)
    for cand in candidates:
        try:
            data = _get("/api:8Bv5PK4I/check_counterpaty", {"linkedin_url": "", "company_name": cand}, timeout=10)
        except Exception as exc:
            print(f"[ce_check] check_counterpaty({cand!r}) failed: {exc}", flush=True)
            continue
        if isinstance(data, dict) and data.get("id"):
            return int(data["id"])
    return None


def parse_maybe_json(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except Exception:
            return value
    return value


_FINDINGS = "/api:ZOgNudGF/corporate_events_checker/company_findings"


def flatten_company_findings(data: dict) -> List[dict]:
    """The company_findings answer holds the findings in groups (missing_events, data_issues, other): one list, no repeats."""
    items: List[dict] = []
    seen = set()
    for group in ("missing_events", "data_issues", "other"):
        for f in data.get(group) or []:
            if isinstance(f, dict) and f.get("id") not in seen:
                seen.add(f.get("id"))
                items.append(f)
    return items


def fetch_stored_findings(company_id: int) -> List[dict]:
    """Every finding Xano holds for the company (status left empty = all statuses), grouped by the endpoint."""
    return flatten_company_findings(_get(_FINDINGS, {"company_id": company_id, "status": ""}, auth=True))
