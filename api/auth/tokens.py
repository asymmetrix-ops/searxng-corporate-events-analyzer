"""Shared auth token extraction and Xano bearer validation."""

from __future__ import annotations

import os
import time
from typing import Dict, Tuple

import requests
from fastapi import Request

from .constants import SESSION_TOKEN_KEY

XANO_BASE_URL = os.getenv("XANO_BASE_URL", "https://xdil-abvj-o7rq.e2.xano.io").rstrip("/")
XANO_AUTH_VALIDATE_PATH = "/api:vnXelut6/auth/me"
XANO_PROBE_PATH = "/api:8Bv5PK4I/counterparty_roles"

_bearer_cache: Dict[str, Tuple[bool, float]] = {}
_CACHE_TTL_SEC = 300.0


def extract_bearer_token(request: Request) -> str:
    auth = (request.headers.get("authorization") or "").strip()
    if not auth.lower().startswith("bearer "):
        return ""
    return auth[7:].strip()


def get_request_auth_token(request: Request) -> str:
    """Session cookie token first, then Authorization: Bearer."""
    session_token = (request.session.get(SESSION_TOKEN_KEY) or "").strip()
    if session_token:
        return session_token
    return extract_bearer_token(request)


def validate_xano_bearer_token(token: str) -> bool:
    """Check token against Xano; cache results briefly."""
    if not token or len(token) < 20:
        return False

    now = time.monotonic()
    cached = _bearer_cache.get(token)
    if cached and cached[1] > now:
        return cached[0]

    valid = False
    probe_paths = (XANO_AUTH_VALIDATE_PATH, XANO_PROBE_PATH)
    for path in probe_paths:
        try:
            resp = requests.get(
                f"{XANO_BASE_URL}{path}",
                headers={"Authorization": f"Bearer {token}"},
                timeout=8,
            )
            # 200/403 = token accepted; 401 = rejected
            if resp.status_code in (200, 403):
                valid = True
                break
            if resp.status_code == 404:
                valid = True
                break
        except requests.RequestException:
            continue

    _bearer_cache[token] = (valid, now + _CACHE_TTL_SEC)
    return valid


def is_authenticated(request: Request) -> bool:
    session_token = (request.session.get(SESSION_TOKEN_KEY) or "").strip()
    if session_token:
        return True

    bearer = extract_bearer_token(request)
    if not bearer:
        return False
    return validate_xano_bearer_token(bearer)
