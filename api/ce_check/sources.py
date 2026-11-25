"""
sources.py — the source order of the Data Steward skill (sources.md §1, §4, §5), as code.

  company page  >  wire copy of its release  >  register / regulator  >  trade press  >  own news
  a competitor database or a deal-rumour service is blocked: never a source.

Shared by verify.py (tier of every evidence entry), resolve.py (primary-first search) and drafts.pick_source
(try the best source first). No imports from the rest of ce_check, so none of them can form a cycle.
"""

from __future__ import annotations

import re
from typing import Iterable, List, Optional
from urllib.parse import urlparse

# competitor databases (§4) and deal-rumour services (§5): a page there never states a public fact we may cite
BLOCKED_DOMAINS = (
    "crunchbase.com", "pitchbook.com", "dealroom.co", "tracxn.com", "cbinsights.com", "zoominfo.com", "owler.com",
    "growjo.com", "craft.co", "wikipedia.org", "clay.com", "rocketreach.co", "latka.com", "getlatka.com", "tofler.in",
    "capitaliq.com", "spglobal.com", "privco.com", "mergr.com", "golden.com", "apollo.io", "signalhire.com",
    "leadiq.com", "lusha.com", "mergermarket.com", "debtwire.com", "dealreporter.com", "betaville.co.uk",
    # data aggregators found live (a deal list page, "Latest Investments by Exiger"): never a source
    "multiples.vc", "parsers.vc", "wellfound.com", "angel.co", "f6s.com", "signal.nfx.com", "stockanalysis.com",
    "cbinsights.com", "pitchbook.com", "similarweb.com", "zoominfo.com", "datanyze.com",
    # a program rewrites other news here ("prime supporter" for "founder"): a quote from it proves nothing (found live)
    "startupcityapac.com",
)
WIRE_DOMAINS = ("prnewswire.com", "businesswire.com", "globenewswire.com", "newswire.com", "investegate.co.uk",
                "mondovisione.com", "londonstockexchange.com")
REGISTER_DOMAINS = ("sec.gov", "company-information.service.gov.uk", "companieshouse.gov.uk")
OWN_NEWS = re.compile(r"asymmetrixintelligence\.com/article/\d+$")

# An adviser's tombstone page (an M&A boutique's list of deals) restates a deal: it ranks below trade press.
ADVISER_DOMAINS = ("oaklins.com", "lincolninternational.com", "hl.com", "harriswilliams.com", "gcaglobal.com", "lazard.com",
                   "evercore.com", "moelis.com", "jefferies.com", "raymondjames.com", "stifel.com", "kpmg.com", "pwc.com",
                   "dealroom.net", "mergerlinks.com")

# party = the website of a party of the deal itself (the acquirer, the target, the investor): its own release outranks
# trade press and an adviser page (found live: spectrumequity.com was tagged trade press)
TIER_RANK = {"company": 0, "wire": 1, "register": 2, "party": 3, "trade_press": 4, "adviser": 5, "own_news": 6, "blocked": 9}


def host_of(url: str) -> str:
    try:
        return (urlparse(url).hostname or "").lower().removeprefix("www.")
    except Exception:
        return ""


def on_domain(host: str, domains: Iterable[str]) -> bool:
    return any(host == d or host.endswith("." + d) for d in domains)


def _compact(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (text or "").lower())


def is_party_site(host: str, parties: Optional[Iterable[str]]) -> bool:
    """The host belongs to one of the parties: 'spectrumequity.com' to 'Spectrum Equity', 'sagemount.com' to 'Bregal Sagemount'."""
    label = _compact(host.rsplit(".", 1)[0].rsplit(".", 1)[-1]) if "." in host else _compact(host)
    if len(label) < 5:
        return False
    for name in parties or ():
        n = _compact(re.sub(r"\b(inc|llc|ltd|corp|co|plc|gmbh|group|holdings|capital|partners)\b\.?", "", name or "", flags=re.I)) or _compact(name)
        if len(n) >= 5 and (label in n or n in label):
            return True
    return False


def source_tier(url: str, company_url: Optional[str] = None, parties: Optional[Iterable[str]] = None) -> str:
    """blocked | own_news | company | wire | register | party | trade_press | adviser."""
    host = host_of(url)
    if not host:
        return "blocked"
    if on_domain(host, BLOCKED_DOMAINS):
        return "blocked"
    if "asymmetrixintelligence.com" in host and OWN_NEWS.search((url or "").split("?")[0].rstrip("/")):
        return "own_news"
    own = host_of(company_url or "")
    if own and (host == own or host.endswith("." + own)):
        return "company"
    if on_domain(host, WIRE_DOMAINS):
        return "wire"
    if on_domain(host, REGISTER_DOMAINS):
        return "register"
    if on_domain(host, ADVISER_DOMAINS):
        return "adviser"
    if is_party_site(host, parties):
        return "party"
    return "trade_press"


def source_rank(url: str, company_url: Optional[str] = None, parties: Optional[Iterable[str]] = None) -> int:
    return TIER_RANK[source_tier(url, company_url, parties)]


def sort_by_tier(urls: List[str], company_url: Optional[str] = None) -> List[str]:
    """Best source first; stable, so equal tiers keep the order they came in."""
    return sorted(urls, key=lambda u: source_rank(u, company_url))
