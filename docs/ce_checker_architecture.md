# CE Checker: architecture (text version of ce_checker_architecture.html)

Nodes: ce_check_job.py (manual trigger), CMS (reviewer), Xano, ce_check engine, Dedupe, Search v2, Matcher + checks, Enrich steps, Web sources, Fact gate (LLM judge).

1. **Full run**: job opens a run, engine loads profile and events from Xano, skips what Xano already stores, searches the web (v2), matches web vs DB, enriches matched events (people, advisers, amounts, partnerships, resolve), judge verifies every fact against a quote, hard gate, dedupe by meaning, job posts findings to Xano.
2. **Data issues**: code checks (missing_data, inconsistency, duplicates, roles), wrong_data with guards, resolve for empty dates, confirm current date, judge; no firm evidence means possible_issue with no suggested value.
3. **Missing events**: web event with no DB twin, StoredIndex check, draft (source by tier, party filtering, payload), judge requires a SUPPORTED deal_type, findings posted.
4. **CMS review**: findings list, card, Accept / Edit / Discard / Revert straight to Xano with audit log.
5. **Full enrich**: POST /ce_check/full_enrich, smart enrich of the source page, merge (checker's verified fields win, additions flagged unverified), cascade bodies, CMS saves via create_corporate_event, create_counterparty, individuals, create_advisor.
