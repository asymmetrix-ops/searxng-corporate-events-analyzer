"""
xano.py — thin client for the "Peers & Competitors" Xano API group.

Base: https://xdil-abvj-o7rq.e2.xano.io/api:1HMAPNSY/v1/{endpoint}
All endpoints in this group are public (no bearer auth) — unlike the
products_users / ia_writer groups, which require XANO_EMAIL/PASSWORD login.
"""

from __future__ import annotations

import os
import time
from typing import Any, Dict, List, Optional

import requests

_BASE = os.getenv("XANO_BASE_URL", "https://xdil-abvj-o7rq.e2.xano.io").rstrip("/")
_GROUP = "/api:1HMAPNSY"
_TIMEOUT = 20
# search_competitors and get_corporate_events (with large filter_company_ids
# lists) appear to do real-time scoring/filtering work server-side rather
# than a plain indexed lookup — 20s isn't reliably enough headroom for them,
# observed as a hard ReadTimeout on search_competitors for company_id=6598.
_TIMEOUT_SLOW = 120

_RETRYABLE = (requests.exceptions.Timeout, requests.exceptions.ConnectionError)
_MAX_RETRIES = 3
_RETRY_BACKOFF_SEC = 2.0


def _request(method: str, url: str, timeout: float, **kwargs) -> requests.Response:
    """requests call with retry-on-timeout/connection-error only — never
    retries on a real HTTP error status (4xx/5xx), only on the connection
    actually failing to complete."""
    last_exc: Optional[Exception] = None
    for attempt in range(_MAX_RETRIES + 1):
        try:
            resp = requests.request(method, url, timeout=timeout, **kwargs)
            resp.raise_for_status()
            return resp
        except _RETRYABLE as exc:
            last_exc = exc
            if attempt < _MAX_RETRIES:
                print(
                    f"[competitors/xano] {method} {url} attempt {attempt + 1} failed ({exc!r}) — "
                    f"retrying in {_RETRY_BACKOFF_SEC * (attempt + 1)}s",
                    flush=True,
                )
                time.sleep(_RETRY_BACKOFF_SEC * (attempt + 1))
                continue
            raise
    raise last_exc  # pragma: no cover — loop always returns or raises above


def _get(endpoint: str, params: Optional[Dict[str, Any]] = None, timeout: float = _TIMEOUT) -> Any:
    resp = _request("GET", f"{_BASE}{_GROUP}/{endpoint}", timeout=timeout, params=params or {})
    return resp.json()


def _post(endpoint: str, payload: Optional[Dict[str, Any]] = None, timeout: float = _TIMEOUT) -> Any:
    resp = _request("POST", f"{_BASE}{_GROUP}/{endpoint}", timeout=timeout, json=payload or {})
    return resp.json()


def _patch(endpoint: str, payload: Optional[Dict[str, Any]] = None, timeout: float = _TIMEOUT) -> Any:
    resp = _request("PATCH", f"{_BASE}{_GROUP}/{endpoint}", timeout=timeout, json=payload or {})
    return resp.json()


def get_company_details(company_id: int) -> Optional[Dict[str, Any]]:
    """GET /get_company_details — returns None if the company has no row."""
    rows = _get("get_company_details", {"company_id": company_id})
    if isinstance(rows, list) and rows:
        return rows[0]
    return None


def get_financial_metrics(company_id: int, year: Optional[int] = None) -> List[Dict[str, Any]]:
    """GET /get_financial_metrics — full history (newest first) unless year is given."""
    params: Dict[str, Any] = {"company_id": company_id}
    if year is not None:
        params["year"] = year
    rows = _get("get_financial_metrics", params)
    return rows if isinstance(rows, list) else []


def get_corporate_events(
    filter_company_ids: Optional[List[int]] = None,
    deal_types: Optional[List[str]] = None,
    deal_status: Optional[List[str]] = None,
    page: int = 1,
    per_page: int = 50,
) -> Dict[str, Any]:
    """POST /get_corporate_events — single page; caller paginates via curPage/nextPage."""
    payload: Dict[str, Any] = {"Page": page, "Per_page": min(per_page, 50)}
    if filter_company_ids:
        payload["filter_company_ids"] = filter_company_ids
    if deal_types:
        payload["deal_types"] = deal_types
    if deal_status:
        payload["Deal_Status"] = deal_status
    return _post("get_corporate_events", payload, timeout=_TIMEOUT_SLOW)


