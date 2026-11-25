"""
service.py — orchestration of one /ce_check run. Writes nothing to Xano.

load profile+events by company_id → search (existing engine) → match against DB →
Data Fix on existing events + drafts for missing ones → findings.
"""

from __future__ import annotations

import importlib
import json
import threading
from concurrent.futures import ThreadPoolExecutor
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional

from . import advisors, amounts, confirm, dedupe, refine, roles, datafix, drafts, matching as m, messages, page, partnerships, people, resolve as source_resolver, verify, xano
from .schemas import CheckRequest


RECENT_DAYS = 3  # drafts dated within the last days are dropped (the date read was the page's, not the event's)
RANK_EXTRA = 10  # enrich a few more than the cap, so a failed enrichment does not leave a slot empty
CONF_ORDER = {"low": 0, "medium": 1, "high": 2}


@dataclass
class Deps:
    fetch_company: Callable[[int], dict]
    fetch_events: Callable[[int], List[dict]]
    generate_events: Callable[[str, int, str], List[dict]]
    lookup_company_id: Callable[[str], Optional[int]]
    fetch_text: Callable[[str], str]
    enrich: Callable[[dict], Optional[dict]]
    search_sources: Callable[[str], List[str]] = lambda q: []  # free copies of a source: web search → urls
    event_from_url: Callable[[str, str], Optional[tuple]] = lambda url, name: None  # (raw event, enrichment) or None
    judge: Optional[Callable[[str, str, str], Dict[str, str]]] = None  # fact judge; None = verify step skipped (stubbed tests)
    extract: Optional[Callable[[str, str, str], Dict[str, Any]]] = None  # source reader for resolve; None = resolve step skipped
    csuite: Optional[Callable[[str], bool]] = None  # engine's strict C-suite title filter; None = key_people findings pass unchanged
    find_linkedin: Optional[Callable[[str, str, str], str]] = None  # engine's LinkedIn profile search
    da_classify: Optional[Callable[[str, Optional[str]], Dict[str, Any]]] = None  # D&A classifier for the other side of a partnership
    fetch_stored: Optional[Callable[[int], List[dict]]] = None  # the company's findings already in Xano: no work for a deal it holds


def default_deps() -> Deps:
    def generate_events(name: str, max_events: int, version: str) -> List[dict]:
        if version == "v2":
            from query_builder_v2 import generate_corporate_events_v2
            return generate_corporate_events_v2(name, max_events=max_events) or []
        from searxng_analyzer import generate_corporate_events
        return generate_corporate_events(name, max_events=max_events) or []

    fetch_text = page.fetch_text  # smart-enrich page loader: direct → Scrapfly → Jina, plus the page's own date

    def enrich(ev: dict) -> Optional[dict]:
        server = importlib.import_module("server")
        res = server.ai_enrich_single_event(ev)  # same enrichment as the main flow; description/deal type stay the search's own
        return None if not isinstance(res, dict) or "error" in res else res

    def search_sources(query: str) -> List[str]:
        from serper_client import get_serper_api_key, serper_search_sync
        res = serper_search_sync(query, get_serper_api_key(), num_results=6)
        return [r.get("link", "") for r in res.get("organic_results", [])]

    def event_from_url(url: str, name: str) -> Optional[tuple]:
        """One source page → one raw AI event (a single fetch + one LLM call), for the isolated test."""
        res = enrich({"source_url": url, "company": name, "title": "", "counterparties": [name]})
        if not res:
            return None
        parties = [{"company_name": p.get("name", ""), "type": p.get("role", "")}
                   for p in res.get("parties") or [] if isinstance(p, dict) and p.get("name")]
        if not any(c["company_name"].strip().lower() == name.strip().lower() for c in parties):
            parties.append({"company_name": name, "type": ""})
        raw = {"Event (short)": res.get("title") or res.get("description") or "", "description": res.get("description") or res.get("title") or "",
               "long_description": res.get("long_description") or "", "Announcement Date": res.get("announcement_date") or "",
               "Closed Date": res.get("closed_date") or "", "Deal Type": res.get("deal_type") or "",
               "Deal Status": res.get("deal_status") or "", "Source URL": url, "counterparties": parties, "advisors": [],
               "investment_amount_m": res.get("amount"), "investment_currency": res.get("currency") or "",
               "funding_stage": res.get("stage") or ""}
        return raw, res

    return Deps(xano.fetch_company, xano.fetch_events, generate_events, xano.lookup_company_id, fetch_text, enrich,
                search_sources, event_from_url, verify.default_judge(), source_resolver.default_extract(),
                people.default_csuite(), people.default_find_linkedin(), partnerships.default_classify(),
                xano.fetch_stored_findings)


