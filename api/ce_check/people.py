"""
people.py — checks for `key_people` findings, taken from the existing CE search engine (searxng_analyzer /
searxng_ce_helpers) and the Data Steward role rule.

A key_people finding says "the matched web event names people the database event lacks". Names alone were passed
through. Now a person stays only if

  1. the title is strict C-suite (searxng_ce_helpers.title_is_strict_csuite: Chief…, CEO/CFO/…, investor-equivalent),
     the same filter the engine applies when it extracts individuals;
  2. the person belongs to a deal party that is not an investor (the engine never looks for people at investors)
     and is within the engine's cap of 2 people per company;
  3. the event's source page has a sentence that names the person together with the title or the company
     (the role rule: the quote comes from the page, never from memory). A person the page does not name is KEPT with
     no quote, so verify marks the entry UNSURE ("not named on the source page") and the reviewer decides: the engine
     itself allows "the known CEO at the time of the deal, even if not quoted", and a live check on JETNET showed
     11 of 16 model-extracted people were of that kind.

Each person is matched to the people the platform already knows (drafts.match_person: the company's management roles
and the people on its events, fuzzy name match). The entry then carries individual_id and is_new, so the reviewer
links an existing person instead of creating a duplicate.

A LinkedIn profile is looked up with the engine's own search_linkedin_profile ("Name" Company Role, first result). A
profile found only by name is no proof of the role: it is added as an UNSURE entry that the reviewer sees, and the
profile address must contain the person's last name (else it is thrown away).

A finding with no C-suite person at a non-investor party is dropped. Else suggested_value becomes the verified names and `evidence` holds one entry
per person (field, person, title, company, source_url, quote) that verify.py then judges.
"""

from __future__ import annotations

import re
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import drafts, matching as m, roles

MAX_PEOPLE_PER_COMPANY = 2  # the engine's hard cap ("at most 2 individuals per company")
_TITLE_STOP = {"and", "the", "of", "for", "chief", "officer"}

Csuite = Callable[[str], bool]
FindLinkedin = Callable[[str, str, str], str]


def default_csuite() -> Csuite:
    from searxng_ce_helpers import title_is_strict_csuite
    return title_is_strict_csuite


def default_find_linkedin() -> FindLinkedin:
    from searxng_analyzer import search_linkedin_profile
    return search_linkedin_profile


def is_people_finding(f: dict) -> bool:
    return f.get("finding_type") == "data_issue" and f.get("field") == "key_people" and f.get("issue_type") == "missing_data"


def _title_words(title: str) -> List[str]:
    words = [w for w in re.split(r"[^A-Za-z]+", title or "") if len(w) >= 3 and w.lower() not in _TITLE_STOP]
    return words + ([title] if title else [])


def _linkedin_matches(url: str, name: str) -> bool:
    last = re.sub(r"[^a-z]", "", (name.split()[-1] if name.split() else "").lower())
    slug = (url or "").lower()
    return "linkedin.com/in/" in slug and "/company/" not in slug and len(last) >= 3 and last in re.sub(r"[^a-z/]", "", slug)


def verify_key_people(findings: List[dict], db_events: List[dict], ai_for_db: Dict[int, dict], *, fetch_text: Callable[[str], str],
                      csuite: Csuite, find_linkedin: Optional[FindLinkedin] = None,
                      known_people: Optional[List[dict]] = None) -> Tuple[List[dict], List[dict], Dict[str, int]]:
    """→ (findings, dropped, stats). Findings that are not key_people findings pass through untouched."""
    by_id = {e["id"]: e for e in db_events if e.get("id") is not None}
    stats = {"checked": 0, "kept": 0, "dropped": 0, "people_verified": 0, "people_unverified": 0}
    out: List[dict] = []
    dropped: List[dict] = []
    for f in findings:
        if not is_people_finding(f):
            out.append(f)
            continue
        db = by_id.get(f.get("corporate_event_id"))
        ai = ai_for_db.get(id(db)) if db is not None else None
        if ai is None:
            out.append(f)  # no matched web event to read: nothing to check against, leave as it was
            continue
        stats["checked"] += 1
        text = fetch_text(ai["source_url"]) if ai.get("source_url") else ""
        entries: List[dict] = []
        for cp in ai["counterparties"]:
            if roles.of(cp) in ("investor", "advisor"):
                continue  # the engine looks for people at the sides of the deal only
            cands = []
            for ind in cp.get("individuals") or []:
                name, title = (ind.get("name") or "").strip(), (ind.get("title") or "").strip()
                if not name or not title or not csuite(title) or not m.plausible_person(name):
                    continue
                quote = drafts.find_quote(text, [name], require_any=[cp["name"]] + _title_words(title)) if text else ""
                cands.append((name, title, quote))
            cands.sort(key=lambda c: not c[2])  # people the page names come first; the cap then keeps them
            for name, title, quote in cands[:MAX_PEOPLE_PER_COMPANY]:
                who = {"field": "key_people", "person": name, "title": title, "company": cp["name"]}
                if known_people is not None:  # the person may already exist on the platform: link, do not create
                    iid = drafts.match_person(name, known_people)
                    who.update(individual_id=iid, is_new=iid is None)
                # No quote is kept, not dropped: verify marks it UNSURE ("not named on the source page") and the
                # reviewer decides. The engine itself allows "the known CEO at the time, even if not quoted".
                entries.append({**who, "source_url": ai.get("source_url") or "", "quote": quote,
                                **({} if quote else {"note": "the person is not named on the source page" if text
                                                     else "the source page could not be read"})})
                if find_linkedin:
                    try:
                        url = find_linkedin(name, cp["name"], title) or ""
                    except Exception as exc:
                        print(f"[ce_check] linkedin search failed for {name!r}: {exc}", flush=True)
                        url = ""
                    if url and _linkedin_matches(url, name):
                        entries.append({**who, "source_url": url, "quote": "", "found_by": "linkedin_search"})
        named = [e for e in entries if not e.get("found_by")]
        if not named:
            dropped.append({"corporate_event_id": f.get("corporate_event_id"), "field": "key_people",
                            "reason": "the web event names no C-suite person at a party that is not an investor"})
            stats["dropped"] += 1
            continue
        f["suggested_value"] = list(dict.fromkeys(e["person"] for e in named))
        f["evidence"] = entries
        stats["kept"] += 1
        stats["people_verified"] += len({e["person"] for e in named if e["quote"]})
        stats["people_unverified"] += len({e["person"] for e in named if not e["quote"]})
        out.append(f)
    return out, dropped, stats
