"""
refine.py — what a drafted new event still needs after its source is picked (found live on Insurity, rows 200-203).

  upgrade_source : a deal first found in trade press is looked up again in the company's own newsroom and on the wires.
                   A primary release outranks a digest ("Week of July 18, 2016") that restates it. (Tropics: the Business
                   Wire release is 13.06.2016, the digest 18.07.2016.)
  header_date    : a company, wire, register or party release states its own date in its header. When the model gave no
                   date, or the date has no quote on the page, that header date is the announcement date. (Epic-Premier:
                   "25.06.2020" stood on the page, the record said "UNSURE, no quote found".)
  filter_parties : a party must be on the source page. Not on the page, a duplicate, or a shareholder who "joins X and Y as an
                   investor" (X and Y are the existing owners, not investors of the deal) is dropped to dropped_parties.
                   (General Atlantic twice; Ares Capital and LexisNexis nowhere in the release; Genstar and TA already owners.)
"""

from __future__ import annotations

import re
from typing import Callable, Dict, List, Optional, Tuple

from . import drafts, matching as m, roles, sources

PRIMARY = ("company", "wire", "register", "party")
_MONTH = r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\.?"
HEADER_DATE = re.compile(rf"\b({_MONTH} \d{{1,2}}, \d{{4}}|\d{{1,2}} {_MONTH} \d{{4}})\b")
_OWNERS = re.compile(r"\b(?:joins|joining)\s+([^.]{3,220}?)\s+as\s+(?:an?\s+)?(?:investors?|shareholders?|owners?)\b", re.I)
_SPECIFICITY = {"majority": 3, "minority": 3, "unknown": 1}


def _clean_date(s: str) -> str:
    s = re.sub(r"\bSept\b\.?", "Sep", s)
    return re.sub(r"\b(Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\.", r"\1", s)


def header_date(text: str):
    """The first full date in the first 700 characters of a release (its dateline / header), or None."""
    head = re.sub(r"^Published:[^.]*\(page metadata\)\.\s*", "", text or "")[:700]
    mt = HEADER_DATE.search(head)
    if not mt:
        return None, ""
    d, approx = m.parse_date(_clean_date(mt.group(1)))
    return (d, head[max(0, mt.start() - 50):mt.end() + 90].strip()) if d and not approx else (None, "")


def _norm(text: str) -> str:
    return " " + re.sub(r"\s+", " ", re.sub(r"[^a-z0-9]+", " ", (text or "").lower())).strip() + " "


def filter_parties(ev: dict, text: str) -> None:
    """Keep the sides of the deal; drop investors / others that are not on the page, duplicates and existing owners."""
    if not text:
        return  # an unreadable page cannot show who is on it: nothing is dropped
    page = _norm(text)
    owners = _norm(" ".join(_OWNERS.findall(text)))
    kept: List[dict] = []
    dropped: List[dict] = []
    for cp in ev["counterparties"]:
        name = cp["name"]
        if not name or roles.of(cp) in roles.SIDES + ("advisor",):
            kept.append(cp)  # the sides of the deal stay (an acronym on the page must not remove a target)
            continue
        forms = {_norm(f).strip() for f in m.name_aliases(name) | {name}}
        on_page = any(f and f"{f}" in page.replace("  ", " ") and (" " + f + " ") in page for f in forms)
        if not on_page:
            dropped.append({"name": name, "role": cp["type"], "reason": "not on the source page"})
        elif any(f and (" " + f + " ") in owners for f in forms):
            dropped.append({"name": name, "role": cp["type"], "reason": "existing shareholder, not an investor of this deal"})
        else:
            twin = next((k for k in kept if m.related_names(k["name"], name) and roles.of(k) == "investor"), None)
            if twin is None:
                kept.append(cp)
            elif _specific(cp) > _specific(twin):  # "Investor (minority)" is more exact than "Investor (unknown size)"
                kept[kept.index(twin)] = cp
                dropped.append({"name": name, "role": twin["type"], "reason": "duplicate of a more exact role"})
            else:
                dropped.append({"name": name, "role": cp["type"], "reason": "duplicate"})
    ev["counterparties"] = kept
    ev["_dropped_parties"] = (ev.get("_dropped_parties") or []) + dropped


