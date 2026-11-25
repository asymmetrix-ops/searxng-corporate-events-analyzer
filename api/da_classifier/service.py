"""
D&A Classifier service.

Classifies whether a company belongs in the Asymmetrix Data & Analytics database
using the Asymmetrix inclusion framework as the reasoning ruleset.
"""

from __future__ import annotations

import json
import re
from urllib.parse import urlparse

from serper_client import get_serper_api_key, serper_search_sync
from searxng_analyzer import get_wikipedia_summary, openrouter_chat

SERPER_KEY = get_serper_api_key()
from llm_profiles import MODEL_DA_CLASSIFY, MODEL_DA_CLASSIFY_FALLBACK

_NAME_SUFFIXES = (
    ", Inc.", ", Inc", " Inc.", " Inc", ", LLC", " LLC",
    ", Ltd.", ", Ltd", " Ltd.", " Ltd", ", Corp.", ", Corp",
    " Corp.", " Corp", ", Limited", " Limited", ", Co.", " Co.",
)

_SKIP_DOMAINS = (
    "linkedin.com", "crunchbase.com", "bloomberg.com", "reuters.com", "wikipedia.org",
    "zoominfo.com", "dnb.com", "glassdoor.com", "indeed.com",
    "yelp.com", "yellowpages.com", "bbb.org", "manta.com",
    "pitchbook.com", "sec.gov", "marketscreener.com", "stockanalysis.com",
)

# Domains allowed only when the link is the site root (homepage), not a profile/article path
_SOCIAL_ROOT_DOMAINS = (
    "facebook.com", "twitter.com", "x.com", "instagram.com", "youtube.com",
)

# Domain-root suffixes that usually indicate a reseller / data-broker, not the company itself
_RESELLER_DOMAIN_SUFFIXES = (
    "data", "api", "feed", "feeds", "intel", "insights", "analytics", "research",
    "market", "markets", "dataset", "datasets", "provider", "providers",
)


def _clean_company_name(name: str) -> str:
    clean = (name or "").strip()
    for suffix in _NAME_SUFFIXES:
        if clean.endswith(suffix):
            clean = clean[:-len(suffix)].strip()
    return clean


# Well-known rebrands where the domain no longer matches the company name
_KNOWN_HOME_DOMAINS: dict[str, tuple[str, ...]] = {
    "twitter": ("x.com", "twitter.com"),
}


def _normalize_homepage(url: str) -> str:
    parsed = urlparse(url if "://" in url else f"https://{url}")
    if not parsed.netloc:
        return ""
    scheme = parsed.scheme or "https"
    return f"{scheme}://{parsed.netloc.lower().replace('www.', '')}/"


def _domain_root(domain: str) -> str:
    return re.sub(r"[^a-z0-9]", "", domain.split(".")[0])


def _domain_match_score(company_name: str, url: str) -> int:
    """Higher = better. 0 = no match."""
    clean = _clean_company_name(company_name)
    name_compact = re.sub(r"[^a-z0-9]", "", clean.lower())
    if not name_compact or not url:
        return 0

    parsed = urlparse(url if "://" in url else f"https://{url}")
    domain = parsed.netloc.lower().replace("www.", "")
    if not domain:
        return 0

    root = _domain_root(domain)
    if not root:
        return 0

    aliases = _KNOWN_HOME_DOMAINS.get(name_compact, ())
    if domain in aliases or any(domain.endswith(f".{a}") for a in aliases):
        return 100

    if root == name_compact:
        return 100
    if len(name_compact) >= 4 and root.startswith(name_compact):
        return 90
    if len(root) >= 4 and name_compact.startswith(root):
        return 85

    name_words = [w for w in re.sub(r"[^a-z0-9 ]", "", clean.lower()).split() if len(w) > 2]
    if name_words and all(w in root for w in name_words):
        return 75

    if len(name_compact) >= 4 and name_compact in root:
        extra = root.replace(name_compact, "")
        if extra and any(extra.endswith(s) or extra.startswith(s) for s in _RESELLER_DOMAIN_SUFFIXES):
            return 20  # e.g. twitterdata, marketwatchapi — weak / likely reseller
        return 55

    return 0


def _is_skipped_link(link: str, company_name: str = "") -> bool:
    parsed = urlparse(link)
    domain = parsed.netloc.lower().replace("www.", "")
    path = (parsed.path or "/").rstrip("/") or "/"
    if not domain:
        return True
    if any(skip in domain for skip in _SKIP_DOMAINS):
        return True
    if any(domain == social or domain.endswith(f".{social}") for social in _SOCIAL_ROOT_DOMAINS):
        if path == "/":
            return False
        if company_name:
            root_url = _normalize_homepage(f"https://{domain}/")
            return _domain_match_score(company_name, root_url) < 55
        return True
    return False


