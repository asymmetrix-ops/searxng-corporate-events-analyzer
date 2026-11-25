"""
Central OpenRouter model slugs for analyze workflows.

Premium models stay on high-stakes steps (CE extraction, Sonar-backed enrichment).
Economy tier uses DeepSeek for narrow extraction/classification tasks.
"""

DEEPSEEK_PRIMARY = "deepseek/deepseek-chat"
DEEPSEEK_FALLBACK = "deepseek/deepseek-v4.1-flash-1017"  # cheap too ($0.15/$0.60 per M); the old anthropic/claude-3-5-haiku is gone from OpenRouter

# Premium — keep on v2 analyze (quality-critical)
MODEL_CE_EXTRACTION = "deepseek/deepseek-v4.1-flash"
MODEL_SUMMARY = "perplexity/sonar-pro"
MODEL_TOP_MANAGEMENT = "perplexity/sonar-pro"
MODEL_CP_ENRICHMENT = "perplexity/sonar-pro"

# Rich company profiles (analyze overview + standalone /generate_description)
MODEL_DESCRIPTION = "deepseek/deepseek-v4.1-flash"
MODEL_DESCRIPTION_FALLBACK = "openai/gpt-4o-mini"

# Economy — safe DeepSeek replacements
MODEL_CEO_EXTRACTION = DEEPSEEK_PRIMARY
MODEL_OWNERSHIP = DEEPSEEK_PRIMARY
MODEL_MGMT_FALLBACK = DEEPSEEK_PRIMARY
MODEL_DA_CLASSIFY = DEEPSEEK_PRIMARY
MODEL_DA_CLASSIFY_FALLBACK = DEEPSEEK_FALLBACK
MODEL_FACT_JUDGE = DEEPSEEK_PRIMARY  # /ce_check verify: tries to disprove each finding from its quote
MODEL_FACT_JUDGE_FALLBACK = DEEPSEEK_FALLBACK
MODEL_FACT_JUDGE_FALLBACK2 = "openai/gpt-4o-mini"  # cheap and not DeepSeek ($0.15/$0.60 per M): for when DeepSeek providers fail ("Provider returned error")
MODEL_FACT_EXTRACT = DEEPSEEK_PRIMARY
MODEL_FACT_EXTRACT_FALLBACKS = (DEEPSEEK_FALLBACK, "openai/gpt-4o-mini")  # /ce_check resolve: reads a source page, returns a date + verbatim quote
MODEL_MCP_JUDGE = DEEPSEEK_PRIMARY
MODEL_MCP_JUDGE_FALLBACK = DEEPSEEK_FALLBACK
MODEL_COUNTERPARTY_TYPE = DEEPSEEK_PRIMARY
MODEL_INVESTOR_BACKFILL = DEEPSEEK_PRIMARY
MODEL_COMPANY_CLASSIFY = DEEPSEEK_PRIMARY
MODEL_COMPANY_CLASSIFY_FALLBACK = DEEPSEEK_FALLBACK