def _specific(cp: dict) -> int:
    t = (cp.get("type") or "").lower()
    return max((v for k, v in _SPECIFICITY.items() if k in t), default=0)


def upgrade_source(ai: dict, company: dict, company_url: Optional[str], current_url: str, parties: List[str], *,
                   search: Callable[[str], List[str]], fetch_text: Callable[[str], str]) -> Optional[Tuple[str, List[dict]]]:
    """Look for the deal's primary release (the company's newsroom, then the wires) when the source is weaker.
    → (url, evidence) of a company / wire page that quotes the deal, else None. At most two searches."""
    if sources.source_rank(current_url, company_url, parties) <= sources.TIER_RANK["wire"]:
        return None
    others = [c["name"] for c in ai["counterparties"] if c["name"] and roles.of(c) in roles.SIDES and not m.cps_equal(c, company)]
    if not others:
        return None
    core = f'"{company.get("name", "")}" "{others[0]}"'
    own = sources.host_of(company_url or "")
    queries = ([f"site:{own} {core}"] if own else []) + [f"{core} (prnewswire OR businesswire OR globenewswire)"]
    for q in queries:
        try:
            urls = search(q) or []
        except Exception as exc:
            print(f"[ce_check] upgrade search failed: {exc}", flush=True)
            continue
        urls = sorted((u for u in urls if u != current_url), key=lambda u: sources.source_rank(u, company_url, parties))
        for u in urls[:3]:
            if sources.source_rank(u, company_url, parties) > sources.TIER_RANK["wire"]:
                break
            ev = {**ai, "source_url": u}
            deal = drafts.build_evidence(ev, "deal_type", ai["deal_type_raw"], fetch_text)
            if deal and deal[0].get("quote"):
                date = drafts.build_evidence(ev, "announcement_date", ai["announcement_date"] or ai["closed_date"], fetch_text) \
                    if (ai["announcement_date"] or ai["closed_date"]) else []
                return u, deal + date
    return None


def refine_missing(ai: dict, company: dict, company_url: Optional[str], src: str, evidence: List[dict], d,
                   *, search: Callable[[str], List[str]], fetch_text: Callable[[str], str], stats: Dict[str, int]):
    """→ (src, evidence, d) after the upgrade, the header date and the party filter."""
    parties = [c["name"] for c in ai["counterparties"] if c["name"]]
    up = upgrade_source(ai, company, company_url, src, parties, search=search, fetch_text=fetch_text)
    if up:
        src, evidence = up
        ai["source_url"] = src
        stats["source_upgraded"] = stats.get("source_upgraded", 0) + 1
    text = fetch_text(src) if src else ""
    if sources.source_tier(src, company_url, parties) in PRIMARY and text:
        hd, snippet = header_date(text)
        date_entry = next((e for e in evidence if e.get("field") == "announcement_date"), None)
        quoted = bool(date_entry and date_entry.get("quote"))
        # (a completion is often announced AFTER it closed: the header date may follow the closed date, as for Epic-Premier)
        if hd and (not ai["announcement_date"] or ai["announcement_approx"] or not quoted):
            ai["announcement_date"], ai["announcement_approx"], ai["announcement_raw"] = hd, False, m.iso(hd)
            new = drafts.build_evidence({**ai, "source_url": src}, "announcement_date", hd, fetch_text)[0]
            new["quote"] = new["quote"] or snippet  # the release's own header, when no sentence carries the date and a name
            evidence = [e for e in evidence if e.get("field") != "announcement_date"] + [new]
            d = hd
            stats["date_from_header"] = stats.get("date_from_header", 0) + 1
    filter_parties(ai, text)
    return src, evidence, d