def get_all_corporate_events(
    filter_company_ids: List[int],
    deal_types: Optional[List[str]] = None,
    deal_status: Optional[List[str]] = None,
    max_pages: int = 5,
) -> List[Dict[str, Any]]:
    """Paginate get_corporate_events until exhausted or max_pages hit."""
    items: List[Dict[str, Any]] = []
    page = 1
    while page <= max_pages:
        data = get_corporate_events(filter_company_ids, deal_types, deal_status, page=page)
        batch = data.get("items", []) or []
        items.extend(batch)
        if not data.get("nextPage"):
            break
        page = data["nextPage"]
    return items


def search_competitors(company_id: int, per_page: int = 50, offset: int = 1) -> Dict[str, Any]:
    """GET /search_competitors — single page. `offset` here is a page number per the API.
    Uses the slow timeout — this endpoint appears to score/filter the whole
    candidate pool server-side rather than a plain indexed lookup."""
    return _get(
        "search_competitors",
        {"company_id": company_id, "Per_page": per_page, "Offset": offset},
        timeout=_TIMEOUT_SLOW,
    )


def search_competitors_all(company_id: int, max_pages: int = 4) -> Dict[str, Any]:
    """Paginate search_competitors, merging in_db_peers across pages.

    Caps at max_pages (default 4 * 50 = 200 candidates) — the raw pool can run
    into the hundreds and is dominated by long-tail keyword matches once past
    the first few pages, so unbounded pagination buys little signal for a lot
    of extra Xano calls downstream.
    """
    first = search_competitors(company_id, per_page=50, offset=1)
    peers = list(first.get("in_db_peers", []) or [])
    target_company = first.get("target_company", {})
    match_breakdown = first.get("match_breakdown", {})
    page = first.get("nextPage")
    pages_fetched = 1
    while page and pages_fetched < max_pages:
        try:
            nxt = search_competitors(company_id, per_page=50, offset=page)
        except _RETRYABLE as exc:
            # Page 1 already gave a usable, score-ranked pool; a timeout on a
            # long-tail page shouldn't reject the whole run.
            print(f"[competitors/xano] search_competitors page {page} gave up ({exc!r}) — using {len(peers)} candidates from {pages_fetched} page(s)", flush=True)
            break
        peers.extend(nxt.get("in_db_peers", []) or [])
        page = nxt.get("nextPage")
        pages_fetched += 1
    return {
        "target_company": target_company,
        "in_db_peers": peers,
        "match_breakdown": match_breakdown,
        "pages_fetched": pages_fetched,
        "truncated": bool(page),
    }


_REVERSE_GROUP = os.getenv("XANO_COMPETITORS_OF_GROUP", "/api:lqZy8LiD:develop")


def competitors_of_company(company_id: int) -> List[Dict[str, Any]]:
    """GET competitors_of_company — companies that analyst-written content
    (Company Analysis) links to `company_id`: i.e. other companies whose
    competitor list includes it, plus that list's other members. Returns
    [{id, name, url, sources}]."""
    resp = _request(
        "GET", f"{_BASE}{_REVERSE_GROUP}/competitors_of_company",
        timeout=_TIMEOUT_SLOW, params={"company_id": company_id},
    )
    resp.raise_for_status()
    rows = resp.json()
    return rows if isinstance(rows, list) else []


def write_competitors(
    company_id: int,
    peers: Optional[List[int]] = None,
    potential_acquirers: Optional[List[int]] = None,
    acquisition_targets: Optional[List[int]] = None,
    force_overwrite: bool = False,
    source: str = "AI",
) -> Dict[str, Any]:
    """PATCH /write_competitors. Everything this service writes is agent output,
    so it is tagged source="AI" (the Xano endpoint defaults to "Human")."""
    payload = {
        "company_id": company_id,
        "peers": peers or [],
        "potential_acquirers": potential_acquirers or [],
        "acquisition_targets": acquisition_targets or [],
        "force_overwrite": force_overwrite,
        "source": source,
    }
    return _patch("write_competitors", payload)


def search_companies(query: str, per_page: int = 10) -> List[Dict[str, Any]]:
    """GET /search_companies — simple name search (ILIKE)."""
    rows = _get("search_companies", {"query": query, "per_page": per_page, "Offset": 1})
    return rows if isinstance(rows, list) else []


def search_companies_advanced(payload: Dict[str, Any]) -> Dict[str, Any]:
    """POST /search_companies_advanced."""
    return _post("search_companies_advanced", payload)
