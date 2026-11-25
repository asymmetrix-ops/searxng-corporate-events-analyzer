"""
xano_notify.py — create a CMS notification through Xano (POST /api:notifCMS1/notifications_create).

Never raises: a notification that cannot be sent is logged and returns None, so the job that wanted to tell someone
about a problem does not fail because of the telling. The same dedupe_key inside Xano keeps one notification per issue.
"""

from __future__ import annotations

import json
import os
from typing import Any, Dict, List, Optional

import requests

_BASE = os.getenv("XANO_BASE_URL", "https://xdil-abvj-o7rq.e2.xano.io").rstrip("/")
_PATH = os.getenv("XANO_NOTIFY_PATH", "/api:notifCMS1/notifications_create")


def _token() -> str:
    from api.ce_check.xano import _auth_token  # the service login the engine already uses
    return _auth_token()


def notify(user_id: int, *, source: str, event_type: str, message: str, target_type: str = "", target_id: int = 0,
           actor_label: str = "", actor_user_id: int = 0, item_ids: Optional[List[int]] = None,
           meta: Optional[Dict[str, Any]] = None, dedupe_key: str = "") -> Optional[dict]:
    """Create one notification for user_id. Returns Xano's answer, or None when it could not be created."""
    body = {
        "user_id": str(user_id), "source": source, "event_type": event_type, "message": message,
        "actor_user_id": str(actor_user_id), "actor_label": actor_label,
        "target_type": target_type, "target_id": str(target_id),
        "item_ids": ",".join(str(i) for i in (item_ids or [])), "item_count": str(max(1, len(item_ids or []))),
        "meta": json.dumps(meta or {}, default=str), "dedupe_key": dedupe_key,
    }
    try:
        for attempt in (0, 1):
            resp = requests.post(f"{_BASE}{_PATH}", json=body, headers={"Authorization": f"Bearer {_token() if attempt == 0 else _refresh()}"}, timeout=15)
            if resp.status_code != 401 or attempt:
                break
        resp.raise_for_status()
        return resp.json() if resp.content else {}
    except Exception as exc:
        print(f"[notify] could not create {event_type!r} for user {user_id}: {exc}", flush=True)
        return None


def _refresh() -> str:
    from api.ce_check.xano import _auth_token
    return _auth_token(refresh=True)


SOURCE = os.getenv("NOTIFY_SOURCE", "hades")
EVENT_EXPORT_ISSUE = "export_issue"
DEVELOPER_USER_ID = int(os.getenv("NOTIFY_DEV_USER_ID", "66"))


def report_export_issue(url: str, attempts: Dict[str, str], *, job_id: int = 0, requested_by: int = 0,
                        requested_label: str = "") -> Dict[str, Optional[dict]]:
    """No way of pulling the dataset worked: tell the developer (every step and why it failed) and, if known, the person
    who pasted the link. One notification per link and day per recipient (dedupe_key)."""
    from datetime import date
    steps = "; ".join(f"{k}: {v}" for k, v in attempts.items()) or "no step ran"
    day = date.today().isoformat()
    meta = {"url": url, "attempts": attempts, "job_id": job_id}
    common = dict(source=SOURCE, event_type=EVENT_EXPORT_ISSUE, target_type="dataset_import", target_id=job_id,
                  actor_user_id=requested_by, actor_label=requested_label, meta=meta)
    out = {"developer": notify(DEVELOPER_USER_ID, message=f"Export from {url} failed, needs a developer. {steps}",
                               dedupe_key=f"export_issue:dev:{url}:{day}", **common)}
    if requested_by and requested_by != DEVELOPER_USER_ID:
        out["requester"] = notify(requested_by, message=f"Could not pull the data from {url} automatically. A developer has been told. "
                                                        "You can upload an Excel / CSV file in the meantime.",
                                  dedupe_key=f"export_issue:user:{url}:{day}:{requested_by}", **common)
    return out