DRAFT_WORKERS = 5  # missing-event drafts built at once
ENRICH_WORKERS = 6  # source enrichment calls at once (each is a page fetch + a model call: network time, not CPU)


def _parallel_enrich(deps: "Deps", events: List[dict], name: str) -> Dict[int, Optional[dict]]:
    """Enrich the events at the same time. → {id(event): result or None}; a failure of one never stops the others."""
    def one(ev: dict):
        try:
            return id(ev), deps.enrich(_enrich_input(ev, name))
        except Exception as exc:
            print(f"[ce_check] enrich failed for {ev['title'][:60]!r}: {exc}", flush=True)
            return id(ev), None

    if not events:
        return {}
    with ThreadPoolExecutor(max_workers=min(ENRICH_WORKERS, len(events))) as pool:
        return dict(pool.map(one, events))


def _merge_same_deals(findings: List[dict], company: dict, meta: Dict[str, Any]) -> List[dict]:
    """The same deal found twice in one run (a target written two ways, two dates for it): keep the better supported one.
    Found live: Epic-Premier and Epic-Premier Insurance Solutions, 25.06.2020 and 10.07.2020."""
    def strength(f: dict):
        entries = [e for e in f.get("evidence") or [] if isinstance(e, dict)]
        return (-CONF_ORDER.get(f.get("confidence"), 0), -sum(1 for e in entries if verify._firm(e)))

    deals = sorted((f for f in findings if f.get("finding_type") == "missing_event"), key=strength)
    keep: List[dict] = []
    for f in deals:
        if any(dedupe.same_deal(f.get("payload") or {}, g.get("payload") or {}, company) for g in keep):
            meta["merged_same_deal_after_verify"] = meta.get("merged_same_deal_after_verify", 0) + 1
            continue
        keep.append(f)
    return [f for f in findings if f.get("finding_type") != "missing_event" or f in keep]


def _former_names(company_info: dict) -> List[str]:
    """Former names of the company (profile field Former_name: a list, or a string)."""
    raw = company_info.get("Former_name") if isinstance(company_info, dict) else None
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raw = [raw]
    return [str(x).strip() for x in (raw or []) if str(x).strip()]


def _known_people(profile: dict, db_events: List[dict]) -> List[dict]:
    people: List[dict] = []
    company = profile.get("Company", profile) if isinstance(profile, dict) else {}
    for key in ("Managmant_Roles_current", "Management_Roles_current", "Managmant_Roles_past", "Management_Roles_past"):
        for role in (profile.get(key) or company.get(key) or []):
            if isinstance(role, dict):
                people.append({"name": role.get("Individual_text") or role.get("name") or "",
                               "id": role.get("individuals_id") or role.get("individual_id")})
    for ev in db_events:
        for cp in ev["counterparties"]:
            for ind in cp["individuals"]:
                people.append({"name": ind.get("name") or ind.get("Individual_text") or "",
                               "id": ind.get("individuals_id") or ind.get("individual_id") or ind.get("id")})
    return [p for p in people if p["name"]]


