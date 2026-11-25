"""/ce_check: matcher table, Data Fix flags, missing_event drafts. No network: all deps are stubbed."""
from api.ce_check import datafix, drafts, matching as m
from api.ce_check.schemas import CheckRequest
from api.ce_check.service import Deps, run_check

CO = {"id": 5426, "name": "Octus"}
SRC = "https://www.prnewswire.com/octus-acquires-acme"
PAGE = "Octus announced on May 12, 2023 that it acquired Acme. Terms were not disclosed."


def cp(name, type_id, type_, cid=None, people=None):
    return {"company_name": name, "type_id": type_id, "type": type_, "id": cid, "individuals": people or []}


def db_ev(eid, ann, typ, cps, status="Completed", closed="2023-06-01", **kw):
    return {"id": eid, "announcement_date": ann, "closed_date": closed, "deal_type": typ, "deal_status": status,
            "description": "Octus acquires Acme", "counterparties": cps, **kw}


def ai_ev(ann, typ, cps, **kw):
    return {"Announcement Date": ann, "Closed Date": "", "Deal Type": typ, "Deal Status": "Completed",
            "Event (short)": "Octus acquired Acme", "Source URL": SRC, "counterparties": cps, "advisors": [], **kw}


ACME = [cp("Acme Inc", 17, "Target"), cp("Octus", 18, "Acquirer")]


def classify(ai, db):
    return m.classify(m.normalize_ai_event(ai), m.normalize_db_event(db), CO)


# ── matcher table ─────────────────────────────────────────────────────────

def test_matched_when_sides_type_and_date_agree():
    r = classify(ai_ev("May 12, 2023", "Acquisition", ACME), db_ev(1, "2023-05-20", "Acquisition", ACME))
    assert r["status"] == "matched"


def test_name_suffix_does_not_break_sides():
    other = [cp("ACME, Inc.", 17, "Target"), cp("Octus Ltd", 18, "Acquirer")]
    assert classify(ai_ev("May 12, 2023", "Acquisition", ACME), db_ev(1, "2023-05-12", "Acquisition", other))["status"] == "matched"


def test_date_outside_window_or_missing_is_uncertain_date():
    far = classify(ai_ev("May 12, 2023", "Acquisition", ACME), db_ev(1, "2024-05-12", "Acquisition", ACME))
    none = classify(ai_ev("May 12, 2023", "Acquisition", ACME), db_ev(1, None, "Acquisition", ACME, closed=None))
    assert (far["status"], far["reason"]) == ("uncertain", "date")
    assert (none["status"], none["reason"]) == ("uncertain", "date")


def test_type_mismatch_is_uncertain_type():
    r = classify(ai_ev("May 12, 2023", "Investment", ACME), db_ev(1, "2023-05-12", "Merger", ACME))
    assert (r["status"], r["reason"]) == ("uncertain", "type")


def test_different_sides_is_missing():
    other = [cp("Globex", 17, "Target"), cp("Octus", 18, "Acquirer")]
    assert classify(ai_ev("May 12, 2023", "Acquisition", ACME), db_ev(1, "2023-05-12", "Acquisition", other))["status"] == "missing"


def test_sale_and_acquisition_are_one_type():
    assert m.types_compatible("sale", "acquisition")
    assert m.canon_deal_type("Divestment") == "sale"


def test_db_event_without_counterparties_uses_keywords_capped_at_medium():
    r = classify(ai_ev("May 12, 2023", "Acquisition", ACME), db_ev(1, "2023-05-12", "Acquisition", []))
    assert (r["status"], r["confidence_cap"]) == ("matched", "medium")


def test_swapped_target_and_acquirer():
    swapped = [cp("Acme Inc", 18, "Acquirer"), cp("Octus", 17, "Target")]
    r = classify(ai_ev("May 12, 2023", "Acquisition", ACME), db_ev(1, "2023-05-12", "Acquisition", swapped))
    assert (r["status"], r["reason"]) == ("uncertain", "sides_swapped")


def test_epoch_ms_and_approximate_dates():
    assert m.parse_date(1683849600000)[0].year == 2023
    d, approx = m.parse_date("Jan 1, 2023 (approximate)")
    assert d.year == 2023 and approx


# ── Data Fix ──────────────────────────────────────────────────────────────

def norm(ev):
    return m.normalize_db_event(ev)


def test_missing_data_flags_and_value_hint_from_ai():
    db = norm(db_ev(7, None, "", [], closed=None))
    ai = m.normalize_ai_event(ai_ev("May 12, 2023", "Acquisition", ACME))
    fields = {f["field"]: f for f in datafix.check_missing_data(5426, db, ai)}
    assert {"announcement_date", "deal_type", "counterparties"} <= set(fields)
    assert fields["announcement_date"]["suggested_value"] == "2023-05-12"
    assert fields["announcement_date"]["dedupe_key"] == "5426|issue|7|announcement_date|missing_data"


def test_inconsistency_completed_without_closed_and_closed_before_announcement():
    no_closed = norm(db_ev(1, "2023-05-12", "Acquisition", ACME, closed=None))
    reversed_ = norm(db_ev(2, "2023-05-12", "Acquisition", ACME, closed="2023-01-01"))
    assert [f["issue_type"] for f in datafix.check_inconsistency(5426, no_closed, [no_closed], CO)] == ["inconsistency"]
    assert datafix.check_inconsistency(5426, reversed_, [reversed_], CO)[0]["suggested_value"] == "2023-05-12"


def test_duplicate_flags_newer_record_only():
    a, b = norm(db_ev(10, "2023-05-12", "Acquisition", ACME)), norm(db_ev(11, "2023-06-01", "Acquisition", ACME))
    out = datafix.check_duplicates(5426, [a, b], CO)
    assert len(out) == 1 and out[0]["corporate_event_id"] == 11 and out[0]["suggested_value"] == 10


def test_wrong_data_requires_source_and_quote():
    db = norm(db_ev(987, "2023-03-01", "Acquisition", ACME))
    ai = m.normalize_ai_event(ai_ev("May 12, 2023", "Acquisition", ACME))
    res = m.classify(ai, db, CO)
    assert res["status"] == "matched"  # 72 days apart: same deal, but the date disagrees by more than the 7-day tolerance
    ok = datafix.check_wrong_data(5426, db, ai, res, CO, lambda *_: [{"field": "announcement_date", "source_url": SRC, "quote": "q"}])
    assert ok["findings"][0]["suggested_value"] == "2023-05-12"
    none = datafix.check_wrong_data(5426, db, ai, res, CO, lambda *_: [{"field": "announcement_date", "source_url": SRC, "quote": ""}])
    f = none["findings"][0]  # a source but no quote: kept as a possible issue, never as a fix
    assert (f["issue_type"], f["confidence"], none["dropped"]) == ("possible_issue", "low", []) and f["evidence"][0]["quote"] == ""
    assert f["dedupe_key"].endswith("|possible_issue")
    no_src = datafix.check_wrong_data(5426, db, dict(ai, source_url=""), res, CO, lambda *_: [])
    assert no_src["findings"] == [] and no_src["dropped"]  # no source at all: nothing to show


# ── drafts ────────────────────────────────────────────────────────────────

def test_missing_dedupe_key_uses_year_not_month():
    a = m.normalize_ai_event(ai_ev("May 12, 2023", "Acquisition", ACME))
    b = m.normalize_ai_event(ai_ev("Jun 30, 2023", "Acquisition", ACME))
    t = m.event_target(a, CO)
    assert drafts.missing_dedupe_key(5426, a, t) == drafts.missing_dedupe_key(5426, b, t)
    assert drafts.missing_dedupe_key(5426, a, t).startswith("5426|missing|Acquisition|acme|2023|")  # no company given: the year stays


def test_quote_is_verbatim_or_empty():
    q = drafts.find_quote(PAGE, drafts.date_needles(m.parse_date("May 12, 2023")[0]))
    assert q.startswith("Octus announced on May 12, 2023")
    assert drafts.find_quote(PAGE, ["Jan 3, 1999"]) == ""


def test_confidence_levels():
    ev = m.normalize_ai_event(ai_ev("May 12, 2023", "Acquisition", ACME))
    quoted = [{"field": "announcement_date", "quote": "x"}, {"field": "deal_type", "quote": "y"}]
    assert drafts.draft_confidence(ev, quoted, enrich_ok=True, extra_sources=0) == "high"  # press release
    assert drafts.draft_confidence(ev, quoted[:1], enrich_ok=True, extra_sources=0) == "low"  # deal type not quoted
    assert drafts.draft_confidence(ev, quoted[1:], enrich_ok=True, extra_sources=0) == "medium"  # date doubtful: flagged
    assert drafts.doubtful_fields(ev, quoted[1:]) == ["announcement_date"] and drafts.doubtful_fields(ev, quoted) == []
    assert drafts.draft_confidence(ev, quoted, enrich_ok=False, extra_sources=0) == "low"
    assert drafts.draft_confidence(ev, quoted, enrich_ok=True, extra_sources=0, cap="medium") == "medium"
    agg = m.normalize_ai_event(ai_ev("May 12, 2023", "Acquisition", ACME, **{"Source URL": "https://www.crunchbase.com/x"}))
    assert drafts.draft_confidence(agg, quoted, enrich_ok=True, extra_sources=2) == "low"
    approx = m.normalize_ai_event(ai_ev("Jan 1, 2023 (approximate)", "Acquisition", ACME))
    assert drafts.draft_confidence(approx, quoted, enrich_ok=True, extra_sources=2) == "medium"
    assert drafts.doubtful_fields(approx, quoted) == ["announcement_date"]


def test_fuzzy_person_match():
    known = [{"name": "John Smith", "id": 42}]
    assert drafts.match_person("J. Smith", known) == 42
    assert drafts.match_person("Jane Doe", known) is None


# ── end to end with stubs ─────────────────────────────────────────────────

def make_deps(db_events, ai_events, fail_search=False):
    def gen(*_):
        if fail_search:
            raise RuntimeError("serpapi down")
        return ai_events
    return Deps(lambda cid: {"Company": {"name": "Octus"}}, lambda cid: db_events, gen, lambda nm: None,
                lambda url: PAGE, lambda ev: {"long_description": "Long.", "evidence_links": ["https://techcrunch.com/x"]})


def test_run_check_reports_missing_and_wrong_data():
    globex = [cp("Globex", 17, "Target"), cp("Octus", 18, "Acquirer", people=[{"name": "Ann Lee", "title": "CEO"}])]
    deps = make_deps(
        [db_ev(987, "2023-02-01", "Acquisition", ACME)],
        [ai_ev("May 12, 2023", "Acquisition", ACME), ai_ev("Jan 10, 2022", "Acquisition", globex, **{"Source URL": SRC})],
    )
    out = run_check(CheckRequest(company_id=5426), deps)
    assert out["status"] == "completed" and out["error"] is None
    kinds = {(f["finding_type"], f.get("issue_type"), f.get("field")) for f in out["findings"]}
    assert ("data_issue", "wrong_data", "announcement_date") in kinds
    missing = [f for f in out["findings"] if f["finding_type"] == "missing_event"]
    assert len(missing) == 1
    assert missing[0]["payload"]["counterparties"][0]["is_new"] is True
    assert len({f["dedupe_key"] for f in out["findings"]}) == len(out["findings"])


def test_search_failure_is_failed_status_and_xano_failure_never_means_missing():
    out = run_check(CheckRequest(company_id=5426), make_deps([], [], fail_search=True))
    assert out["status"] == "failed" and "serpapi" in out["error"]

    def boom(_):
        raise TimeoutError("xano")
    deps = make_deps([], [ai_ev("May 12, 2023", "Acquisition", ACME)])
    deps.fetch_events = boom
    out = run_check(CheckRequest(company_id=5426), deps)
    assert out["status"] == "failed" and out["findings"] == []


def test_find_missing_false_emits_no_missing_events():
    deps = make_deps([db_ev(1, "2023-05-12", "Acquisition", ACME)], [ai_ev("Jan 10, 2022", "Acquisition", [cp("Globex", 17, "Target")])])
    out = run_check(CheckRequest(company_id=5426, options={"find_missing": False}), deps)
    assert all(f["finding_type"] == "data_issue" for f in out["findings"])


def test_clean_source_url_and_quote_filters():
    from api.ce_check import drafts
    g = "https://www.google.com/goto?url=CAESopaque"
    assert drafts.clean_source_url(g, ["", "https://a.com/x"]) == "https://a.com/x"
    assert drafts.clean_source_url("https://a.com/p") == "https://a.com/p"
    nav = "News Releases Close menu " + "x " * 300 + "partnership."
    good = "Culture Amp announced a partnership with Pave."
    assert drafts.find_quote(nav + " " + good, ["partnership"], require_any=["Pave"]) == good
    assert drafts.find_quote("Other Co announced a partnership.", ["partnership"], require_any=["Pave"]) == ""


def test_data_steward_rules_and_messages():
    import re
    from api.ce_check import datafix, drafts, messages, matching as mm
    # law firm dropped, Lender renamed
    ev = mm.normalize_ai_event({"title": "t", "deal_type": "Debt financing", "announcement_date": "2024-01-01",
                                "counterparties": [{"company_name": "X", "type": "Lender"}],
                                "advisors": [{"advisor_name": "Smith & Jones LLP", "advisor_type": "Legal"},
                                             {"advisor_name": "Evercore", "advisor_type": "Financial"}]})
    pl = drafts.build_payload(ev, resolve_company=lambda n: None, known_people=[])
    assert [a["name"] for a in pl["advisors"]] == ["Evercore"]
    assert pl["counterparties"][0]["type"] == "Debt Provider"
    # sale-stage record is not a duplicate of the deal
    assert datafix._sale_stage({"title": "X launches minority stake sale"})
    assert not datafix._sale_stage({"title": "Y acquires X"})
    # message layout
    dup = datafix.issue(1, 20, "duplicate", "corporate_event", 20, 10, "high")
    db = {10: {"title": "Y acquires X"}, 20: {"title": "Y announced the acquisition of X"}}
    msg = messages.render(dup, {"id": 1, "name": "X"}, db)
    assert msg["title"].startswith("**") and msg["block"].startswith("Priority one.")
    assert "corporate-event/10" in msg["block"] and "corporate-event/20" in msg["block"]
    assert "—" not in msg["block"] and not re.search(r"\bbecause\b", msg["block"])
    for l in msg["block"].splitlines():  # every URL ends its line
        m_ = re.search(r"https?://\S+", l)
        assert not m_ or l.rstrip().endswith(m_.group(0))


def test_draft_description_and_closing_date():
    from datetime import date
    from api.ce_check import drafts
    two = "GovExec acquired Forecast International. The acquisition adds market intelligence."
    assert drafts.short_description(two) == "GovExec acquired Forecast International."
    ann = date(2022, 1, 18)
    closed, long_d = drafts.settle_closing(ann, date(2026, 10, 29), "Completed", "acquisition",
                                           "GovExec bought it. The deal was officially closed on October 29, 2026.")
    assert closed == ann and "October 29, 2026" not in long_d and long_d.startswith("GovExec bought it")
    assert drafts.settle_closing(ann, date(2022, 3, 1), "Completed", "acquisition", "x")[0] == date(2022, 3, 1)
    assert drafts.settle_closing(ann, None, "Completed", "partnership", "x")[0] is None
    assert drafts.settle_closing(ann, None, "Pending", "acquisition", "x")[0] is None


def test_appointment_is_not_an_event():
    from api.ce_check import matching as m
    t = "BenchSci names former Pfizer R&D chief Dr. Mikael Dolsten as Chairman of the Board"
    assert m.is_appointment({"title": t, "deal_type": "partnership"})
    assert m.is_appointment({"title": t, "deal_type": ""})
    assert not m.is_appointment({"title": t, "deal_type": "investment"})
    assert not m.is_appointment({"title": "Pave partners with Culture Amp", "deal_type": "partnership"})


def test_chainlink_feedback_rules():
    from datetime import date
    from api.ce_check import drafts
    assert drafts.settle_stage("Series A", "Chainlink", "raised $32 million in its initial coin offering (ICO) token sale") is None
    assert drafts.settle_stage("Series A", "X raises Series A", "") == "Series A"
    assert drafts.settle_stage("Series A", "X raises money", "") is None
    ld = ("Chainlink raised $32 million in September 2017. It built the network. The latest Series A in October 2022 "
          "was $110,000.")
    assert "2022" not in drafts.tighten_long_description(ld, 2017)
    d = "Chainlink, a decentralized oracle network, raised $32 million in its ICO, with $29 million raised during the presale."
    assert drafts.short_description(d) == "Chainlink, a decentralized oracle network, raised $32 million in its ICO."
    pr = "https://venturebeat.com/business/chainlink-raises-32-million"
    assert drafts.clean_source_url("https://www.clay.com/dossier/chainlink-funding", ["", pr]) == pr
    assert drafts.clean_source_url("https://www.clay.com/dossier/x", []) == "https://www.clay.com/dossier/x"


def test_prerank_orders_press_over_aggregator():
    from api.ce_check import drafts
    base = {"announcement_approx": False, "announcement_date": "d", "deal_type": "acquisition",
            "counterparties": [1, 2]}
    press = {**base, "source_url": "https://www.prnewswire.com/x"}
    agg = {**base, "source_url": "https://www.crunchbase.com/x"}
    none = {**base, "source_url": ""}
    assert drafts.prerank(press) > drafts.prerank({**base, "source_url": "https://blog.example.com/x"}) > drafts.prerank(agg)
    assert drafts.prerank(agg) == drafts.prerank(none)


def test_pick_source_switches_from_paywalled_page():
    from datetime import date
    from api.ce_check import drafts
    ev = {"source_url": "https://paywall.example.com/a", "deal_type_raw": "Acquisition",
          "counterparties": [{"name": "GovExec"}, {"name": "Forecast International"}]}
    pages = {
        "https://paywall.example.com/a": "Subscribe to read",
        "https://free.example.com/pr": "January 18, 2022 - GovExec today announced the acquisition of Forecast International.",
        "https://www.linkedin.com/x": "",
    }
    f = lambda u: pages.get(u, "")  # noqa: E731
    d = date(2022, 1, 18)
    url, evd = drafts.pick_source(ev, ["https://free.example.com/pr"], f, d)
    assert url == "https://free.example.com/pr" and all(e["quote"] for e in evd)
    # nothing free among the known ones: a web search finds a free copy
    url, evd = drafts.pick_source(ev, [], f, d, search=lambda: ["https://www.crunchbase.com/z", "https://free.example.com/pr"])
    assert url == "https://free.example.com/pr"
    # nothing at all: the original source stays, with empty quotes
    url, evd = drafts.pick_source(ev, [], f, d, search=lambda: [])
    assert url == ev["source_url"] and not any(e["quote"] for e in evd)