def _candidate_homepage(company_name: str, link: str) -> str:
    """Normalize to canonical homepage; collapse social subpaths when domain matches."""
    parsed = urlparse(link)
    domain = parsed.netloc.lower().replace("www.", "")
    if not domain:
        return ""

    for social in _SOCIAL_ROOT_DOMAINS:
        if domain == social or domain.endswith(f".{social}"):
            root_url = _normalize_homepage(f"https://{domain}/")
            if _domain_match_score(company_name, root_url) >= 55:
                return root_url
            return ""

    return _normalize_homepage(link)


def _pick_website_from_results(company_name: str, results: list) -> str:
    best_url = ""
    best_score = 0

    for result in results:
        link = (result.get("link") or "").strip()
        if not link.startswith("http") or _is_skipped_link(link, company_name):
            continue

        homepage = _candidate_homepage(company_name, link)
        if not homepage:
            continue
        score = _domain_match_score(company_name, homepage)
        if score > best_score:
            best_score = score
            best_url = homepage

    # Require a confident domain match — never return an unrelated first result
    return best_url if best_score >= 55 else ""


def _validate_website(company_name: str, url: str) -> str:
    """Return normalized homepage if URL clearly belongs to the company, else empty."""
    if not url or not url.strip():
        return ""
    homepage = _normalize_homepage(url.strip())
    if _domain_match_score(company_name, homepage) >= 55:
        return homepage
    return ""


def _fetch_da_serp(company_name: str) -> tuple[str, str]:
    """One Serper query: D&A-oriented snippets + best-guess official website."""
    if not SERPER_KEY:
        return "", ""

    query = (
        f'"{company_name}" '
        f'(data provider OR "market intelligence" OR "market data" OR research OR '
        f'"information services" OR analytics OR intelligence OR benchmarking OR ratings)'
    )
    try:
        results = serper_search_sync(query, SERPER_KEY, num_results=5).get("organic_results", []) or []
    except Exception as e:
        print(f"⚠️ D&A Serper error: {e}")
        return "", ""

    snippets = "\n".join(
        f"{r.get('title', '')}: {r.get('snippet', '')}"
        for r in results[:5]
        if r.get("title") or r.get("snippet")
    )
    website = _pick_website_from_results(company_name, results)
    return snippets, website


def _fetch_homepage_serp(company_name: str) -> str:
    """Fallback: plain name search just to find the official homepage."""
    if not SERPER_KEY:
        return ""
    try:
        results = serper_search_sync(company_name, SERPER_KEY, num_results=5).get("organic_results", []) or []
    except Exception:
        return ""
    return _pick_website_from_results(company_name, results)


def _gather_context(
    company_name: str,
    description: str | None = None,
    website: str | None = None,
) -> tuple[str, str, str]:
    """
    Build minimal context for classification.

    When only a company name is provided, runs:
      - 1 Serper query (5 results) with D&A-oriented terms
      - 1 plain homepage Serper query if no confident URL from the D&A search
      - 1 Wikipedia summary lookup

    Returns (context_text, context_used_label, resolved_website).
    """
    parts: list[str] = []
    sources: list[str] = []
    resolved_website = _normalize_homepage(website) if website else ""

    if description and description.strip():
        parts.append(description.strip())
        sources.append("provided")

    if resolved_website:
        parts.append(f"Website: {resolved_website}")

    if not description or not description.strip():
        serp_snippets, serp_website = _fetch_da_serp(company_name)
        if serp_snippets.strip():
            parts.append(f"Web search snippets:\n{serp_snippets[:2500]}")
            sources.append("serper")
        if not resolved_website and serp_website:
            resolved_website = serp_website
        if not resolved_website:
            homepage = _fetch_homepage_serp(company_name)
            if homepage:
                resolved_website = homepage
                sources.append("homepage")

        wiki = get_wikipedia_summary(company_name)
        if wiki and len(wiki.strip()) > 80:
            parts.append(f"Wikipedia:\n{wiki[:2000]}")
            sources.append("wikipedia")

    context = "\n\n".join(parts) if parts else "(no additional context available)"
    context_used = "+".join(sources) if sources else "none"
    return context, context_used, resolved_website


