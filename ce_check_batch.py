"""
ce_check_batch.py — many companies at once: the same check as ce_check_job.py, N companies in parallel.

Each company is checked by api.ce_check.service.run_check (its own data-issue and missing-event branches already run
side by side) and posted to Xano through the job's run_one. Companies are independent; one failure never stops the rest.

Every outside service has a ceiling shared by ALL companies (a semaphore), so 20 companies at once do not
become 20 x the calls per second the search, page-loader and model providers allow:

  CE_LIMIT_SEARCH   generate_events (the web search, many calls inside)      default 10
  CE_LIMIT_LLM      judge / extract / enrich / D&A classifier calls           default 30
  CE_LIMIT_FETCH    page loads (direct, Scrapfly, Jina)                       default 30
  CE_LIMIT_SERPER   source searches                                           default 20

  python ce_check_batch.py --candidates 20 --dry-run          # the first 20 candidates, nothing written
  python ce_check_batch.py --company-id 1818 --company-id 6424 --workers 2
  python ce_check_batch.py --candidates 20 --workers 20       # writes runs/results to Xano

--max-companies is the guard: default 20, a bigger sweep is a deliberate choice (--max-companies 100).
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Optional, Any, Callable, Dict, List

import ce_check_job as job  # loads .env first
from api.ce_check.service import default_deps


def limited(fn: Callable, gate: threading.Semaphore) -> Callable:
    """The same function, at most as many calls at once as the gate allows (all companies share the gate)."""
    if fn is None:
        return None

    def wrapper(*a, **kw):
        with gate:
            return fn(*a, **kw)
    return wrapper


def shared_deps(limit_search: int, limit_llm: int, limit_fetch: int, limit_serper: int):
    """Default deps with one set of gates, built once and handed to every company."""
    d = default_deps()
    search, llm, fetch, serper = (threading.Semaphore(n) for n in (limit_search, limit_llm, limit_fetch, limit_serper))
    return dataclasses.replace(
        d,
        generate_events=limited(d.generate_events, search),
        fetch_text=limited(d.fetch_text, fetch),
        search_sources=limited(d.search_sources, serper),
        enrich=limited(d.enrich, llm),
        event_from_url=limited(d.event_from_url, llm),
        judge=limited(d.judge, llm),
        extract=limited(d.extract, llm),
        da_classify=limited(d.da_classify, llm),
        find_linkedin=limited(d.find_linkedin, llm),
    )


def openrouter_budget():
    """(remaining dollars or None when the key has no limit, error text or None). Read-only, costs nothing."""
    import requests
    key = (os.getenv("OPENROUTER_API_KEY") or os.getenv("OPEN_ROUTER_KEY") or "").strip()
    if not key:
        return None, "no OpenRouter key in the environment"
    try:
        r = requests.get("https://openrouter.ai/api/v1/key", headers={"Authorization": f"Bearer {key}"}, timeout=15)
        r.raise_for_status()
        data = r.json().get("data") or {}
        return data.get("limit_remaining"), None
    except Exception as exc:
        return None, f"could not read the key budget: {exc}"


COST_PER_COMPANY = 0.08  # dollars: measured 0.04-0.064 per company on two batches of 20 (OpenRouter only)


def pick_candidates(token: str, n: int, force: bool, windows: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """The first n companies of /candidates, across ALL its pages (a page holds ~100). The count is checked against
    total_matched, so a short read is reported, never silent."""
    items: List[Dict[str, Any]] = []
    seen = set()
    page, total_matched, total_pages = 1, None, None
    while len(items) < n:
        params: Dict[str, Any] = {"max_companies": n, "page": page, **(windows or {})}
        if force:
            params["force"] = "true"
        for attempt in range(4):  # Xano answers an occasional 500 ("Invalid name: ...") that passes on the next call
            try:
                data = job.xano("GET", "/candidates", token, params=params)
                break
            except Exception as exc:
                if attempt == 3:
                    raise
                print(f"[batch] /candidates page {page} failed ({str(exc)[:120]}); retry {attempt + 1}", flush=True)
                time.sleep(3 * (attempt + 1))
        batch = data.get("items") or []
        total_matched = data.get("total_matched", total_matched)
        total_pages = data.get("total_pages", total_pages)
        for it in batch:
            if it.get("company_id") not in seen:
                seen.add(it.get("company_id"))
                items.append(it)
        print(f"[batch] candidates page {page}/{total_pages or '?'}: +{len(batch)} (collected {len(items)} of {total_matched} matched)", flush=True)
        if not batch or not data.get("has_more"):
            break
        page += 1
    items = items[:n]
    want = min(n, total_matched) if isinstance(total_matched, int) else None
    if want is not None and len(items) < want:
        print(f"[batch] WARNING: read {len(items)} candidates, expected {want} (total_matched {total_matched})", flush=True)
    return items


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--company-id", type=int, action="append", default=[], help="repeatable")
    ap.add_argument("--candidates", type=int, default=0, help="take this many companies from /candidates")
    ap.add_argument("--workers", type=int, default=20, help="companies checked at the same time")
    ap.add_argument("--max-companies", type=int, default=20, help="guard against an accidental sweep")
    ap.add_argument("--trigger", default="sweep", choices=["daily", "manual", "new_match", "sweep"])
    ap.add_argument("--max-events", type=int, default=20)
    ap.add_argument("--max-findings", type=int, default=20)
    ap.add_argument("--force", action="store_true", help="ignore cooldown when reading /candidates")
    ap.add_argument("--window-days", type=int, default=0, help="ce / content / fin / status window of /candidates (Xano default when 0)")
    ap.add_argument("--cooldown-days", type=int, default=0, help="cooldown of /candidates (Xano default when 0)")
    ap.add_argument("--dry-run", action="store_true", help="check only; nothing is sent to Xano")
    ap.add_argument("--out", help="write the per-company summary here (JSON)")
    ap.add_argument("--budget-guard", action="store_true",
                    help="start even when the key cannot pay for every company: stop taking new companies once the key's "
                         "remaining budget falls under --reserve (the ones left stay untouched; run again to continue)")
    ap.add_argument("--reserve", type=float, default=2.5, help="dollars kept back for the companies already running (budget guard)")
    ap.add_argument("--skip-preflight", action="store_true", help="do not check the OpenRouter budget before starting")
    args = ap.parse_args()

    token = job.get_token()
    items: List[Dict[str, Any]] = []
    if args.candidates:
        windows: Dict[str, Any] = {}
        if args.window_days:
            windows.update({f"{k}_window_days": args.window_days for k in ("ce", "content", "fin", "status")})
        if args.cooldown_days:
            windows["cooldown_days"] = args.cooldown_days
        items += pick_candidates(token, args.candidates, args.force, windows)
    known = {i["company_id"] for i in items}
    for cid in args.company_id:
        if cid not in known:
            items.append(job.pick_item(token, cid, args.force))
    if not items:
        print("nothing to do: pass --company-id or --candidates")
        return 2
    if len(items) > args.max_companies:
        print(f"refusing: {len(items)} companies, --max-companies is {args.max_companies}")
        return 2

    if not args.skip_preflight:
        # A provider that refuses calls makes every search come back empty, and an empty run is posted as "completed":
        # check the budget first, so a batch never writes runs that only mean "the model was not reachable".
        remaining, err = openrouter_budget()
        need = COST_PER_COMPANY * len(items)
        if err:
            print(f"[batch] WARNING: {err}", flush=True)
        elif remaining is not None and args.budget_guard and remaining >= args.reserve + 0.5:
            print(f"[batch] OpenRouter budget left: ${remaining:.2f}; budget guard on: about "
                  f"{int((remaining - args.reserve) / COST_PER_COMPANY)} of {len(items)} companies fit, then it stops cleanly", flush=True)
        elif remaining is not None and remaining < need:
            print(f"refusing: OpenRouter key has ${remaining:.2f} left, about ${need:.2f} needed for {len(items)} companies "
                  f"(--skip-preflight to ignore)")
            return 2
        elif remaining is not None:
            print(f"[batch] OpenRouter budget left: ${remaining:.2f}", flush=True)

    limits = {k: int(os.getenv(f"CE_LIMIT_{k.upper()}", d)) for k, d in (("search", 10), ("llm", 30), ("fetch", 30), ("serper", 20))}
    deps = shared_deps(limits["search"], limits["llm"], limits["fetch"], limits["serper"])
    batch_id = time.strftime("%Y-%m-%d") + "-" + args.trigger
    print(f"[batch] {len(items)} companies, {min(args.workers, len(items))} at once, limits={limits}, dry_run={args.dry_run}", flush=True)

    budget_before = openrouter_budget()[0]
    started = time.time()
    summary: List[Dict[str, Any]] = []
    out_of_budget = threading.Event()
    done_watching = threading.Event()

    def watch_budget() -> None:
        """Below the reserve no NEW company starts: a run that only means "the model was not reachable" is never written."""
        while not done_watching.wait(45):
            left, _ = openrouter_budget()
            if left is not None and left < args.reserve and not out_of_budget.is_set():
                out_of_budget.set()
                print(f"[batch] BUDGET GUARD: ${left:.2f} left (reserve ${args.reserve:.2f}); no new companies will start", flush=True)

    if args.budget_guard and not args.skip_preflight:
        threading.Thread(target=watch_budget, daemon=True).start()

    def one(item: Dict[str, Any]) -> Dict[str, Any]:
        t0 = time.time()
        if out_of_budget.is_set():
            return {"company_id": item["company_id"], "status": "skipped_budget", "error": None, "seconds": 0.0, "findings": {}, "run_id": None}
        try:
            res = job.run_one(token, item, args.trigger, batch_id, args.dry_run, args.max_events, args.max_findings, None, deps)
            kinds: Dict[str, int] = {}
            for f in res.get("findings") or []:
                kinds[f.get("finding_type", "?")] = kinds.get(f.get("finding_type", "?"), 0) + 1
            return {"company_id": item["company_id"], "status": res.get("status"), "error": res.get("error"),
                    "seconds": round(time.time() - t0, 1), "findings": kinds, "run_id": res.get("run_id")}
        except Exception as exc:  # one company never stops the batch
            return {"company_id": item["company_id"], "status": "crashed", "error": str(exc)[:500],
                    "seconds": round(time.time() - t0, 1), "findings": {}, "run_id": None}

    with ThreadPoolExecutor(max_workers=max(1, min(args.workers, len(items)))) as pool:
        futures = [pool.submit(one, it) for it in items]
        for fut in as_completed(futures):
            row = fut.result()
            summary.append(row)
            print(f"[batch] {len(summary)}/{len(items)} company {row['company_id']}: {row['status']} in {row['seconds']}s "
                  f"findings={row['findings']}" + (f" error={row['error']}" if row["error"] else ""), flush=True)

    done_watching.set()
    wall = round(time.time() - started, 1)
    budget_after = openrouter_budget()[0]
    spent = round(budget_before - budget_after, 2) if budget_before is not None and budget_after is not None else None
    skipped = [r for r in summary if r["status"] == "skipped_budget"]
    ran = [r for r in summary if r["status"] != "skipped_budget"]
    secs = sorted(r["seconds"] for r in ran) or [0.0]
    failed = [r for r in ran if r["status"] != "completed"]
    report = {"companies": len(ran), "skipped_budget": len(skipped), "wall_seconds": wall, "median_seconds": secs[len(secs) // 2],
              "slowest_seconds": secs[-1], "failed": len(failed), "dry_run": args.dry_run, "limits": limits,
              "openrouter_spent_usd": spent, "usd_per_company": round(spent / len(ran), 3) if spent is not None and ran else None, "rows": summary}
    print("BATCH_RESULT" + json.dumps({k: v for k, v in report.items() if k != "rows"}), flush=True)
    if args.out:
        with open(args.out, "w") as fh:
            json.dump(report, fh, indent=2)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