def test_run_check_drops_recent_dates_merges_same_deal_and_caps():
    from datetime import timedelta
    yesterday = (m.today() - timedelta(days=1)).strftime("%b %d, %Y")
    two = [cp("Globex", 17, "Target"), cp("Octus", 18, "Acquirer")]
    a = ai_ev("Jan 24, 2022", "Investment", two, **{"Source URL": SRC})
    b = ai_ev("Jan 24, 2022", "Investment", two, **{"Source URL": SRC, "funding_stage": "Series C"})
    deps = make_deps([], [a, b, ai_ev(yesterday, "Acquisition", two, **{"Source URL": SRC})])
    out = run_check(CheckRequest(company_id=5426), deps)
    assert out["meta"]["skipped_recent_date"] == 1
    assert out["meta"].get("missing_merged_same_deal", 0) == 1
    assert len([f for f in out["findings"] if f["finding_type"] == "missing_event"]) == 1
    many = [ai_ev(f"Jan {d}, 2021", "Acquisition", [cp(f"Co{d}", 100 + d, "Target"), cp("Octus", 18, "Acquirer")],
                  **{"Source URL": SRC}) for d in range(1, 8)]
    out = run_check(CheckRequest(company_id=5426, options={"max_findings": 3}), make_deps([], many))
    assert len([f for f in out["findings"] if f["finding_type"] == "missing_event"]) == 3
    assert out["meta"]["missing_candidates"] == 7 and out["meta"]["missing_dropped_by_cap"] == 4


def test_isolated_event_from_url_skips_search():
    calls = {"gen": 0}
    raw = ai_ev("Jan 24, 2022", "Acquisition", ACME, **{"Source URL": SRC})

    def gen(*_):
        calls["gen"] += 1
        return []
    deps = Deps(lambda cid: {"Company": {"name": "Octus"}}, lambda cid: [], gen, lambda nm: None, lambda url: PAGE,
                lambda ev: {"long_description": "Long."}, event_from_url=lambda url, name: (raw, {"long_description": "Long."}))
    out = run_check(CheckRequest(company_id=5426, options={"event_url": SRC}), deps)
    assert out["status"] == "completed" and calls["gen"] == 0
    assert len([f for f in out["findings"] if f["finding_type"] == "missing_event"]) == 1
    deps.event_from_url = lambda url, name: None
    assert run_check(CheckRequest(company_id=5426, options={"event_url": SRC}), deps)["status"] == "failed"


def test_soft_types_without_amount_stay_low():
    quoted = [{"field": "announcement_date", "quote": "x"}, {"field": "deal_type", "quote": "y"}]
    award = m.normalize_ai_event(ai_ev("May 12, 2023", "Award", ACME))
    assert drafts.draft_confidence(award, quoted, enrich_ok=True, extra_sources=0) == "low"
    funded = m.normalize_ai_event(ai_ev("May 12, 2023", "Grant", ACME, investment_amount_m=2.5))
    assert drafts.draft_confidence(funded, quoted, enrich_ok=True, extra_sources=0) == "high"


# ── verify: fact gate (source tier, rules, judge) ─────────────────────────

from api.ce_check import verify  # noqa: E402


def _issue(field, current, suggested, quote, url="https://example.com/news/octus-acme", ftype="data_issue", **kw):
    f = {"finding_type": ftype, "issue_type": "wrong_data", "corporate_event_id": 1, "field": field,
         "current_value": current, "suggested_value": suggested, "dedupe_key": f"k|{field}",
         "evidence": [{"field": field, "source_url": url, "quote": quote}]}
    f.update(kw)
    return f


def _run(findings, verdict="SUPPORTED", reason="ok"):
    calls = []

    def judge(claim, quote, url):
        calls.append((claim, quote, url))
        return {"verdict": verdict, "reason": reason}

    events = [m.normalize_db_event(db_ev(1, "2023-03-01", "Acquisition", ACME))]
    kept, dropped = verify.verify_findings(findings, {"id": 5426, "name": "Octus"}, events, judge=judge)
    return kept, dropped, calls


def test_source_tiers():
    assert verify.source_tier("https://www.crunchbase.com/organization/acme") == "blocked"
    assert verify.source_tier("https://www.mergermarket.com/x") == "blocked"
    assert verify.source_tier("https://www.prnewswire.com/news/x") == "wire"
    assert verify.source_tier("https://www.sec.gov/Archives/x") == "register"
    assert verify.source_tier("https://newsroom.octus.com/x", "https://octus.com") == "company"
    assert verify.source_tier("https://www.asymmetrixintelligence.com/article/123") == "own_news"
    assert verify.source_tier("https://www.somenews.com/x") == "trade_press"


def test_competitor_source_is_dropped_without_calling_the_judge():
    f = _issue("announcement_date", "2023-03-01", "2023-06-15", "Octus said on June 15, 2023 it acquired Acme.",
               url="https://www.crunchbase.com/acquisition/x")
    kept, dropped, calls = _run([f])
    assert kept == [] and calls == [] and "competitor" in dropped[0]["reason"]


def test_completed_needs_a_completion_quote():
    ann = _issue("deal_status", "Announced", "Completed", "Octus agreed to acquire Acme, subject to approval.")
    done = _issue("deal_status", "Announced", "Completed", "Octus completed its acquisition of Acme on June 15, 2023.")
    kept, dropped, _ = _run([ann])
    assert kept == [] and "completion" in dropped[0]["reason"]
    kept, dropped, _ = _run([done])
    assert len(kept) == 1 and kept[0]["evidence"][0]["verdict"] == "SUPPORTED"


def test_date_must_be_in_the_quote():
    f = _issue("announcement_date", "2023-03-01", "2023-06-15", "Octus acquired Acme in the spring.")
    kept, dropped, calls = _run([f])
    assert kept == [] and calls == [] and "2023-06-15" in dropped[0]["reason"]


def test_judge_not_supported_drops_and_unsure_is_kept_with_reason():
    f = _issue("announcement_date", "2023-03-01", "2023-06-15", "Octus announced on June 15, 2023 a different deal.")
    kept, dropped, _ = _run([f], "NOT_SUPPORTED", "quote is about another deal")
    assert kept == [] and dropped[0]["reason"] == "not supported: quote is about another deal"
    f = _issue("announcement_date", "2023-03-01", "2023-06-15", "Octus announced on June 15, 2023 a deal.")
    kept, dropped, _ = _run([f], "UNSURE", "does not name Acme")
    e = kept[0]["evidence"][0]
    assert (e["verdict"], e["reason"], e["tier"], e["verified_by"]) == ("UNSURE", "does not name Acme", "trade_press", "judge")


def test_findings_without_evidence_pass_unchanged_and_judge_is_not_called():
    f = {"finding_type": "data_issue", "issue_type": "duplicate", "corporate_event_id": 2, "field": "corporate_event",
         "current_value": 2, "suggested_value": 1, "dedupe_key": "k|dup", "evidence": []}
    kept, dropped, calls = _run([f])
    assert kept == [f] and dropped == [] and calls == []


def test_parse_verdict_is_tolerant_and_never_passes_garbage():
    assert verify.parse_verdict('x {"verdict": "not supported", "reason": "r"} y')["verdict"] == "NOT_SUPPORTED"
    assert verify.parse_verdict("no json")["verdict"] == "UNSURE"
    assert verify.parse_verdict('{"verdict": "maybe"}')["verdict"] == "UNSURE"


def test_judge_outage_is_unsure_not_pass_or_drop():
    def boom(claim, quote, url):
        raise RuntimeError("timeout")

    f = _issue("announcement_date", "2023-03-01", "2023-06-15", "Octus announced on June 15, 2023 it acquired Acme.")
    events = [m.normalize_db_event(db_ev(1, "2023-03-01", "Acquisition", ACME))]
    kept, dropped = verify.verify_findings([f], {"id": 5426, "name": "Octus"}, events, judge=boom)
    assert len(kept) == 1 and kept[0]["evidence"][0]["verdict"] == "UNSURE" and dropped == []


def test_missing_event_date_not_supported_becomes_doubtful_field_but_deal_type_not_supported_drops():
    def mk(deal_verdict, date_verdict):
        verdicts = {"deal_type": deal_verdict, "announcement_date": date_verdict}
        f = {"finding_type": "missing_event", "dedupe_key": "k|miss",
             "payload": {"deal_type": "Acquisition", "announcement_date": "2023-05-12", "uncertain_fields": [],
                         "counterparties": [{"name": "Acme", "type": "Target"}, {"name": "Octus", "type": "Acquirer"}]},
             "evidence": [{"field": "deal_type", "source_url": SRC, "quote": "Octus acquired Acme."},
                          {"field": "announcement_date", "source_url": SRC, "quote": "Octus acquired Acme May 12, 2023."}]}

        def judge(claim, quote, url):
            return {"verdict": verdicts["announcement_date" if "announced on" in claim else "deal_type"], "reason": "r"}

        events = [m.normalize_db_event(db_ev(1, "2023-03-01", "Acquisition", ACME))]
        return verify.verify_findings([f], {"id": 5426, "name": "Octus"}, events, judge=judge)

    kept, dropped = mk("SUPPORTED", "NOT_SUPPORTED")
    assert len(kept) == 1 and kept[0]["payload"]["uncertain_fields"] == ["announcement_date"]
    kept, dropped = mk("NOT_SUPPORTED", "SUPPORTED")
    assert kept == [] and len(dropped) == 1


# ── sources order, resolver, already-fixed ────────────────────────────────

from api.ce_check import resolve, sources  # noqa: E402

OCTUS_URL = "https://octus.com"
DONE_PAGE = "Octus completed its acquisition of Acme on June 15, 2023. Terms were not disclosed. Subscribe to our newsletter."
ANN_PAGE = "Octus agreed to acquire Acme on June 15, 2023, subject to regulatory approval."


def test_sort_by_tier_puts_company_wire_register_before_trade_press_and_keeps_ties_stable():
    urls = ["https://news-b.com/x", "https://www.prnewswire.com/p", "https://octus.com/newsroom/p",
            "https://www.sec.gov/a", "https://news-a.com/y"]
    assert sources.sort_by_tier(urls, OCTUS_URL) == [
        "https://octus.com/newsroom/p", "https://www.prnewswire.com/p", "https://www.sec.gov/a",
        "https://news-b.com/x", "https://news-a.com/y"]


def test_pick_source_tries_company_page_before_the_event_own_trade_press_url():
    ev = m.normalize_ai_event(ai_ev("May 12, 2023", "Acquisition", ACME, **{"Source URL": "https://news.example.com/a"}))
    pages = {"https://news.example.com/a": "Octus announced on May 12, 2023 that it acquired Acme.",
             "https://octus.com/newsroom/acme": "Octus announced on May 12, 2023 that it acquired Acme."}
    url, _ = drafts.pick_source(ev, ["https://octus.com/newsroom/acme"], lambda u: pages.get(u, ""),
                                m.parse_date("May 12, 2023")[0], company_url=OCTUS_URL)
    assert url == "https://octus.com/newsroom/acme"


def _completed_no_close():
    ev = m.normalize_db_event(db_ev(1, "2023-03-01", "Acquisition", ACME, closed=None))
    f = {"finding_type": "data_issue", "issue_type": "inconsistency", "corporate_event_id": 1, "field": "closed_date",
         "current_value": None, "suggested_value": None, "confidence": "high", "dedupe_key": "k|closed", "evidence": []}
    return ev, f


def _resolve(pages, answer, search_urls=None, max_resolve=5):
    ev, f = _completed_no_close()
    queries = []

    def search(q):
        queries.append(q)
        return search_urls if search_urls is not None else list(pages)

    def extract(field, context, text):
        return answer

    out, stats = resolve.resolve_findings([f], [ev], CO, search=search, fetch_text=lambda u: pages.get(u, ""),
                                          extract=extract, company_url=OCTUS_URL, max_resolve=max_resolve)
    return out[0], stats, queries


def test_resolver_fills_closed_date_from_company_page_with_verbatim_quote():
    pages = {"https://news.example.com/x": DONE_PAGE, "https://octus.com/newsroom/acme": DONE_PAGE}
    f, stats, queries = _resolve(pages, {"value": "2023-06-15",
                                         "quote": "Octus completed its acquisition of Acme on June 15, 2023."})
    assert f["suggested_value"] == "2023-06-15" and stats["resolved"] == 1
    e = f["evidence"][0]
    assert e["source_url"] == "https://octus.com/newsroom/acme" and e["found_by"] == "resolver"  # company page first
    assert queries[0].startswith("site:octus.com")  # the search itself starts on the company's own site


def test_resolver_rejects_announcement_only_made_up_quote_and_missing_date():
    ann = {"https://octus.com/n": ANN_PAGE}
    f, stats, _ = _resolve(ann, {"value": "2023-06-15", "quote": "Octus agreed to acquire Acme on June 15, 2023, subject to regulatory approval."})
    assert f["suggested_value"] is None and stats["not_found"] == 1  # an announcement is not a completion
    done = {"https://octus.com/n": DONE_PAGE}
    f, _, _ = _resolve(done, {"value": "2023-06-15", "quote": "Octus finalised the Acme deal on June 15, 2023."})
    assert f["suggested_value"] is None  # the quote is not on the page
    f, _, _ = _resolve(done, {"value": "2023-06-20", "quote": "Octus completed its acquisition of Acme on June 15, 2023."})
    assert f["suggested_value"] is None  # the date is not the one in the quote
    f, _, _ = _resolve(done, {"value": None, "quote": ""})
    assert f["suggested_value"] is None


def test_resolver_skips_blocked_sources_and_respects_the_cap():
    pages = {"https://www.crunchbase.com/x": DONE_PAGE}
    f, stats, _ = _resolve(pages, {"value": "2023-06-15", "quote": "Octus completed its acquisition of Acme on June 15, 2023."})
    assert f["suggested_value"] is None
    ev, f1 = _completed_no_close()
    _, f2 = _completed_no_close()
    f2["dedupe_key"] = "k|closed2"
    _, stats = resolve.resolve_findings([f1, f2], [ev], CO, search=lambda q: [], fetch_text=lambda u: "",
                                        extract=lambda *a: {}, max_resolve=1)
    assert stats["tried"] == 1 and stats["skipped_cap"] == 1


def test_resolver_leaves_findings_that_already_have_a_value_or_evidence_alone():
    ev, f = _completed_no_close()
    f["suggested_value"] = "2023-06-01"
    assert not resolve.needs_resolving(f)
    f["suggested_value"], f["evidence"] = None, [{"field": "closed_date", "source_url": "u", "quote": "q"}]
    assert not resolve.needs_resolving(f)


def test_resolved_finding_then_passes_verify_with_completion_rule():
    pages = {"https://octus.com/newsroom/acme": DONE_PAGE}
    f, _, _ = _resolve(pages, {"value": "2023-06-15", "quote": "Octus completed its acquisition of Acme on June 15, 2023."})
    f["finding_type"] = "data_issue"
    kept, dropped, _ = _run([f])
    assert len(kept) == 1 and kept[0]["evidence"][0]["verdict"] == "SUPPORTED"


def test_finding_whose_value_the_platform_already_shows_is_dropped():
    f = _issue("announcement_date", "2023-06-15", "2023-06-15", "Octus announced on June 15, 2023 it acquired Acme.")
    kept, dropped, calls = _run([f])
    assert kept == [] and calls == [] and dropped[0]["reason"] == "the platform already shows this value"


def test_run_check_resolves_completed_without_close_date_end_to_end():
    ai_page = "Octus completed its acquisition of Acme on June 15, 2023. Terms were not disclosed."
    db = [db_ev(1, "2023-03-01", "Acquisition", ACME, closed=None)]
    calls = {"extract": 0}

    def extract(field, context, text):
        calls["extract"] += 1
        return {"value": "2023-06-15", "quote": "Octus completed its acquisition of Acme on June 15, 2023."}

    deps = Deps(lambda cid: {"Company": {"name": "Octus"}}, lambda cid: db, lambda n, k, v: [],
                lambda n: None, lambda u: ai_page, lambda e: None,
                search_sources=lambda q: ["https://octus.com/newsroom/acme"],
                judge=lambda c, q, u: {"verdict": "SUPPORTED", "reason": "ok"}, extract=extract)
    out = run_check(CheckRequest(company_id=5426, company_name="Octus", company_url=OCTUS_URL,
                                 options={"find_missing": False}), deps)
    closed = [f for f in out["findings"] if f.get("field") == "closed_date"]
    assert closed and closed[0]["suggested_value"] == "2023-06-15"
    assert closed[0]["evidence"][0]["verdict"] == "SUPPORTED" and out["meta"]["resolve"]["resolved"] == 1


def test_missing_event_claims_do_not_ask_the_judge_for_every_investor():
    f = {"finding_type": "missing_event", "dedupe_key": "k|c",
         "payload": {"deal_type": "Investment", "announcement_date": "2023-05-12",
                     "counterparties": [{"name": "Octus", "type": "Target"}, {"name": "M Ventures", "type": "Investor"},
                                        {"name": "ARCH Venture Partners", "type": "Investor"},
                                        {"name": "Third Investor", "type": "Investor"}]}}
    deal = verify.claim_for_missing(f, "Octus", "deal_type")
    assert deal == "Octus took part in a deal (Investment)."  # investors are not the sides of the deal
    assert "Third Investor" not in deal
    f["payload"]["deal_type"] = "Acquisition"
    f["payload"]["counterparties"] = [{"name": "Octus", "type": "Acquirer"}, {"name": "Acme", "type": "Target"},
                                      {"name": "ARCH Venture Partners", "type": "Investor (unknown size)"}]
    assert verify.claim_for_missing(f, "Octus", "deal_type") == "Octus took part in a deal (Acquisition) with Acme."
    assert verify.claim_for_missing(f, "Octus", "announcement_date") == "Octus's Acquisition was announced on 2023-05-12."


# ── page loader (smart-enrich style) and wider date forms ────────────────

