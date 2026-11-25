"""Service (per-app) tokens: identify the caller through Xano `hades/service_me` and check its scopes for the path.

A service token is an `API Applications` token from `hades/service_login_v2`. Each app has its own client_id and a list
of scopes stored in Xano. A request with a service token is allowed only when one of its scopes is listed for the path
below. Paths that are not listed are denied for service tokens (default deny). User tokens are not affected.
"""

from __future__ import annotations

import os
import time
from typing import Dict, List, Optional, Tuple

import requests

XANO_BASE_URL = os.getenv("XANO_BASE_URL", "https://xdil-abvj-o7rq.e2.xano.io").rstrip("/")
SERVICE_ME_PATH = os.getenv("XANO_SERVICE_ME_PATH", "/api:vnXelut6/hades/service_me")

# Path prefix -> scopes of which the caller needs ANY ONE. First match wins. Edit here to open a route to a new scope.
SCOPE_RULES: List[Tuple[str, Tuple[str, ...]]] = [
    ("/api/da-classifier", ("search_engine.da_classifier",)),
    ("/api/mcp-detector", ("search_engine.mcp_detector",)),
    ("/analyze", ("search_engine.analyze",)),
    ("/smart_enrich_event", ("search_engine.analyze",)),
    ("/enrich_event", ("search_engine.analyze",)),
    ("/extract_event_meta", ("search_engine.analyze",)),
    ("/ai_extract_event_from_url", ("search_engine.analyze",)),
    ("/counterparty_company_lookup", ("search_engine.analyze",)),
    ("/companies_search", ("search_engine.analyze",)),
    ("/investors_search", ("search_engine.analyze",)),
    ("/api/dataset-import", ("search_engine.dataset_import",)),
    ("/ce_check", ("search_engine.ce_check",)),  # /ce_check and /ce_check/full_enrich (CMS server)
    # profile-completeness: descriptions, classification, products & users, competitors
    ("/generate_description", ("search_engine.profile_generate",)),
    ("/api/company-classification", ("search_engine.profile_generate",)),
    ("/api/products-users", ("search_engine.profile_generate",)),
    ("/api/competitors", ("search_engine.profile_generate",)),
]

_CACHE_TTL_SEC = float(os.getenv("SERVICE_TOKEN_CACHE_SEC", "60"))  # a deactivated app is cut off within this time
_cache: Dict[str, Tuple[Optional[dict], float]] = {}


def _scope_names(raw) -> List[str]:
    """Scope names from whatever Xano returns: strings, {"name"/"scope": ...} rows, one comma-separated string; no repeats."""
    if isinstance(raw, str):
        raw = raw.split(",")
    names: List[str] = []
    for item in raw or []:
        if isinstance(item, dict):
            item = item.get("name") or item.get("scope") or item.get("key") or ""
        name = str(item).strip()
        if name and name not in names:
            names.append(name)
    return names


def required_scopes(path: str) -> Optional[Tuple[str, ...]]:
    for prefix, scopes in SCOPE_RULES:
        if path == prefix or path.startswith(prefix + "/"):
            return scopes
    return None


def resolve_service_token(token: str) -> Optional[dict]:
    """Return {"client_id", "app_id", "scopes"} for a valid, active service token, else None (e.g. a user token)."""
    if not token or len(token) < 20:
        return None
    now = time.monotonic()
    hit = _cache.get(token)
    if hit and hit[1] > now:
        return hit[0]

    info: Optional[dict] = None
    try:
        resp = requests.get(
            f"{XANO_BASE_URL}{SERVICE_ME_PATH}",
            headers={"Authorization": f"Bearer {token}"},
            timeout=8,
        )
        if resp.status_code == 200:
            data = resp.json() or {}
            info = {
                "client_id": data.get("client_id"),
                "app_id": data.get("app_id"),
                "scopes": _scope_names(data.get("scopes")),
            }
        elif resp.status_code >= 500:
            return None  # do not cache an outage; the caller falls back to user-token validation
    except requests.RequestException:
        return None

    if len(_cache) > 500:
        _cache.clear()
    _cache[token] = (info, now + _CACHE_TTL_SEC)
    return info


def service_allowed(path: str, info: dict) -> bool:
    need = required_scopes(path)
    if not need:
        return False  # default deny
    return any(s in info.get("scopes", []) for s in need)