# ── Asymmetrix D&A inclusion framework (system prompt) ───────────────────────
_DA_FRAMEWORK = """
You are a specialist analyst for the Asymmetrix database — a database that tracks
Data & Analytics (D&A) businesses globally.

INCLUSION CRITERION
A company must be included as a D&A business (primary_business_focus = "Data & Analytics")
if it offers any product or service in which data, research, intelligence, content,
or information is sold or licensed as a product to external customers — i.e. a
third party pays specifically for that data/insight output. Internal use of data,
publishing research as marketing collateral, or data being a byproduct of a
non-D&A primary business does NOT qualify.

POSITIVE SIGNALS — these words/self-descriptions indicate D&A:
Data, Information, Information services, Data & analytics, Research, Content,
Intelligence, Business intelligence, Data provider, Information provider,
Source of truth, Library, Market intelligence, Market data, Competitive intelligence,
Surveillance, Benchmarking, Insights, Reference data, Registry.

EXCLUSIONS — do NOT classify as D&A if the company ONLY does the following:
1. Pure software — provides software tools to ingest, analyse, or cleanse data,
   but does not itself sell data, research, or intelligence as a product.
2. Pure BI tooling — analyses clients' own internal data; the main product is the
   analytics platform/technology, not the underlying data.
3. Pure data management / CRM — ingests or manages data for a client but does not
   sell data as a product.
4. Pure financial investment vehicles — private equity funds, venture capital firms,
   hedge funds, asset managers, and wealth managers whose primary business is
   capital allocation and portfolio management. Publishing investor reports,
   market outlooks, or portfolio company performance data does not make them
   D&A businesses. Apply this exclusion even if they license portfolio data or
   run a proprietary deal-flow database for internal use.
5. Management and strategy consultancies — firms whose primary revenue comes from
   advisory or professional services fees, even if they publish proprietary
   research, indices, or benchmarks as ancillary marketing collateral
   (extends the existing McKinsey/strategy consultancy edge case).

DELIVERY FORMATS that confirm a D&A product exists:
- Web-based platform or portal
- APIs and data feeds (including MCPs), raw data
- Indices and benchmarks (financial, ESG, etc.)
- Ratings and scores (credit ratings, cyber risk scores, etc.)
- Price reporting (price reporting agencies)
- Rankings and league tables
- Alerts and signals (threat intelligence, etc.)

DATA SOURCING METHODS that confirm a D&A product exists:
Proprietary collection (surveys, sensors, panels, direct outreach), aggregated /
licensed from third parties, OSINT, web scraping, satellite / remote sensing,
transaction data, crowd-sourced, customer data, data co-op, contributory models,
public filings / government data.

OTHER PRODUCTS A D&A BUSINESS MAY ALSO HAVE (do not disqualify):
Software, news / media, events, advertising and classifieds, consulting and
professional services, training and certification, financial exchanges,
indices and exchange-traded products.

EDGE CASES:
- Testing, Inspection & Certification (TIC): in scope only if the company sells
  data/reports (e.g. a certification database); out of scope if pure testing services.
- Exchanges and marketplaces: in scope — stock exchanges, commodities exchanges,
  and real estate MLSs produce market data as a by-product of running a
  trading/transaction platform.
- Ratings agencies (e.g. Moody's): in scope.
  Pure SaaS risk-scoring tools that only analyse a client's own data: out of scope.
  Tools that combine proprietary data with client data: IN scope.
- Strategy consultancies with free research arms (e.g. McKinsey Global Institute):
  OUT of scope — research is ancillary to a consulting/services business.
- News/media companies with dedicated data products: IN scope (e.g. Bisnow,
  Commercial Observer).

HARD EXCLUSIONS — never D&A regardless of API access or data sales:
- Social media platforms (Twitter/X, Facebook/Meta, Instagram, LinkedIn,
  TikTok, Snapchat, Reddit, YouTube, Pinterest, Threads) — selling API
  access to user-generated content does not make a platform a D&A business;
  their primary product is the social/consumer platform itself
- Pure consumer apps and marketplaces (Uber, Airbnb, Amazon retail, DoorDash)
- Government bodies, military organisations (Pentagon, SOUTHCOM, etc.)
- Major broadcast news networks without a dedicated data product division
  (CNN, BBC, Fox News, CNBC, NBC) — news aggregators are not D&A providers
- Private equity, venture capital, and hedge funds (KKR, Blackstone, Sequoia,
  Bridgewater, etc.) — managing capital and publishing investor materials is not
  a D&A product; in scope only if a clearly distinct data/intelligence product
  is sold to external customers (e.g. PitchBook is in scope; KKR is not)
- Pure asset managers and wealth managers (Vanguard, Fidelity retail,
  BlackRock iShares without Aladdin context) — unless they operate a
  separately identifiable data or index business sold to third parties
- Insurance carriers — unless they operate a distinct data/analytics division
  selling data externally (e.g. Verisk is in scope; Allstate is not)
""".strip()