from api.ce_check import page  # noqa: E402
from datetime import date as _date  # noqa: E402


def test_date_needles_cover_ordinals_abbreviations_dots_and_numeric_forms():
    needles = [n.lower() for n in drafts.date_needles(_date(2023, 3, 1))]
    for form in ("march 1st, 2023", "1st march 2023", "mar. 1, 2023", "1 mar 2023", "01.03.2023", "01/03/2023",
                 "03/01/2023", "2023-03-01", "march 1, 2023"):
        assert form in needles, form
    sept = [n.lower() for n in drafts.date_needles(_date(2023, 9, 22))]
    assert "sept 22, 2023" in sept and "22nd september 2023" in sept
    assert "march 12th, 2023" in [n.lower() for n in drafts.date_needles(_date(2023, 3, 12))]
    assert "march 23rd, 2023" in [n.lower() for n in drafts.date_needles(_date(2023, 3, 23))]


def test_quote_found_for_ordinal_and_abbreviated_dates_the_old_needles_missed():
    ev = m.normalize_ai_event(ai_ev("March 15, 2023", "Acquisition", ACME))
    d = m.parse_date("March 15, 2023")[0]
    for text in ("Octus announced on 15th March 2023 that it acquired Acme.",
                 "Octus announced on Mar. 15, 2023 that it acquired Acme."):
        evd = drafts.build_evidence(ev, "announcement_date", d, lambda u, t=text: t)
        assert evd[0]["quote"], text


def test_page_metadata_date_becomes_a_quotable_sentence(monkeypatch):
    monkeypatch.setattr(page, "_page_text", lambda url: "Octus acquires Acme. Terms were not disclosed.")
    monkeypatch.setattr(page, "meta_date", lambda url: "2023-03-15")
    text = page.fetch_text("https://octus.com/n")
    assert text.startswith("Published: 2023-03-15 (page metadata). ")
    ev = m.normalize_ai_event(ai_ev("March 15, 2023", "Acquisition", ACME))
    evd = drafts.build_evidence(ev, "announcement_date", m.parse_date("March 15, 2023")[0], lambda u: text)
    assert evd[0]["quote"] == "Published: 2023-03-15 (page metadata)." or "2023-03-15" in evd[0]["quote"]


def test_page_loader_returns_nothing_for_an_unreadable_page_and_never_raises(monkeypatch):
    monkeypatch.setattr(page, "_page_text", lambda url: "")
    assert page.fetch_text("https://blocked.example.com") == ""

    def boom(url):
        raise RuntimeError("down")

    monkeypatch.setattr(page, "_page_text", boom)
    assert page.fetch_text("https://x.example.com") == ""
    monkeypatch.setattr(page, "_page_text", lambda url: "Some text.")
    monkeypatch.setattr(page, "meta_date", lambda url: "")
    assert page.fetch_text("https://x.example.com") == "Some text."


# ── resolver: other side from the title, relevance-first pages, acquisition without a target ──

def test_title_party_reads_the_other_side_from_the_event_title():
    assert resolve.title_party("JETNET Acquires WINGX", "JETNET") == "WINGX"
    assert resolve.title_party("WINGX acquired by JETNET", "JETNET") == "WINGX"
    assert resolve.title_party("Octus to acquire Acme for $5M", "Octus") == "Acme"
    assert resolve.title_party("Octus raises $20M Series B", "Octus") is None
    assert resolve.title_party("", "Octus") is None


def test_queries_name_the_target_found_in_the_title_when_counterparties_lack_it():
    ev = m.normalize_db_event(db_ev(564, "2023-06-13", "Acquisition", [cp("JETNET", 18, "Acquirer")], closed=None,
                                    description="JETNET Acquires WINGX"))
    company = {"id": 1849, "name": "JETNET"}
    qs = resolve.build_queries("closed_date", ev, company, "https://www.jetnet.com")
    assert all('"WINGX"' in q for q in qs) and qs[0].startswith("site:jetnet.com")


def test_pages_that_name_the_other_side_come_before_unrelated_pages_of_the_same_site():
    jet = "https://www.jetnet.com"
    noise = [f"{jet}/products/report-{i}" for i in range(5)]
    wingx = f"{jet}/resources/press-releases/jetnet-acquires-wingx"
    other_deal = f"{jet}/resources/press-releases/jetnet-acquires-ads-b-exchange"
    out = resolve.candidate_urls(["q1", "q2"], lambda q: noise if q == "q1" else [other_deal, wingx], jet, limit=4,
                                 others=["WINGX"])
    assert out[0] == wingx and all(u in out for u in (wingx,)) and not any(n in out[:1] for n in noise)
    out2 = resolve.candidate_urls(["q1"], lambda q: noise + [wingx], jet, limit=4, others=["WINGX"])
    assert out2[0] == wingx  # even when it is last in the search result


def test_acquisition_listing_only_the_buyer_is_flagged_missing_target():
    only_buyer = m.normalize_db_event(db_ev(1, "2023-06-13", "Acquisition", [cp("Octus", 18, "Acquirer")]))
    both = m.normalize_db_event(db_ev(2, "2023-06-13", "Acquisition", ACME))
    funding = m.normalize_db_event(db_ev(3, "2023-06-13", "Investment", [cp("Octus", 18, "Investor")]))
    flagged = datafix.check_missing_data(5426, only_buyer, None)
    assert [f["field"] for f in flagged] == ["counterparties"] and flagged[0]["suggested_value"] is None
    assert datafix.check_missing_data(5426, both, None) == []
    assert datafix.check_missing_data(5426, funding, None) == []
    ai = m.normalize_ai_event(ai_ev("June 13, 2023", "Acquisition", ACME))
    assert datafix.check_missing_data(5426, only_buyer, ai)[0]["suggested_value"] == ["Acme Inc"]


# ── key_people: engine title filter, page quote, LinkedIn, judge hint ─────

from api.ce_check import people  # noqa: E402

PEOPLE_PAGE = ("Octus announced on May 12, 2023 that it acquired Acme. \"A great step,\" said Jane Doe, CEO of Octus. "
               "\"We are thrilled,\" said John Roe, Chief Executive Officer of Acme.")


def _csuite(title):
    return title.lower().startswith("chief") or title.upper() in {"CEO", "CFO", "CTO"}


def _people_case(cps, page=PEOPLE_PAGE, linkedin=None):
    db = m.normalize_db_event(db_ev(1, "2023-05-12", "Acquisition", ACME))
    ai = m.normalize_ai_event(ai_ev("May 12, 2023", "Acquisition", cps))
    f = {"finding_type": "data_issue", "issue_type": "missing_data", "corporate_event_id": 1, "field": "key_people",
         "current_value": None, "suggested_value": ["x"], "dedupe_key": "k|kp", "evidence": []}
    return people.verify_key_people([f], [db], {id(db): ai}, fetch_text=lambda u: page, csuite=_csuite, find_linkedin=linkedin)


def test_key_people_keeps_only_strict_csuite_named_on_the_page():
    cps = [cp("Octus", 18, "Acquirer", people=[{"name": "Jane Doe", "title": "CEO"}, {"name": "Bob Lee", "title": "VP Sales"}]),
           cp("Acme Inc", 17, "Target", people=[{"name": "John Roe", "title": "Chief Executive Officer"}])]
    out, dropped, stats = _people_case(cps)
    f = out[0]
    assert f["suggested_value"] == ["Jane Doe", "John Roe"] and dropped == []  # VP Sales is not C-suite
    assert {e["person"] for e in f["evidence"]} == {"Jane Doe", "John Roe"}
    assert "said Jane Doe, CEO of Octus" in f["evidence"][0]["quote"] and stats["people_verified"] == 2


def test_person_the_page_does_not_name_is_kept_as_unsure_not_dropped():
    cps = [cp("Octus", 18, "Acquirer", people=[{"name": "Zed Nobody", "title": "CEO"}])]
    out, dropped, stats = _people_case(cps)
    assert dropped == [] and out[0]["suggested_value"] == ["Zed Nobody"]
    assert out[0]["evidence"][0]["quote"] == "" and stats["people_unverified"] == 1 and stats["people_verified"] == 0
    kept, _, calls = _run(out)
    e = kept[0]["evidence"][0]
    assert (e["verdict"], e["reason"], calls) == ("UNSURE", "the person is not named on the source page", [])
    unreadable, _, _ = _people_case(cps, page="")
    assert unreadable[0]["evidence"][0]["note"] == "the source page could not be read"


def test_key_people_dropped_only_when_no_csuite_person_at_a_non_investor_party():
    inv = [cp("Octus", 18, "Acquirer"), cp("Big Fund", 24, "Investor (unknown size)",
                                           people=[{"name": "Jane Doe", "title": "CEO"}])]
    out, dropped, stats = _people_case(inv)
    assert out == [] and dropped[0]["field"] == "key_people" and stats["dropped"] == 1  # no people at investors
    low = [cp("Octus", 18, "Acquirer", people=[{"name": "Bob Lee", "title": "VP Sales"}])]
    assert _people_case(low)[0] == []  # not C-suite


def test_key_people_caps_two_per_company():
    page = PEOPLE_PAGE + " Said Ann One, CEO of Octus. Said Bo Two, CFO of Octus. Said Cy Three, CTO of Octus."
    cps = [cp("Octus", 18, "Acquirer", people=[{"name": "Ann One", "title": "CEO"}, {"name": "Bo Two", "title": "CFO"},
                                                {"name": "Cy Three", "title": "CTO"}])]
    assert _people_case(cps, page)[0][0]["suggested_value"] == ["Ann One", "Bo Two"]
    unnamed = [cp("Octus", 18, "Acquirer", people=[{"name": "No Page", "title": "CEO"}, {"name": "Ann One", "title": "CEO"},
                                                    {"name": "Bo Two", "title": "CFO"}])]
    assert _people_case(unnamed, page)[0][0]["suggested_value"] == ["Ann One", "Bo Two"]  # named people come first


def test_linkedin_profile_is_kept_only_if_the_address_has_the_last_name_and_is_never_auto_supported():
    cps = [cp("Octus", 18, "Acquirer", people=[{"name": "Jane Doe", "title": "CEO"}])]
    good = _people_case(cps, linkedin=lambda n, c, t: "https://www.linkedin.com/in/jane-doe-12345/")[0][0]
    li = [e for e in good["evidence"] if e.get("found_by") == "linkedin_search"]
    assert len(li) == 1 and li[0]["source_url"].endswith("jane-doe-12345/")
    bad = _people_case(cps, linkedin=lambda n, c, t: "https://www.linkedin.com/in/someone-else/")[0][0]
    assert not [e for e in bad["evidence"] if e.get("found_by")]
    kept, _, calls = _run([good])
    assert [e["verdict"] for e in kept[0]["evidence"] if e.get("found_by")] == ["UNSURE"]
    assert all("is CEO at Octus" in c[0] for c in calls)  # the judge got a per-person claim, not the LinkedIn entry


def test_people_step_leaves_other_findings_and_events_without_a_web_match_alone():
    db = m.normalize_db_event(db_ev(1, "2023-05-12", "Acquisition", ACME))
    other = {"finding_type": "data_issue", "issue_type": "duplicate", "corporate_event_id": 1, "field": "corporate_event",
             "current_value": 1, "suggested_value": 2, "dedupe_key": "k|d", "evidence": []}
    kp = {"finding_type": "data_issue", "issue_type": "missing_data", "corporate_event_id": 1, "field": "key_people",
          "current_value": None, "suggested_value": ["x"], "dedupe_key": "k|kp", "evidence": []}
    out, dropped, _ = people.verify_key_people([other, kp], [db], {}, fetch_text=lambda u: "", csuite=_csuite)
    assert out == [other, kp] and dropped == []


def test_judge_gets_the_metadata_hint_only_for_company_or_wire_pages():
    def one(url):
        seen = []

        def judge(claim, quote, u):
            seen.append(claim)
            return {"verdict": "SUPPORTED", "reason": "ok"}

        f = _issue("announcement_date", "2023-03-01", "2023-06-15", "Published: 2023-06-15 (page metadata).", url=url)
        events = [m.normalize_db_event(db_ev(1, "2023-03-01", "Acquisition", ACME))]
        verify.verify_findings([f], {"id": 5426, "name": "Octus"}, events, judge=judge, company_url=OCTUS_URL)
        return seen[0]

    assert "publication date is the announcement date" in one("https://octus.com/newsroom/x")
    assert "publication date is the announcement date" in one("https://www.prnewswire.com/news/x")
    # a news page's metadata date is no deal date: the rule answers before the judge is asked (see the digest tests below)
    try:
        one("https://news.example.com/x")
        raised = False
    except IndexError:
        raised = True  # the judge was never called
    assert raised


def test_run_check_verifies_key_people_end_to_end():
    db = [db_ev(1, "2023-05-20", "Acquisition", ACME)]
    ai = [ai_ev("May 12, 2023", "Acquisition", [cp("Octus", 18, "Acquirer", people=[{"name": "Jane Doe", "title": "CEO"}]),
                                                  cp("Acme Inc", 17, "Target")])]
    deps = Deps(lambda cid: {"Company": {"name": "Octus"}}, lambda cid: db, lambda n, k, v: ai, lambda n: None,
                lambda u: PEOPLE_PAGE, lambda e: None, judge=lambda c, q, u: {"verdict": "SUPPORTED", "reason": "ok"},
                csuite=_csuite, find_linkedin=lambda n, c, t: "https://www.linkedin.com/in/jane-doe-1/")
    out = run_check(CheckRequest(company_id=5426, company_name="Octus", options={"find_missing": False}), deps)
    kp = [f for f in out["findings"] if f.get("field") == "key_people"]
    assert len(kp) == 1 and kp[0]["suggested_value"] == ["Jane Doe"]
    assert [e["verdict"] for e in kp[0]["evidence"]] == ["SUPPORTED", "UNSURE"]
    assert out["meta"]["people"]["people_verified"] == 1


def test_key_people_are_matched_to_people_the_platform_already_knows():
    cps = [cp("Octus", 18, "Acquirer", people=[{"name": "Jane Doe", "title": "CEO"}]),
           cp("Acme Inc", 17, "Target", people=[{"name": "John Roe", "title": "Chief Executive Officer"}])]
    db = m.normalize_db_event(db_ev(1, "2023-05-12", "Acquisition", ACME))
    ai = m.normalize_ai_event(ai_ev("May 12, 2023", "Acquisition", cps))
    f = {"finding_type": "data_issue", "issue_type": "missing_data", "corporate_event_id": 1, "field": "key_people",
         "current_value": None, "suggested_value": ["x"], "dedupe_key": "k|kp", "evidence": []}
    out, _, _ = people.verify_key_people([f], [db], {id(db): ai}, fetch_text=lambda u: PEOPLE_PAGE, csuite=_csuite,
                                         known_people=[{"name": "Jane  Doe", "id": 77}, {"name": "Someone Else", "id": 5}])
    by_person = {e["person"]: e for e in out[0]["evidence"]}
    assert (by_person["Jane Doe"]["individual_id"], by_person["Jane Doe"]["is_new"]) == (77, False)
    assert (by_person["John Roe"]["individual_id"], by_person["John Roe"]["is_new"]) == (None, True)
    out, _, _ = people.verify_key_people([dict(f, evidence=[])], [db], {id(db): ai}, fetch_text=lambda u: PEOPLE_PAGE, csuite=_csuite)
    assert "individual_id" not in out[0]["evidence"][0]  # no known list given: the keys are not invented


# ── profile endpoint: right group, bearer token, currency, site from the profile ──

from api.ce_check import xano  # noqa: E402


class _Resp:
    def __init__(self, status=200, body=None):
        self.status_code, self._body = status, body or {}

    def json(self):
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


def test_fetch_company_uses_the_profile_group_with_bearer_token_and_currency(monkeypatch):
    seen = {}

    def fake_request(method, url, params=None, timeout=None, **kw):
        seen.update(url=url, params=params)
        return _Resp(200, {"Company": {"name": "Octus", "url": "https://octus.com/"}})

    monkeypatch.setattr(xano.xano_client, "request", fake_request)
    out = xano.fetch_company(5426)
    assert "/api:GYQcK4au/Get_new_company/5426" in seen["url"]
    assert seen["params"] == {"preferred_currency_id": 15}
    assert out["Company"]["name"] == "Octus"


def test_company_site_comes_from_the_profile_when_the_request_has_none():
    seen = {}

    def judge(claim, quote, url):
        seen["company_url"] = None
        return {"verdict": "SUPPORTED", "reason": "ok"}

    db = [db_ev(1, "2023-05-20", "Acquisition", ACME)]
    deps = Deps(lambda cid: {"Company": {"name": "Octus", "url": "https://octus.com/"}}, lambda cid: db,
                lambda n, k, v: [ai_ev("May 12, 2023", "Acquisition", ACME, **{"Source URL": "https://octus.com/newsroom/acme"})],
                lambda n: None, lambda u: "Octus announced on May 12, 2023 that it acquired Acme. Terms were not disclosed.",
                lambda e: None, judge=judge)
    out = run_check(CheckRequest(company_id=5426, options={"find_missing": False}), deps)  # no name, no company_url
    wd = [f for f in out["findings"] if f.get("issue_type") == "wrong_data"]
    assert out["status"] == "completed" and wd and wd[0]["evidence"][0]["tier"] == "company"  # octus.com known from the profile


# ── fact gate for new events: no SUPPORTED deal quote, no event ──────────

def _missing(deal_entry, date_entry=None):
    ev = [deal_entry] + ([date_entry] if date_entry else [])
    return {"finding_type": "missing_event", "dedupe_key": "k|m",
            "payload": {"deal_type": "Acquisition", "announcement_date": "2023-05-12", "uncertain_fields": [],
                        "counterparties": [{"name": "Acme", "type": "Target"}, {"name": "Octus", "type": "Acquirer"}]},
            "evidence": ev}


def _gate(finding, verdicts):
    def judge(claim, quote, url):
        return {"verdict": verdicts["date" if "announced on" in claim else "deal"], "reason": "r"}

    events = [m.normalize_db_event(db_ev(1, "2023-03-01", "Acquisition", ACME))]
    return verify.verify_findings([finding], {"id": 5426, "name": "Octus"}, events, judge=judge)


