"""
job_store.py — same Upstash Redis REST pattern as api/products_users/job_store.py,
kept as its own copy (rather than a shared import) so the two features' job
lifecycles and key namespaces stay independent.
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
    return f"competitors:job:{job_id}"


def _batch_key(batch_id: str) -> str:
    return f"competitors:batch:{batch_id}"


class JobStoreConfigError(RuntimeError):
    """Raised when Upstash Redis env vars are missing."""


def _cmd(*args) -> Any:
    if not _URL or not _TOKEN:
        raise JobStoreConfigError(
            "UPSTASH_REDIS_URL / UPSTASH_REDIS_TOKEN are not set — the competitors "
            "job store cannot read or write job state without them."
        )
    resp = requests.post(
        _URL,
        headers={"Authorization": f"Bearer {_TOKEN}", "Content-Type": "application/json"},
        json=list(args),
        timeout=10,
    )
    resp.raise_for_status()
    return resp.json().get("result")


def create_job(job_id: str, company_id: Optional[int], company_name: Optional[str] = None) -> None:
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
    raw = _cmd("GET", _key(job_id))
    if raw is None:
        return
    data = json.loads(raw)
    if "result" in fields and fields["result"] is not None and not isinstance(fields["result"], dict):
        fields["result"] = fields["result"].dict()
    data.update(fields)
    _cmd("SET", _key(job_id), json.dumps(data), "EX", _TTL)


def get_job(job_id: str) -> Optional[Dict[str, Any]]:
    raw = _cmd("GET", _key(job_id))
    if raw is None:
        return None
    return json.loads(raw)


def create_batch(batch_id: str, items: list) -> None:
    """items: list of dicts, one per BatchItemStatus (already .dict()'d)."""
    data = {"batch_id": batch_id, "items": items}
    _cmd("SET", _batch_key(batch_id), json.dumps(data), "EX", _TTL)


def get_batch(batch_id: str) -> Optional[Dict[str, Any]]:
    raw = _cmd("GET", _batch_key(batch_id))
    if raw is None:
        return None
    return json.loads(raw)
