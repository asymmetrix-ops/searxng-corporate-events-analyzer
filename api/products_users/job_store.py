"""
job_store.py
Shared job state backed by Upstash Redis REST API.
Each job is stored as a JSON string under key  products_users:job:{job_id}
with a 24-hour TTL.  No extra Python package required — uses requests.
"""

from __future__ import annotations

import json
import os
from typing import Any, Dict, Optional

import requests

_URL = os.getenv("UPSTASH_REDIS_URL", "").rstrip("/")
_TOKEN = os.getenv("UPSTASH_REDIS_TOKEN", "")
_TTL = 86400  # 24 hours


def _key(job_id: str) -> str:
    return f"products_users:job:{job_id}"


def _batch_key(job_id: str) -> str:
    return f"products_users:batch:{job_id}"


class JobStoreConfigError(RuntimeError):
    """Raised when Upstash Redis env vars are missing."""


def _cmd(*args) -> Any:
    """Execute a single Redis command via Upstash REST API."""
    if not _URL or not _TOKEN:
        raise JobStoreConfigError(
            "UPSTASH_REDIS_URL / UPSTASH_REDIS_TOKEN are not set — the products/users "
            "job store cannot read or write job state without them."
        )
    resp = requests.post(
        _URL,
        headers={
            "Authorization": f"Bearer {_TOKEN}",
            "Content-Type": "application/json",
        },
        json=list(args),
        timeout=10,
    )
    resp.raise_for_status()
    return resp.json().get("result")


# ─── Public API ───────────────────────────────────────────────────────────────

def create_job(job_id: str, company_id: int, company_name: Optional[str] = None) -> None:
    data = {
        "job_id": job_id,
        "status": "queued",
        "company_id": company_id,
        "company_name": company_name,
        "progress": "Queued — starting shortly…",
        "result": None,
        "error": None,
    }
    _cmd("SET", _key(job_id), json.dumps(data), "EX", _TTL)


def update_job(job_id: str, **fields: Any) -> None:
    """Merge fields into the existing job JSON."""
    raw = _cmd("GET", _key(job_id))
    if raw is None:
        return
    data = json.loads(raw)
    if "result" in fields and fields["result"] is not None and not isinstance(fields["result"], dict):
        fields["result"] = fields["result"].dict()
    data.update(fields)
    _cmd("SET", _key(job_id), json.dumps(data), "EX", _TTL)


def get_job(job_id: str) -> Optional[Dict[str, Any]]:
    """Return the job as a dict, or None if not found."""
    raw = _cmd("GET", _key(job_id))
    if raw is None:
        return None
    return json.loads(raw)


# ─── Batch jobs ───────────────────────────────────────────────────────────────

def _serialize_batch_fields(fields: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(fields)
    if "results" in out and out["results"] is not None:
        serialized = []
        for item in out["results"]:
            if hasattr(item, "dict"):
                serialized.append(item.dict())
            else:
                serialized.append(item)
        out["results"] = serialized
    return out


def create_batch_job(job_id: str, total: int, items: Optional[list] = None, parallelism: int = 3) -> None:
    data = {
        "job_id": job_id,
        "status": "queued",
        "total": total,
        "completed": 0,
        "failed": 0,
        "pending_decisions": 0,
        "parallelism": parallelism,
        "items": items or [],
        "progress": "Queued — starting shortly…",
        "results": [],
        "error": None,
    }
    _cmd("SET", _batch_key(job_id), json.dumps(data), "EX", _TTL)


def update_batch_job(job_id: str, **fields: Any) -> None:
    raw = _cmd("GET", _batch_key(job_id))
    if raw is None:
        return
    data = json.loads(raw)
    data.update(_serialize_batch_fields(fields))
    _cmd("SET", _batch_key(job_id), json.dumps(data), "EX", _TTL)


def get_batch_job(job_id: str) -> Optional[Dict[str, Any]]:
    raw = _cmd("GET", _batch_key(job_id))
    if raw is None:
        return None
    return json.loads(raw)