def _enrich_input(ai: dict, company_name: str) -> dict:
    """ai_enrich_single_event joins counterparties as plain names, so pass names, not dicts."""
    return {**ai["raw"], "company": company_name, "counterparties": [c["name"] for c in ai["counterparties"] if c["name"]]}


def _dedupe(findings: List[dict]) -> List[dict]:
    seen, out = set(), []
    for f in findings:
        if f["dedupe_key"] in seen:
            continue
        seen.add(f["dedupe_key"])
        out.append(f)
    return out


def _merge_meta(meta: Dict[str, Any], *parts: Dict[str, Any]) -> None:
    """Fold the meta of parallel branches into one: numbers add up, lists join, anything else is set."""
    for part in parts:
        for key, value in part.items():
            old = meta.get(key)
            if isinstance(value, bool) or not isinstance(value, (int, float, list)) or old is None:
                meta[key] = value
            elif isinstance(value, list):
                meta[key] = list(old) + value
            else:
                meta[key] = old + value


def run_check(req: CheckRequest, deps: Optional[Deps] = None) -> Dict[str, Any]:
    deps = deps or default_deps()
    started = time.time()
    db_events_for_msgs: List[dict] = []
    company_ref: Dict[str, Any] = {"id": req.company_id, "name": req.company_name or ""}
    cid, opts = req.company_id, req.options
    company_url: Optional[str] = req.company_url  # replaced by the profile's website below when the request has none
    meta: Dict[str, Any] = {"db_events": 0, "ai_events": 0, "matched": 0, "uncertain": 0, "missing": 0,
                            "dropped": [], "skipped_checks": ["wrong_data:company_hq_sector"]}

    def result(status: str, error: Optional[str] = None, findings: Optional[List[dict]] = None) -> Dict[str, Any]:
        meta["seconds"] = round(time.time() - started, 1)
        unique = _dedupe(findings or [])
        t_verify = time.time()
        if opts.verify and deps.judge and unique:
            unique, rejected = verify.verify_findings(unique, company_ref, db_events_for_msgs, judge=deps.judge,
                                                      company_url=company_url)
            meta["dropped"] += rejected
            unavailable = sum(1 for f in unique for e in f.get("evidence") or []
                              if isinstance(e, dict) and e.get("reason") == verify.JUDGE_UNAVAILABLE)
            unique = _merge_same_deals(unique, company_ref, meta)
            meta["verify"] = {"dropped": len(rejected), "kept": len(unique), "judge_unavailable": unavailable}
            if unavailable:
                print(f"[ce_check] WARNING: the fact judge was unavailable for {unavailable} evidence entries (all UNSURE)", flush=True)
        meta.setdefault("timings", {})["verify"] = round(time.time() - t_verify, 1)
        # Paste-ready Catalyst messages for Data Fix findings (Data Steward /datafix format). Not sent to Xano.
        msgs = messages.render_all(unique, company_ref, db_events_for_msgs) if opts.messages else []
        return {"company_id": cid, "company": dict(company_ref), "status": status, "error": error, "findings": unique,
                "messages": msgs, "meta": meta}

    try:
        try:
            profile = deps.fetch_company(cid)
        except Exception as exc:  # profile only supplies the name and known people; events are what matter
            print(f"[ce_check] profile load failed, continuing without it: {exc}", flush=True)
            profile = {}
        company_info = profile.get("Company", profile) if isinstance(profile, dict) else {}
        name = req.company_name or company_info.get("name") or ""
        company_url = req.company_url or company_info.get("url") or None
        if not name:
            return result("failed", "company name unknown: not passed and not found in Xano")
        former = _former_names(company_info)
        company = {"id": cid, "name": name, "aliases": former}
        company_ref["name"], company_ref["aliases"] = name, former

        db_events = [m.normalize_db_event(e) for e in deps.fetch_events(cid)]  # raises on Xano failure
    except Exception as exc:
        return result("failed", f"Xano load failed: {exc}")
    meta["db_events"] = len(db_events)
    stored_index = dedupe.StoredIndex([])
    meta["skipped_already_stored"] = 0
    if deps.fetch_stored:  # what Xano already holds: no page fetch, enrichment or judge call is spent on it again
        try:
            stored_index = dedupe.StoredIndex(deps.fetch_stored(cid))
        except Exception as exc:
            print(f"[ce_check] could not read the stored findings, no early skip: {exc}", flush=True)
    db_events_for_msgs.extend(db_events)

    findings: List[dict] = []

    # ── code-only Data Fix checks ──────────────────────────────────────────
    ai_for_db: Dict[int, dict] = {}
    ai_matched: Dict[int, dict] = {}  # id(db event) → best matched AI event, for missing_data hints and wrong_data
    ai_events: List[dict] = []
    matches: List[Dict[str, Any]] = []

    if opts.find_missing or opts.check_existing:
        pre_enriched = None
        try:
            if opts.event_url:  # isolated test: one event from one page, no web search
                got = deps.event_from_url(opts.event_url, name)
                if not got:
                    return result("failed", f"could not read an event from {opts.event_url}")
                raw, pre_enriched = [got[0]], got[1]
            else:
                t_search = time.time()
                raw = deps.generate_events(name, opts.max_events, opts.query_version)
                meta.setdefault("timings", {})["search"] = round(time.time() - t_search, 1)
        except Exception as exc:
            return result("failed", f"event search failed: {exc}")
        ai_events = [m.normalize_ai_event(e) for e in raw if isinstance(e, dict)]
        # The search is by name ("Pave" also finds Pave Bank): keep only events where the checked company
        # is a counterparty. Events without counterparties can't be verified and are dropped too.
        me = {"name": name, "id": cid, "aliases": former}
        about_company = [ev for ev in ai_events if any(m.cps_equal(cp, me) for cp in ev["counterparties"])]
        meta["skipped_other_entity"] = len(ai_events) - len(about_company)
        ai_events = about_company
        # A list or index page ("E Source's list of 13 acquisitions") is no deal: an acquisition names its target.
        no_target = [ev for ev in ai_events if ev["deal_type"] == "acquisition"
                     and not any(roles.of(c) == "target" for c in ev["counterparties"])]
        meta["skipped_no_target"] = len(no_target)
        ai_events = [ev for ev in ai_events if ev not in no_target]
        not_events = [ev for ev in ai_events if m.is_appointment(ev)]  # board/leadership appointments
        meta["skipped_appointments"] = len(not_events)
        ai_events = [ev for ev in ai_events if ev not in not_events]
        for ai in ai_events:  # google.com/goto links → direct source (counterparty announcement URL as fallback)
            ai["source_url"] = drafts.clean_source_url(ai["source_url"], [c["announcement_url"] for c in ai["counterparties"]])
        for ai in ai_events:
            ai["aliases"] = former
            ai["self_names"] = [name]
        meta["ai_events"] = len(ai_events)

        # Search snippets often carry no date. Enrich those events from their source page first:
        # a date-less event can neither be matched (±90 days) nor drafted.
        enrichment: Dict[int, Optional[dict]] = {id(ev): pre_enriched for ev in ai_events} if pre_enriched else {}
        if opts.enrich:
            dateless = [ai for ai in ai_events if not (ai["announcement_date"] or ai["closed_date"]) and ai["source_url"]]
            enrichment.update(_parallel_enrich(deps, dateless, name))  # at the same time, not one after the other
            for ai in dateless:
                got = enrichment.get(id(ai)) or {}
                ai["announcement_date"], ai["announcement_approx"] = m.parse_date(got.get("announcement_date"))
                ai["closed_date"], _ = m.parse_date(got.get("closed_date"))
                ai["announcement_raw"] = got.get("announcement_date") or ""
                if not ai["deal_type"] and got.get("deal_type"):
                    ai["deal_type_raw"], ai["deal_type"] = got["deal_type"], m.canon_deal_type(got["deal_type"])
        meta["search_empty"] = not ai_events

        cache: Dict[str, Optional[int]] = {}

        def resolve(nm: str) -> Optional[int]:
            if nm not in cache:
                cache[nm] = deps.lookup_company_id(nm)
            return cache[nm]

        for ai in ai_events:
            res = m.find_match(ai, db_events, company)
            if res["status"] == "missing":
                # second pass with Xano ids for the AI counterparties (names alone may not line up)
                for cp in ai["counterparties"]:
                    if not cp["id"] and cp["name"]:
                        cp["id"] = resolve(cp["name"])
                res = m.find_match(ai, db_events, company)
            res["ai_event"] = ai
            matches.append(res)
            meta[res["status"]] += 1
            if res["status"] != "missing":
                ai_for_db.setdefault(id(res["db_event"]), ai)
                if res["status"] == "matched":  # people, advisers, amounts and gap-fills only from an event that IS this record
                    ai_matched.setdefault(id(res["db_event"]), ai)

    fetch_text = _cached(deps.fetch_text)  # shared by wrong_data and missing_event evidence

    def issues_branch(meta: Dict[str, Any], findings: List[dict]) -> List[dict]:
        """Data Fix on the recorded events: held issues dropped, then advisers, amounts, people and resolve."""
        if opts.check_existing:
            evidence_fn = lambda ai, field, value: drafts.build_evidence(ai, field, value, fetch_text)  # noqa: E731
            for db in db_events:
                if db["id"] is None:
                    continue
                findings += datafix.check_missing_data(cid, db, ai_matched.get(id(db)))
                findings += datafix.check_inconsistency(cid, db, db_events, company)
                findings += datafix.check_roles(cid, db)
            findings += datafix.check_duplicates(cid, [e for e in db_events if e["id"] is not None], company)
            # Several web articles can describe the same recorded event. The best-matching article goes first, and
            # one DB event + field gets one finding and one drop, not one per article.
            seen_wd: set = set()
            confirmed = {"n": 0}

            def confirm_fn(db_ev_: dict, ai_ev_: dict) -> Optional[dict]:
                if confirmed["n"] >= 5:  # a search and a few page reads each: bounded per run
                    return None
                confirmed["n"] += 1
                return confirm.confirm_current_date(db_ev_, ai_ev_, company, fetch_text=fetch_text, search=deps.search_sources,
                                                    company_url=company_url)

            for res in sorted((r for r in matches if r["status"] != "missing"), key=lambda r: -(r.get("score") or 0.0)):
                wd = datafix.check_wrong_data(cid, res["db_event"], res["ai_event"], res, company, evidence_fn,
                                              skip=stored_index.issue_fields, confirm_fn=confirm_fn)
                for f in wd["findings"]:
                    key = (f["corporate_event_id"], f["field"])
                    if key not in seen_wd:
                        seen_wd.add(key)
                        findings.append(f)
                for d in wd["dropped"]:
                    key = (d["corporate_event_id"], d["field"])
                    if key not in seen_wd:
                        seen_wd.add(key)
                        meta["dropped"].append(d)

        # Findings Xano already holds are dropped here, BEFORE the page fetches, searches and model calls below.
        held_issues = [f for f in findings if f.get("finding_type") == "data_issue" and stored_index.holds_issue(f)]
        if held_issues:
            findings = [f for f in findings if f not in held_issues]
            meta["skipped_already_stored"] = meta.get("skipped_already_stored", 0) + len(held_issues)

        # ── advisors findings: no law firms; each adviser looked up on the source page, UNSURE when the page does not name it
        if opts.check_existing and opts.people:
            findings, rejected, meta["advisors"] = advisors.verify_advisors(findings, db_events, ai_matched, fetch_text=fetch_text, company=company)
            meta["dropped"] += rejected

        # ── investment amounts: the figure must be on the source page (else it stays as an unconfirmed UNSURE)
        if opts.check_existing and opts.people:
            findings, meta["amounts"] = amounts.verify_amounts(findings, db_events, ai_matched, fetch_text=fetch_text)

        # ── key_people findings: only strict C-suite people that a source page names (engine rules + role rule)
        if opts.check_existing and opts.people and deps.csuite:
            findings, rejected, meta["people"] = people.verify_key_people(
                findings, db_events, ai_matched, fetch_text=fetch_text, csuite=deps.csuite, find_linkedin=deps.find_linkedin,
                known_people=_known_people(profile, db_events))
            meta["dropped"] += rejected

        # ── find a source for empty/wrong fields that have no proposed value (skill: Completed needs a completion source)
        if opts.check_existing and opts.resolve and deps.extract and opts.max_resolve:
            findings, meta["resolve"] = source_resolver.resolve_findings(
                findings, db_events, company, search=deps.search_sources, fetch_text=fetch_text, extract=deps.extract,
                company_url=company_url, max_resolve=opts.max_resolve)
        return findings

    def missing_branch(meta: Dict[str, Any]) -> List[dict]:
        """New events the search found and the database lacks: drafted, ranked, capped."""
        findings: List[dict] = []
        # ── missing events ────────────────────────────────────────────────────
        if opts.find_missing:
            known_people = _known_people(profile, db_events)
            today = m.today()
            cands = []
            for res in matches:
                if res["status"] != "missing":
                    continue
                ai = res["ai_event"]
                if stored_index.holds_event(ai, company):
                    meta["skipped_already_stored"] = meta.get("skipped_already_stored", 0) + 1
                    continue
                d = ai["announcement_date"] or ai["closed_date"]
                if not d or d > today:  # only past events with a usable date
                    meta["skipped_no_past_date"] = meta.get("skipped_no_past_date", 0) + 1
                    continue
                if (today - d).days < RECENT_DAYS:  # a date this close to today is nearly always the page's own date
                    meta["skipped_recent_date"] = meta.get("skipped_recent_date", 0) + 1
                    continue
                cands.append((drafts.prerank(ai), res, ai, d))
            # Ranking: the search may find far more events than a reviewer should get. Pre-rank on what is known
            # before any network call, enrich only the best few, then keep the highest confidence ones; low
            # confidence drafts only fill the slots that medium/high leave free.
            cands.sort(key=lambda c: -c[0])
            pool = cands[:opts.max_findings + RANK_EXTRA]
            meta["missing_candidates"] = len(cands)
            if opts.enrich:  # the whole pool is enriched at the same time; the loop below then finds the results ready
                enrichment.update(_parallel_enrich(deps, [ai for _s, _r, ai, _d in pool if ai["source_url"] and id(ai) not in enrichment], name))
            def build_one(item):
                score, res, ai, d = item
                stats: Dict[str, Any] = {}
                enriched, enrich_ok, extra = None, True, 0
                if opts.enrich and ai["source_url"]:
                    try:
                        enriched = enrichment[id(ai)] if id(ai) in enrichment else deps.enrich(_enrich_input(ai, name))
                    except Exception as exc:
                        print(f"[ce_check] enrich failed for {ai['title'][:60]!r}: {exc}", flush=True)
                    enrich_ok = enriched is not None
                    if enriched:
                        host = drafts._host(ai["source_url"])
                        extra = len({drafts._host(u) for u in enriched.get("evidence_links") or [] if drafts._host(u) not in ("", host)})
                elif opts.enrich:
                    enrich_ok = False  # nothing to enrich from → no evidence

                others = [c["name"] for c in ai["counterparties"] if c["name"] and not m.cps_equal(c, company)][:2]
                query = " ".join([name, *others, ai["deal_type_raw"] or "", str(d.year)]).strip()
                alt = [c["announcement_url"] for c in ai["counterparties"]] + list((enriched or {}).get("evidence_links") or [])
                src, evidence = drafts.pick_source(ai, alt, fetch_text, d, search=lambda q=query: deps.search_sources(q),
                                                   company_url=company_url)
                if src != ai["source_url"]:
                    stats["source_switched"] = stats.get("source_switched", 0) + 1
                    ai["source_url"] = src
                # the primary release outranks a digest; a release's header date; only the parties the page names
                src, evidence, d = refine.refine_missing(ai, company, company_url, src, evidence, d,
                                                         search=deps.search_sources, fetch_text=fetch_text, stats=stats)
                target = m.event_target(ai, company)
                return ((score, (ai["deal_type"], (target or {}).get("id") or m.normalize_name((target or {}).get("name", "")),
                                      ai["announcement_date"] or ai["closed_date"]), {
                    "finding_type": "missing_event",
                    "confidence": drafts.draft_confidence(ai, evidence, enrich_ok=enrich_ok, extra_sources=extra,
                                                          cap=res.get("confidence_cap")),
                    "dedupe_key": drafts.missing_dedupe_key(cid, ai, target, company),
                    "payload": {**drafts.build_payload(ai, resolve_company=resolve, known_people=known_people, enriched=enriched, company=company),
                                "uncertain_fields": drafts.doubtful_fields(ai, evidence)},
                    "evidence": evidence,
                }), stats)

            # each draft is page fetches and searches (network time): build them at the same time, in order
            if pool:
                with ThreadPoolExecutor(max_workers=min(DRAFT_WORKERS, len(pool))) as drafters:
                    done = list(drafters.map(build_one, pool))
            else:
                done = []
            built = [entry for entry, _stats in done]
            _merge_meta(meta, *[st for _e, st in done])
            built.sort(key=lambda b: (-CONF_ORDER[b[2]["confidence"]], -b[0]))
            # The same deal found twice under different funding stages (or titles): keep the best-supported one.
            seen, unique = set(), []
            for score, group, f in built:
                if group in seen:
                    meta["missing_merged_same_deal"] = meta.get("missing_merged_same_deal", 0) + 1
                    continue
                seen.add(group)
                unique.append((score, f))
            built = unique
            kept = built[:opts.max_findings]
            meta["missing_kept"] = len(kept)
            meta["missing_dropped_by_cap"] = len(cands) - len(kept)
            meta["missing_dropped_low"] = sum(1 for _, f in built[opts.max_findings:] if f["confidence"] == "low")
            findings += [f for _, f in kept]
        return findings

    # The two branches share nothing but read-only inputs: they run at the same time, each with its own meta, merged after.
    t0 = time.time()
    meta_i: Dict[str, Any] = {"dropped": []}
    meta_m: Dict[str, Any] = {}
    with ThreadPoolExecutor(max_workers=2) as branches:
        fut_i = branches.submit(issues_branch, meta_i, findings)
        fut_m = branches.submit(missing_branch, meta_m)
        findings = fut_i.result() + fut_m.result()
    _merge_meta(meta, meta_i, meta_m)
    meta.setdefault("timings", {})["branches"] = round(time.time() - t0, 1)


    # ── a partnership is a D&A company with another D&A company; a data feed into a CRM / software platform is an integration
    if opts.find_missing and opts.partnerships and deps.da_classify:
        findings, meta["integrations"], meta["partnerships"] = partnerships.split_integrations(findings, company, deps.da_classify)

    return result("completed", None, findings)


def _cached(fn: Callable[[str], str]) -> Callable[[str], str]:
    """One fetch per url even when several threads ask for it at the same time."""
    store: Dict[str, str] = {}
    locks: Dict[str, threading.Lock] = {}
    guard = threading.Lock()

    def wrapper(url: str) -> str:
        with guard:
            lock = locks.setdefault(url, threading.Lock())
        with lock:
            if url not in store:
                store[url] = fn(url)
        return store[url]

    return wrapper