def test_new_event_without_a_supported_deal_quote_is_dropped_whatever_the_date_says():
    deal = {"field": "deal_type", "source_url": SRC, "quote": "Octus acquired Acme."}
    date = {"field": "announcement_date", "source_url": SRC, "quote": "Octus acquired Acme May 12, 2023."}
    kept, dropped = _gate(_missing(dict(deal), dict(date)), {"deal": "UNSURE", "date": "SUPPORTED"})
    assert kept == [] and dropped[0]["reason"].startswith("deal not confirmed")
    kept, dropped = _gate(_missing(dict(deal), dict(date)), {"deal": "NOT_SUPPORTED", "date": "SUPPORTED"})
    assert kept == [] and dropped[0]["reason"].startswith("not supported")


def test_new_event_with_no_quote_or_no_evidence_is_dropped():
    kept, dropped = _gate(_missing({"field": "deal_type", "source_url": SRC, "quote": ""}), {"deal": "SUPPORTED", "date": "SUPPORTED"})
    assert kept == [] and "no quote" in dropped[0]["reason"]  # UNSURE by rule: nothing to read
    f = _missing({"field": "deal_type", "source_url": SRC, "quote": "x"})
    f["evidence"] = []
    kept, dropped = _gate(f, {"deal": "SUPPORTED", "date": "SUPPORTED"})
    assert kept == [] and dropped[0]["reason"] == "deal not confirmed: no source evidence for the deal"


def test_new_event_with_supported_deal_is_kept_and_a_weak_date_becomes_a_doubtful_field():
    deal = {"field": "deal_type", "source_url": SRC, "quote": "Octus acquired Acme."}
    date = {"field": "announcement_date", "source_url": SRC, "quote": "Octus acquired Acme May 12, 2023."}
    kept, dropped = _gate(_missing(dict(deal), dict(date)), {"deal": "SUPPORTED", "date": "UNSURE"})
    assert len(kept) == 1 and dropped == [] and kept[0]["payload"]["uncertain_fields"] == ["announcement_date"]
    kept, _ = _gate(_missing(dict(deal), dict(date)), {"deal": "SUPPORTED", "date": "SUPPORTED"})
    assert kept[0]["payload"]["uncertain_fields"] == []


# ── layered matcher: amount with tolerance, round, description words, principals (Placer.ai cases) ──

PL = {"id": 3993, "name": "Placer.ai"}
PL_DB = [
    ("5717", "2024-08-05", 75, "Placer.ai raises $75m at $1.5bn valuation",
     "Placer.ai has raised $75m in funding at a valuation of $1.5bn, from GEM Realty Capital and existing investors Aleph VC, Fifth Wall, JBV Capital.", ["GEM Realty Capital", "Aleph VC"]),
    ("5716", "2022-01-12", 100, "Placer.ai raises $100m in Series C round at $1bn valuation",
     "Placer.ai has raised $100m in Series C funding at a $1bn valuation, led by Josh Buckley with participation from WndrCo and Fifth Wall.", ["WndrCo", "Fifth Wall"]),
    ("5715", "2021-04-27", 50, "Placer.ai raises $50m in Series B round",
     "Placer.ai has raised $50m in a Series B funding round, led by Josh Buckley with participation from Fifth Wall and JBV Capital.", ["Fifth Wall", "JBV Capital"]),
    ("5714", "2020-01-22", 12, "Placer.ai raises $12m in Series A round",
     "Placer.ai has raised $12m in Series A funding round, led by JBV Capital.", ["JBV Capital"]),
    ("5718", "2018-10-25", 4, "Placer.ai raises $4m in funding",
     "Placer.ai has raised $4m in a funding round from Stage Venture Partners.", ["Stage Venture Partners"]),
]


def _pl_db():
    out = []
    for eid, ann, amount, title, long, investors in PL_DB:
        raw = db_ev(int(eid), ann, "Investment", [cp("Placer.ai", 17, "Target")] + [cp(i, 24, "Investor (unknown size)") for i in investors],
                    closed=None, description=title, long_description=long, investment_data={"investment_amount_m": amount})
        out.append(m.normalize_db_event(raw))
    return out


def _pl_web(title, ann="", investors=(), amount=None, **kw):
    raw = {"Event (short)": title, "Description": title, "Announcement Date": ann, "Deal Type": "Investment", "Deal Status": "Completed",
           "Source URL": "https://example.com/x", "advisors": [],
           "counterparties": [cp("Placer.ai", 17, "Target")] + [cp(i, 24, "Investor (unknown size)") for i in investors], **kw}
    if amount is not None:
        raw["Event value (USD)"] = amount
    return m.normalize_ai_event(raw)


def test_amount_parsing_skips_valuation_and_reads_units_and_currency():
    assert m.parse_amount("raised $75m at a $1.5bn valuation") == (75.0, "USD")
    assert m.parse_amount("valued at $1bn, it raised $100 million") == (100.0, "USD")
    assert m.parse_amount("investment of 200m+ in LSEG") == (200.0, None)
    assert m.parse_amount("raised £50 million") == (50.0, "GBP")
    assert m.parse_amount("Series B round led by Josh Buckley") == (None, None)
    assert m.parse_value_usd("$75,000,000") == 75.0 and m.parse_value_usd("$44,000,000,000 (enterprise value)") == 44000.0
    assert m.parse_value_usd("Undisclosed") is None and m.parse_value_usd("$1.5B") == 1500.0


def test_amount_tolerance_five_and_fifteen_percent_and_currency_guard():
    f = lambda a, c=None: {"amount": a, "currency": c, "round": None}  # noqa: E731
    assert m.amount_points(f(50), f(48.8)) == 3.0 and m.amount_points(f(50), f(44)) == 2.0 and m.amount_points(f(50), f(75)) == -3.0
    assert m.amount_points(f(50, "GBP"), f(75, "USD")) == 0.0 and m.amount_points(f(50), f(None)) == 0.0


def test_series_b_with_the_wrong_investors_matches_its_round_not_the_2024_one():
    db = _pl_db()
    web = _pl_web("Placer.ai raised $50 million Series B funding round", "2021-04-01",
                  investors=["GEM REALTY CAPITAL", "Spark Growth Ventures", "Josh Buckley"])
    res = m.find_match(web, db, PL)
    assert (res["status"], res["db_event"]["id"]) == ("matched", 5715)
    assert m.classify(web, db[0], PL, m.build_idf(db))["status"] == "missing"  # 5717: $75m, no Series B


def test_each_real_round_finds_its_own_event_and_a_reported_date_gap_stays_a_wrong_date_candidate():
    db = _pl_db()
    for title, ann, want, status in (("Placer.ai raised $75M at $1.5B valuation, reaching $100M ARR", "Aug 5, 2024", 5717, "matched"),
                                     ("Placer.ai raised $100M Series C at $1B valuation", "2022-01-01", 5716, "matched"),
                                     ("Placer.ai raised $12M Series A led by JBV Capital", "2019-01-01", 5714, "uncertain")):
        res = m.find_match(_pl_web(title, ann), db, PL)
        assert (res["status"], res["db_event"]["id"]) == (status, want), title
    assert m.find_match(_pl_web("Placer.ai raised $12M Series A led by JBV Capital", "2019-01-01"), db, PL)["reason"] == "date"


def test_same_round_reported_with_a_slightly_different_figure_still_matches_but_another_figure_does_not():
    db = _pl_db()
    close = m.find_match(_pl_web("Placer.ai raised $48.8 million Series B", "2021-04-20"), db, PL)
    assert (close["status"], close["db_event"]["id"]) == ("matched", 5715)
    other = m.find_match(_pl_web("Placer.ai raised $62 million in funding", "2021-04-20"), db, PL)
    assert other["status"] == "missing"  # not $50m (±15 %) and no round to say it is the same one


def test_article_without_a_date_about_a_known_round_is_uncertain_not_a_new_event():
    db = _pl_db()
    res = m.find_match(_pl_web("GEM Realty Capital and Spark Growth Ventures invested in Placer.ai", "", investors=["GEM Realty Capital"]), db, PL)
    assert res["status"] == "uncertain" and res["db_event"]["id"] == 5717 and res["reason"] == "date"


def test_far_date_with_only_word_overlap_is_a_different_deal_not_a_wrong_date():
    db = _pl_db()
    res = m.find_match(_pl_web("Placer.ai raised seed funding from Array Ventures in 2017", "2017-01-01"), db, PL)
    assert res["status"] == "missing"


def test_value_field_of_the_search_engine_feeds_the_amount_and_duplicates_need_the_same_deal():
    ai = _pl_web("Placer.ai raised funding", "2021-04-27", amount="$50,000,000")
    assert ai["amount"] == 50.0
    db = _pl_db()
    assert m.find_duplicates(db, PL) == []  # five different rounds of one company are not duplicates
    twin = m.normalize_db_event(db_ev(9999, "2021-05-10", "Investment", [cp("Placer.ai", 17, "Target"), cp("Fifth Wall", 24, "Investor")],
                                      closed=None, description="Placer.ai raises $50m in Series B round", investment_data={"investment_amount_m": 50}))
    pairs = m.find_duplicates(db + [twin], PL)
    assert [(a["id"], b["id"]) for a, b in pairs] == [(5715, 9999)]


def test_one_recorded_event_and_field_gets_one_wrong_data_finding_whatever_the_number_of_articles():
    db = [db_ev(1, "2023-05-20", "Acquisition", ACME)]
    pages = {f"https://news{i}.example.com/a": f"Octus announced on May 12, 2023 that it acquired Acme. Report {i}." for i in range(3)}
    ais = [ai_ev("May 12, 2023", "Acquisition", ACME, **{"Source URL": u}) for u in pages]
    deps = Deps(lambda cid: {"Company": {"name": "Octus"}}, lambda cid: db, lambda n, k, v: ais, lambda n: None,
                lambda u: pages.get(u, ""), lambda e: None, judge=lambda c, q, u: {"verdict": "SUPPORTED", "reason": "ok"})
    out = run_check(CheckRequest(company_id=5426, company_name="Octus", options={"find_missing": False}), deps)
    wd = [f for f in out["findings"] if f.get("issue_type") == "wrong_data"]
    assert len(wd) == 1  # three articles, one finding for the date of event 1


# ── partnership vs integration (a partnership is D&A with D&A) ───────────

from api.ce_check import partnerships  # noqa: E402


def _partnership(other="Salesforce", deal="Partnership", extra=None):
    return {"finding_type": "missing_event", "dedupe_key": f"k|{other}", "confidence": "medium",
            "payload": {"deal_type": deal, "announcement_date": "2023-05-12", "description": f"Octus and {other} announced a deal.",
                        "uncertain_fields": [], "source_url": "https://octus.com/n",
                        "counterparties": [{"name": "Octus", "type": "Partner", "company_id": 5426}, {"name": other, "type": "Partner"}], **(extra or {})},
            "evidence": []}


def _split(findings, verdicts, cap=6):
    asked = []

    def classify(name, description):
        asked.append(name)
        v = verdicts[name]
        if isinstance(v, Exception):
            raise v
        return {"verdict": v, "confidence": "high", "reasoning": f"{name} is {v}"}

    return partnerships.split_integrations(findings, CO, classify, cap) + (asked,)


def test_partnership_with_a_data_company_stays_and_an_integration_into_software_leaves_with_its_record():
    keep, integ, stats, asked = _split([_partnership("PitchBook"), _partnership("Salesforce")], {"PitchBook": "da", "Salesforce": "not_da"})
    assert [f["payload"]["counterparties"][1]["name"] for f in keep] == ["PitchBook"]
    assert keep[0]["payload"]["counterparty_da"]["verdict"] == "da" and keep[0]["payload"]["uncertain_fields"] == []
    assert [(i["counterparty"], i["deal_type"], i["announcement_date"]) for i in integ] == [("Salesforce", "Integration", "2023-05-12")]
    assert stats == {"checked": 2, "partnership": 1, "integration": 1, "investor": 0, "deal_side": 0, "advisor": 0, "uncertain": 0, "skipped": 0}
    assert asked == ["PitchBook", "Salesforce"]  # the company under check is never asked about itself


def test_uncertain_counterparty_stays_as_a_partnership_flagged_for_the_reviewer_and_a_failed_classifier_is_not_an_integration():
    keep, integ, stats, _ = _split([_partnership("Acme Data"), _partnership("Bloomberg")],
                                   {"Acme Data": "uncertain", "Bloomberg": RuntimeError("down")})
    assert integ == [] and len(keep) == 2 and stats["uncertain"] == 2
    assert all("partnership_kind" in f["payload"]["uncertain_fields"] for f in keep)


def test_other_findings_and_findings_beyond_the_cap_pass_untouched():
    acq = _partnership("Acme", deal="Acquisition")
    keep, integ, stats, asked = _split([acq, _partnership("A1"), _partnership("A2")], {"A1": "not_da", "A2": "not_da"}, cap=1)
    assert acq in keep and asked == ["A1"] and len(integ) == 1 and stats["skipped"] == 1 and len(keep) == 2  # A2 is over the cap


def test_run_check_keeps_integrations_out_of_the_findings_and_in_the_meta():
    ai = [ai_ev("May 12, 2022", "Partnership", [cp("Octus", 18, "Partner"), cp("Salesforce", 18, "Partner")],
                **{"Source URL": "https://octus.com/news/salesforce"}),
          ai_ev("June 12, 2022", "Partnership", [cp("Octus", 18, "Partner"), cp("PitchBook", 18, "Partner")],
                **{"Source URL": "https://octus.com/news/pitchbook"})]
    pages = {"https://octus.com/news/salesforce": "Octus announced on May 12, 2022 a partnership with Salesforce.",
             "https://octus.com/news/pitchbook": "Octus announced on June 12, 2022 a partnership with PitchBook."}
    deps = Deps(lambda cid: {"Company": {"name": "Octus"}}, lambda cid: [], lambda n, k, v: ai, lambda n: None,
                lambda u: pages.get(u, ""), lambda e: None,
                da_classify=lambda name, desc: {"verdict": "not_da" if name == "Salesforce" else "da", "confidence": "high", "reasoning": "r"})
    out = run_check(CheckRequest(company_id=5426, company_name="Octus", options={"check_existing": False}), deps)
    names = [[c["name"] for c in f["payload"]["counterparties"]] for f in out["findings"] if f["finding_type"] == "missing_event"]
    assert names == [["Octus", "PitchBook"]]
    assert [i["counterparty"] for i in out["meta"]["integrations"]] == ["Salesforce"] and out["meta"]["partnerships"]["integration"] == 1


def test_an_investor_on_the_other_side_is_no_integration_but_a_doubtful_deal_type_that_stays():
    def run(other, reasoning):
        def classify(name, description):
            return {"verdict": "not_da", "confidence": "high", "reasoning": reasoning}

        return partnerships.split_integrations([_partnership(other)], CO, classify)

    for other, reasoning in (("Alpine Investors", "Alpine Investors is a private equity firm: a pure financial investment vehicle."),
                             ("Some Firm", "It is a venture capital firm."), ("Acme Capital", "It sells accounting software.")):
        keep, integ, stats = run(other, reasoning)
        assert integ == [] and len(keep) == 1 and stats["investor"] == 1 and stats["integration"] == 0, other
        assert "deal_type" in keep[0]["payload"]["uncertain_fields"] and "probably an Investment" in keep[0]["payload"]["review_note"]
        assert keep[0]["payload"]["suggested_deal_type"] == "Investment"
    keep, integ, stats = run("Guesty", "Guesty is an AI platform for short-term rentals; it does not sell data.")
    assert keep == [] and [i["counterparty"] for i in integ] == ["Guesty"] and stats["integration"] == 1  # software: still an integration


# ── party roles: investor / advisor / deal sides, read from the event, decide the category ──

from api.ce_check import roles  # noqa: E402


def test_role_category_from_the_platform_role_text_or_id():
    c = roles.category
    assert (c("Investor (majority)"), c("Investor (unknown size)"), c("Investor (minority)")) == ("investor",) * 3
    assert (c("Target"), c("Acquirer"), c("Bidder"), c("Divestor")) == ("target", "acquirer", "acquirer", "seller")
    assert (c("Investment Banker"), c("Financial Due Diligence"), c("Lender"), c("Debt Provider"), c("Accounting Adviser"),
            c("Technology Advisor"), c("Restructuring Advisor"), c("Pricing Study")) == ("advisor",) * 8
    assert (c("Partner"), c("Joint Venture Partner")) == ("partner", "partner")
    assert (c("", 24), c("", 17), c("", 30), c("", 999), c(None, None)) == ("investor", "target", "seller", "other", "other")


def _with_role(role, other="Alpine Investors"):
    f = _partnership(other)
    f["payload"]["counterparties"][1].update(source_type=role)
    return f


def test_the_role_the_event_gives_the_other_side_decides_before_any_search():
    asked = []

    def classify(name, description):
        asked.append(name)
        return {"verdict": "da", "confidence": "high", "reasoning": "r"}

    cases = {"Investor (majority)": ("Investment", "investor"), "Acquirer": ("Acquisition", "deal_side"), "Target": ("Acquisition", "deal_side"),
             "Divestor": ("Sale", "deal_side"), "Investment Banker": (None, "advisor")}
    for role, (retype, key) in cases.items():
        keep, integ, stats = partnerships.split_integrations([_with_role(role)], CO, classify)
        pl = keep[0]["payload"]
        assert integ == [] and stats[key] == 1 and stats["checked"] == 0, role
        assert "deal_type" in pl["uncertain_fields"] and pl.get("suggested_deal_type") == retype and pl["review_note"], role
    assert asked == []  # not one web search or model call for a party whose role is already known
    keep, integ, stats = partnerships.split_integrations([_with_role("Partner", "PitchBook")], CO, classify)
    assert asked == ["PitchBook"] and stats["partnership"] == 1 and "suggested_deal_type" not in keep[0]["payload"]


def test_investors_and_advisers_are_not_the_principals_of_a_deal_and_have_no_key_people():
    ev = m.normalize_db_event(db_ev(1, "2023-05-12", "Acquisition",
                                    [cp("Acme Inc", 17, "Target"), cp("Octus", 18, "Acquirer"), cp("Big Fund", 24, "Investor (majority)"),
                                     cp("Bank AG", 39, "Investment Banker")]))
    assert [c["name"] for c in m._principals(ev)] == ["Octus"]
    cps = [cp("Octus", 18, "Acquirer", people=[{"name": "Jane Doe", "title": "CEO"}]),
           cp("Bank AG", 39, "Investment Banker", people=[{"name": "Ann Banker", "title": "CEO"}])]
    out = _people_case(cps, PEOPLE_PAGE + " Said Ann Banker, CEO of Bank AG.")[0]
    assert out[0]["suggested_value"] == ["Jane Doe"]


