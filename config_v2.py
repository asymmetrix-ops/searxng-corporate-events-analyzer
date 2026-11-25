"""
config_v2.py — static configuration for Query Builder V2 (proposals A–E).

Data-team rules:
  • Edit ONLY this file to update sponsor lists and ambiguous-name rules.
  • Never edit query_builder_v2.py to add individual values.
"""

# ---------------------------------------------------------------------------
# Proposal D — PE sponsor site list
# ---------------------------------------------------------------------------
# Used by queries_pe_sponsors() to build site: filter queries.
# Each entry is a bare domain (no scheme, no trailing slash).
# Expand this list as the data team identifies more D&A-active sponsors.
PE_SPONSOR_SITES: list[str] = [
    "vistaequitypartners.com",
    "thomabravo.com",
    "insightpartners.com",
    "hgcapital.com",
    "warburgpincus.com",
    "silverlake.com",
    "bain.com",
    "kkr.com",
    "carlyle.com",
    "franciscopartners.com",
    "apax.com",
    "permira.com",
    "tpg.com",
    "advent.com",
    "bridgepointgroup.com",
]

# PE/growth-equity classification signals.
# If ANY of these tokens appear in classification snippets, _pe_signal() fires.
PE_SIGNAL_TOKENS: list[str] = [
    "private equity",
    "pe-backed",
    "pe backed",
    "pe firm",
    "growth equity",
    "growth capital",
    "leveraged buyout",
    "lbo",
    "portfolio company",
    "sponsor-backed",
    "sponsor backed",
    "backed by",
    "buyout",
    "recapitalization",
    "recap",
]

# ---------------------------------------------------------------------------
# Proposal E — Ambiguous-name disambiguation
# ---------------------------------------------------------------------------
# E fires when:  len(name) <= AMBIGUOUS_NAME_MAX_LEN  OR  name in AMBIGUOUS_NAME_LIST
AMBIGUOUS_NAME_MAX_LEN: int = 7

AMBIGUOUS_NAME_LIST: list[str] = [
    "Vector",
    "Pulse",
    "Stream",
    "Atlas",
    "Fabric",
    "Prism",
    "Apex",
    "Nexus",
    "Lattice",
    "Canvas",
    "Trace",
    "Chord",
    "Sigma",
    "Pivot",
    "Relay",
    "Anchor",
    "Beacon",
    "Cipher",
    "Orbit",
    "Signal",
    "Spark",
    "Vortex",
]

# Sector disambiguator terms appended to queries for ambiguous names.
DISAMBIGUATION_SECTOR_TERMS: list[str] = [
    "data",
    "analytics",
    "software",
    "technology",
]

# ---------------------------------------------------------------------------
# Proposal B — Date-window operator boundaries
# ---------------------------------------------------------------------------
# Three non-overlapping windows used instead of per-year slices.
# Format: (after_date, before_date, label)
DATE_WINDOWS: list[tuple[str, str, str]] = [
    ("2023-01-01", "2026-06-01", "recent"),
    ("2019-01-01", "2023-01-01", "mid"),
    ("2015-01-01", "2019-01-01", "deep"),
]

# Deep window fires only when the company was founded before this year.
DEEP_WINDOW_FOUNDED_CUTOFF: int = 2017

# ---------------------------------------------------------------------------
# General query limits
# ---------------------------------------------------------------------------
# Startup pack now includes investor-roster queries; raised accordingly.
MAX_QUERY_COUNT: int = 26
