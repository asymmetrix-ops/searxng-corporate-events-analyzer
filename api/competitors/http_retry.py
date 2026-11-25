"""POST with retry for rate-limited / flaky upstreams (OpenRouter, Serper).

Batch runs fan out many jobs at once; a single 429 or timeout used to
silently degrade that job's output. Retry transient failures with backoff.
"""
from __future__ import annotations

import random
import time
from typing import Any, Optional

import requests

_RETRY_STATUSES = {408, 425, 429, 500, 502, 503, 504}


def post_with_retry(url: str, *, attempts: int = 3, base_delay: float = 2.0, label: str = "", **kwargs: Any) -> requests.Response:
    """Return the last response, or raise the last exception if every attempt raised."""
    last_exc: Optional[BaseException] = None
    resp: Optional[requests.Response] = None
    for attempt in range(attempts):
        try:
            resp = requests.post(url, **kwargs)
            if resp.status_code not in _RETRY_STATUSES:
                return resp
            last_exc = None
            delay = base_delay * (2 ** attempt)
            retry_after = resp.headers.get("Retry-After", "")
            if retry_after.isdigit():
                delay = max(delay, min(float(retry_after), 20.0))
            reason = f"HTTP {resp.status_code}"
        except requests.RequestException as exc:
            resp, last_exc = None, exc
            delay = base_delay * (2 ** attempt)
            reason = repr(exc)
        if attempt < attempts - 1:
            print(f"[competitors/retry] {label or url} {reason} — retry {attempt + 1}/{attempts - 1} in {delay:.1f}s", flush=True)
            time.sleep(delay + random.uniform(0, 1))
    if resp is not None:
        return resp
    assert last_exc is not None
    raise last_exc