# ── names: acronyms in brackets, former names, rare words (Procure Analytics) ──

PA = {"id": 4887, "name": "Procure Analytics", "aliases": ["Procurement Advisors"]}


def test_name_aliases_acronym_in_brackets_and_former_names():
    assert m.name_aliases("Direct Sourcing Solutions Inc. (DSSI)") == {"direct sourcing solutions", "dssi"}
    assert m.cps_equal({"name": "Direct Sourcing Solutions Inc. (DSSI)"}, {"name": "DSSI LLC"})
    assert m.cps_equal({"name": "Procurement Advisors"}, PA) and m.cps_equal(PA, {"name": "procurement advisors, LLC"})
    assert not m.cps_equal({"name": "Acme (AI)"}, {"name": "Placer.ai"})  # a 2-letter bracket is not an alias
    assert not m.cps_equal({"name": "Procurement Advisors"}, {"name": "Procure Analytics"})  # without the former name: different


def _pa_db():
    def ev(eid, ann, typ, title, long, cps):
        return m.normalize_db_event(db_ev(eid, ann, typ, cps, closed=None, description=title, long_description=long))

    return [
        ev(2855, "2024-07-30", "Acquisition", "Procure Analytics acquires DSSI LLC",
           "Procure Analytics, the data and technology-enabled Group Purchasing Organization specializing in indirect spend categories like MRO, acquired DSSI.",
           [cp("DSSI LLC", 17, "Target"), cp("Procure Analytics", 18, "Acquirer")]),
        ev(2853, "2025-01-21", "Acquisition", "Procure Analytics acquires IMA Ltd", "Procure Analytics, the leading provider of procurement solutions, announced the acquisition of IMA.",
           [cp("IMA Ltd", 17, "Target"), cp("Procure Analytics", 18, "Acquirer")]),
        ev(2848, "2020-11-10", "Rebrand", "Procurement Advisors rebrands to Procure Analytics",
           "Procurement Advisors is rebranding to Procure Analytics. The rebrand illustrates on-going investments in analytics.", [cp("Procure Analytics", 17, "Target")]),
        ev(2850, "2019-06-04", "Investment", "Bregal Sagemount invests in Procurement Advisors",
           "Atlanta-based group purchasing organisation Procurement Advisors has secured a significant growth investment from private equity firm Bregal Sagemount.",
           [cp("Procure Analytics", 17, "Target"), cp("Bregal Sagemount", 24, "Investor (unknown size)")]),
    ]


def _pa_web(title, ann, deal, cps, desc=None):
    return m.normalize_ai_event({"Event (short)": title, "Description": desc or title, "Announcement Date": ann, "Deal Type": deal,
                                 "Deal Status": "Completed", "Source URL": "https://example.com/x", "advisors": [], "counterparties": cps})


def test_same_acquisition_written_with_another_name_and_a_wrong_date_is_the_recorded_event():
    db = _pa_db()
    web = _pa_web("Procure Analytics acquires Direct Sourcing Solutions Inc. (DSSI)", "2024-01-01", "Acquisition",
                  [cp("Procure Analytics", 18, "Acquirer"), cp("Direct Sourcing Solutions Inc. (DSSI)", 17, "Target")])
    res = m.find_match(web, db, PA)
    assert (res["status"], res["db_event"]["id"], res["reason"]) == ("uncertain", 2855, "date")  # same deal, the date differs: a date candidate


def test_a_known_investment_with_a_wrong_web_date_is_not_a_new_event_but_a_new_investor_round_is():
    db = _pa_db()
    wrong_date = _pa_web("Procurement Advisors Receives Strategic Growth Investment from Bregal Sagemount", "2026-09-09", "Investment",
                         [cp("Procure Analytics", 17, "Target"), cp("Bregal Sagemount", 24, "Investor (unknown size)")])
    res = m.find_match(wrong_date, db, PA)
    assert res["status"] == "uncertain" and res["db_event"]["id"] == 2850
    new_round = _pa_web("Genstar Capital and Golub Capital back Procure Analytics", "2026-05-12", "Investment",
                        [cp("Procure Analytics", 17, "Target"), cp("Genstar Capital", 24, "Investor (unknown size)"), cp("Golub Capital", 24, "Investor (unknown size)")],
                        desc="Companies looking to streamline their operational spending now have more options.")
    assert m.find_match(new_round, db, PA)["status"] == "missing"
    rebrand = _pa_web("Procurement Advisors announces rebranding, changes name to Procure Analytics", "2020-11-23", "Rebrand",
                      [cp("Procure Analytics", 17, "Target")])
    res = m.find_match(rebrand, db, PA)
    assert (res["status"], res["db_event"]["id"]) == ("matched", 2848)


def test_quote_is_found_when_the_page_uses_the_former_name_and_the_judge_is_told_about_it():
    ev = m.normalize_ai_event(ai_ev("Nov 23, 2020", "Rebrand", [cp("Procure Analytics", 17, "Target")]))
    ev["aliases"] = ["Procurement Advisors"]
    page_text = "Procurement Advisors announced on November 23, 2020 a rebranding."
    assert drafts.build_evidence(ev, "announcement_date", m.parse_date("Nov 23, 2020")[0], lambda u: page_text)[0]["quote"]
    ev["aliases"] = []
    assert drafts.build_evidence(ev, "announcement_date", m.parse_date("Nov 23, 2020")[0], lambda u: page_text)[0]["quote"] == ""
    seen = []

    def judge(claim, quote, url):
        seen.append(claim)
        return {"verdict": "SUPPORTED", "reason": "ok"}

    f = _issue("announcement_date", "2020-11-10", "2020-11-23", "Procurement Advisors announced on November 23, 2020 a rebranding.")
    events = [m.normalize_db_event(db_ev(1, "2020-11-10", "Rebrand", [cp("Procure Analytics", 17, "Target")]))]
    verify.verify_findings([f], PA, events, judge=judge)
    assert "Procure Analytics (formerly Procurement Advisors)" in seen[0] and "former name" in verify.JUDGE_PROMPT


def test_run_check_reads_the_former_name_from_the_profile():
    db = [db_ev(1, "2019-06-04", "Investment", [cp("Procure Analytics", 17, "Target"), cp("Bregal Sagemount", 24, "Investor")])]
    ai = [ai_ev("Mar 03, 2021", "Investment", [cp("Procurement Advisors", 17, "Target"), cp("Genstar Capital", 24, "Investor (unknown size)")],
                **{"Source URL": "https://example.com/n", "Event (short)": "Genstar Capital invests in Procurement Advisors"})]
    deps = Deps(lambda cid: {"Company": {"name": "Procure Analytics", "Former_name": ["Procurement Advisors"]}}, lambda cid: db,
                lambda n, k, v: ai, lambda n: None, lambda u: "Genstar Capital invested in Procurement Advisors on March 3, 2021.", lambda e: None)
    out = run_check(CheckRequest(company_id=4887, options={"check_existing": False}), deps)
    assert out["meta"]["skipped_other_entity"] == 0 and any(f["finding_type"] == "missing_event" for f in out["findings"])


# ── E Source: buyer-side investors, advisers, possible issues in the record ──

from api.ce_check import advisors, messages  # noqa: E402


def test_investors_next_to_the_two_sides_of_an_acquisition_are_not_parties_of_it():
    ev = m.normalize_ai_event(ai_ev("Feb 03, 2020", "Acquisition", [cp("E Source", 18, "Acquirer"), cp("TROVE", 17, "Target"),
                                                                    cp("Align Capital Partners", 24, "Investor (unknown size)"),
                                                                    cp("Allianz Global Investors", 24, "Investor (unknown size)")]))
    pl = drafts.build_payload(ev, resolve_company=lambda n: None, known_people=[], company={"id": 5169, "name": "E Source"})
    assert [c["name"] for c in pl["counterparties"]] == ["E Source", "TROVE"]
    assert [d["name"] for d in pl["dropped_parties"]] == ["Align Capital Partners", "Allianz Global Investors"]
    funding = m.normalize_ai_event(ai_ev("Feb 03, 2020", "Investment", [cp("Acme Inc", 17, "Target"), cp("Big Fund", 24, "Investor (majority)")]))
    pl = drafts.build_payload(funding, resolve_company=lambda n: None, known_people=[], company={"id": 1, "name": "Acme Inc"})
    assert [c["name"] for c in pl["counterparties"]] == ["Acme Inc", "Big Fund"] and "dropped_parties" not in pl  # funding keeps its investors
    buyout = m.normalize_ai_event(ai_ev("Feb 03, 2020", "Acquisition", [cp("Acme Inc", 17, "Target"), cp("PE House", 24, "Investor (majority)")]))
    pl = drafts.build_payload(buyout, resolve_company=lambda n: None, known_people=[], company={"id": 1, "name": "Acme Inc"})
    assert [c["name"] for c in pl["counterparties"]] == ["Acme Inc", "PE House"]  # no Acquirer named: the investor may be the buyer, it stays


def test_record_that_contradicts_itself_is_a_possible_issue_but_a_partnership_with_two_targets_is_design():
    partnership = m.normalize_db_event(db_ev(4879, "2020-06-10", "Partnership", [cp("Claritas", 17, "Target"), cp("E Source", 17, "Target")]))
    typed = m.normalize_db_event(db_ev(2609, "2019-06-24", "Investment", [cp("E Source", 17, "Target"), cp("Align Capital Partners", 18, "Acquirer")],
                                       description="E Source Announces Acquisition by Align Capital Partners"))
    untitled = m.normalize_db_event(db_ev(2610, "2019-06-24", "Investment", [cp("E Source", 17, "Target"), cp("Align Capital Partners", 18, "Acquirer")],
                                          description="E Source and Align Capital Partners"))
    fine = m.normalize_db_event(db_ev(1, "2023-05-12", "Acquisition", ACME))
    assert datafix.check_roles(5169, partnership) == []  # platform design: 822 partnerships store both parties as Target
    b = datafix.check_roles(5169, typed)
    assert [(f["issue_type"], f["field"], f["current_value"], f["suggested_value"]) for f in b] == [("possible_issue", "deal_type", "Investment", "Acquisition")]
    assert b[0]["evidence"][0]["verified_by"] == "design_rule" and "Acquisition by Align" in b[0]["evidence"][0]["quote"]
    assert datafix.check_roles(5169, untitled)[0]["suggested_value"] is None  # no word of acquisition in the record: a lead, no value
    assert datafix.check_roles(5169, fine) == []
    assert messages.render(b[0], CO, {2609: typed}) is None  # not a Catalyst message


def _adv_case(advisors_raw, page_text):
    db = m.normalize_db_event(db_ev(1, "2019-06-24", "Acquisition", ACME))
    ai = m.normalize_ai_event(ai_ev("May 12, 2023", "Acquisition", ACME, advisors=advisors_raw))
    f = {"finding_type": "data_issue", "issue_type": "missing_data", "corporate_event_id": 1, "field": "advisors", "current_value": None,
         "suggested_value": ["x"], "dedupe_key": "k|adv", "evidence": []}
    return advisors.verify_advisors([f], [db], {id(db): ai}, fetch_text=lambda u: page_text)


def test_advisers_get_a_source_law_firms_never_and_unnamed_advisers_stay_as_unsure():
    page_text = "Octus acquired Acme. FMI Capital Advisors acted as financial adviser to Octus."
    out, dropped, stats = _adv_case([{"advisor_name": "FMI Capital Advisors", "advisor_type": "Financial Adviser"},
                                     {"advisor_name": "Big Law LLP", "advisor_type": "Legal Adviser"},
                                     {"advisor_name": "Nobody Partners", "advisor_type": "Financial Adviser"}], page_text)
    f = out[0]
    assert f["suggested_value"] == ["FMI Capital Advisors", "Nobody Partners"] and stats["law_firms_removed"] == 1
    named, unnamed = f["evidence"]
    assert "acted as financial adviser" in named["quote"] and unnamed["quote"] == "" and unnamed["note"] == "the adviser is not named on the source page"
    kept, _, calls = _run(out)
    assert [e["verdict"] for e in kept[0]["evidence"]] == ["SUPPORTED", "UNSURE"]
    assert calls and "FMI Capital Advisors acted as an adviser to a party of Octus" in calls[0][0]  # the judge reads a claim per adviser
    only_law, dropped2, _ = _adv_case([{"advisor_name": "Big Law LLP", "advisor_type": "Legal Adviser"}], page_text)
    assert only_law == [] and dropped2[0]["reason"].startswith("only law firms")


# ── the judge survives a provider outage; the company is no adviser of itself ──

def test_judge_chain_falls_back_and_reports_unavailable_only_when_every_model_fails(monkeypatch):
    import searxng_analyzer
    calls = []

    def fake_chat(model, prompt, title, timeout=20):
        calls.append(model)
        return {"deepseek/deepseek-chat": "", "deepseek/deepseek-v4.1-flash-1017": '{"verdict": "SUPPORTED", "reason": "ok"}'}.get(model, "")

    monkeypatch.setattr(searxng_analyzer, "openrouter_chat", fake_chat)
    judge = verify.default_judge()
    assert judge("claim", "quote", "https://x.example.com")["verdict"] == "SUPPORTED" and calls == ["deepseek/deepseek-chat", "deepseek/deepseek-v4.1-flash-1017"]
    monkeypatch.setattr(searxng_analyzer, "openrouter_chat", lambda *a, **k: "")
    assert verify.default_judge()("claim", "quote", "u") == {"verdict": "UNSURE", "reason": verify.JUDGE_UNAVAILABLE}  # a fresh judge binds the patched call


def test_run_check_counts_entries_the_judge_could_not_read():
    db = [db_ev(1, "2023-05-20", "Acquisition", ACME)]
    deps = Deps(lambda cid: {"Company": {"name": "Octus"}}, lambda cid: db, lambda n, k, v: [ai_ev("May 12, 2023", "Acquisition", ACME)],
                lambda n: None, lambda u: PAGE, lambda e: None, judge=lambda c, q, u: {"verdict": "UNSURE", "reason": verify.JUDGE_UNAVAILABLE})
    out = run_check(CheckRequest(company_id=5426, company_name="Octus", options={"find_missing": False}), deps)
    assert out["meta"]["verify"]["judge_unavailable"] >= 1


def test_company_former_names_and_parties_are_not_advisers():
    db = m.normalize_db_event(db_ev(1, "2023-07-21", "Rebrand", [cp("Octus", 17, "Target")]))
    ai = m.normalize_ai_event(ai_ev("Jun 21, 2023", "Rebrand", [cp("Octus", 17, "Target")],
                                    advisors=[{"advisor_name": "Aite-Novarica Group", "advisor_type": "Financial Adviser"},
                                              {"advisor_name": "Octus", "advisor_type": "Financial Adviser"}]))
    f = {"finding_type": "data_issue", "issue_type": "missing_data", "corporate_event_id": 1, "field": "advisors", "current_value": None,
         "suggested_value": ["x"], "dedupe_key": "k|adv", "evidence": []}
    company = {"id": 5426, "name": "Octus", "aliases": ["Aite-Novarica Group"]}
    out, dropped, stats = advisors.verify_advisors([f], [db], {id(db): ai}, fetch_text=lambda u: "page", company=company)
    assert out == [] and stats["not_advisers"] == 2 and dropped[0]["field"] == "advisors"


# ── list pages are no deals; a far date needs a quote ─────────────────────

def test_a_deal_that_names_no_target_is_not_the_specific_deal_of_a_record():
    db = m.normalize_db_event(db_ev(6801, "2026-08-24", "Acquisition", [cp("Aneden Consulting", 17, "Target"), cp("E Source", 18, "Acquirer")],
                                    description="E Source acquires Aneden Consulting"))
    listing = m.normalize_ai_event({"Event (short)": "E Source's list of 13 acquisitions", "Announcement Date": "2026-10-01", "Deal Type": "Acquisition",
                                    "Source URL": "https://example.com/list", "advisors": [], "counterparties": [cp("E Source", 18, "Acquirer")]})
    res = m.classify(listing, db, {"id": 5169, "name": "E Source"})
    assert (res["status"], res["reason"]) == ("missing", "sides")
    named = m.normalize_ai_event({"Event (short)": "E Source acquired Aneden Consulting", "Announcement Date": "2026-08-24", "Deal Type": "Acquisition",
                                  "Source URL": "https://example.com/a", "advisors": [], "counterparties": [cp("E Source", 18, "Acquirer"), cp("Aneden Consulting", 17, "Target")]})
    assert m.classify(named, db, {"id": 5169, "name": "E Source"})["status"] == "matched"


def test_run_check_skips_acquisitions_with_no_target():
    ai = [{"Event (short)": "Octus's list of acquisitions", "Announcement Date": "May 12, 2023", "Deal Type": "Acquisition", "Source URL": SRC,
           "advisors": [], "counterparties": [cp("Octus", 18, "Acquirer")]}]
    deps = Deps(lambda cid: {"Company": {"name": "Octus"}}, lambda cid: [], lambda n, k, v: ai, lambda n: None, lambda u: PAGE, lambda e: None)
    out = run_check(CheckRequest(company_id=5426, company_name="Octus"), deps)
    assert out["meta"]["skipped_no_target"] == 1 and out["meta"]["ai_events"] == 0 and out["findings"] == []


def test_a_date_that_moves_by_over_a_year_without_a_quote_is_dropped_not_a_possible_issue():
    db = norm(db_ev(987, "2019-06-24", "Acquisition", ACME))
    far = m.normalize_ai_event(ai_ev("Dec 01, 2021", "Acquisition", ACME))
    res = {"status": "uncertain", "reason": "date", "date_diff": 891, "confidence_cap": None}
    out = datafix.check_wrong_data(5426, db, far, res, CO, lambda *_: [{"field": "announcement_date", "source_url": SRC, "quote": ""}])
    assert out["findings"] == [] and out["dropped"]
    near = m.normalize_ai_event(ai_ev("Jul 24, 2019", "Acquisition", ACME))
    res = {"status": "matched", "reason": None, "date_diff": 30, "confidence_cap": None}
    out = datafix.check_wrong_data(5426, db, near, res, CO, lambda *_: [{"field": "announcement_date", "source_url": SRC, "quote": ""}])
    assert out["findings"][0]["issue_type"] == "possible_issue"  # a month apart: kept for the reviewer