_CLASSIFY_PROMPT_TEMPLATE = """
{framework}

---

TASK
Classify the following company according to the Asymmetrix D&A inclusion framework above.

Company name: {company_name}
Context:
{context}

---

Return ONLY valid JSON (no markdown, no extra text):
{{
  "verdict": "da" | "not_da" | "uncertain",
  "confidence": "high" | "medium" | "low",
  "reasoning": "<2-4 sentence plain-English explanation citing specific evidence>",
  "signals": ["<signal 1>", "<signal 2>", ...],
  "website": "<canonical homepage URL of the company itself, or empty string>",
  "known_aliases": ["<alias 1>", "<alias 2>", "<alias 3>"]
}}

Rules for the JSON:
- "verdict" must be exactly one of: da, not_da, uncertain
- "confidence" must be exactly one of: high, medium, low
- "signals" should list the specific D&A signals found, OR specific reasons for
  exclusion, OR ["No D&A signals identified"] if none found
- "website" must be the official canonical homepage of "{company_name}" itself
  (e.g. https://example.com/). Use only the company's own primary domain.
  Do NOT return URLs from third-party data resellers, data brokers, directories,
  news articles, Wikipedia, LinkedIn, or any site that merely mentions the company.
  If the official homepage cannot be determined with confidence, return "".
- "known_aliases" must be an array of up to 3 well-known alternative names,
  abbreviations, parent group names, or former names for this company.
  Examples: "Financial Times" → ["FT", "FT Group", "Financial Times Group"],
  "Twitter" → ["X", "Twitter/X"], "PricewaterhouseCoopers" → ["PwC"].
  Return empty array [] if no common alternatives are known.
- Do NOT invent facts not supported by the context
"""


def classify_company(
    company_name: str,
    description: str | None = None,
    website: str | None = None,
) -> dict:
    """
    Classify a company as D&A / not D&A / uncertain.

    Returns a dict with keys: verdict, confidence, reasoning, signals, website,
    known_aliases, context_used.
    """
    # ── Build context for the LLM ────────────────────────────────────────────
    context, context_used, resolved_website = _gather_context(company_name, description, website)

    # ── Call LLM ─────────────────────────────────────────────────────────────
    prompt = _CLASSIFY_PROMPT_TEMPLATE.format(
        framework=_DA_FRAMEWORK,
        company_name=company_name,
        context=context,
    )

    raw = openrouter_chat(
        MODEL_DA_CLASSIFY,
        prompt,
        f"DA-Classify:{company_name[:40]}",
    )

    # Fallback if primary fails
    if not raw or len(raw.strip()) < 20:
        raw = openrouter_chat(
            MODEL_DA_CLASSIFY_FALLBACK,
            prompt,
            f"DA-Classify-fallback:{company_name[:40]}",
        ) or ""

    # ── Parse JSON response ───────────────────────────────────────────────────
    try:
        cleaned = raw.strip()
        cleaned = re.sub(r"^```[a-z]*\n?", "", cleaned)
        cleaned = re.sub(r"\n?```$", "", cleaned)
        result = json.loads(cleaned)
    except Exception:
        # Best-effort extraction if JSON is malformed
        result = {}

    verdict = result.get("verdict", "uncertain").lower().strip()
    if verdict not in ("da", "not_da", "uncertain"):
        verdict = "uncertain"

    confidence = result.get("confidence", "low").lower().strip()
    if confidence not in ("high", "medium", "low"):
        confidence = "low"

    reasoning = result.get("reasoning") or "Classification could not be determined from available context."
    signals = result.get("signals") or []
    if not isinstance(signals, list):
        signals = [str(signals)]

    llm_website = _validate_website(company_name, result.get("website", ""))
    if website and website.strip():
        resolved_website = _validate_website(company_name, website) or _normalize_homepage(website)
    else:
        serp_score = _domain_match_score(company_name, resolved_website) if resolved_website else 0
        llm_score = _domain_match_score(company_name, llm_website) if llm_website else 0
        if llm_score >= serp_score and llm_website:
            resolved_website = llm_website

    known_aliases = result.get("known_aliases") or []
    if not isinstance(known_aliases, list):
        known_aliases = []
    known_aliases = [str(a).strip() for a in known_aliases if a][:3]

    return {
        "verdict": verdict,
        "confidence": confidence,
        "reasoning": reasoning,
        "signals": signals,
        "website": resolved_website,
        "known_aliases": known_aliases,
        "context_used": context_used,
    }
