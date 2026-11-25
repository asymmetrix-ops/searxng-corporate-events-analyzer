"""
ce_check_job.py — Corporate Events Checker job: candidates → runs → ce_check → results.

Reads candidates from Xano, opens a run per company, checks the company with the engine
(api.ce_check.service.run_check, same code as POST /ce_check) and posts the findings back.
The engine itself never writes to Xano; this job does, through /corporate_events_checker/results.

Companies are processed one by one. --max-companies is hard-capped (default 1) so the job can't turn
into a batch by accident; the full sweep is a separate, deliberate step.

  python ce_check_job.py --company-id 5013            # one company, writes to Xano
  python ce_check_job.py --company-id 5013 --dry-run  # same, but nothing is written
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from typing import Any, Dict, Optional

import requests
from dotenv import load_dotenv

load_dotenv()  # XANO_EMAIL / XANO_PASSWORD / XANO_TOKEN are read before any other module loads .env

from api.auth import xano_client  # noqa: E402
from api.ce_check import dedupe  # noqa: E402
from api.ce_check.schemas import CheckRequest  # noqa: E402
from api.ce_check.service import run_check

BASE = os.getenv("XANO_BASE_URL", "https://xdil-abvj-o7rq.e2.xano.io").rstrip("/")
GROUP = "/api:ZOgNudGF/corporate_events_checker"
HARD_CAP = 5


def get_token() -> str:
    """Kept for callers; the token itself is handled by xano_client (service credentials, legacy fallback)."""
    return ""


def xano(method: str, path: str, token: str, **kw) -> Any:
    resp = xano_client.request(method, f"{BASE}{GROUP}{path}", timeout=60, **kw)
    if not resp.ok:
        raise RuntimeError(f"Xano {method} {path} -> {resp.status_code}: {resp.text[:300]}")
    return resp.json()


def pick_item(token: str, company_id: int, force: bool) -> Dict[str, Any]:
    """The company's item from /candidates, or a manual one when it is not (currently) a candidate."""
    params: Dict[str, Any] = {"max_companies": 100}
    if force:
        params["force"] = "true"
    data = xano("GET", "/candidates", token, params=params)
    for item in data.get("items", []):
        if item.get("company_id") == company_id:
            return item
    print(f"[job] company {company_id} is not in candidates ({data.get('total_matched')} matched) — manual run")
    return {"company_id": company_id, "company_name": None, "company_url": None, "reason_codes": [], "reasons": []}


def fetch_stored(token: str, company_id: int) -> list:
    """Every finding Xano holds for the company (all statuses), from the company_findings endpoint."""
    from api.ce_check.xano import flatten_company_findings
    return flatten_company_findings(xano("GET", "/company_findings", token, params={"company_id": company_id, "status": ""}))


def run_one(token: str, item: Dict[str, Any], trigger: str, batch_id: str, dry_run: bool, max_events: int, max_findings: int = 20, event_url: Optional[str] = None, deps: Any = None) -> Dict[str, Any]:
    cid = item["company_id"]
    run_id: Optional[int] = None
    if not dry_run:
        runs = xano("POST", "/runs", token, json={
            "companies": [{"company_id": cid, "reason_codes": item.get("reason_codes", []), "reasons": item.get("reasons", [])}],
            "trigger_source": trigger, "batch_id": batch_id})
        run_id = next(r["run_id"] for r in runs["runs"] if r["company_id"] == cid)
        print(f"[job] run {run_id} opened for company {cid}")

    try:
        out = run_check(CheckRequest(company_id=cid, company_name=item.get("company_name"),
                                     company_url=item.get("company_url"), options={"max_events": max_events, "max_findings": max_findings, "event_url": event_url, **({"check_existing": False} if event_url else {})}), deps)
    except Exception as exc:  # never leave the run stuck in "running"
        import traceback
        trace = traceback.format_exc()
        print(f"[job] check crashed for company {cid}:\n{trace}", flush=True)
        out = {"company_id": cid, "status": "failed", "error": (f"{exc} | " + " <- ".join(trace.strip().splitlines()[-4:]))[:2000], "findings": [], "meta": {}}
    print(f"[job] check: status={out['status']} findings={len(out['findings'])} messages={len(out.get('messages', []))} meta={json.dumps(out.get('meta'), default=str)}")

    # Xano skips a finding whose dedupe_key it knows, but a key can change between runs (a year, a re-read date).
    # So the new findings are compared with the stored ones by what they say, and a deal Xano holds is not posted again.
    if out["status"] == "completed" and out["findings"]:
        try:
            stored = fetch_stored(token, cid)
            kept, held = dedupe.drop_stored(out["findings"], stored, out.get("company") or {"id": cid, "name": item.get("company_name") or ""})
        except Exception as exc:  # a failure here must not lose the run: post as before, Xano still skips known keys
            print(f"[job] dedupe against stored findings failed, posting as is: {exc}")
            kept, held = out["findings"], []
        if held:
            drop_keys = {h["dedupe_key"] for h in held}
            out["findings"] = kept
            out["messages"] = [x for x in out.get("messages", []) if x.get("finding_dedupe_key") not in drop_keys]
            out["meta"]["already_stored"] = held
            print(f"[job] {len(held)} finding(s) already stored in Xano, not posted again: {json.dumps(held)}")

    if dry_run:
        return {"dry_run": True, **out}
    body = {"run_id": run_id, "status": out["status"], "error": out.get("error"), "findings": out["findings"],
            "messages": out.get("messages", []), "meta": out.get("meta", {})}
    result = xano("POST", "/results", token, json=body)
    print(f"[job] results posted: {json.dumps(result)}")
    return {"run_id": run_id, "results": result, **out}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--company-id", type=int, action="append", required=True, help="repeatable, at most %d" % HARD_CAP)
    ap.add_argument("--trigger", default="manual", choices=["daily", "manual", "new_match", "sweep"])
    ap.add_argument("--max-events", type=int, default=20, help="events the search may return (20 = same as the main flow)")
    ap.add_argument("--max-findings", type=int, default=20, help="missing_event drafts kept per run, best confidence first")
    ap.add_argument("--company-name", help="used when the company is not in candidates and Xano has no profile for the id (manual run)")
    ap.add_argument("--company-url", help="company website: the source search starts on its own site (manual run)")
    ap.add_argument("--force", action="store_true", help="ignore cooldown when looking the company up in candidates")
    ap.add_argument("--event-url", help="isolated test: draft only the event on this page (one company, no web search; implies no Data Fix checks)")
    ap.add_argument("--dry-run", action="store_true", help="check only; no runs/results are sent to Xano")
    args = ap.parse_args()
    if len(args.company_id) > HARD_CAP:
        print(f"refusing: more than {HARD_CAP} companies")
        return 2

    if args.event_url and len(args.company_id) != 1:
        print("refusing: --event-url takes exactly one --company-id")
        return 2
    token = get_token()
    batch_id = time.strftime("%Y-%m-%d") + "-" + args.trigger
    for cid in args.company_id:
        item = pick_item(token, cid, args.force)
        if args.company_name and not item.get("company_name"):
            item["company_name"] = args.company_name
        if args.company_url and not item.get("company_url"):
            item["company_url"] = args.company_url
        res = run_one(token, item, args.trigger, batch_id, args.dry_run, args.max_events, args.max_findings, args.event_url)
        print("JOB_RESULT" + json.dumps({k: v for k, v in res.items() if k not in ("findings", "messages")}, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