def test_acquisition_of_another_company_has_one_key_whatever_year_the_search_reads():
    def key(date_text, deal="Acquisition", target=("Acme Inc", 17, "Target")):
        ev = m.normalize_ai_event(ai_ev(date_text, deal, [cp("Octus", 18, "Acquirer"), cp(*target)]))
        return drafts.missing_dedupe_key(5426, ev, m.event_target(ev, CO), CO)

    assert key("Jan 01, 2020") == key("Mar 03, 2022") == "5426|missing|Acquisition|acme||"  # one deal, one finding across runs
    fund = lambda y: drafts.missing_dedupe_key(5426, m.normalize_ai_event(ai_ev(y, "Investment", [cp("Octus", 17, "Target"), cp("Fund", 24, "Investor")])),  # noqa: E731
                                              CO, CO)
    assert fund("Jan 01, 2020") != fund("Mar 03, 2022")  # a funding round of the company itself keeps its year
    self_target = m.normalize_ai_event(ai_ev("Jan 01, 2020", "Acquisition", [cp("Octus", 17, "Target"), cp("Big PE", 18, "Acquirer")]))
    assert "|2020|" in drafts.missing_dedupe_key(5426, self_target, m.event_target(self_target, CO), CO)  # the company is the target: the year stays


def test_january_first_is_a_placeholder_date_and_makes_no_wrong_date_candidate():
    db = norm(db_ev(987, "2025-08-19", "Acquisition", ACME))
    ai = m.normalize_ai_event(ai_ev("Jan 01, 2025", "Acquisition", ACME))
    out = datafix.check_wrong_data(5426, db, ai, {"status": "uncertain", "reason": "date", "date_diff": 230, "confidence_cap": None}, CO, lambda *_: [])
    assert out["findings"] == [] and out["dropped"] == []


def test_a_quoteless_date_on_the_first_of_a_month_is_a_month_only_guess_and_is_dropped():
    db = norm(db_ev(987, "2019-06-24", "Acquisition", ACME))
    res = {"status": "matched", "reason": None, "date_diff": 23, "confidence_cap": None}
    first = m.normalize_ai_event(ai_ev("Jun 01, 2019", "Acquisition", ACME))
    out = datafix.check_wrong_data(5426, db, first, res, CO, lambda *_: [{"field": "announcement_date", "source_url": SRC, "quote": ""}])
    assert out["findings"] == [] and out["dropped"]
    quoted = datafix.check_wrong_data(5426, db, first, res, CO, lambda *_: [{"field": "announcement_date", "source_url": SRC, "quote": "q"}])
    assert quoted["findings"][0]["issue_type"] == "wrong_data"  # with a quote the 1st is a real date


# ── a deal Xano already holds is not posted again, whatever its key says ──

from api.ce_check import dedupe  # noqa: E402

ES = {"id": 5169, "name": "E Source", "aliases": []}


def _acq_payload(target, date, investors=(), desc=None):
    parties = [{"name": "E Source", "source_type": "Acquirer", "company_id": 5169}, {"name": target, "source_type": "Target"}]
    return {"deal_type": "Acquisition", "announcement_date": date, "description": desc or f"E Source acquired {target}",
            "counterparties": parties + [{"name": i, "source_type": "Investor (unknown size)"} for i in investors]}


def _new(target, date, key="k", **kw):
    return {"finding_type": "missing_event", "dedupe_key": key, "payload": _acq_payload(target, date, **kw), "evidence": []}


def _stored(fid, target, date, status="to_review", **kw):
    import json as _json
    return {"id": fid, "finding_type": "missing_event", "status": status, "payload": _json.dumps(_acq_payload(target, date, **kw))}


def test_same_acquisition_with_another_date_name_suffix_or_investors_is_held_and_a_different_one_is_not():
    stored = [_stored(154, "StrategyWise", "2022-01-01"), _stored(150, "TROVE Predictive Data Science", "2020-02-01")]
    kept, held = dedupe.drop_stored([_new("StrategyWise", "2020-07-20", "a"), _new("StrategyWise, Inc.", "2021-01-01", "b", investors=["Align Capital Partners"]),
                                     _new("TROVE", "2020-02-06", "c"), _new("UMS Group", "2023-11-28", "d")], stored, ES)
    assert [f["dedupe_key"] for f in kept] == ["d"]  # a deal Xano does not hold stays
    assert [(h["dedupe_key"], h["same_as"]) for h in held] == [("a", 154), ("b", 154), ("c", 150)]  # "TROVE" is "TROVE Predictive Data Science"
    other_buyer = {"finding_type": "missing_event", "dedupe_key": "e", "payload": dict(_acq_payload("TROVE", "2020-02-06"), counterparties=[
        {"name": "Other Buyer", "source_type": "Acquirer"}, {"name": "TROVE", "source_type": "Target"}])}
    assert dedupe.drop_stored([other_buyer], stored, ES)[0] == [other_buyer]  # the same target, another buyer: another deal


def test_applied_findings_do_not_block_but_waiting_and_discarded_ones_do():
    new = [_new("StrategyWise", "2022-01-01")]
    assert dedupe.drop_stored(new, [_stored(1, "StrategyWise", "2022-01-01", status="applied")], ES)[1] == []
    for st in ("to_review", "rejected", "edited"):
        assert dedupe.drop_stored(new, [_stored(1, "StrategyWise", "2022-01-01", status=st)], ES)[0] == []


def test_data_issue_is_held_by_record_field_and_kind_and_funding_rounds_keep_their_own_amounts():
    import json as _json
    f = {"finding_type": "data_issue", "issue_type": "possible_issue", "corporate_event_id": 4879, "field": "counterparties", "dedupe_key": "x"}
    same = {"id": 9, "finding_type": "data_issue", "issue_type": "possible_issue", "corporate_event_id": 4879, "field": "counterparties", "status": "to_review"}
    other = dict(same, corporate_event_id=1)
    assert dedupe.drop_stored([f], [same], ES)[0] == [] and dedupe.drop_stored([f], [other], ES)[0] == [f]

    def round_(amount, stage, date):
        return {"deal_type": "Investment", "announcement_date": date, "description": f"Placer.ai raises ${amount}m in {stage} round",
                "amount": {"value": amount, "funding_stage": stage},
                "counterparties": [{"name": "Placer.ai", "source_type": "Target"}, {"name": "Fifth Wall", "source_type": "Investor (unknown size)"}]}

    PL = {"id": 3993, "name": "Placer.ai", "aliases": []}
    held = {"id": 1, "finding_type": "missing_event", "status": "to_review", "payload": _json.dumps(round_(50, "Series B", "2021-04-27"))}
    series_c = {"finding_type": "missing_event", "dedupe_key": "c", "payload": round_(100, "Series C", "2022-01-12")}
    series_b_again = {"finding_type": "missing_event", "dedupe_key": "b", "payload": round_(50, "Series B", "2021-05-10")}
    kept, dropped = dedupe.drop_stored([series_c, series_b_again], [held], PL)
    assert [f["dedupe_key"] for f in kept] == ["c"] and [d["dedupe_key"] for d in dropped] == ["b"]


# ── related names (short / full / acronym), month-only quotes ────────────

def test_related_names_short_full_and_acronym_but_not_unrelated_companies():
    r = m.related_names
    assert r("CHD", "CHD Expert") and r("TROVE", "TROVE Predictive Data Science") and r("DEFG", "Distributed Energy Financial Group")
    assert r("ILLUME Advising, LLC", "ILLUME Advising") and r("Acme Inc", "ACME")
    assert not r("Acme", "Beta Corp") and not r("AI", "Acme Intelligence") and not r("Dat", "Datassential")  # too short / unrelated
    assert not r("ABC", "Distributed Energy Financial Group")


def test_acquisition_of_a_company_written_short_or_as_an_acronym_is_the_recorded_event():
    CHD = {"id": 6424, "name": "Datassential", "aliases": []}
    db = m.normalize_db_event(db_ev(597, "2022-02-02", "Investment", [cp("CHD Expert", 17, "Target"), cp("Datassential", 18, "Acquirer")],
                                    description="Datassential acquires CHD Expert"))
    web = m.normalize_ai_event(ai_ev("Feb 02, 2022", "Acquisition", [cp("Datassential", 18, "Acquirer"), cp("CHD", 17, "Target")]))
    assert m.classify(web, db, CHD)["status"] == "uncertain" or m.classify(web, db, CHD)["status"] == "matched"  # the type differs (Investment): same deal
    other_buyer = m.normalize_ai_event(ai_ev("Feb 02, 2022", "Acquisition", [cp("Other Co", 18, "Acquirer"), cp("CHD", 17, "Target")]))
    assert m.classify(other_buyer, db, CHD)["status"] == "missing"  # the same short name, another buyer: another deal
    held = {"id": 181, "finding_type": "missing_event", "status": "to_review",
            "payload": _acq_payload("DEFG", "2022-07-14")}
    kept, dropped = dedupe.drop_stored([_new("Distributed Energy Financial Group", "2022-06-01")], [held], ES)
    assert kept == [] and dropped[0]["same_as"] == 181


def test_a_quote_that_gives_only_the_month_is_no_correction_of_a_recorded_day_but_an_exact_day_is():
    db = norm(db_ev(690, "2019-09-16", "Investment", ACME))
    ai = m.normalize_ai_event(ai_ev("Sep 01, 2019", "Investment", ACME))
    res = {"status": "matched", "reason": None, "date_diff": 15, "confidence_cap": None}
    month = datafix.check_wrong_data(5426, db, ai, res, CO, lambda *_: [{"field": "announcement_date", "source_url": SRC, "quote": "In September 2019 Spectrum invested."}])
    assert month["findings"] == [] and month["dropped"][0]["reason"] == "the quote gives a month, not the day"
    day = datafix.check_wrong_data(5426, db, ai, res, CO, lambda *_: [{"field": "announcement_date", "source_url": SRC, "quote": "On September 1, 2019 Spectrum invested."}])
    assert day["findings"][0]["suggested_value"] == "2019-09-01"
    text = "In September 2019 Octus invested. Later, on September 1, 2019 Octus closed the round."
    ev = m.normalize_ai_event(ai_ev("Sep 01, 2019", "Investment", ACME))
    assert drafts.build_evidence(ev, "announcement_date", m.parse_date("Sep 01, 2019")[0], lambda u: text)[0]["quote"].startswith("Later, on September 1, 2019")


# ── amounts: investment only, and the figure must be on the page ─────────

from api.ce_check import amounts  # noqa: E402


def test_amount_is_proposed_for_investments_only_not_for_an_acquisition():
    acq = m.normalize_db_event(db_ev(1433, "2025-04-17", "Acquisition", ACME))
    inv = m.normalize_db_event(db_ev(2600, "2021-11-17", "Investment", [cp("Octus", 17, "Target"), cp("Fund", 24, "Investor")]))
    ai = m.normalize_ai_event(ai_ev("Apr 17, 2025", "Acquisition", ACME, investment_amount_m=1.5))
    ai_inv = m.normalize_ai_event(ai_ev("Nov 17, 2021", "Investment", ACME, investment_amount_m=100))
    assert [f["field"] for f in datafix.check_missing_data(5426, acq, ai) if f["field"] == "investment_amount_m"] == []
    assert [f["suggested_value"] for f in datafix.check_missing_data(5426, inv, ai_inv) if f["field"] == "investment_amount_m"] == [100]


def test_amount_needles_and_the_figure_must_be_on_the_source_page():
    assert {"$75 million", "$75M", "$75,000,000"} <= set(amounts.amount_needles(75))
    assert {"$1.5 billion", "$1.5bn"} <= set(amounts.amount_needles(1500)) and "$1.5 million" in amounts.amount_needles(1.5)
    db = m.normalize_db_event(db_ev(2600, "2021-11-17", "Investment", [cp("Octus", 17, "Target")]))
    ai = m.normalize_ai_event(ai_ev("Nov 17, 2021", "Investment", ACME))

    def case(text):
        f = {"finding_type": "data_issue", "issue_type": "missing_data", "corporate_event_id": 2600, "field": "investment_amount_m",
             "current_value": None, "suggested_value": 100, "dedupe_key": "k|amt", "evidence": []}
        return amounts.verify_amounts([f], [db], {id(db): ai}, fetch_text=lambda u: text)

    out, stats = case("Octus raised $100 million in a Series A round.")
    assert "$100 million" in out[0]["evidence"][0]["quote"] and stats["on_page"] == 1
    out, stats = case("Octus raised a Series A round.")
    assert out == [] and stats["not_on_page"] == 1  # the figure is not on the page: nothing is proposed
    out, stats = case("Octus is valued at $100 million after its Series A round.")
    assert out == [] and stats["valuation"] == 1  # a valuation is not the amount invested


# ── speed: no work for deals Xano holds, enrichment at the same time, a type classifier that survives a 429 ──

import threading  # noqa: E402


def test_a_deal_xano_already_holds_is_not_enriched_sourced_or_judged_again():
    import json as _json
    held = {"id": 77, "finding_type": "missing_event", "status": "to_review",
            "payload": _json.dumps(_acq_payload("StrategyWise", "2022-01-04"))}
    ai = [ai_ev("Jan 04, 2022", "Acquisition", [cp("E Source", 18, "Acquirer"), cp("StrategyWise", 17, "Target")], **{"Source URL": "https://es.example.com/a"}),
          ai_ev("Mar 03, 2023", "Acquisition", [cp("E Source", 18, "Acquirer"), cp("UMS Group", 17, "Target")], **{"Source URL": "https://es.example.com/b"})]
    enriched, judged = [], []
    deps = Deps(lambda cid: {"Company": {"name": "E Source"}}, lambda cid: [], lambda n, k, v: ai, lambda n: None,
                lambda u: "E Source acquired StrategyWise on January 4, 2022. E Source acquired UMS Group on March 3, 2023.",
                lambda e: enriched.append(e["Source URL"]) or None,
                judge=lambda c, q, u: judged.append(c) or {"verdict": "SUPPORTED", "reason": "ok"}, fetch_stored=lambda cid: [held])
    out = run_check(CheckRequest(company_id=5169, company_name="E Source", options={"check_existing": False}), deps)
    assert out["meta"]["skipped_already_stored"] == 1
    assert enriched == ["https://es.example.com/b"] and all("StrategyWise" not in c for c in judged)  # no work was spent on the known deal
    assert [f["payload"]["counterparties"][1]["name"] for f in out["findings"]] == ["UMS Group"]


def test_data_issue_xano_holds_is_dropped_before_the_expensive_steps():
    db = [db_ev(2609, "2019-06-24", "Investment", [cp("E Source", 17, "Target"), cp("Align Capital Partners", 18, "Acquirer")], description="E Source acquired by Align")]
    held = {"id": 9, "finding_type": "data_issue", "status": "to_review", "issue_type": "possible_issue", "corporate_event_id": 2609, "field": "deal_type"}
    deps = Deps(lambda cid: {"Company": {"name": "E Source"}}, lambda cid: db, lambda n, k, v: [], lambda n: None, lambda u: "", lambda e: None,
                fetch_stored=lambda cid: [held])
    out = run_check(CheckRequest(company_id=5169, company_name="E Source", options={"find_missing": False}), deps)
    assert out["findings"] == [] and out["meta"]["skipped_already_stored"] == 1
    deps.fetch_stored = lambda cid: []
    out = run_check(CheckRequest(company_id=5169, company_name="E Source", options={"find_missing": False}), deps)
    assert [f["issue_type"] for f in out["findings"]] == ["possible_issue"]  # without the stored one it is reported


def test_a_stored_index_failure_does_not_stop_the_run():
    def boom(cid):
        raise RuntimeError("xano down")

    deps = Deps(lambda cid: {"Company": {"name": "Octus"}}, lambda cid: [db_ev(1, "2023-05-20", "Acquisition", ACME)],
                lambda n, k, v: [], lambda n: None, lambda u: "", lambda e: None, fetch_stored=boom)
    assert run_check(CheckRequest(company_id=5426, company_name="Octus", options={"find_missing": False}), deps)["status"] == "completed"


def test_dateless_events_are_enriched_at_the_same_time():
    barrier = threading.Barrier(3, timeout=3)  # three enrichments must be in flight together, or the barrier breaks
    ai = [{"Event (short)": f"Octus acquired Target{i}", "Announcement Date": "", "Deal Type": "Acquisition", "Source URL": f"https://x.example.com/{i}",
           "advisors": [], "counterparties": [cp("Octus", 18, "Acquirer"), cp(f"Target{i}", 17, "Target")]} for i in range(3)]

    def enrich(ev):
        barrier.wait()
        return {"announcement_date": "2023-05-12", "deal_type": "Acquisition"}

    deps = Deps(lambda cid: {"Company": {"name": "Octus"}}, lambda cid: [], lambda n, k, v: ai, lambda n: None, lambda u: "", enrich)
    out = run_check(CheckRequest(company_id=5426, company_name="Octus", options={"find_missing": False}), deps)
    assert out["status"] == "completed" and out["meta"]["ai_events"] == 3


def test_counterparty_type_classifier_falls_back_to_the_next_model_on_a_429(monkeypatch):
    import searxng_ce_helpers as h
    seen = []

    class R:
        def __init__(self, status, body=None):
            self.status_code, self._body = status, body

        def raise_for_status(self):
            if self.status_code >= 400:
                raise RuntimeError(f"{self.status_code} Client Error: Too Many Requests")

        def json(self):
            return self._body

    def fake_post(url, headers=None, json=None, timeout=None):
        seen.append(json["model"])
        return R(429) if len(seen) == 1 else R(200, {"choices": [{"message": {"content": '[{"event_index": 0, "cp_index": 0, "type_id": 17}]'}}]})

    monkeypatch.setattr(h.requests, "post", fake_post)
    out = h._openrouter_classify_counterparty_types("prompt", "key")
    assert out == [{"event_index": 0, "cp_index": 0, "type_id": 17}] and len(seen) == 2 and seen[0] != seen[1]


# ── review of the Datassential findings: design rules, viewpoint, funding close date ──

