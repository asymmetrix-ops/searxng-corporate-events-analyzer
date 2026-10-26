"""
Company Classification Generator — taxonomy constants.

Values here must match the Xano `product_type` / `revenue_model` /
`data_collection_method` fields exactly: no other values, no spelling or
punctuation changes. Keep in sync with the project instructions doc.
"""

from __future__ import annotations

PRODUCT_TYPES = [
    "Data",
    "Research",
    "Software",
    "News / Other Media",
    "Events",
    "Consulting",
    "Training",
    "Executive Networks",
    "Expert Networks",
    "Other",
]

DATA_COLLECTION_METHODS = [
    "Crowd Sourced",
    "Customer Data",
    "Data Co-op",
    "Data Exhaust",
    "Give-to-Get / Contributory",
    "Manual",
    "Public Filings / Government Data",
    "Purchased Data",
    "Satellite Data",
    "Sensor / IoT Data",
    "Surveys",
    "Transaction-Generated",
    "Web Scraping",
    "Telemetry",
]

REVENUE_MODELS = [
    "Subscription",
    "Consumption-Based / Usage-Based",
    "Freemium",
    "Consulting",
    "Advertising",
    "Sponsorship",
    "Transaction Fees",
    "Licensing",
    "Other",
]

CONFIDENCE_LEVELS = ("high", "medium", "low")

_ALLOWED_FLAG_PREFIXES = (
    "CONGLOMERATE",
    "TAXONOMY_GAP",
    "SEGMENT_DATA_ISSUE",
    "NOT_INCLUDED",
    "NO_DATA_PRODUCT",
    "MCP_MISSING_FIELDS",
)
