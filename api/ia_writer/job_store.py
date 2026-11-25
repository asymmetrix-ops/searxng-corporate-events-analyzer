"""
job_store.py
Shared job state backed by Upstash Redis REST API.
Each job is stored as a JSON string under key  ia_writer:job:{job_id}
with a 24-hour TTL.  No extra Python package required — uses requests.
"""

from __future__ import annotations

import json
import os
from typing import Any, Dict, Optional

import requests

_URL   = os.getenv("UPSTASH_REDIS_URL", "").rstrip("/")
_TOKEN = os.getenv("UPSTASH_REDIS_TOKEN", "")
_TTL   = 86400  # 24 hours


def _key(job_id: str) -> str:
    return f"ia_writer:job:{job_id}"


def _cmd(*args) -> Any:
    """Execute a single Redis command via Upstash REST API."""
    resp = requests.post(
        _URL,
        headers={
            "Authorization": f"Bearer {_TOKEN}",
            "Content-Type":  "application/json",
        },
        json=list(args),
        timeout=10,
    )
    resp.raise_for_status()
    return resp.json().get("result")


# ─── Public API ───────────────────────────────────────────────────────────────

def create_job(job_id: str, company_id: int) -> None:
    data = {
        "job_id":     job_id,
        "status":     "queued",
        "company_id": company_id,
        "progress":   "Queued — starting shortly…",
        "company_name": None,
        "result":     None,
        "error":      None,
    }
    _cmd("SET", _key(job_id), json.dumps(data), "EX", _TTL)


def update_job(job_id: str, **fields: Any) -> None:
    """Merge fields into the existing job JSON."""
    raw = _cmd("GET", _key(job_id))
    if raw is None:
        return
    data = json.loads(raw)
    # Serialize FullAnalysisResponse if needed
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