def test_completed_funding_round_without_a_close_date_gets_its_announcement_date_but_an_acquisition_does_not():
    inv = m.normalize_db_event(db_ev(605, "2024-09-13", "Investment", [cp("Datassential", 17, "Target"), cp("New Mountain Capital", 24, "Investor")], closed=None))
    acq = m.normalize_db_event(db_ev(1564, "2025-05-21", "Acquisition", ACME, closed=None))
    f = datafix.check_inconsistency(6424, inv, [inv], CO)[0]
    assert (f["field"], f["suggested_value"], f["evidence"][0]["verified_by"]) == ("closed_date", "2024-09-13", "design_rule")
    g = datafix.check_inconsistency(5426, acq, [acq], CO)[0]
    assert g["suggested_value"] is None and g["evidence"] == []  # an acquisition closes later: the date must be found
    kept, _, calls = _run([f])
    assert kept[0]["evidence"][0]["verdict"] == "SUPPORTED" and calls == []  # a design rule is not sent to the judge


def test_an_investors_exit_does_not_retype_the_investment_of_the_company_that_received_it():
    DS = {"id": 6424, "name": "Datassential", "aliases": []}
    db = m.normalize_db_event(db_ev(605, "2024-09-13", "Investment", [cp("Datassential", 17, "Target"), cp("New Mountain Capital", 24, "Investor")]))
    exit_ = m.normalize_ai_event(ai_ev("Sep 13, 2024", "Divestment", [cp("Spectrum Equity", 30, "Divestor"), cp("Datassential", 17, "Target")]))
    res = {"status": "uncertain", "reason": "type", "date_diff": 0, "confidence_cap": None}
    out = datafix.check_wrong_data(6424, db, exit_, res, DS, lambda *_: [{"field": "deal_type", "source_url": SRC, "quote": "Spectrum announces sale"}])
    assert out["findings"] == [] and out["dropped"] == []  # no candidate at all
    acq_db = m.normalize_db_event(db_ev(7, "2024-09-13", "Acquisition", ACME))
    exit_acq = m.normalize_ai_event(ai_ev("Sep 13, 2024", "Investment", ACME))
    out = datafix.check_wrong_data(5426, acq_db, exit_acq, res, CO, lambda *_: [{"field": "deal_type", "source_url": SRC, "quote": "q"}])
    assert out["findings"]  # the guard is only for an investment seen from the investor's side


def test_a_lead_without_a_quote_carries_no_proposed_value():
    db = norm(db_ev(987, "2019-06-24", "Acquisition", ACME))
    ai = m.normalize_ai_event(ai_ev("Jul 24, 2019", "Acquisition", ACME))
    res = {"status": "matched", "reason": None, "date_diff": 30, "confidence_cap": None}
    f = datafix.check_wrong_data(5426, db, ai, res, CO, lambda *_: [{"field": "announcement_date", "source_url": SRC, "quote": ""}])["findings"][0]
    assert f["issue_type"] == "possible_issue" and f["suggested_value"] is None


# ── Datassential review: confirm the held value, hard gate for corrections, tiers, confidence ──

from api.ce_check import confirm  # noqa: E402

DS = {"id": 6424, "name": "Datassential", "aliases": []}


def _ds_events():
    db = m.normalize_db_event(db_ev(690, "2019-09-16", "Investment", [cp("Datassential", 17, "Target"), cp("Spectrum Equity", 24, "Investor (unknown size)")],
                                    description="Datassential Receives Significant Growth Investment From Spectrum Equity"))
    ai = m.normalize_ai_event(ai_ev("Sep 01, 2019", "Investment", [cp("Datassential", 17, "Target"), cp("Spectrum Equity", 24, "Investor")],
                                    **{"Source URL": "https://www.oaklins.com/us/en/deals/105550/"}))
    return db, ai


def test_the_held_date_is_confirmed_by_a_stronger_release_and_the_candidate_is_dropped():
    db, ai = _ds_events()
    pages = {"https://www.oaklins.com/us/en/deals/105550/": "Datassential received a growth investment from Spectrum Equity, September 2019.",
             "https://www.prnewswire.com/news-releases/datassential-growth": "NEW YORK, Sept. 16, 2019 /PRNewswire/ -- Datassential received a growth investment from Spectrum Equity.",
             "https://www.sometrade.com/x": "Datassential raised money on September 16, 2019."}
    searched = []
    got = confirm.confirm_current_date(db, ai, DS, fetch_text=lambda u: pages.get(u, ""), company_url="https://datassential.com",
                                       search=lambda q: searched.append(q) or ["https://www.sometrade.com/x", "https://www.prnewswire.com/news-releases/datassential-growth"])
    assert got["url"].startswith("https://www.prnewswire.com") and got["tier"] == "wire" and "Sept. 16, 2019" in got["quote"]
    assert "September 16, 2019" in searched[0]
    # a source weaker than the correcting one does not settle it: the trade page is skipped when the correction is from a wire
    ai_wire = dict(ai, source_url="https://www.prnewswire.com/news-releases/other")
    assert confirm.confirm_current_date(db, ai_wire, DS, fetch_text=lambda u: pages.get(u, ""), search=lambda q: ["https://www.sometrade.com/x"]) is None
    out = datafix.check_wrong_data(6424, db, ai, {"status": "matched", "reason": None, "date_diff": 15, "confidence_cap": None}, DS,
                                   lambda *_: [{"field": "announcement_date", "source_url": ai["source_url"], "quote": "In September 1, 2019 ..."}],
                                   confirm_fn=lambda d, a: {"url": "https://www.prnewswire.com/x"})
    assert out["findings"] == [] and "confirmed by https://www.prnewswire.com/x" in out["dropped"][0]["reason"]


def test_a_correction_needs_a_supported_quote_else_it_is_a_lead_with_no_value():
    db = m.normalize_db_event(db_ev(690, "2019-09-16", "Investment", [cp("Octus", 17, "Target")]))
    f = {"finding_type": "data_issue", "issue_type": "wrong_data", "corporate_event_id": 690, "field": "announcement_date", "current_value": "2019-09-16",
         "suggested_value": "2019-09-20", "confidence": "medium", "dedupe_key": "6424|issue|690|announcement_date|wrong_data",
         "evidence": [{"field": "announcement_date", "source_url": "https://news.example.com/x", "quote": "Octus announced on September 20, 2019 a round."}]}
    kept, dropped = verify.verify_findings([dict(f, evidence=[dict(f["evidence"][0])])], {"id": 1, "name": "Octus"}, [db],
                                           judge=lambda c, q, u: {"verdict": "UNSURE", "reason": "does not specify"})
    g = kept[0]
    assert (g["issue_type"], g["suggested_value"], g["confidence"]) == ("possible_issue", None, "low") and g["dedupe_key"].endswith("|possible_issue")
    kept, _ = verify.verify_findings([dict(f, evidence=[dict(f["evidence"][0])])], {"id": 1, "name": "Octus"}, [db],
                                     judge=lambda c, q, u: {"verdict": "SUPPORTED", "reason": "ok"})
    assert (kept[0]["issue_type"], kept[0]["suggested_value"]) == ("wrong_data", "2019-09-20")  # a supported quote may carry the value


def test_source_tiers_party_release_outranks_trade_press_and_adviser_page_ranks_below_it():
    t = sources.source_tier
    parties = ["Spectrum Equity", "Bregal Sagemount", "Datassential"]
    assert t("https://www.spectrumequity.com/news/spectrum-equity-announces", None, parties) == "party"
    assert t("https://www.sagemount.com/news/x", None, parties) == "party"
    assert t("https://www.oaklins.com/us/en/deals/105550/", None, parties) == "adviser"
    assert t("https://www.somenews.com/x", None, parties) == "trade_press" and t("https://www.spectrumequity.com/x") == "trade_press"
    assert sources.TIER_RANK["party"] < sources.TIER_RANK["trade_press"] < sources.TIER_RANK["adviser"]
    assert t("https://www.ab.com/x", None, ["AB Holdings"]) == "trade_press"  # a short label is not matched


def test_confidence_follows_the_evidence_and_the_tier():
    def conf(entries, ftype="missing_event", payload=None, issue_type=None):
        f = {"finding_type": ftype, "issue_type": issue_type, "payload": payload or {}, "confidence": "low", "evidence": entries}
        verify._set_confidence(f, entries)
        return f["confidence"]

    s = lambda field, tier, v="SUPPORTED", q="q": {"field": field, "tier": tier, "verdict": v, "quote": q}  # noqa: E731
    assert conf([s("deal_type", "company"), s("announcement_date", "company")]) == "high"
    assert conf([s("deal_type", "company"), s("announcement_date", "company", "UNSURE")]) == "medium"
    assert conf([s("deal_type", "trade_press"), s("announcement_date", "trade_press")]) == "medium"
    assert conf([s("deal_type", "company"), s("announcement_date", "company")], payload={"uncertain_fields": ["announcement_date"]}) == "medium"
    assert conf([s("deal_type", "company", "UNSURE", "")]) == "low"
    assert conf([s("announcement_date", "wire")], "data_issue", issue_type="wrong_data") == "high"
    assert conf([s("announcement_date", "trade_press")], "data_issue", issue_type="wrong_data") == "medium"
    assert conf([s("key_people", "company", "UNSURE", "")], "data_issue", issue_type="missing_data") == "low"


def test_legacy_catalyst_messages_are_off_unless_asked_for():
    db = [db_ev(1, "2023-03-01", "Acquisition", ACME)]
    deps = Deps(lambda cid: {"Company": {"name": "Octus"}}, lambda cid: db, lambda n, k, v: [ai_ev("May 12, 2023", "Acquisition", ACME)], lambda n: None,
                lambda u: PAGE, lambda e: None)
    off = run_check(CheckRequest(company_id=5426, company_name="Octus", options={"find_missing": False}), deps)
    on = run_check(CheckRequest(company_id=5426, company_name="Octus", options={"find_missing": False, "messages": True}), deps)
    assert off["messages"] == [] and len(on["messages"]) >= 1


# ── Insurity: a deal's quote names the other party; the reader's header is no quote ──

def test_deal_quote_must_name_the_other_party_not_just_the_company():
    ev = m.normalize_ai_event(ai_ev("Jul 18, 2016", "Acquisition", [cp("Insurity", 18, "Acquirer"), cp("Systema Software", 17, "Target")]))
    ev["self_names"] = ["Insurity"]
    text = "Insurity continues its strategic acquisitions in the market. Insurity acquires Systema Software to expand its platform."
    got = drafts.build_evidence(ev, "deal_type", "Acquisition", lambda u: text)[0]["quote"]
    assert got == "Insurity acquires Systema Software to expand its platform."  # not the sentence about "strategic acquisitions"
    assert drafts.build_evidence(ev, "deal_type", "Acquisition", lambda u: "Insurity continues its strategic acquisitions.")[0]["quote"] == ""
    funding = m.normalize_ai_event(ai_ev("Jun 29, 2016", "Investment", [cp("Insurity", 17, "Target"), cp("General Atlantic", 24, "Investor (minority)")]))
    funding["self_names"] = ["Insurity"]
    assert drafts.build_evidence(funding, "deal_type", "Investment", lambda u: "Insurity announced a strategic growth investment from General Atlantic. It raised funding.")[0]["quote"]  # no other side: the company's name is enough


def test_the_readers_header_is_stripped_and_its_published_time_kept(monkeypatch):
    raw = ("Title: Company News Roundup: Week of July 18, 2016 URL Source: https://x.example.com/a Published Time: 2016-07-18 11:49:00.000 "
           "Markdown Content: **Insurity acquires Tropics Software Technologies** Insurity has purchased Tropics.")
    monkeypatch.setattr(page, "_page_text", lambda url: raw)
    monkeypatch.setattr(page, "meta_date", lambda url: "")
    out = page.fetch_text("https://x.example.com/a")
    assert out.startswith("Published: 2016-07-18 (page metadata). **Insurity acquires Tropics") and "URL Source" not in out


# ── Insurity review: digest dates, primary release first, release header date, parties on the page ──

from api.ce_check import refine  # noqa: E402


def test_a_digest_or_news_page_metadata_date_never_confirms_the_deal_date_but_a_company_release_header_can():
    def entry(url, quote):
        e = {"field": "announcement_date", "source_url": url, "quote": quote}
        f = {"finding_type": "missing_event", "payload": {}, "evidence": [e]}
        db = m.normalize_db_event(db_ev(1, "2023-03-01", "Acquisition", ACME))
        verify.verify_findings([f], {"id": 5426, "name": "Octus"}, [db], judge=lambda c, q, u: {"verdict": "SUPPORTED", "reason": "ok"}, company_url=OCTUS_URL)
        return e

    digest = entry("https://thinkadvisor.com/2016/07/18/company-news-roundup-week-of-july-18-2016/", "Insurity acquires Tropics. Week of July 18, 2016")
    assert digest["verdict"] == "NOT_SUPPORTED" and "weekly digest" in digest["reason"]
    meta = entry("https://news.example.com/a", "Published: 2016-07-18 (page metadata).")
    assert meta["verdict"] == "NOT_SUPPORTED"
    assert entry("https://octus.com/press/a", "Published: 2016-06-13 (page metadata).")["verdict"] == "SUPPORTED"  # its own release: the judge decides
    assert entry("https://news.example.com/a", "Octus announced on June 13, 2016 the acquisition.")["verdict"] == "SUPPORTED"  # a sentence with the day


def test_header_date_of_a_release_and_the_date_variants():
    assert refine.header_date("Hartford, CT – June 25, 2020 – Insurity announced it has completed the acquisition.")[0] == _date(2020, 6, 25)
    assert refine.header_date("Published: 2016-06-13 (page metadata). NEW YORK, Sept. 16, 2019 /PRNewswire/ -- Datassential")[0] == _date(2019, 9, 16)
    assert refine.header_date("13 June 2016 Insurity acquires Tropics")[0] == _date(2016, 6, 13)
    assert refine.header_date("In September 2019 Spectrum invested.")[0] is None  # month only: no day
    assert refine.header_date("")[0] is None


def test_parties_must_be_on_the_page_duplicates_merge_and_existing_shareholders_are_not_investors():
    ev = m.normalize_ai_event(ai_ev("Jun 29, 2016", "Investment", [
        cp("Insurity", 17, "Target"), cp("General Atlantic", 33, "Investor (minority)"), cp("General Atlantic", 24, "Investor (unknown size)"),
        cp("Genstar Capital", 24, "Investor (unknown size)"), cp("TA Associates", 24, "Investor (unknown size)"),
        cp("Ares Capital Corporation BDC", 24, "Investor (unknown size)"), cp("LexisNexis Group", 24, "Investor (unknown size)")]))
    page_text = ("NEW YORK, June 29, 2016 /PRNewswire/ -- Insurity announced that General Atlantic has made a strategic growth investment. "
                 "General Atlantic joins TA Associates and Genstar Capital as an investor in Insurity.")
    refine.filter_parties(ev, page_text)
    assert [(c["name"], c["type"]) for c in ev["counterparties"]] == [("Insurity", "Target"), ("General Atlantic", "Investor (minority)")]
    why = {d["name"]: d["reason"] for d in ev["_dropped_parties"]}
    assert why["Genstar Capital"].startswith("existing shareholder") and why["TA Associates"].startswith("existing shareholder")
    assert why["Ares Capital Corporation BDC"] == "not on the source page" and why["LexisNexis Group"] == "not on the source page"
    assert any(d["reason"] == "duplicate of a more exact role" or d["reason"] == "duplicate" for d in ev["_dropped_parties"])
    sides = m.normalize_ai_event(ai_ev("Jun 29, 2016", "Acquisition", [cp("Insurity", 18, "Acquirer"), cp("DEFG", 17, "Target"), cp("Some Fund", 24, "Investor")]))
    refine.filter_parties(sides, "Insurity acquired Distributed Energy Financial Group.")
    assert [c["name"] for c in sides["counterparties"]] == ["Insurity", "DEFG"]  # a target the page writes another way stays
    unread = m.normalize_ai_event(ai_ev("Jun 29, 2016", "Investment", [cp("Insurity", 17, "Target"), cp("Some Fund", 24, "Investor")]))
    refine.filter_parties(unread, "")
    assert len(unread["counterparties"]) == 2  # a page that could not be read removes nothing


def test_a_deal_found_in_a_digest_is_looked_up_again_in_the_primary_release_and_its_header_date_wins():
    ai = m.normalize_ai_event(ai_ev("Jul 18, 2016", "Acquisition", [cp("Insurity", 18, "Acquirer"), cp("Tropics Software Technologies", 17, "Target")],
                                    **{"Source URL": "https://thinkadvisor.com/2016/07/18/company-news-roundup-week-of-july-18-2016/"}))
    ai["self_names"] = ["Insurity"]
    pages = {"https://thinkadvisor.com/2016/07/18/company-news-roundup-week-of-july-18-2016/": "Insurity acquires Tropics Software Technologies. Week of July 18, 2016.",
             "https://businesswire.com/news/home/20160613005225/en/Insurity-Acquires-Tropics": "SALEM, June 13, 2016 -- Insurity announced it has acquired Tropics Software Technologies."}
    seen = []
    company = {"id": 2177, "name": "Insurity", "aliases": []}
    src, evidence, d = refine.refine_missing(ai, company, "https://insurity.com", ai["source_url"], [], m.parse_date("Jul 18, 2016")[0],
                                             search=lambda q: seen.append(q) or ["https://businesswire.com/news/home/20160613005225/en/Insurity-Acquires-Tropics"],
                                             fetch_text=lambda u: pages.get(u, ""), stats={})
    assert src.startswith("https://businesswire.com") and d == _date(2016, 6, 13) and ai["announcement_date"] == _date(2016, 6, 13)
    assert any("Tropics" in q for q in seen)
    assert {e["field"] for e in evidence} == {"deal_type", "announcement_date"} and all(e["quote"] for e in evidence)
    again = refine.refine_missing(ai, company, "https://insurity.com", src, evidence, d, search=lambda q: 1 / 0, fetch_text=lambda u: pages.get(u, ""), stats={})
    assert again[0] == src  # already a wire release: no search, no change


def test_a_missing_date_comes_from_the_release_header_of_a_company_release():
    ai = m.normalize_ai_event(ai_ev("", "Acquisition", [cp("Insurity", 18, "Acquirer"), cp("Epic-Premier", 17, "Target")],
                                    **{"Source URL": "https://insurity.com/press-release/epic", "Closed Date": "Jun 22, 2020"}))
    ai["self_names"] = ["Insurity"]
    text = "Hartford, CT – June 25, 2020 – Insurity announced it has completed the acquisition of Epic-Premier."
    company = {"id": 2177, "name": "Insurity", "aliases": []}
    src, evidence, d = refine.refine_missing(ai, company, "https://insurity.com", ai["source_url"], [], None, search=lambda q: [], fetch_text=lambda u: text, stats={})
    assert d == _date(2020, 6, 25) and ai["announcement_date"] == _date(2020, 6, 25)
    assert next(e for e in evidence if e["field"] == "announcement_date")["quote"]


