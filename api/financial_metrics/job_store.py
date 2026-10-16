"""
job_store.py — same Upstash Redis REST pattern as api/competitors/job_store.py
(own key namespace). Falls back to a process-local dict when the Upstash env
vars are absent so the feature can be run and tested locally.
"""

from __future__ import annotations

import json
import os
import threading
from typing import Any, Dict, Optional

import requests

_URL = os.getenv("UPSTASH_REDIS_URL", "").rstrip("/")
_TOKEN = os.getenv("UPSTASH_REDIS_TOKEN", "")
_TTL = 86400
_MEM: Dict[str, str] = {}
_LOCK = threading.Lock()


def _key(job_id: str) -> str:
    return f"financial_metrics:job:{job_id}"


def _cmd(*args) -> Any:
    resp = requests.post(
        _URL,
        headers={"Authorization": f"Bearer {_TOKEN}", "Content-Type": "application/json"},
        json=list(args),
        timeout=10,
    )
    resp.raise_for_status()
    return resp.json().get("result")


def _get_raw(job_id: str) -> Optional[str]:
    if _URL and _TOKEN:
        return _cmd("GET", _key(job_id))
    with _LOCK:
        return _MEM.get(job_id)


def _set_raw(job_id: str, data: Dict[str, Any]) -> None:
    raw = json.dumps(data)
    if _URL and _TOKEN:
        _cmd("SET", _key(job_id), raw, "EX", _TTL)
    else:
        with _LOCK:
            _MEM[job_id] = raw


def create_job(job_id: str, company_id: int, financial_year: int) -> None:
    _set_raw(job_id, {
        "job_id": job_id, "status": "queued", "company_id": company_id,
        "financial_year": financial_year, "progress": "Queued — starting shortly…",
        "result": None, "error": None,
    })


def update_job(job_id: str, **fields: Any) -> None:
    raw = _get_raw(job_id)
    if raw is None:
        return
    data = json.loads(raw)
    data.update(fields)
    _set_raw(job_id, data)


def get_job(job_id: str) -> Optional[Dict[str, Any]]:
    raw = _get_raw(job_id)
    return json.loads(raw) if raw else None
