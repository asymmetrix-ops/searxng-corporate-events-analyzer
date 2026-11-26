"""Outbound Xano auth for the search engine's own calls.

Preferred: this app's API Applications credentials (XANO_CLIENT_ID / XANO_CLIENT_SECRET, token from
POST /api:vnXelut6/hades/service_login_v2, valid 1 hour, scopes set on the API_Applications row).
Transitional fallback: the legacy shared account (XANO_EMAIL / XANO_PASSWORD). Xano endpoints that still
use `auth = "user"` reject a service token with 401, so such a call is retried once with the legacy token
and remembered (per path), until the endpoint gets an API Applications copy. Remove the fallback, and the
legacy variables, when every endpoint is migrated.
"""

from __future__ import annotations

import os
import re
import threading
import time
from typing import Dict, Optional

import requests

_BASE = os.getenv("XANO_BASE_URL", "https://xdil-abvj-o7rq.e2.xano.io").rstrip("/")
_lock = threading.Lock()
_cache: Dict[str, Dict[str, float | str]] = {}  # kind -> {"token", "exp"}
_legacy_only: set = set()  # service-copy URLs that refused the service token


def _service_creds():
    cid = (os.getenv("XANO_CLIENT_ID") or "").strip()
    sec = (os.getenv("XANO_CLIENT_SECRET") or "").strip()
    return (cid, sec) if cid and sec else None


def _legacy_creds():
    email = (os.getenv("XANO_EMAIL") or "").strip()
    pw = (os.getenv("XANO_PASSWORD") or "").strip()
    return (email, pw) if email and pw else None


def _login(kind: str) -> Dict[str, float | str]:
    if kind == "service":
        cid, sec = _service_creds()  # type: ignore[misc]
        resp = requests.post(f"{_BASE}/api:vnXelut6/hades/service_login_v2",
                             json={"client_id": cid, "client_secret": sec}, timeout=20)
        resp.raise_for_status()
        body = resp.json()
        ttl = float(body.get("expires_in") or 3600)
    else:
        email, pw = _legacy_creds()  # type: ignore[misc]
        resp = requests.post(f"{_BASE}/api:vnXelut6/auth/service-login",
                             json={"email": email, "password": pw}, timeout=20)
        resp.raise_for_status()
        body = resp.json()
        ttl = 3000.0
    token = (body.get("authToken") or "").strip()
    if not token:
        raise RuntimeError("Xano login returned no authToken")
    return {"token": token, "exp": time.time() + ttl - 60}


def _token(kind: str, force: bool = False) -> str:
    with _lock:
        c = _cache.get(kind)
        if c and not force and time.time() < float(c["exp"]):
            return str(c["token"])
        _cache[kind] = _login(kind)
        return str(_cache[kind]["token"])


def configured() -> bool:
    return bool(_service_creds() or _legacy_creds())


def _key(url: str) -> str:
    return re.sub(r"\d+", "{n}", url.split("?", 1)[0])


# Endpoints that have an API Applications copy ("svc/<path>", scope search_engine.core). Add a line when a copy is built.
_SVC = [
    (None, re.compile(r"^(fx/rates_12m_avg|fx/rates_daily)$")),
    (None, re.compile(r"^(Get_new_company|get_company_analysis_context)/\d+$")),
    (None, re.compile(r"^(product_and_users/write|data_type/candidates)$")),
    (None, re.compile(r"^corporate_events_checker/(candidates|runs|results|company_findings)$")),
    ("POST", re.compile(r"^profile_card_drafts$")),
]
_URL_RE = re.compile(r"^(?P<head>https?://[^/]+/api:[^/]+/)(?P<path>.+)$")


def _svc_url(method: str, url: str) -> Optional[str]:
    m = _URL_RE.match(url.split("?", 1)[0])
    if not m:
        return None
    for verb, rx in _SVC:
        if (verb is None or verb == method.upper()) and rx.match(m.group("path")):
            return f"{m.group('head')}svc/{m.group('path')}"
    return None


def request(method: str, url: str, **kwargs) -> requests.Response:
    """requests.request with a Xano bearer token.

    Endpoints with a service copy go to it with the service token; anything the copy refuses (401/403/404)
    and every other endpoint uses the legacy user token until its copy exists.
    """
    attempts = []  # (kind, url)
    svc = _svc_url(method, url) if _service_creds() else None
    if svc and _key(svc) not in _legacy_only:
        attempts.append(("service", svc))
    if _legacy_creds():
        attempts.append(("legacy", url))
    if not attempts:
        raise RuntimeError("Set XANO_CLIENT_ID + XANO_CLIENT_SECRET (or the legacy XANO_EMAIL + XANO_PASSWORD).")

    extra = dict(kwargs.pop("headers", None) or {})
    resp: Optional[requests.Response] = None
    for i, (kind, target) in enumerate(attempts):
        for attempt in (0, 1):  # second attempt = expired token, log in again
            resp = requests.request(method, target, headers={**extra, "Authorization": f"Bearer {_token(kind, force=bool(attempt))}"}, **kwargs)
            if resp.status_code != 401:
                break
        # 5xx too: a service copy that crashes ("500 ERROR_FATAL Invalid name: ...", found on svc/corporate_events_checker/candidates)
        # must not stop a job that the original endpoint can serve
        if kind == "service" and (resp.status_code in (401, 403, 404) or resp.status_code >= 500) and i + 1 < len(attempts):
            _legacy_only.add(_key(target))
            continue
        return resp
    return resp  # type: ignore[return-value]