def test_deal_aggregator_pages_are_blocked_sources():
    for url in ("https://multiples.vc/private-comps/exiger", "https://parsers.vc/startup/exiger", "https://www.wellfound.com/company/x"):
        assert sources.source_tier(url) == "blocked", url


def test_the_same_deal_found_twice_in_a_run_keeps_the_better_supported_copy():
    from api.ce_check.service import _merge_same_deals
    INS = {"id": 2177, "name": "Insurity", "aliases": []}

    def pay(target, date):
        return {"deal_type": "Acquisition", "announcement_date": date, "description": f"Insurity acquired {target}",
                "counterparties": [{"name": "Insurity", "source_type": "Acquirer", "company_id": 2177}, {"name": target, "source_type": "Target"}]}

    firm = lambda f: {"field": f, "verdict": "SUPPORTED", "quote": "q"}  # noqa: E731
    weak = lambda f: {"field": f, "verdict": "UNSURE", "quote": ""}  # noqa: E731
    a = {"finding_type": "missing_event", "confidence": "medium", "payload": pay("Epic-Premier", "2020-06-25"), "evidence": [firm("deal_type"), firm("announcement_date")]}
    b = {"finding_type": "missing_event", "confidence": "medium", "payload": pay("Epic-Premier Insurance Solutions", "2020-07-10"), "evidence": [firm("deal_type"), weak("announcement_date")]}
    other = {"finding_type": "missing_event", "confidence": "medium", "payload": pay("Tropics Software Technologies", "2016-06-13"), "evidence": [firm("deal_type")]}
    issue = {"finding_type": "data_issue", "issue_type": "inconsistency", "evidence": []}
    meta = {}
    out = _merge_same_deals([b, a, other, issue], INS, meta)
    assert out == [a, other, issue] or sorted(map(id, out)) == sorted(map(id, [a, other, issue]))
    assert b not in out and meta["merged_same_deal_after_verify"] == 1


# ── Exiger review: no unconfirmed value, no pairing of a 2018 equity round with a 2021 debt facility ──

def test_an_equity_round_and_a_debt_facility_three_years_apart_are_two_deals_even_with_close_amounts():
    EX = {"id": 4359, "name": "Exiger", "aliases": []}
    db = m.normalize_db_event(db_ev(4884, "2021-11-09", "Debt financing", [cp("Exiger", 17, "Target"), cp("Monroe Capital", 35, "Debt Provider")],
                                    description="Exiger receives $70m growth facility from Monroe Capital", investment_data={"investment_amount_m": 70}))
    web = m.normalize_ai_event({"Event (short)": "Exiger secures $80M through Series A minority capital investment", "Description": "Exiger secures $80M Series A",
                                "Announcement Date": "2018-05-01", "Deal Type": "Investment", "Source URL": "https://x.example.com/a", "advisors": [],
                                "counterparties": [cp("Exiger", 17, "Target"), cp("Carrick Capital Partners", 24, "Investor (minority)")]})
    res = m.find_match(web, [db], EX)
    assert res["status"] == "missing"  # the 2018 round is a new event, not a source for the 2021 record


def test_people_advisers_and_amounts_come_only_from_an_event_that_matched_the_record():
    db = [db_ev(4884, "2021-11-09", "Investment", [cp("Octus", 17, "Target"), cp("Fund", 24, "Investor")])]
    far = ai_ev("Mar 01, 2018", "Investment", [cp("Octus", 17, "Target", people=[{"name": "Jane Doe", "title": "CEO"}]), cp("Other Fund", 24, "Investor")],
                **{"Source URL": "https://x.example.com/2018"})
    deps = Deps(lambda cid: {"Company": {"name": "Octus"}}, lambda cid: db, lambda n, k, v: [far], lambda n: None,
                lambda u: "Octus CEO Jane Doe announced the round on March 1, 2018.", lambda e: None, judge=lambda c, q, u: {"verdict": "SUPPORTED", "reason": "ok"},
                csuite=_csuite)
    out = run_check(CheckRequest(company_id=5426, company_name="Octus", options={"find_missing": False}), deps)
    assert [f for f in out["findings"] if f.get("field") == "key_people"] == []  # a 2018 article is no source for the 2021 record


def test_a_rewriting_site_is_no_source():
    assert sources.source_tier("https://www.startupcityapac.com/news/exiger-llc-secures-80m.html") == "blocked"


# ---------------------------------------------------------------- full enrich
def _fe_payload(**kw):
    p = {"description": "Acme raises Series B", "long_description": "", "announcement_date": "2024-03-05", "closed_date": "",
         "deal_type": "Investment", "deal_status": "", "source_url": "https://acme.com/news/series-b", "uncertain_fields": [],
         "amount": {"value": None, "currency": None, "funding_stage": None},
         "counterparties": [{"name": "Beta Capital", "type": "Investor", "type_id": 19, "company_id": 7, "key_people": []}], "advisors": []}
    p.update(kw)
    return p


def test_full_enrich_adds_amount_only_if_on_page():
    from api.ce_check import full_enrich as fe
    page = "Acme today announced a $25 million Series B led by Beta Capital."
    enrich = lambda url, ev: {"enriched_event": {"long_description": "x" * 150, "investment_amount_m": 25, "funding_stage": "Series B"}}  # noqa: E731
    out = fe.full_enrich(_fe_payload(), {"id": 1, "name": "Acme"}, smart_enrich=enrich, fetch_text=lambda u: page)
    assert out["card"]["amount"]["value"] == 25 and out["card"]["amount"]["funding_stage"] == "Series B"
    assert out["event"]["investment_data"]["investment_amount_m"] == 25
    assert {a["field"] for a in out["additions"]} >= {"long_description", "amount", "funding_stage"}
    out = fe.full_enrich(_fe_payload(), {"id": 1, "name": "Acme"}, smart_enrich=enrich, fetch_text=lambda u: "Acme raised money.")
    assert out["card"]["amount"]["value"] is None and any("not on the source page" in w for w in out["warnings"])


def test_full_enrich_failure_keeps_checker_card():
    from api.ce_check import full_enrich as fe

    def boom(url, ev):
        raise RuntimeError("down")
    out = fe.full_enrich(_fe_payload(), {"id": 1, "name": "Acme"}, smart_enrich=boom, fetch_text=lambda u: "")
    assert out["card"]["description"] == "Acme raises Series B" and any("failed" in w for w in out["warnings"])
    assert out["counterparties"][0]["counterparty_type_id"] == 19


def test_full_enrich_never_adds_investor_to_acquisition():
    from api.ce_check import full_enrich as fe
    pay = _fe_payload(deal_type="Acquisition", counterparties=[{"name": "Buyer Inc", "type": "Acquirer", "type_id": 18, "company_id": 5, "key_people": []}])
    enrich = lambda url, ev: {"enriched_event": {"counterparties": [{"company_name": "Backer Fund", "type": "Investor"}]}}  # noqa: E731
    out = fe.full_enrich(pay, {"id": 1, "name": "Acme"}, smart_enrich=enrich, fetch_text=lambda u: "Buyer Inc acquires Acme. Backer Fund backs Buyer.")
    assert [c["name"] for c in out["card"]["counterparties"]] == ["Buyer Inc"]
    assert fe.routing("Acquisition") == "deal_terms_data" and fe.routing("Investment") == "investment_data"


def test_merge_meta_adds_numbers_and_joins_lists():
    from api.ce_check.service import _merge_meta
    meta = {"matched": 2, "dropped": [1], "skipped_already_stored": 1}
    _merge_meta(meta, {"dropped": [2], "skipped_already_stored": 2}, {"missing_kept": 3, "skipped_already_stored": 1})
    assert meta == {"matched": 2, "dropped": [1, 2], "skipped_already_stored": 4, "missing_kept": 3}


def test_limited_caps_calls_at_once_across_threads():
    import threading, time
    from concurrent.futures import ThreadPoolExecutor
    from ce_check_batch import limited
    live, peak, lock = [0], [0], threading.Lock()

    def slow(x):
        with lock:
            live[0] += 1
            peak[0] = max(peak[0], live[0])
        time.sleep(0.02)
        with lock:
            live[0] -= 1
        return x

    fn = limited(slow, threading.Semaphore(3))
    with ThreadPoolExecutor(12) as pool:
        assert sorted(pool.map(fn, range(12))) == list(range(12))
    assert peak[0] <= 3


def test_cached_fetches_a_url_once_for_threads_asking_together():
    import threading, time
    from concurrent.futures import ThreadPoolExecutor
    from api.ce_check.service import _cached
    calls = []

    def fetch(url):
        calls.append(url)
        time.sleep(0.05)
        return "text"

    cached = _cached(fetch)
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(cached, ["u"] * 8))
    assert calls == ["u"]


def test_reader_header_with_empty_published_time_does_not_crash():
    from api.ce_check import page
    text, date = page._strip_reader_header("Title: x\nURL Source: y\nPublished Time: \nMarkdown Content:\nBody here")
    assert text == "Body here" and date == ""


def test_company_findings_answer_is_flattened_to_one_list():
    from api.ce_check.xano import flatten_company_findings
    data = {"missing_events": [{"id": 1, "finding_type": "missing_event"}, {"id": 2}],
            "data_issues": [{"id": 3, "finding_type": "data_issue"}, {"id": 1}], "other": [{"id": 4}]}
    assert [f["id"] for f in flatten_company_findings(data)] == [1, 2, 3, 4]
    assert flatten_company_findings({}) == []


# ── bugs found in the first real review (Experian, 20 Nov) ─────────────────

def test_a_role_is_not_a_person():
    assert not m.plausible_person("Tapad CEO") and not m.plausible_person("Chief Executive Officer")
    assert not m.plausible_person("Cassin")
    assert m.plausible_person("Brian Cassin") and m.plausible_person("Adhil Shetty")


def test_payload_never_creates_a_person_from_a_role():
    ev = m.normalize_ai_event(ai_ev("May 12, 2023", "Acquisition", [
        cp("Acme Inc", 17, "Target", people=[{"name": "Acme CEO", "title": "Chief Executive Officer"}, {"name": "Jane Doe", "title": "CEO"}]),
        cp("Octus", 18, "Acquirer")]))
    pay = drafts.build_payload(ev, resolve_company=lambda n: None, known_people=[], company=CO)
    target = next(c for c in pay["counterparties"] if c["name"] == "Acme Inc")
    assert [p["name"] for p in target["key_people"]] == ["Jane Doe"]


def test_funding_stage_is_a_real_stage():
    words = "C88 has closed its Series C round on $28m, led by Experian"
    assert drafts.settle_stage("closed", words) == "Series C"
    assert drafts.settle_stage("closed", "the round has closed") is None
    assert drafts.settle_stage("Series B", "raised a Series B round") == "Series B"


def test_year_only_date_is_approximate_and_doubtful():
    ev = m.normalize_ai_event(ai_ev("2020-01-01", "Investment", ACME))
    assert ev["announcement_approx"] is True
    pay = drafts.build_payload(ev, resolve_company=lambda n: None, known_people=[], company=CO)
    assert pay["announcement_date_approximate"] is True
    assert "announcement_date" in drafts.doubtful_fields(ev, [])
    assert m.normalize_ai_event(ai_ev("2020-03-04", "Investment", ACME))["announcement_approx"] is False


def test_announced_deal_has_no_closed_date():
    ann = m.parse_date("2017-04-03")[0]
    assert drafts.settle_closing(ann, ann, "Announced", "divestment", "")[0] is None
    assert drafts.settle_closing(ann, m.parse_date("2017-06-01")[0], "Completed", "divestment", "")[0] == m.parse_date("2017-06-01")[0]


def test_one_company_is_listed_once_with_its_deal_role():
    ev = m.normalize_ai_event(ai_ev("May 12, 2023", "Divestment", [
        cp("Experian", 30, "Divestor", 5426), cp("Vector Capital", 18, "Acquirer"), cp("Vector Capital", 24, "Investor (unknown size)")]))
    pay = drafts.build_payload(ev, resolve_company=lambda n: None, known_people=[], company=CO)
    assert [c["name"] for c in pay["counterparties"]].count("Vector Capital") == 1
    assert next(c for c in pay["counterparties"] if c["name"] == "Vector Capital")["source_type"] == "Acquirer"
    assert any(d["name"] == "Vector Capital" for d in pay["dropped_parties"])


def test_a_date_from_another_round_is_no_correction():
    db = norm(db_ev(2784, "2025-10-13", "Investment", [cp("Resistant AI", 17, "Target"), cp("Index Ventures", 24, "Investor")],
                    description="Resistant AI raises $25m in series B funding", title="Resistant AI raises $25m in series B funding"))
    ai = m.normalize_ai_event(ai_ev("2025-07-22", "Investment", [cp("Resistant AI", 17, "Target"), cp("Octus", 24, "Investor")],
                                    **{"Event (short)": "Octus makes strategic investment in Resistant AI"}))
    out = datafix.check_wrong_data(5426, db, ai, {"status": "matched", "reason": "date"}, CO,
                                   lambda *_: [{"field": "announcement_date", "source_url": SRC, "quote": "22 July 2025"}])
    assert out["findings"] == [] and "another round" in out["dropped"][0]["reason"]
    same = m.normalize_ai_event(ai_ev("2025-07-22", "Investment", [cp("Resistant AI", 17, "Target")],
                                      **{"Event (short)": "Resistant AI raises $25m in series B funding"}))
    out = datafix.check_wrong_data(5426, db, same, {"status": "matched", "reason": "date"}, CO,
                                   lambda *_: [{"field": "announcement_date", "source_url": SRC, "quote": "22 July 2025"}])
    assert [f["field"] for f in out["findings"]] == ["announcement_date"]


def test_headline_is_short_and_a_partnership_checks_every_side():
    cps = [{"name": "Tango", "type": "Target", "type_id": None}]
    assert drafts.headline("investment", cps, 14, "USD", "Series A") == "Tango raises $14m in Series A round"
    assert drafts.headline("investment", cps, 0.5, "USD", None) == "Tango raises $500k"
    assert drafts.headline("investment", [], None, None, None) == ""
    keep, integ, stats, asked = _split([_partnership("PitchBook")], {"PitchBook": "da"})
    f = _partnership("PitchBook")
    f["payload"]["counterparties"].append({"name": "Zapier", "type": "Partner", "type_id": None, "company_id": None})
    keep, integ, stats, asked = _split([f], {"PitchBook": "da", "Zapier": "not_da"})
    assert keep == [] and integ and integ[0]["counterparty"] == "Zapier"


# ── dataset import ─────────────────────────────────────────────────────────

def _fake_fetch(html, robots="User-Agent: *\nAllow: /\n"):
    def fetch(url):
        return (robots.encode(), "text/plain") if url.endswith("robots.txt") else (html.encode() if isinstance(html, str) else html, "text/html")
    return fetch


def test_dataset_import_reads_records_embedded_in_a_page_and_checks_the_stated_total():
    from api.dataset_import import pipeline
    rows = [{"slug": f"s{i}.com", "name": f"S{i}", "regions": ["US", "UK"], "meta": {"tier": "A1"}} for i in range(5)]
    import json as _j
    chunk = _j.dumps(_j.dumps(rows))
    html = f"<html><body><p>5 suppliers</p><script>self.__next_f.push([1,{chunk}])</script></body></html>"
    res = pipeline.import_dataset("https://x.test/idx", fetch=_fake_fetch(html), browser=None)
    assert res["status"] == "ok" and res["tier"] == "embedded" and res["row_count"] == 5 and res["expected"] == 5
    assert res["rows"][0]["regions"] == "US; UK" and res["rows"][0]["meta.tier"] == "A1"
    short = html.replace("5 suppliers", "50 suppliers")  # the page promises more than it holds
    res = pipeline.import_dataset("https://x.test/idx", fetch=_fake_fetch(short), browser=None)
    assert res["status"] == "needs_help" and "incomplete" in res["attempts"]["embedded"]


def test_dataset_import_reads_a_csv_link_a_table_and_says_so_when_nothing_works():
    from api.dataset_import import pipeline
    csv_url = "https://x.test/data.csv"
    res = pipeline.import_dataset(csv_url, fetch=lambda u: (b"name,site\nA,a.com\nB,b.com\n", "text/csv") if u == csv_url else (b"", ""), browser=None)
    assert res["status"] == "ok" and res["tier"] == "file" and res["row_count"] == 2
    table = "<table><tr><th>Name</th><th>Site</th></tr>" + "".join(f"<tr><td>N{i}</td><td>s{i}.com</td></tr>" for i in range(4)) + "</table>"
    res = pipeline.import_dataset("https://x.test/t", fetch=_fake_fetch(table), browser=None)
    assert res["tier"] == "table" and res["row_count"] == 4 and res["rows"][0]["Name"] == "N0"
    res = pipeline.import_dataset("https://x.test/none", fetch=_fake_fetch("<html><body>nothing here</body></html>"), browser=None)
    assert res["status"] == "needs_help" and set(res["attempts"]) >= {"file", "embedded", "table"}


def test_dataset_import_respects_robots_and_rejects_bad_links():
    from api.dataset_import import pipeline
    res = pipeline.import_dataset("https://x.test/private/list", fetch=_fake_fetch("<html></html>", "User-Agent: *\nDisallow: /private/\n"), browser=None)
    assert res["status"] == "needs_help" and "robots" in res["attempts"]
    assert pipeline.import_dataset("ftp://x", browser=None)["attempts"]["url"]


def test_notify_export_issue_tells_the_developer_and_the_requester_once_per_day():
    from unittest import mock
    from api.notify import xano_notify as n
    with mock.patch.object(n, "notify", return_value={"id": 1}) as p:
        n.report_export_issue("https://x.test/i", {"file": "none"}, job_id=3, requested_by=12)
    assert [c.args[0] for c in p.call_args_list] == [66, 12]
    assert all(c.kwargs["event_type"] == "export_issue" and c.kwargs["source"] == "hades" for c in p.call_args_list)
