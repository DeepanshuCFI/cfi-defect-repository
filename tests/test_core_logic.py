"""Unit tests for the pure decision logic (CLAUDE.md: dedup, scoring, gate).
Clustering (ST_ClusterDBSCAN) is SQL-side — verified live via `pipeline.run recompute`.

Run: python3 -m pytest tests/ -q
"""
import math
from datetime import date

from pipeline.processing.dedup import is_same_crash
from pipeline.processing.gate import publishable
from pipeline.processing.score import components, tier, total_score
from pipeline.fetch import is_content_duplicate
from pipeline.store import coerce_incident

GATE = {"extraction_confidence_min": 0.7, "geocode_confidence_min": 0.6,
        "require_infra_implicated": True}
CFG = {"casualty_weights": {"fatality": 5, "grievous_injury": 2, "minor_injury": 1},
       "recency_half_life_days": 90}
WEIGHTS = {"w1_fatalities_weighted": 0.30, "w2_crash_frequency": 0.25, "w3_recency": 0.15,
           "w4_vulnerable_user_share": 0.15, "w5_defect_severity": 0.10,
           "w6_evidence_strength": 0.05}
TIERS = {"critical": 75, "high": 50, "medium": 25, "watch": 0}


# ---------------------------------------------------------------- budget split
from pipeline.llmcost import extraction_share  # noqa: E402


def test_extraction_share_scales_with_adjudication_demand():
    b = 1.95
    # light day (measured 19-20 Jul: ~20 pending) -> extraction gets most of the budget
    light = extraction_share(20 + 30, b)
    # heavy backlog -> reserve grows, but never past the cap
    heavy = extraction_share(500, b)
    assert light > heavy
    assert 0.5 <= light <= 0.85
    assert math.isclose(heavy, 0.5)          # cap: adjudication never takes >50%


def test_extraction_share_floor_protects_adjudication():
    # zero pending must still reserve the floor — new incidents this run need review
    assert math.isclose(extraction_share(0, 1.95), 0.85)


def test_extraction_share_survives_zero_budget():
    assert extraction_share(10, 0) == 0.5


# ---------------------------------------------------------------- geocode vocabulary
# DB CHECK constraint pins geocode_method to this list (migrations/001, 012).
ALLOWED_GEOCODE_METHODS = {"coords_in_text", "landmark_district", "road_city",
                           "city_centroid", "district_centroid", "manual"}


def test_geocode_method_always_in_controlled_vocabulary(monkeypatch):
    """Regression: suffixed methods ('landmark_district_unanchored') violated the DB
    CHECK constraint and would have failed every geocode UPDATE."""
    from pipeline.processing import geocode as gc
    for state, span in (("", 0.5), ("Odisha", 0.5), ("Uttar Pradesh", 47.0)):
        for ftype in ("locality", "street"):
            monkeypatch.setattr(gc, "_resolve", lambda q, s=state, sp=span, ft=ftype: {
                "lat": 27.5, "lon": 78.05, "state": s, "district": "Hathras",
                "display": "x", "span_km": sp, "name": "Bisawar", "ftype": ft})
            for kwargs in ({}, {"admin_state": "Uttar Pradesh", "admin_district": "Hathras"}):
                g = gc.geocode("Bisawar road", **kwargs)
                if g["geocode_method"] is not None:
                    assert g["geocode_method"] in ALLOWED_GEOCODE_METHODS, g["geocode_method"]
                assert g["geocode_qualifier"] in (None, "unanchored", "stateless_hit",
                                                  "districtless_hit", "wide_area")
                assert g["geocode_precision"] in (None, *gc.placematch.PRECISIONS)


# ---------------------------------------------------------------- geocode anchoring
def test_unanchored_geocode_capped_below_publish_bar(monkeypatch):
    """#276 (2026-07-18): 'near Bisawar village, Vidhipur road,' with NO state geocoded
    to Odisha at 0.80 and published — a Hathras (UP) crash. With no state/district the
    state guard cannot run, so confidence must be capped below the 0.6 gate."""
    from pipeline.processing import geocode as gc
    monkeypatch.setattr(gc, "_resolve", lambda q: {
        "lat": 20.69553, "lon": 86.162129, "state": "Odisha", "display": "Bisawar, Odisha",
        "name": "Bisawar", "ftype": "locality"})
    g = gc.geocode("near Bisawar village, Vidhipur road, ")
    assert g["lat"] is not None
    assert g["geocode_confidence"] <= gc.UNANCHORED_MAX_CONF < 0.6   # -> review, not public
    assert g["geocode_qualifier"] == "unanchored"


def test_anchored_geocode_keeps_full_confidence(monkeypatch):
    from pipeline.processing import geocode as gc
    monkeypatch.setattr(gc, "_resolve", lambda q: {
        "lat": 27.5, "lon": 78.05, "state": "Uttar Pradesh", "district": "Hathras",
        "display": "Bisawar, Hathras, UP", "name": "Bisawar", "ftype": "locality"})
    g = gc.geocode("near Bisawar village, Vidhipur road", admin_district="Hathras",
                   admin_state="Uttar Pradesh")
    assert g["geocode_confidence"] >= 0.6
    assert g["geocode_qualifier"] is None


def test_state_guard_still_rejects_wrong_state_when_anchored(monkeypatch):
    from pipeline.processing import geocode as gc
    monkeypatch.setattr(gc, "_resolve", lambda q: {
        "lat": 20.69553, "lon": 86.162129, "state": "Odisha", "display": "Bisawar, Odisha"})
    g = gc.geocode("near Bisawar village", admin_state="Uttar Pradesh")
    assert g["lat"] is None      # every ladder rung rejected — no wrong-state pin


def test_stateless_hit_capped(monkeypatch):
    # anchored query, but the HIT carries no state metadata: guard ran on nothing
    from pipeline.processing import geocode as gc
    monkeypatch.setattr(gc, "_resolve", lambda q: {
        "lat": 27.5, "lon": 78.05, "state": "", "display": "somewhere", "span_km": 0.5,
        "name": "Bisawar", "ftype": "locality"})
    g = gc.geocode("near Bisawar village", admin_state="Uttar Pradesh")
    assert g["geocode_confidence"] <= gc.STATELESS_HIT_MAX_CONF < 0.6
    assert g["geocode_qualifier"] == "stateless_hit"


def test_wide_area_hit_capped(monkeypatch):
    # 'Outer Ring Road, Delhi' family: a 47km way must not pin at 0.7
    from pipeline.processing import geocode as gc
    monkeypatch.setattr(gc, "_resolve", lambda q: {
        "lat": 28.55, "lon": 77.19, "state": "Delhi", "district": "South Delhi",
        "display": "Outer Ring Road", "span_km": 47.0,
        "name": "Outer Ring Road", "ftype": "street"})
    g = gc.geocode("Outer Ring Road", admin_state="Delhi", admin_district="South Delhi")
    assert g["geocode_confidence"] <= gc.WIDE_AREA_MAX_CONF < 0.6
    assert g["geocode_qualifier"] == "wide_area"


def test_dedup_without_locality_never_matches():
    # near_duplicate must fail toward KEEPING the article when unscoped (JsonlStore
    # mirrors the DBStore guard: no district & no state -> global compare forbidden)
    from pipeline.store import JsonlStore
    s = JsonlStore.__new__(JsonlStore)
    s._rows = [{"dedup_hash": "6d20e41c77ea5e12", "district": "Pilibhit", "state": "UP"}]
    assert not s.near_duplicate("6d20e41c77ea5e12", district=None, state=None)


# ---------------------------------------------------------------- site watch
from pipeline.processing.watch import name_matches  # noqa: E402


def test_watch_variant_plus_locality_matches():
    t = "तेजाजी नगर चौराहे पर तेज रफ्तार ट्रक ने बाइक सवार को टक्कर मारी, Indore में हादसा"
    assert name_matches(t, None, ["तेजाजी नगर", "Tejaji Nagar"], "Indore", "Indore")


def test_watch_generic_name_needs_locality():
    # 'Medical College Junction' exists in every city — must NOT match without
    # city/district corroboration
    t = "accident at medical college junction leaves two injured"
    assert not name_matches(t, None, ["Medical College Junction"], "Kozhikode", "Kozhikode")
    assert name_matches(t, "Kozhikode", ["Medical College Junction"], "Kozhikode", "Kozhikode")


def test_watch_no_variant_no_match():
    assert not name_matches("a crash on some road in Indore", None,
                            ["Tejaji Nagar"], "Indore", "Indore")


# ---------------------------------------------------------------- incident coercion
def test_coerce_stringly_null_casualties():
    # daily run #9 (2026-07-10) died on injuries="null" (string) hitting an int column
    inc = coerce_incident({"fatalities": "null", "injuries": "None",
                           "extraction_confidence": "null"})
    assert inc["fatalities"] == 0 and inc["injuries"] == 0
    assert inc["extraction_confidence"] == 0.0   # fails gate -> review queue, honest


def test_coerce_numeric_strings_and_real_numbers_survive():
    inc = coerce_incident({"fatalities": "3", "injuries": 2.0,
                           "extraction_confidence": "0.85"})
    assert inc["fatalities"] == 3 and inc["injuries"] == 2
    assert math.isclose(inc["extraction_confidence"], 0.85)


def test_coerce_nullish_text_fields_become_none():
    inc = coerce_incident({"road_name": "null", "admin_district": " N/A ",
                           "fatalities": 1, "injuries": 0})
    assert inc["road_name"] is None and inc["admin_district"] is None


# ---------------------------------------------------------------- content dedup (ingest)
# Real simhashes from production (2026-07-09): distinct-location defect stories that the
# old global Hamming<=6 rule wrongly collapsed. Marauri street-light (Pilibhit) sits at
# Hamming 6 from a Chittorgarh hospital story and 5 from Kota/Pratapgarh crashes.
H_MARAURI = "6d20e41c77ea5e12"      # Pilibhit street lights out on NH
H_CHITTORGARH = "6d20e49d27ea5f1a"  # unrelated hospital story, Hamming 6 from Marauri
H_KOTA = "6f20e49d67ea5f12"         # NH-27 crash, Hamming 5 from Marauri


def test_content_dup_exact_rereport():
    # genuine re-report (Hamming 0) is still a duplicate
    assert is_content_duplicate(H_MARAURI, [H_MARAURI], hamming_max=3)


def test_content_dup_tight_threshold_rejects_distinct_stories():
    # the production false-positive cluster: distinct stories at Hamming 5-6 must NOT
    # dedupe at the new threshold of 3 (old threshold of 6 wrongly collapsed them)
    assert not is_content_duplicate(H_MARAURI, [H_KOTA, H_CHITTORGARH], hamming_max=3)
    assert is_content_duplicate(H_MARAURI, [H_KOTA, H_CHITTORGARH], hamming_max=6)  # old bug


def test_content_dup_empty_hash_never_matches():
    assert not is_content_duplicate("", [H_MARAURI], hamming_max=3)
    assert not is_content_duplicate(H_MARAURI, [""], hamming_max=3)


# ---------------------------------------------------------------- dedup
def _inc(d, f=1, i=0):
    return {"crash_date": d, "fatalities": f, "injuries": i}


def test_same_crash_merges():
    assert is_same_crash(_inc(date(2026, 7, 1)), _inc(date(2026, 7, 2)), dist_m=200)


def test_different_date_never_merges():
    assert not is_same_crash(_inc(date(2026, 7, 1)), _inc(date(2026, 7, 4)), dist_m=50)


def test_far_apart_never_merges():
    assert not is_same_crash(_inc(date(2026, 7, 1)), _inc(date(2026, 7, 1)), dist_m=5000)


def test_casualty_mismatch_never_merges():
    a, b = _inc(date(2026, 7, 1), f=1), _inc(date(2026, 7, 1), f=4)
    assert not is_same_crash(a, b, dist_m=100)


def test_undated_never_merges():
    assert not is_same_crash(_inc(None), _inc(date(2026, 7, 1)), dist_m=10)


# ---------------------------------------------------------------- scoring
RAW0 = {"fatalities": 0, "injuries": 0, "inc_6mo": 0, "days_since_last": None,
        "vulnerable_share": 0.0, "max_severity": 0.0, "n_sources": 0,
        "avg_geocode_conf": 0.0}


def test_zero_hotspot_scores_zero():
    assert total_score(components(RAW0, CFG), WEIGHTS) == 0.0


def test_score_monotonic_in_fatalities():
    lo = components({**RAW0, "fatalities": 1}, CFG)
    hi = components({**RAW0, "fatalities": 5}, CFG)
    assert total_score(hi, WEIGHTS) > total_score(lo, WEIGHTS)


def test_components_bounded_0_1():
    raw = {"fatalities": 100, "injuries": 500, "inc_6mo": 50, "days_since_last": 0,
           "vulnerable_share": 1.0, "max_severity": 5.0, "n_sources": 20,
           "avg_geocode_conf": 1.0}
    comp = components(raw, CFG)
    assert all(0.0 <= v <= 1.0 for v in comp.values())
    assert total_score(comp, WEIGHTS) <= 100.0


def test_recency_decay_half_life():
    c = components({**RAW0, "days_since_last": 90}, CFG)
    assert math.isclose(c["recency"], math.exp(-1), rel_tol=1e-6)


def test_repeat_crash_hotspot_outranks_single():
    single = {**RAW0, "fatalities": 2, "inc_6mo": 1, "days_since_last": 10,
              "n_sources": 1, "avg_geocode_conf": 0.8}
    repeat = {**RAW0, "fatalities": 2, "inc_6mo": 4, "days_since_last": 10,
              "n_sources": 4, "avg_geocode_conf": 0.8}
    assert (total_score(components(repeat, CFG), WEIGHTS)
            > total_score(components(single, CFG), WEIGHTS))


def test_tiers():
    assert tier(80, TIERS) == "critical"
    assert tier(60, TIERS) == "high"
    assert tier(30, TIERS) == "medium"
    assert tier(5, TIERS) == "watch"


# ---------------------------------------------------------------- confidence gate
def test_gate_passes_good_entry():
    ok, why = publishable(0.85, 0.8, True, ["potholes_or_broken_surface"], GATE)
    assert ok and why == "gate_passed"


def test_gate_blocks_low_extraction():
    ok, why = publishable(0.5, 0.9, True, ["potholes_or_broken_surface"], GATE)
    assert not ok and why == "extraction_confidence_below_min"


def test_gate_blocks_centroid_geocode():
    ok, why = publishable(0.9, 0.4, True, ["potholes_or_broken_surface"], GATE)
    assert not ok and why == "geocode_confidence_below_min"


def test_gate_blocks_no_infra():
    ok, why = publishable(0.9, 0.9, False, [], GATE)
    assert not ok and why == "infra_not_implicated"


def test_gate_blocks_other_infrastructure_only():
    ok, why = publishable(0.9, 0.9, True, ["other_infrastructure"], GATE)
    assert not ok and why == "other_infrastructure_needs_review"


def test_reviewer_override_wins():
    ok, why = publishable(0.1, 0.1, False, [], GATE, reviewed_approved=True)
    assert ok and why == "reviewer_approved"


# ---------------------------------------------------------------- auto-review policy
from pipeline.processing.auto_review import decide  # noqa: E402


def test_autoreview_publish_needs_conf_and_geocode():
    v = {"verdict": "confirm_publish", "confidence": 0.9}
    assert decide(v, 0.7) == "auto_published"
    assert decide(v, 0.4) is None                    # geocode gate never overridden
    assert decide({"verdict": "confirm_publish", "confidence": 0.6}, 0.9) is None


def test_autoreview_reject_threshold():
    assert decide({"verdict": "confirm_reject", "confidence": 0.9}, None) == "rejected"
    assert decide({"verdict": "confirm_reject", "confidence": 0.7}, None) is None


def test_autoreview_crash_only():
    assert decide({"verdict": "crash_only_ok", "confidence": 0.8}, 0.4) == "machine_ok"
    assert decide({"verdict": "crash_only_ok", "confidence": 0.5}, 0.9) is None


def test_autoreview_needs_human_never_acts():
    assert decide({"verdict": "needs_human", "confidence": 0.99}, 0.9) is None


# ------------------------------------------------- process-queue priority (31 Jul 2026)
# The defect-first ordering must rank the WHOLE queue, not the slice already loaded.
# Regression: cmd_process sorted rows AFTER `order by id limit 1000` fetched them, so on
# 31 Jul the window held 21 of 601 defect-vocabulary articles and the other 580 were
# invisible to the budget — it spent the day on the oldest behaviour-crash tail instead.
from pipeline.store import JsonlStore  # noqa: E402

DEFECT = ["pothole", "गड्ढा"]


def _queue(*texts):
    """A JsonlStore over synthetic rows, no filesystem touched."""
    s = object.__new__(JsonlStore)
    s._rows = [{"id": i, "processing_status": "fetched", "clean_text": t}
               for i, t in enumerate(texts)]
    return s


def test_priority_reaches_past_the_window():
    # 3 filler rows then a defect row, window of 3: the defect row must still surface
    q = _queue("bike skidded", "lorry overturned", "driver dozed off", "deep pothole here")
    got = q.articles_by_status("fetched", limit=3, priority_terms=DEFECT)
    assert [a["id"] for a in got][0] == 3, "defect article outside the window was starved"


def test_priority_is_fifo_within_each_group():
    q = _queue("गड्ढा one", "speeding", "pothole two", "overtaking", "गड्ढा three")
    got = [a["id"] for a in q.articles_by_status("fetched", limit=5, priority_terms=DEFECT)]
    assert got == [0, 2, 4, 1, 3]          # defect block id-ascending, then the tail


def test_priority_terms_absent_keeps_plain_order():
    q = _queue("pothole", "speeding", "गड्ढा")
    assert [a["id"] for a in q.articles_by_status("fetched", limit=2)] == [0, 1]


def test_priority_tolerates_missing_clean_text():
    s = object.__new__(JsonlStore)
    s._rows = [{"id": 0, "processing_status": "fetched", "clean_text": None},
               {"id": 1, "processing_status": "fetched", "clean_text": "pothole"}]
    got = [a["id"] for a in s.articles_by_status("fetched", limit=2, priority_terms=DEFECT)]
    assert got == [1, 0]


# ------------------------------------------------ Google News resolver (31 Jul 2026)
# Google throttles the batchexecute decoder partway through a large run; the failure
# used to be swallowed whole, so >half of each day's collection was stored unresolved
# and never fetched or retried. Guards: repeats must never re-hit the network, a
# throttled failure must never be persisted as if it were an answer, and the breaker
# must stop the run from hammering a service already refusing it.
import sys  # noqa: E402
import types  # noqa: E402

import pytest  # noqa: E402

from pipeline.collectors import rss  # noqa: E402

GURL = "https://news.google.com/rss/articles/{}"


@pytest.fixture
def resolver(tmp_path, monkeypatch):
    """Isolated resolver: temp disk cache, stubbed decoder, zeroed counters."""
    monkeypatch.setattr(rss, "CACHE_PATH", tmp_path / "gnews.json")
    monkeypatch.setattr(rss, "_disk", None)
    rss.reset_run_state()
    calls: list[str] = []
    box = {"ok": True}

    def stub(url, interval=1):
        calls.append(url)
        if not box["ok"]:
            return {"status": False}
        return {"status": True, "decoded_url": "https://publisher.example/" + url[-4:]}

    monkeypatch.setitem(sys.modules, "googlenewsdecoder",
                        types.SimpleNamespace(gnewsdecoder=stub))
    yield rss, calls, box
    rss.reset_run_state()


def test_repeat_url_never_rehits_the_network(resolver):
    r, calls, _ = resolver
    u = GURL.format("aaaa")
    assert r.resolve_url(u)[1] is True
    r.save_cache()
    r._resolve_cache.clear()                  # simulate the next day's fresh process
    monkeypatched_disk = r._disk
    r._disk = None                            # force a reload from the temp cache file
    assert r.resolve_url(u) == (monkeypatched_disk[u], True)
    assert len(calls) == 1, "cached resolution still cost a Google round-trip"
    assert r.STATS["hit_disk"] == 1


def test_failures_are_never_persisted(resolver):
    r, _, box = resolver
    box["ok"] = False
    u = GURL.format("bbbb")
    assert r.resolve_url(u) == (u, False)
    r.save_cache()
    assert u not in r._disk, "a throttled miss was cached and would poison the entry"


def test_breaker_trips_and_then_stops_calling(resolver):
    r, calls, box = resolver
    box["ok"] = False
    for i in range(r.FAILURE_STREAK_TRIP):
        r.resolve_url(GURL.format(f"c{i:03d}"))
    assert r.throttled()
    before = len(calls)
    r.resolve_url(GURL.format("dddd"))
    assert len(calls) == before, "kept calling Google after the breaker tripped"
    assert r.STATS["skipped_throttled"] == 1


def test_success_resets_the_failure_streak(resolver):
    r, _, box = resolver
    box["ok"] = False
    for i in range(r.FAILURE_STREAK_TRIP - 1):
        r.resolve_url(GURL.format(f"e{i:03d}"))
    box["ok"] = True
    r.resolve_url(GURL.format("ffff"))
    box["ok"] = False
    for i in range(r.FAILURE_STREAK_TRIP - 1):
        r.resolve_url(GURL.format(f"g{i:03d}"))
    assert not r.throttled(), "streak should have restarted after the success"


def test_reset_breaker_gives_a_fresh_chance(resolver):
    r, _, box = resolver
    box["ok"] = False
    for i in range(r.FAILURE_STREAK_TRIP):
        r.resolve_url(GURL.format(f"h{i:03d}"))
    assert r.throttled()
    r.reset_breaker()
    assert not r.throttled()


def test_corrupt_cache_file_does_not_kill_the_run(resolver, tmp_path):
    r, _, _ = resolver
    (tmp_path / "gnews.json").write_text("{not json")
    r._disk = None
    assert r.resolve_url(GURL.format("iiii"))[1] is True


# ------------------------------------------------------- LLM backend adapter (1 Aug)
# The subscription backend has no dollar cap to stop against — it has an opaque rate
# limit that lands mid-run. The contract that makes a killed session cost nothing is:
# a usage refusal raises RateLimited, run._api_limit_hit() recognises it, the stage
# stops, and unfinished rows keep their processing_status so the next run resumes.
# A missed rate-limit match would instead look like a per-item failure and silently
# drop articles, so these guard the detection as much as the plumbing.
from pipeline import llm  # noqa: E402


def test_backend_defaults_to_api(monkeypatch):
    monkeypatch.delenv("LLM_BACKEND", raising=False)
    assert llm.backend() == "api", "importing the adapter must not switch backends"


def test_cli_env_strips_api_credentials(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-should-not-propagate")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "should-not-propagate")
    env = llm._cli_env()
    assert "ANTHROPIC_API_KEY" not in env, "child would bill the API instead of the plan"
    assert "ANTHROPIC_AUTH_TOKEN" not in env


@pytest.mark.parametrize("msg", [
    "Rate limit exceeded", "You have hit your usage limit", "429 Too Many Requests",
    "quota exhausted", "Limit reached — try again later",
])
def test_usage_refusals_are_rate_limited_not_item_failures(msg):
    assert llm._RATE_LIMIT.search(msg), f"{msg!r} would be mistaken for a bad article"


def test_ordinary_errors_are_not_mistaken_for_rate_limits():
    for msg in ["connection reset", "invalid model", "no such file"]:
        assert not llm._RATE_LIMIT.search(msg)


def test_rate_limit_stops_the_stage_and_resumes_next_run():
    """The whole resumability contract in one assertion."""
    from pipeline.run import _api_limit_hit
    assert _api_limit_hit(llm.RateLimited("usage limit")) is True
    assert _api_limit_hit(RuntimeError("connection reset")) is False


def test_json_extraction_tolerates_fences_and_preamble():
    assert llm._extract_json('```json\n{"a": 1}\n```') == {"a": 1}
    assert llm._extract_json('Sure, here it is: {"a": 2} — hope that helps') == {"a": 2}


def test_json_extraction_refuses_rather_than_guesses():
    import pytest as _p
    for bad in ["", "no object here", "{unclosed", "[1,2,3]"]:
        with _p.raises(llm.BackendError):
            llm._extract_json(bad)


def test_cli_model_override_only_applies_to_cli(monkeypatch):
    monkeypatch.setenv("LLM_CLI_MODEL", "claude-opus-5")
    monkeypatch.setenv("LLM_BACKEND", "cli")
    assert llm.model_for("relevance") == "claude-opus-5"
    monkeypatch.setenv("LLM_BACKEND", "api")
    assert llm.model_for("relevance") != "claude-opus-5"   # config wins on the API path


# ------------------------------------------------ district anchoring (1 Aug 2026)
# The 18 Jul fix anchored geocodes to STATE and stopped a Hathras crash landing in
# Odisha. It could not stop a Gopalganj crash landing in Nawada — both are Bihar.
# Measured: 'NH-531, Gopalganj, Bihar' resolved to a road in NAWADA at 0.80, past the
# 0.6 gate; three such pins from three districts clustered into one phantom hotspot,
# and 34 of 35 escalation candidates were built that way. These cases are the real
# ones from that audit.
from pipeline.processing.geocode import _district_ok  # noqa: E402


def test_confident_district_mismatch_is_rejected():
    assert _district_ok("Nawada", "Gopalganj") is False        # hotspot #377
    assert _district_ok("Purnia", "Munger") is False           # sampled 1 Aug
    assert _district_ok("Gorakhpur", "Ambedkar Nagar") is False


def test_renamed_districts_are_not_false_rejections():
    """A naive equality check would reject correct pins for every renamed district —
    1 of 3 sampled mismatches was this case, not an error."""
    assert _district_ok("Aurangabad", "Chhatrapati Sambhajinagar") is True
    assert _district_ok("Chhatrapati Sambhajinagar", "Aurangabad") is True
    assert _district_ok("Allahabad", "Prayagraj") is True
    assert _district_ok("Faizabad", "Ayodhya") is True
    assert _district_ok("Gurgaon", "Gurugram") is True


def test_district_suffix_and_case_tolerated():
    assert _district_ok("Bareilly district", "Bareilly") is True
    assert _district_ok("BAREILLY", "bareilly") is True


def test_unknown_district_never_rejects_the_article():
    """Missing on either side is handled by the confidence cap in geocode(), not by
    dropping the record — the guard is for a CONFIDENT mismatch only."""
    assert _district_ok("", "Gopalganj") is True
    assert _district_ok("Nawada", None) is True
    assert _district_ok("", None) is True


def test_ladder_skips_a_wrong_district_hit(monkeypatch):
    """The whole bug, end to end: the first ladder variant matches the right state but
    the wrong district, and must be passed over rather than published."""
    from pipeline.processing import geocode as g
    calls = []

    def fake_resolve(query):
        calls.append(query)
        if len(calls) == 1:                       # most-specific variant: wrong district
            return {"lat": 24.9192, "lon": 85.5367, "state": "Bihar",
                    "district": "Nawada", "display": "Nh20 531, Nawada", "span_km": 0.5,
                    "name": "Manjha", "ftype": "locality"}
        return {"lat": 26.4641, "lon": 84.4400, "state": "Bihar",
                "district": "Gopalganj", "display": "Manjha, Gopalganj, Bihar",
                "span_km": 0.5, "name": "Manjha", "ftype": "locality"}

    monkeypatch.setattr(g, "_resolve", fake_resolve)
    out = g.geocode("NH-531 near Manjha, Gopalganj, Bihar", road_name="NH-531",
                    admin_district="Gopalganj", admin_state="Bihar")
    assert len(calls) > 1, "stopped at the wrong-district hit instead of descending"
    assert out["lat"] == 26.4641, "published the Nawada pin"


def test_districtless_hit_is_capped_below_the_publish_bar(monkeypatch):
    """A provider that returns no district leaves the guard unable to run. Unverified
    is not verified — cap it rather than trust it at 0.80."""
    from pipeline.processing import geocode as g
    monkeypatch.setattr(g, "_resolve", lambda q: {
        "lat": 25.0, "lon": 85.0, "state": "Bihar", "district": "",
        "display": "somewhere, Bihar", "span_km": 0.5,
        "name": "Manjha", "ftype": "locality"})
    out = g.geocode("NH-531 near Manjha, Gopalganj, Bihar", road_name="NH-531",
                    admin_district="Gopalganj", admin_state="Bihar")
    assert out["geocode_confidence"] <= 0.6, "a districtless hit reached the publish bar"
    assert out["geocode_qualifier"] == "districtless_hit"


# ---------------------------------------------------- district repair: who stops voting
# The escalation flag counts every incident that CLUSTERS. cluster.py filters on
# geocode_confidence and nothing else, so machine_ok records — never public, kept on
# purpose so the >=3-in-6-months counter stays honest — vote too. The repair therefore
# has to reach records the publish gate never applied to, and the right remedy for those
# is a lower confidence, not a status change.
import importlib.util as _ilu  # noqa: E402
import pathlib as _pl  # noqa: E402

_spec = _ilu.spec_from_file_location(
    "repair_district_pins",
    _pl.Path(__file__).resolve().parent.parent / "scripts" / "repair_district_pins.py")
_repair = _ilu.module_from_spec(_spec)
_spec.loader.exec_module(_repair)


def test_published_below_gate_demotes():
    assert _repair.plan(published=True, new_conf=0.55) == "demote"


def test_published_above_gate_keeps_its_pin():
    assert _repair.plan(published=True, new_conf=0.8) == "keep"


def test_nonpublic_at_same_confidence_keeps_voting():
    """0.55 is below the 0.6 publish gate but above the 0.5 cluster floor. Demoting a
    machine_ok record here would delete frequency evidence the escalation counter needs
    — the pin is good enough to cluster on, it was only ever unfit to publish."""
    assert _repair.plan(published=False, new_conf=0.55) == "keep"


def test_nonpublic_below_cluster_floor_stops_voting():
    assert _repair.plan(published=False, new_conf=0.4) == "stop_voting"


def test_no_valid_location_never_leaves_the_record_voting():
    """A re-geocode with no district-valid hit yields no confidence at all. Whatever the
    status, the one outcome that must not happen is the old pin quietly standing."""
    assert _repair.plan(published=True, new_conf=None) == "demote"
    assert _repair.plan(published=False, new_conf=None) == "stop_voting"
    assert _repair.plan(published=False, new_conf=0) == "stop_voting"


def test_cluster_floor_matches_the_clusterer():
    """If cluster.py's threshold moves and this constant does not, the repair starts
    leaving voters behind (or silencing records that still cluster) with no test failing.
    """
    from pipeline.processing.cluster import MIN_GEOCODE_CONF
    assert _repair.CLUSTER_MIN_CONF == MIN_GEOCODE_CONF


# ------------------------------------------------- resolver canary (the breaker's blind spot)
from pipeline.run import resolver_alarm  # noqa: E402

# Verbatim stage_stats.collect.resolver from the 1 Aug 2026 scheduled run (run 35).
RUN_35 = {"ok": 1159, "failed": 27, "hit_mem": 1265, "hit_disk": 0,
          "decoded_b64": 0, "skipped_throttled": 2618}


def test_real_run_that_lost_half_its_collection_raises_the_alarm():
    """The regression this canary exists for. The old test was ok/(ok+failed) = 98% and
    stayed silent while 2,618 of 5,069 items went unresolved."""
    msg = resolver_alarm(RUN_35)
    assert msg is not None, "a run that dropped 52% of its collection reported green"
    assert "2618" in msg and "52%" in msg


def test_breaker_cannot_silence_the_alarm():
    """`failed` is capped by the breaker at ~25. Losing MORE must never read as better:
    holding failures fixed and growing the skipped pile has to keep the alarm on."""
    worse = dict(RUN_35, skipped_throttled=5000)
    assert resolver_alarm(worse) is not None


def test_healthy_warm_cache_run_is_quiet():
    """What a warm URL cache should look like: most items served from disk, few calls,
    nothing skipped. This must not page anyone."""
    assert resolver_alarm({"ok": 300, "failed": 5, "hit_mem": 1200, "hit_disk": 3500,
                           "decoded_b64": 0, "skipped_throttled": 0}) is None


def test_disk_hits_count_as_resolved_not_as_losses():
    """A cache hit IS a resolution — if hit_disk were left out of the numerator the fix
    that makes the pipeline healthy would be the thing that trips the alarm."""
    assert resolver_alarm({"ok": 0, "failed": 0, "hit_mem": 0, "hit_disk": 5000,
                           "decoded_b64": 0, "skipped_throttled": 0}) is None


def test_tiny_or_missing_samples_never_fire():
    assert resolver_alarm({"ok": 1, "failed": 40, "skipped_throttled": 0}) is None
    assert resolver_alarm(None) is None
    assert resolver_alarm({}) is None


# --------------------------------------- geocode_qualifier vocabulary vs its constraint
def _constraint_vocabulary() -> set[str]:
    """The terms the newest migration allows in incident.geocode_qualifier."""
    import re
    migs = sorted((_pl.Path(__file__).resolve().parent.parent / "migrations")
                  .glob("[0-9]*.sql"))
    latest = [m for m in migs if "geocode_qualifier_check" in m.read_text()][-1]
    body = latest.read_text()
    clause = body[body.rindex("incident_geocode_qualifier_check"):]
    return set(re.findall(r"'([a-z_]+)'", clause[:clause.index(")")]))


def test_every_qualifier_the_geocoder_writes_is_allowed_by_the_constraint():
    """The 1 Aug regression. 5db87ee added 'districtless_hit' in code with no migration;
    the column's CHECK still listed three terms, so the first provider response missing a
    district would have aborted the geocode batch — and cmd_geocode commits after the
    loop with no try/except, so the whole batch, every run, until someone noticed."""
    from pipeline.processing.geocode import QUALIFIERS
    missing = QUALIFIERS - _constraint_vocabulary()
    assert not missing, f"geocode writes {missing} but no migration allows it"


def test_declared_qualifiers_match_the_branches_that_set_them():
    """QUALIFIERS is only useful if it is the real list. Read the literals actually
    assigned to `qualifier` in the module and hold the declaration against them."""
    import re
    from pipeline.processing import geocode as g
    assigned: set[str] = set()
    for line in _pl.Path(g.__file__).read_text().splitlines():
        # any line that assigns to `qualifier`, whatever shape the expression takes
        # ('x', or `qualifier or 'y'`, or a future one) — matching the expression itself
        # would just make this test brittle in the same way the code is.
        if re.search(r"\bqualifier\s*=", line) and "QUALIFIERS" not in line:
            assigned |= set(re.findall(r'"([a-z_]+)"', line))
    assert assigned == set(g.QUALIFIERS), (
        f"declared {set(g.QUALIFIERS)} but the code assigns {assigned}")


def test_repair_scripts_qualifier_is_allowed_too():
    """The repair writes its own term when no district-valid location exists at all."""
    assert "no_district_valid_location" in _constraint_vocabulary()


# ------------------------------------------- mapbox cache outliving the code that filled it
# _mapbox caches the NORMALIZED dict, so entries freeze in the shape the code had when
# written. 'district' arrived with 5db87ee AFTER that day's run, so every entry in the CI
# cache lacks it — and a missing district reads as districtless_hit, capping good pins at
# 0.55 and making the new guard look over-strict when the cache is what is stale.
PRE_FIX_ENTRY = {"lat": 26.46, "lon": 84.44, "state": "Bihar",
                 "display": "Gopalganj, Bihar", "span_km": 1.0}          # no 'district'
# 16 Nov 2026: the shape grew again (name, ftype, ctx, alts — what the name-evidence
# guard reads). An entry without them is stale in exactly the same way.
_NAMED = {"name": "Gopalganj", "ftype": "place", "ctx": {}, "alts": []}
POST_FIX_ENTRY = dict(PRE_FIX_ENTRY, district="Gopalganj", **_NAMED)
PROVIDER_SAID_NO_DISTRICT = dict(PRE_FIX_ENTRY, district="", **_NAMED)
PRE_NAME_GUARD_ENTRY = dict(PRE_FIX_ENTRY, district="Gopalganj")     # 1 Aug – 16 Nov shape


def test_pre_fix_cache_entry_is_treated_as_a_miss():
    from pipeline.processing import geocode as g
    assert not g._mb_cache_usable(PRE_FIX_ENTRY)


def test_post_fix_entry_is_served_from_cache():
    from pipeline.processing import geocode as g
    assert g._mb_cache_usable(POST_FIX_ENTRY)


def test_an_entry_without_the_features_name_is_refetched():
    """Every entry cached before the name guard lacks name/ftype/ctx. Served as it
    is, it would be rejected by the guard for carrying no name — good pins would
    vanish because the cache is stale, not because the place is unknown."""
    from pipeline.processing import geocode as g
    assert not g._mb_cache_usable(PRE_NAME_GUARD_ENTRY)


def test_empty_district_is_a_real_answer_not_a_stale_one():
    """"district": "" means the provider genuinely returned none — the case
    districtless_hit exists for. Re-fetching it would misreport what Mapbox said."""
    from pipeline.processing import geocode as g
    assert g._mb_cache_usable(PROVIDER_SAID_NO_DISTRICT)


def test_cached_miss_stays_a_miss():
    """A cached None is a real 'Mapbox found nothing'. Invalidating it would re-buy the
    same negative every run."""
    from pipeline.processing import geocode as g
    assert g._mb_cache_usable(None)


def test_stale_entry_is_refetched_and_overwritten(monkeypatch):
    """End to end: a pre-fix entry must not be returned, and the fresh result replaces it
    so the cache heals in one run."""
    from pipeline.processing import geocode as g
    key = "mb|gopalganj, bihar"
    monkeypatch.setattr(g, "_cache", {key: dict(PRE_FIX_ENTRY)})
    monkeypatch.setattr(g, "_save_cache", lambda: None)
    monkeypatch.setattr(g, "MAPBOX_TOKEN", "test-token")

    class R:
        status_code = 200
        def json(self):
            return {"features": [{"geometry": {"coordinates": [84.44, 26.46]},
                                  "properties": {"context": {
                                      "region": {"name": "Bihar"},
                                      "district": {"name": "Gopalganj"}},
                                  "full_address": "Gopalganj, Bihar"}}]}

    monkeypatch.setattr(g.httpx, "get", lambda *a, **k: R())
    out = g._mapbox("Gopalganj, Bihar")
    assert out["district"] == "Gopalganj", "returned the stale entry instead of refetching"
    assert g._cache[key]["district"] == "Gopalganj", "stale entry was not overwritten"


def test_declared_fields_match_what_mapbox_actually_writes(monkeypatch):
    """If the normalizer gains a field and _MB_FIELDS does not, the staleness check stops
    covering it and this whole class of bug returns silently."""
    from pipeline.processing import geocode as g
    monkeypatch.setattr(g, "_cache", {})
    monkeypatch.setattr(g, "_save_cache", lambda: None)
    monkeypatch.setattr(g, "MAPBOX_TOKEN", "test-token")

    class R:
        status_code = 200
        def json(self):
            return {"features": [{"geometry": {"coordinates": [84.4, 26.4]},
                                  "bbox": [84.3, 26.3, 84.5, 26.5],
                                  "properties": {"context": {"region": {"name": "Bihar"}},
                                                 "full_address": "x"}}]}

    monkeypatch.setattr(g.httpx, "get", lambda *a, **k: R())
    written = g._mapbox("anywhere")
    assert set(written) == set(g._MB_FIELDS), (
        f"_mapbox writes {set(written)} but _MB_FIELDS declares {set(g._MB_FIELDS)}")


# --------------------------------------------- cli credential refusal must stop the run
# Run 36 (2 Aug): a revoked oauth token arrived as BackendError and was WARN'd per
# article — 887 identical 401s over 40 minutes, zero work done, run reported green.
# The classification lives in llm._cli; run._raise_if_credential_error maps it to the
# run-fatal ApiCredentialError every stage already checks for.
from pipeline import llm as _llm  # noqa: E402

# Verbatim from run 36's log.
RUN36_401 = "Failed to authenticate. API Error: 401 OAuth access token is invalid."


def _fake_cli(monkeypatch, stdout="", stderr="", returncode=1):
    class P:
        pass
    P.stdout, P.stderr, P.returncode = stdout, stderr, returncode
    monkeypatch.setattr(_llm, "cli_bin", lambda: "/fake/claude")
    monkeypatch.setattr(_llm.subprocess, "run", lambda *a, **k: P)


TOOL = {"input_schema": {"type": "object"}}


def test_cli_401_raises_credential_error_not_backend_error(monkeypatch):
    import json, pytest
    _fake_cli(monkeypatch,
              stdout=json.dumps({"is_error": True, "result": RUN36_401}))
    with pytest.raises(_llm.CredentialError):
        _llm._cli("sys", TOOL, "content", "model-x", 100)


def test_cli_401_on_stderr_with_empty_stdout_also_credential(monkeypatch):
    import pytest
    _fake_cli(monkeypatch, stdout="", stderr=RUN36_401)
    with pytest.raises(_llm.CredentialError):
        _llm._cli("sys", TOOL, "content", "model-x", 100)


def test_cli_rate_limit_still_rate_limited(monkeypatch):
    """The credential check must not swallow the usage-refusal path — RateLimited keeps
    its stop-and-resume semantics."""
    import json, pytest
    _fake_cli(monkeypatch,
              stdout=json.dumps({"is_error": True,
                                 "result": "usage limit reached, try again later"}))
    with pytest.raises(_llm.RateLimited):
        _llm._cli("sys", TOOL, "content", "model-x", 100)


def test_cli_other_error_stays_per_item(monkeypatch):
    import json, pytest
    _fake_cli(monkeypatch,
              stdout=json.dumps({"is_error": True, "result": "prompt is too long"}))
    with pytest.raises(_llm.BackendError):
        _llm._cli("sys", TOOL, "content", "model-x", 100)


def test_credential_error_is_mapped_to_run_fatal():
    """Every WARN site calls _raise_if_credential_error before logging — the mapping is
    what turns 887 warnings into one red run."""
    import pytest
    from pipeline.run import ApiCredentialError, _raise_if_credential_error
    with pytest.raises(ApiCredentialError):
        _raise_if_credential_error(_llm.CredentialError(RUN36_401))


def test_non_credential_errors_pass_through_the_mapper():
    from pipeline.run import _raise_if_credential_error
    _raise_if_credential_error(_llm.BackendError("model overloaded"))   # no raise
    _raise_if_credential_error(ValueError("unrelated"))                 # no raise


# ---------------------------------------------------------------------------
# collect_district log line — fetch-failure regression (runs 44/46, 10-11 Aug 2026)

class _CollectStore:
    def seen_url(self, url): return False
    def near_duplicate(self, *a, **kw): return False
    def insert_article(self, row): return 1


def _feed_item(url, title="feed title"):
    from pipeline.collectors.rss import FeedItem
    return FeedItem(url=url, google_url=url, title=title, published_at=None,
                    source_name="Outlet", source_domain="outlet.example",
                    query="q", language="en", resolved=True)


def _collect_args():
    import argparse
    return argparse.Namespace(lang_terms=3, days=2, max_per_query=30,
                              delay=0, no_fetch=False)


def _patch_collect_env(monkeypatch, items, fetcher):
    from pipeline import run as run_mod
    monkeypatch.setattr(run_mod.configload, "keywords", lambda: {})
    monkeypatch.setattr(run_mod.configload, "settings", lambda: {})
    monkeypatch.setattr(run_mod.configload, "outlet_tiers", lambda: {})
    monkeypatch.setattr(run_mod.rss, "build_queries",
                        lambda d, kw, max_lang_terms, season_term=None: [("q", "en")])
    monkeypatch.setattr(run_mod.rss, "collect", lambda *a, **kw: items)
    monkeypatch.setattr(run_mod, "fetch_article", fetcher)
    return run_mod


def test_collect_survives_first_fetch_failure(monkeypatch, capsys):
    """When the district's FIRST resolved item raises on fetch, the log line used to
    read the never-assigned fetch result — the UnboundLocalError killed the entire
    collect stage for the run. The item must still insert as 'new', logged under its
    feed title."""
    def _boom(url, delay_s):
        raise OSError("connection reset")
    run_mod = _patch_collect_env(monkeypatch, [_feed_item("https://outlet.example/a")], _boom)
    st = run_mod.collect_district({"state": "Bihar", "district": "Supaul"},
                                  _CollectStore(), _collect_args())
    assert st["new"] == 1 and st["errors"] == 1
    assert "feed title" in capsys.readouterr().out


def test_collect_failed_fetch_never_logs_previous_items_title(monkeypatch, capsys):
    """A failed fetch after a successful one used to print the PREVIOUS item's page
    title (f survived the loop iteration) — same root cause, cosmetic symptom."""
    from types import SimpleNamespace
    def _fetch(url, delay_s):
        if url.endswith("/b"):
            raise OSError("connection reset")
        return SimpleNamespace(blocked_by_robots=False, clean_text="body text",
                               dedup_hash=None, url=url, published_at=None,
                               title="PAGE TITLE FROM ITEM A")
    items = [_feed_item("https://outlet.example/a", title="feed title A"),
             _feed_item("https://outlet.example/b", title="feed title B")]
    run_mod = _patch_collect_env(monkeypatch, items, _fetch)
    st = run_mod.collect_district({"state": "Bihar", "district": "Supaul"},
                                  _CollectStore(), _collect_args())
    out = capsys.readouterr().out
    assert st["new"] == 2
    assert any("feed title B" in ln for ln in out.splitlines())
    assert sum("PAGE TITLE FROM ITEM A" in ln for ln in out.splitlines()) == 1


# ---------------------------------------------------------------------------
# resolver canary v2 — per-run loss demotes to a warning unless the aged backlog
# shows the recovery path (nightly Mac-IP sweep) failing (14 Aug 2026)

from pipeline.run import resolver_canary  # noqa: E402

ALARM = "Google News resolver left 2600 of 5100 feed items unresolved (51%)"


def test_resolver_canary_quiet_when_share_healthy():
    # negative control: a growing pile with a HEALTHY resolver is collection volume,
    # not a resolver failure — the canary must not claim otherwise
    assert resolver_canary(None, 25_000, 20_000) is None


def test_resolver_canary_demotes_when_backlog_shrinking():
    assert resolver_canary(ALARM, 20_000, 23_000) is None


def test_resolver_canary_fires_when_backlog_grows():
    msg = resolver_canary(ALARM, 23_000, 20_000)
    assert msg and "not keeping up" in msg and ALARM in msg


def test_resolver_canary_grace_without_history():
    assert resolver_canary(ALARM, 23_000, None) is None
    assert resolver_canary(ALARM, None, 20_000) is None


def test_resolver_canary_floor_ignores_small_piles():
    # 1,900 aged rows is under two days of arrivals — routine churn, not a failure
    assert resolver_canary(ALARM, 1_900, 100) is None


def test_expired_status_is_in_the_migrated_vocabulary():
    """The same-commit rule (migrations 012/013 lesson): code that writes a
    CHECK-constrained term must ship with the migration declaring it."""
    import pathlib
    mig = pathlib.Path(__file__).resolve().parent.parent / "migrations"
    latest = sorted(p for p in mig.glob("*.sql")
                    if "processing_status" in p.read_text())[-1]
    assert "'expired'" in latest.read_text()


# ------------------------------------- health.py <-> stage_stats shape contract
# The 21 Sep 2026 false alarm: health.extraction_alive read
# stage_stats->'process'->>'extracted', but cmd_process returned None, so cmd_daily's
# stage() recorded the string "done" — the counters had never existed in pipeline_run,
# coalesce read 0, and the alert fired every day the queue was non-empty (which it
# permanently is). Same species as the _MB_FIELDS drift test above: a reader and a
# writer of one shape must not be able to drift apart silently.
import argparse  # noqa: E402
import ast  # noqa: E402
import inspect  # noqa: E402
import re  # noqa: E402
import textwrap  # noqa: E402


def _health_stage_stats_paths():
    """(two_level, top_level) JSON paths health.py's SQL reads out of stage_stats."""
    from pipeline.processing import health
    src = inspect.getsource(health)
    two = set(re.findall(r"stage_stats->'(\w+)'->>'(\w+)'", src))
    top = set(re.findall(r"stage_stats->>'(\w+)'", src))
    return two, top


def _stats_literal_keys(fn) -> set:
    """Keys of the `stats = {...}` literal inside fn — its shape without needing a DB."""
    tree = ast.parse(textwrap.dedent(inspect.getsource(fn)))
    for node in ast.walk(tree):
        if (isinstance(node, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id == "stats" for t in node.targets)
                and isinstance(node.value, ast.Dict)):
            return {k.value for k in node.value.keys if isinstance(k, ast.Constant)}
    raise AssertionError(f"no literal `stats = {{...}}` found in {fn.__name__}")


def _run_cmd_process_on_empty_queue(monkeypatch, tmp_path) -> dict:
    """Really execute cmd_process: jsonl mode, empty queue, no DB, zero LLM calls."""
    from pipeline import configload
    from pipeline import db as db_mod
    from pipeline import run as run_mod
    from pipeline import store as store_mod

    def _no_db():
        raise RuntimeError("unit tests have no DB")

    monkeypatch.setattr(store_mod, "ROOT", tmp_path)   # JsonlStore -> tmp, never data/
    monkeypatch.setattr(db_mod, "connect", _no_db)     # reserve sizing takes its fallback
    monkeypatch.setattr(configload, "_db_available", lambda: False)  # config from files
    configload.settings.cache_clear()
    configload.keywords.cache_clear()
    try:
        return run_mod.cmd_process(argparse.Namespace(limit=5, jsonl=True))
    finally:                     # don't leak this test's cached config mode to others
        configload.settings.cache_clear()
        configload.keywords.cache_clear()


def test_cmd_process_returns_the_counters_not_none(monkeypatch, tmp_path):
    out = _run_cmd_process_on_empty_queue(monkeypatch, tmp_path)
    assert isinstance(out, dict), "cmd_process must return its stats dict"
    # stage() records `fn() or "done"` — a falsy return regresses to the string "done"
    assert out, "an empty dict is falsy and would be recorded as 'done'"
    for k in ("extracted", "extracted_light", "prefiltered", "irrelevant",
              "skipped_pure_crash", "failed", "loaded", "stopped_reason"):
        assert k in out, f"cmd_process stopped recording {k!r}"
    assert out["loaded"] == 0
    assert out["stopped_reason"] is None


def test_health_process_paths_exist_in_what_cmd_process_returns(monkeypatch, tmp_path):
    two, _ = _health_stage_stats_paths()
    keys_read = {k for stage, k in two if stage == "process"}
    assert keys_read, "regex found no ->'process'->> paths — did health.py change shape?"
    out = _run_cmd_process_on_empty_queue(monkeypatch, tmp_path)
    missing = keys_read - set(out)
    assert not missing, f"health.py reads {missing} but cmd_process does not record them"
    for k in keys_read:                       # health.py casts them with ::int
        assert isinstance(out[k], int), f"{k!r} must stay an int for health.py's ::int"


def test_health_auto_review_paths_exist_in_auto_review_stats():
    # Since 16 Nov 2026 health judges the CURRENT run's counters in Python, not the
    # previous run's through SQL paths, so the keys it reads are declared rather than
    # found by regex. The contract is the same: reader and writer of one shape.
    from pipeline.processing import health
    keys_read = set(health.AUTO_REVIEW_KEYS_READ)
    assert keys_read, "health.py declares no auto_review keys — did it change shape?"
    from pipeline.processing import auto_review as ar
    missing = keys_read - _stats_literal_keys(ar.run)
    assert not missing, f"health.py reads {missing} but auto_review.run does not count them"


def test_health_declared_process_keys_exist_in_what_cmd_process_returns(monkeypatch, tmp_path):
    from pipeline.processing import health
    out = _run_cmd_process_on_empty_queue(monkeypatch, tmp_path)
    missing = set(health.PROCESS_KEYS_READ) - set(out)
    assert not missing, f"health.py reads {missing} but cmd_process does not record them"


def test_health_paths_point_at_stages_and_keys_cmd_daily_records():
    from pipeline import run as run_mod
    two, top = _health_stage_stats_paths()
    tree = ast.parse(textwrap.dedent(inspect.getsource(run_mod.cmd_daily)))
    staged = {c.args[0].value for c in ast.walk(tree)
              if isinstance(c, ast.Call) and isinstance(c.func, ast.Name)
              and c.func.id == "stage" and c.args and isinstance(c.args[0], ast.Constant)}
    assert staged, "found no stage(...) registrations in cmd_daily"
    unknown = {s for s, _ in two} - staged
    assert not unknown, f"health.py reads stage_stats->{unknown} but cmd_daily never runs them"
    # each stage health reads must have its shape pinned by a test in this section;
    # a new one would be exactly how the "done" false alarm shipped the first time
    covered = {"process", "auto_review"}
    uncovered = {s for s, _ in two} - covered
    assert not uncovered, (f"health.py now reads stage_stats->{uncovered} — add a shape "
                           "test for it here before shipping")
    # top-level paths (llm_spend_usd) are assigned directly on cmd_daily's stats dict
    assigned = {n.slice.value for n in ast.walk(tree)
                if isinstance(n, ast.Subscript) and isinstance(n.value, ast.Name)
                and n.value.id == "stats" and isinstance(n.slice, ast.Constant)}
    missing = top - assigned
    assert not missing, f"health.py reads top-level {missing} but cmd_daily never assigns them"


# ------------------------------------------------------------- process canary
# Dead until 21 Sep 2026 for the same reason as extraction_alive: it gated on
# isinstance(p_stats, dict) and p_stats was always the string "done".
from pipeline.run import process_canary  # noqa: E402


def test_process_canary_fires_when_loaded_articles_go_unhandled():
    msg = process_canary({"loaded": 40, "extracted": 0, "extracted_light": 0,
                          "irrelevant": 0, "prefiltered": 0}, budget_stopped=False)
    assert msg and "handled 0" in msg


def test_process_canary_stays_quiet_on_an_empty_queue():
    # an empty queue is a quiet day, not a failure (extraction_alive's fetched==0 rule)
    assert process_canary({"loaded": 0, "extracted": 0, "extracted_light": 0,
                           "irrelevant": 0, "prefiltered": 0},
                          budget_stopped=False) is None


def test_process_canary_stays_quiet_when_the_budget_stopped_the_run():
    assert process_canary({"loaded": 40, "extracted": 0, "extracted_light": 0,
                           "irrelevant": 0, "prefiltered": 0},
                          budget_stopped=True) is None


def test_process_canary_stays_quiet_when_extraction_stopped_on_its_budget_share():
    # the stage records why it broke out early; a deliberate budget stop at article 0
    # (e.g. an afternoon run inheriting the morning's spend, 85% < the 0.9 line) must
    # not read as a dead extractor. Same dict without the reason still alarms.
    zero = {"loaded": 1000, "extracted": 0, "extracted_light": 0, "irrelevant": 0,
            "prefiltered": 0}
    assert process_canary({**zero, "stopped_reason": "extraction_budget"},
                          budget_stopped=False) is None
    assert process_canary({**zero, "stopped_reason": "api_monthly_limit"},
                          budget_stopped=False) is None
    assert process_canary({**zero, "stopped_reason": None}, budget_stopped=False)


def test_process_canary_stays_quiet_when_work_happened():
    assert process_canary({"loaded": 40, "extracted": 3, "extracted_light": 10,
                           "irrelevant": 5, "prefiltered": 2},
                          budget_stopped=False) is None


def test_process_canary_tolerates_the_legacy_done_string():
    # pre-fix pipeline_run rows hold "done"; the canary must not crash on them
    assert process_canary("done", budget_stopped=False) is None
    assert process_canary("FAILED", budget_stopped=False) is None
    assert process_canary(None, budget_stopped=False) is None


# ------------------------------- stranded real-URL 'new' rows (21 Sep 2026)
# cmd_collect wrote processing_status='new' alongside the RESOLVED publisher URL when a
# page fetched but yielded no clean_text. Every 'new' consumer filters FOR the Google
# redirector, so those rows had no fetch, no retry, no TTL and no health visibility:
# 4,512 leaked between 4 Jul and 21 Sep 2026 at ~72/day. These tests pin the two halves
# of the fix — collect must not mint the state, and the new queue must see it.
from datetime import datetime, timedelta, timezone  # noqa: E402
from pathlib import Path as pathlib_Path  # noqa: E402
from pipeline.store import GNEWS_HOST, GNEWS_LIKE, JsonlStore  # noqa: E402,F811

PUB = "https://www.bhaskar.com/local/bihar/patna/video/patna-crash-1387.html"


def _pile(*rows):
    """JsonlStore over (status, url, created_at) triples. The TTL calls _flush(), so
    this needs a real (throwaway) path — the rows themselves stay in memory."""
    import tempfile
    s = object.__new__(JsonlStore)
    s.path = pathlib_Path(tempfile.mkdtemp()) / "articles.jsonl"
    s._rows = [{"id": i, "processing_status": st, "url": u, "created_at": ts}
               for i, (st, u, ts) in enumerate(rows)]
    return s


def _ts(days_ago):
    return (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat()


def test_stranded_queue_sees_real_url_new_rows():
    q = _pile(("new", PUB, _ts(1)))
    assert [a["id"] for a in q.stranded_articles()] == [0]


def test_stranded_queue_ignores_google_rows():
    """Negative control: the Google backlog belongs to unresolved_articles. If this
    queue also claimed it, both stages would fight over the same rows."""
    q = _pile(("new", GURL.format("aaaa"), _ts(1)))
    assert q.stranded_articles() == []
    assert [a["id"] for a in q.unresolved_articles()] == [0]


def test_the_two_new_queues_partition_the_status():
    """Together they must cover ALL of 'new' — the leak was a gap between them."""
    q = _pile(("new", PUB, _ts(1)), ("new", GURL.format("bb"), _ts(1)),
              ("fetched", PUB + "?x", _ts(1)))
    seen = {a["id"] for a in q.stranded_articles()} | \
           {a["id"] for a in q.unresolved_articles()}
    all_new = {r["id"] for r in q._rows if r["processing_status"] == "new"}
    assert seen == all_new, "a 'new' row belongs to neither queue — that IS the bug"


def test_stranded_queue_ignores_terminal_rows():
    q = _pile(("failed", PUB, _ts(1)), ("expired", PUB + "?a", _ts(1)),
              ("near_duplicate", PUB + "?b", _ts(1)))
    assert q.stranded_articles() == []


def test_stranded_ttl_expires_only_old_real_url_rows():
    q = _pile(("new", PUB, _ts(40)),                     # old real URL -> expired
              ("new", PUB + "?a", _ts(2)),               # recent -> left for the retry
              ("new", GURL.format("cc"), _ts(40)))       # google -> the OTHER TTL's job
    assert q.expire_stale_stranded(days=30) == 1
    assert [r["processing_status"] for r in q._rows] == ["expired", "new", "new"]


def test_stranded_ttl_waits_until_the_backlog_fits_one_retry_pass():
    # 7 Oct 2026: 3,544 of 4,633 stranded rows were already past 30 days while
    # retry_stranded (newest first, 300/run) had tried none of them — a blanket TTL
    # would have expired ~1,200 recoverable articles on the first run after merge.
    from pipeline.run import RETRY_STRANDED_LIMIT, stranded_ttl_due
    assert not stranded_ttl_due(4633)
    assert not stranded_ttl_due(RETRY_STRANDED_LIMIT + 1)
    assert stranded_ttl_due(RETRY_STRANDED_LIMIT)
    assert stranded_ttl_due(0)


def test_daily_hygiene_consults_the_stranded_ttl_gate():
    # the gate only protects the backlog if cmd_daily's hygiene actually asks it, and
    # the retry stage must drain at the same limit the gate is sized to
    from pipeline import run as run_mod
    src = inspect.getsource(run_mod.cmd_daily)
    assert "stranded_ttl_due(" in src
    assert "limit=RETRY_STRANDED_LIMIT" in src


def test_stranded_count_is_separable_from_the_google_backlog():
    """health.py counted all 'new' in one bucket against a 15,000 alert, so 4,512
    stranded rows stayed invisible behind a Google pile that had drained to zero."""
    q = _pile(*([("new", GURL.format(f"g{i}"), _ts(1)) for i in range(9)]
                + [("new", PUB, _ts(1))]))
    assert q.stranded_new_count() == 1
    assert len(q.unresolved_articles()) == 9


def test_collect_retires_a_textless_fetch_instead_of_parking_it_at_new():
    """The leak itself, at its source. A fetch that came back empty must not be left
    claiming it was never fetched — 'new' under a resolved URL is unreachable."""
    import inspect
    from pipeline import run as run_mod
    src = inspect.getsource(run_mod.collect_district)
    assert 'else "failed"' in src or 'if f.clean_text else "failed"' in src, \
        "collect_district no longer retires a textless fetch terminally"
    assert 'if f.clean_text else "new"' not in src, \
        "collect_district still parks a fetched-but-textless row at 'new'"


def test_stranded_terminal_statuses_need_no_new_vocabulary():
    """'failed' and 'expired' are both already declared, so this fix widens no CHECK
    and owes no migration — the store.py same-commit rule is met by adding no term."""
    import pathlib
    mig = pathlib.Path(__file__).resolve().parent.parent / "migrations"
    latest = sorted(p for p in mig.glob("*.sql")
                    if "processing_status" in p.read_text())[-1].read_text()
    for term in ("'failed'", "'expired'"):
        assert term in latest, f"{term} is written by the stranded fix but not declared"


def test_redirector_predicate_is_not_hand_copied_again():
    """Five divergent copies of this predicate are what let the leak hide. New code
    must use the shared constant."""
    import pathlib
    root = pathlib.Path(__file__).resolve().parent.parent
    for mod in ("pipeline/store.py", "pipeline/run.py", "pipeline/processing/health.py"):
        txt = (root / mod).read_text()
        literals = txt.count('"%news.google.com%"') + txt.count("'%news.google.com%'")
        assert literals == 0, f"{mod} hand-copies the redirector pattern; use GNEWS_LIKE"
    assert GNEWS_LIKE == f"%{GNEWS_HOST}%"


# ---------------------------------------------------------------- budget day
from datetime import datetime, timedelta, timezone  # noqa: E402
from pathlib import Path  # noqa: E402

from pipeline.run import BUDGET_TZ, budget_day, prior_spend_today  # noqa: E402

_IST = timezone(timedelta(hours=5, minutes=30))


def test_budget_day_is_the_ist_calendar_day_not_utc():
    # 14 Oct 2026 postmortem: a run that started 20:06Z on 13 Oct (01:36 IST, 14 Oct)
    # was a NEW day for the self-healing guard (IST) but the SAME day for the budget
    # meter (Postgres current_date, UTC session), so it inherited the dispatch run's
    # $20.02, hit the budget stop before touching the queue, and still counted as
    # the day's success — the real morning cron then went retry-only.
    assert budget_day(datetime(2026, 10, 13, 20, 6, tzinfo=timezone.utc)) == date(2026, 10, 14)
    # before 18:30Z the two calendars agree …
    assert budget_day(datetime(2026, 10, 13, 18, 29, tzinfo=timezone.utc)) == date(2026, 10, 13)
    # … and the IST day boundary is exactly 18:30Z
    assert budget_day(datetime(2026, 10, 13, 18, 30, tzinfo=timezone.utc)) == date(2026, 10, 14)


class _Cur:
    """Fake cursor: records the SQL it is handed, returns canned rows."""
    def __init__(self, *rows):
        self.rows, self.calls = [(v,) for v in rows], []

    def execute(self, sql, params=None):
        self.calls.append((sql, params))

    def fetchall(self):
        return self.rows


def test_prior_spend_compares_started_at_on_the_same_ist_day():
    cur = _Cur(20.02)
    now = datetime(2026, 10, 13, 20, 6, tzinfo=timezone.utc)
    assert prior_spend_today(cur, run_id=131, now=now) == 20.02
    sql, params = cur.calls[0]
    assert "current_date" not in sql          # the UTC-day comparison behind the bug
    assert "at time zone" in sql               # started_at is shifted into the budget zone …
    assert date(2026, 10, 14) in params        # … and compared with the IST day
    assert BUDGET_TZ in params and 131 in params


def test_budget_day_matches_the_workflow_guards_calendar():
    # daily.yml's guard decides "did today already succeed?" in Asia/Kolkata; the
    # budget meter must count the same day or the two clocks drift apart again.
    guard = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "daily.yml"
    text = guard.read_text()
    assert "TZ=Asia/Kolkata" in text and "hours=5, minutes=30" in text
    assert BUDGET_TZ == "Asia/Kolkata"
    t = datetime(2026, 1, 1, tzinfo=timezone.utc)
    assert budget_day(t) == t.astimezone(_IST).date()


def test_prior_spend_is_the_days_running_total_not_a_sum_of_totals():
    # Every run records llm_spend_usd inclusive of the baseline it inherited, i.e.
    # the day's running total when it finished. Two earlier runs that spent 5 and
    # then 3 are recorded as 5 and 8; the third run must start from 8, not 13.
    assert prior_spend_today(_Cur(5.0, 8.0), run_id=3) == 8.0
    assert prior_spend_today(_Cur(), run_id=1) == 0.0          # first run of the day


# ------------------------------------------------- adjudication queue order
from pipeline.processing.auto_review import pending_query  # noqa: E402


def test_adjudication_queue_puts_gate_passing_rows_first():
    # 14 Oct 2026: oldest-first alone starved publishing — 2,064 older pending rows
    # sat ahead of the day's fresh candidates and only 73 of them could pass the
    # publish gate; the rest (low-confidence or missing geocodes) can only ever be
    # sent to a human. Publishable rows must be judged first, oldest first within.
    sql, params = pending_query(GATE, limit=200)
    low = " ".join(sql.lower().split())
    order = low.split("order by", 1)[1]
    assert order.index("coalesce(") < order.index("r.id")      # gate expression ranks before age
    assert "r.geom is not null" in order and "r.infra_implicated" in order
    assert "r.extraction_confidence >= %s" in order and "r.geocode_confidence >= %s" in order
    assert ") desc" in order                                    # true (publishable) sorts first …
    assert "coalesce(" in order                                 # … and a NULL confidence never does
    assert low.rstrip().endswith("limit %s")                    # LIMIT stays in SQL: no 2k-row body stream
    assert params == (0.6, 0.7, 0.6, 200)                       # location bar, then the live gate config


def test_adjudication_queue_mirrors_the_publish_gate_config():
    sql, params = pending_query({"extraction_confidence_min": 0.8, "geocode_confidence_min": 0.9,
                                 "require_infra_implicated": False}, limit=50)
    assert params == (0.6, 0.8, 0.9, 50)
    assert "infra_implicated" not in sql.lower().split("order by", 1)[1]   # gate says infra is optional


# ------------------------------------------------- geocode attempted-at marker
from pathlib import Path as _P  # noqa: E402

from pipeline.run import geocode_pending_query, geocode_rescue_query, mark_geocode_attempted  # noqa: E402


class _RecCur:
    def __init__(self): self.calls = []
    def execute(self, sql, params=None): self.calls.append((" ".join(sql.split()), params))


def test_geocode_pending_query_takes_never_tried_rows_first_newest_first():
    # 14 Oct 2026: `where geom is null limit 1000` with no order re-tried the ~3,000-row
    # hard tail the Mac passes had already failed on and located ~50/1,000 a day, while
    # fresh incidents got ~1-in-3 odds per run. Never-attempted rows go first, newest
    # first; then the least-recently attempted, so the tail is still revisited.
    sql, params = geocode_pending_query(1000)
    low = sql.lower()
    assert "where i.geom is null" in low
    order = low.split("order by", 1)[1]
    assert "geocode_attempted_at nulls first" in order
    assert order.index("geocode_attempted_at") < order.index("i.id desc")
    assert low.rstrip().endswith("limit %s") and params == (1000,)


def test_geocode_rescue_query_uses_the_same_marker():
    sql, params = geocode_rescue_query(1000)
    low = sql.lower()
    assert "geocode_confidence < 0.6" in low
    order = low.split("order by", 1)[1]
    assert "geocode_attempted_at nulls first" in order and "i.id desc" in order
    assert params == (1000,)


def test_mark_geocode_attempted_is_one_statement_or_none():
    cur = _RecCur()
    mark_geocode_attempted(cur, [5, 9, 12])
    assert len(cur.calls) == 1                                  # one round trip, not one per row
    sql, params = cur.calls[0]
    assert "geocode_attempted_at" in sql and "now()" in sql and params == ([5, 9, 12],)
    mark_geocode_attempted(cur, [])
    assert len(cur.calls) == 1                                  # nothing to mark, no query


def test_migration_adds_the_marker_column_index_and_backfill():
    sql = (_P(__file__).resolve().parents[1] / "migrations" / "015_geocode_attempted_at.sql").read_text().lower()
    assert "add column if not exists geocode_attempted_at timestamptz" in sql
    assert "create index if not exists" in sql and "where geom is null" in sql
    assert "update incident set geocode_attempted_at = now() where geom is null" in sql   # the tail counts as tried


# ------------------------------------------------- defect-term queries (16 Oct 2026)
# 3.5-month funnel: articles carrying road-defect vocabulary were 13% of the collection
# but 68% of all published pins (pin rate 48% vs 7%), and 87% of pins are casualty-free
# defect reports — yet every one of the 584 daily queries was a CRASH query. Two of the
# three primary-language slots now carry defect terms; the English starter stays.
import json as _json  # noqa: E402

from pipeline.collectors import rss as _rss  # noqa: E402

_KW = {"en": {"crash": ["road accident", "accident"], "infra_defect": ["pothole", "no signage"],
              "query_defect": ["potholes", "waterlogging"]},
       "hi": {"crash": ["सड़क दुर्घटना", "दुर्घटना", "हादसा"], "infra_defect": ["गड्ढा", "गड्ढे", "जलभराव"],
              "query_defect": ["गड्ढे", "जलभराव"]}}
_HI = {"query_name": "Bhadohi", "primary_language": "hi", "starter_query_en": '"Bhadohi" road accident'}


def test_hindi_district_gets_one_crash_and_two_defect_queries_in_four_slots():
    q = _rss.build_queries(_HI, _KW, max_lang_terms=3)
    assert q == [('"Bhadohi" road accident', "en"),
                 ('"Bhadohi" सड़क दुर्घटना', "hi"),
                 ('"Bhadohi" गड्ढे', "hi"),
                 ('"Bhadohi" जलभराव', "hi")]
    assert len(q) == 4                       # same query count as before: Google throttle profile unchanged


def test_defect_queries_fall_back_to_the_infra_defect_list():
    kw = {"hi": {"crash": ["सड़क दुर्घटना", "दुर्घटना"], "infra_defect": ["गड्ढा", "गड्ढे", "जलभराव"]}}
    q = _rss.build_queries(_HI, kw, max_lang_terms=3)
    assert [t for t, _ in q][1:] == ['"Bhadohi" सड़क दुर्घटना', '"Bhadohi" गड्ढा', '"Bhadohi" गड्ढे']


def test_english_district_gets_defect_queries_too():
    row = {"query_name": "Goa", "primary_language": "en", "starter_query_en": '"Goa" road accident'}
    q = _rss.build_queries(row, _KW, max_lang_terms=3)
    assert q == [('"Goa" road accident', "en"), ('"Goa" potholes', "en"), ('"Goa" waterlogging', "en")]


def test_query_defect_is_a_known_keyword_category_everywhere():
    # the CHECK on config_keyword.category, both loaders and the pack must agree, or the
    # CI "Sync configs to DB" step aborts on the first new term (the migration-014 lesson)
    import scripts.load_configs as lc
    from pipeline import configload
    pack = _json.load(open(configload.CONFIG_DIR / "config_keyword_pack.json"))["languages"]
    assert all(len(pack[l].get("query_defect", [])) == 2 for l in ("hi", "en", "mr")), "2 defect query terms per language"
    assert "query_defect" in lc.KEYWORD_CATEGORIES and "query_defect" in configload.KEYWORD_CATEGORIES
    mig = (configload.CONFIG_DIR.parent / "migrations" / "016_query_defect_keywords.sql").read_text()
    assert "'query_defect'" in mig and "config_keyword" in mig
# ------------------------------------------- escalation = casualty crashes, tight pins
# 16 Oct 2026 audit of the 1,770 escalation hotspots: 1,729 sat on one or two identical
# coordinates (avg 1.2 distinct points) because many stories about the same named road
# resolve to the same feature point; 948 held no defect report; wide-area features
# ('Itawa-Bareilly Highway', 'Ganga Expressway') contributed 35-86 "incidents at one
# location". The flag now counts only casualty crashes on tight (non wide-area) pins,
# and records how many distinct points stand behind it so the surface can say "road-level".
from pipeline.processing import score as _score  # noqa: E402


def test_escalation_incident_predicate_is_casualty_crash_on_a_tight_pin():
    pred = " ".join(_score.ESCALATION_INCIDENT_SQL.lower().split())
    assert "i.fatalities > 0 or i.injuries > 0" in pred        # a defect complaint is not a crash
    assert "i.geocode_qualifier is null" in pred               # wide_area / unanchored pins do not vote
    agg = " ".join(_score.HOTSPOT_AGG_SQL.lower().split())
    assert pred in agg and "interval '6 months'" in agg          # applied inside the escalation window
    assert "count(distinct st_astext(i.geom::geometry))" in agg  # distinct points recorded


def test_escalation_flag_and_precision_label():
    esc = {"min_incidents": 3, "window_months": 6}
    assert _score.escalation_flag(3, esc) is True and _score.escalation_flag(2, esc) is False
    assert _score.location_precision(3) == "point"
    assert _score.location_precision(2) == "feature" and _score.location_precision(None) == "feature"


# ------------------------------------------------- yield metrics in health (step 6)
# The 16 Oct 2026 funnel analysis had to be done by hand after 3.5 months. The two
# numbers that say whether collection is aimed at the publishable class now ride in
# the daily health check: pins per 1,000 articles (baseline 40) and the share of
# articles carrying defect vocabulary (baseline 13%, producing 68% of pins).
from pipeline.processing import health as _health  # noqa: E402


def test_yield_per_1000_is_none_without_articles_and_rounds_otherwise():
    assert _health.yield_per_1000(0, 0) is None
    assert _health.yield_per_1000(63, 1575) == 40.0
    assert _health.yield_per_1000(1, 3) == 333.3


def test_defect_vocab_pattern_is_lowercase_escaped_and_multilingual():
    kw = {"en": {"infra_defect": ["Pothole", "no signage (board)"], "crash": ["accident"]},
          "hi": {"infra_defect": ["गड्ढे"]}}
    import re as _re
    pat = _health.defect_vocab_pattern(kw)
    assert pat == "|".join(_re.escape(t) for t in ["no signage (board)", "pothole", "गड्ढे"])
    assert _re.search(pat, "A POTHOLE on NH-28", _re.I) and _re.search(pat, "सड़क पर गड्ढे")
    assert "accident" not in pat                         # crash terms are not defect vocabulary


def test_yield_floors_are_configured_defaults_and_in_the_settings_file():
    import json as _j
    from pipeline import configload
    assert _health.DEFAULTS["min_yield_per_1000_read_7d"] == 40
    assert _health.DEFAULTS["min_defect_vocab_share_7d"] == 0.08
    h = _j.load(open(configload.CONFIG_DIR / "config_settings.json"))["settings"]["health"]
    assert h["min_yield_per_1000_read_7d"] == 40 and h["min_defect_vocab_share_7d"] == 0.08
    # every threshold in the settings file is one the code reads, and agrees with it
    for key, value in h.items():
        assert _health.DEFAULTS[key] == value, f"{key} drifted between file and code"
# ------------------------------------------------- outlet blocklist (step 4, 16 Oct 2026)
# 3.5-month yield by outlet: ETV Bharat 5.0, News18 Hindi 3.5, Navbharat Times 2.7, ABP
# News 4.4, News4Nation 4.5 pins per 1,000 articles against 40 overall — 3.9% of the
# collection for 0.4% of the pins. Items from blocked domains are dropped at the feed,
# before the URL resolver round-trip and the fetch.
def test_blocked_domain_matches_host_and_subdomains_case_insensitively():
    bl = ["etvbharat.com", "hindi.news18.com"]
    assert _rss.blocked_domain("www.etvbharat.com", bl) and _rss.blocked_domain("ETVBharat.com", bl)
    assert _rss.blocked_domain("odisha.etvbharat.com", bl)
    assert _rss.blocked_domain("hindi.news18.com", bl) and not _rss.blocked_domain("www.news18.com", bl)
    assert not _rss.blocked_domain(None, bl) and not _rss.blocked_domain("bhaskar.com", bl)
    assert not _rss.blocked_domain("www.etvbharat.com", [])


def test_collect_skips_blocked_outlets_before_resolving(monkeypatch):
    xml = ('<rss><channel>'
           '<item><title>a</title><link>https://news.google.com/rss/articles/A</link>'
           '<source url="https://www.etvbharat.com">ETV Bharat</source></item>'
           '<item><title>b</title><link>https://news.google.com/rss/articles/B</link>'
           '<source url="https://www.bhaskar.com">Dainik Bhaskar</source></item>'
           '</channel></rss>')

    class _Resp:
        text, status_code = xml, 200
        def raise_for_status(self): pass
    monkeypatch.setattr(_rss.httpx, "get", lambda *a, **kw: _Resp())
    resolved = []
    monkeypatch.setattr(_rss, "resolve_url",
                        lambda gurl, client: (resolved.append(gurl) or (gurl.replace("rss/articles/", "pub/"), True)))
    before = _rss.STATS.get("blocked_outlet", 0)
    items = _rss.collect("q", "hi", skip=lambda d: _rss.blocked_domain(d, ["etvbharat.com"]))
    assert [i.source_name for i in items] == ["Dainik Bhaskar"]
    assert resolved == ["https://news.google.com/rss/articles/B"]   # the blocked item cost no resolver call
    assert _rss.STATS["blocked_outlet"] == before + 1


def test_blocklist_is_configured_with_its_evidence():
    from pipeline import configload
    ing = _json.load(open(configload.CONFIG_DIR / "config_settings.json"))["settings"]["ingestion"]
    assert set(ing["blocked_domains"]) >= {"etvbharat.com", "hindi.news18.com", "navbharattimes.indiatimes.com",
                                           "abplive.com", "news4nation.com"}
    assert "pins per 1,000" in ing["blocked_domains_note"]
# ------------------------------------------------- district cadence (step 7, 16 Oct 2026)
# Yield per district ranged from 135 to 0 pins per 1,000 articles with no clean cut-off
# (top-10 districts = 19% of pins, bottom half = 23%), so districts are not pruned but
# queried on a cadence: top third by recent yield daily, middle third every other day,
# bottom third every third day. Each class is spread across days so the daily query
# count stays even, and a district's collection window grows with its cadence so no
# story falls between two queries. Unrated (thin or new) districts run daily.
from pipeline.run import (district_cadence, district_due, district_yield_ranks,  # noqa: E402
                          DISTRICT_YIELD_SQL, CADENCE_WINDOW_DAYS)


def test_district_cadence_tiers_and_daily_default_for_unrated():
    assert district_cadence(None) == 1 and district_cadence(0.0) == 1 and district_cadence(0.32) == 1
    assert district_cadence(0.34) == 2 and district_cadence(0.66) == 2
    assert district_cadence(0.67) == 3 and district_cadence(0.99) == 3


def test_district_due_hits_exactly_once_per_cycle_and_daily_always():
    for cad in (2, 3):
        for salt in ("Uttar Pradesh/Bhadohi", "Bihar/Sheikhpura", "Rajasthan/Bundi"):
            assert sum(district_due(cad, day, salt) for day in range(739_000, 739_000 + cad)) == 1
    assert all(district_due(1, day, "anything") for day in range(5))
    # different districts in the same class land on different days (spread, not a wave)
    days = {salt: next(d for d in range(3) if district_due(3, d, salt))
            for salt in ("a/1", "a/2", "a/3", "a/4", "a/5", "a/6")}
    assert len(set(days.values())) > 1


def test_district_yield_ranks_order_by_pins_per_article_and_leave_thin_districts_unrated():
    rows = [("UP", "Bhadohi", 400, 54), ("UP", "Baghpat", 400, 3), ("BR", "Patna", 400, 20), ("RJ", "Jalore", 40, 5)]
    r = district_yield_ranks(rows, min_articles=100)
    assert r[("UP", "Bhadohi")] == 0.0
    assert abs(r[("BR", "Patna")] - 1 / 3) < 1e-9 and abs(r[("UP", "Baghpat")] - 2 / 3) < 1e-9
    assert r[("RJ", "Jalore")] is None                 # 40 articles: too thin to rate → daily
    assert district_yield_ranks([]) == {}


def test_district_yield_sql_uses_the_window_and_published_statuses():
    low = " ".join(DISTRICT_YIELD_SQL.lower().split())
    assert CADENCE_WINDOW_DAYS == 60 and f"interval '{CADENCE_WINDOW_DAYS} days'" in low
    assert "'auto_published'" in low and "'reviewed'" in low
    assert "processing_status in ('fetched', 'extracted', 'irrelevant')" in low   # articles with text only
# ------------------------------------------------- review-queue policy (step 5, 16 Oct 2026)
# 4,452 incidents sat in needs_human against 66 human actions in 3.5 months (60 by the
# owner); 2,747 of them could never publish anyway because their location sits below
# the 0.6 bar. The queue was where unpublishable rows went to die, and the adjudicator
# paid to route them there. Unresolved verdicts now go to humans only when the location
# bar is met; the rest, and any needs_human row untouched for 30 days, are 'archived' —
# a terminal, never-public status the Mapbox rescue pass can still pull back to 'auto'.
from pipeline.processing.auto_review import route_unresolved  # noqa: E402
from pipeline.run import ARCHIVE_STALE_REVIEW_SQL, REVIEW_TTL_DAYS  # noqa: E402


def test_unresolved_verdicts_go_to_humans_only_when_the_location_bar_is_met():
    assert route_unresolved(0.8) == "needs_human" and route_unresolved(0.6) == "needs_human"
    assert route_unresolved(0.55) == "archived" and route_unresolved(None) == "archived"


def test_archived_rows_stay_rescuable_and_stale_reviews_expire():
    sql, _ = geocode_rescue_query(10)
    assert "'archived'" in sql.lower()                       # the rescue pass can still pull them back
    low = " ".join(ARCHIVE_STALE_REVIEW_SQL.lower().split())
    assert REVIEW_TTL_DAYS == 30 and f"interval '{REVIEW_TTL_DAYS} days'" in low
    assert "set verification_status = 'archived'" in low and "verification_status = 'needs_human'" in low
    assert "returning id" in low                              # hygiene audit-logs every row it archives


def test_archived_is_a_known_status_and_never_public():
    root = _P(__file__).resolve().parents[1] / "migrations"
    mig = (root / "017_archived_status.sql").read_text()
    assert "'archived'" in mig and "incident_verification_status_check" in mig
    assert "'archived'" not in (root / "010_auto_publish_needs_defect.sql").read_text()   # public_incident view
    assert "'archived'" not in (root / "008_needs_human_status.sql").read_text()          # review_queue view


# ------------------------------------------- score over public evidence (launch review, 16 Oct 2026)
# The priority score and tier were computed over every record clustered at a location,
# including the two thirds that are crash-only and never publish, while the dossier
# showed only the public rows: the top-10 by score were all Critical at 94-96 with seven
# showing zero public deaths, 426 of 529 Critical hotspots showed no public deaths, and
# one hotspot showed 0 deaths publicly while its score was built on 619 hidden ones.
# Scoring inputs now come from public members only; tiers are quantiles of the public
# score distribution (Critical = top 5%, not 17%); hidden counts ride in the breakdown.
from pipeline.processing.score import (quantile_thresholds, TIER_QUANTILES, agg_params,  # noqa: E402
                                       PUBLIC_SOURCES_SQL, PUBLIC_SEVERITY_SQL)
from pipeline.processing import score as _sc  # noqa: E402


def test_quantile_thresholds_cut_the_top_shares_and_stay_monotonic():
    t = quantile_thresholds(range(1, 101))                   # scores 1..100
    assert t == {"critical": 96.0, "high": 86.0, "medium": 61.0, "watch": 0.0}
    assert t["critical"] >= t["high"] >= t["medium"] >= t["watch"]
    assert TIER_QUANTILES == {"critical": 0.05, "high": 0.15, "medium": 0.40}
    assert quantile_thresholds([]) == {"critical": 75.0, "high": 50.0, "medium": 25.0, "watch": 0.0}
    assert quantile_thresholds([50, 50, 50, 50])["critical"] == 50.0      # ties: everyone at the cut qualifies
    custom = quantile_thresholds(range(1, 101), {"critical": 0.10, "high": 0.30, "medium": 0.60})
    assert custom["critical"] == 91.0 and custom["high"] == 71.0 and custom["medium"] == 41.0


def test_scoring_inputs_come_from_public_members_only():
    low = " ".join(_sc.HOTSPOT_AGG_SQL.lower().split())
    assert "left join public_incident pi on pi.id = i.id" in low
    for col in ("sum(i.fatalities) filter (where pi.id is not null)", "sum(i.injuries) filter (where pi.id is not null)",
                "avg(i.geocode_confidence) filter (where pi.id is not null)"):
        assert col in low, col
    assert "coalesce(i.crash_date, a.published_at::date, i.created_at::date)" in low   # a report date every row has
    assert "count(i.id) filter (where pi.id is not null)" in low                            # records_public
    assert "pi.id is null" in low and "i.fatalities > 0 or i.injuries > 0" in low           # hidden casualty crashes
    assert "join public_incident" in " ".join(PUBLIC_SOURCES_SQL.lower().split())
    assert "join public_incident" in " ".join(PUBLIC_SEVERITY_SQL.lower().split())
    from datetime import date as _d
    assert len(agg_params(_d(2026, 10, 16))) == _sc.HOTSPOT_AGG_SQL.count("%s")


# ------------------------------------------------- seasonal defect query term (17 Oct 2026)
# Waterlogging reports ran 691 / 1,089 / 1,038 / 285 a month from July to October 2026
# and fade through the dry months, when unlit roads and visibility take over. The second
# defect query slot follows the season instead of asking every district for waterlogging
# in January.
from pipeline.collectors.rss import seasonal_term  # noqa: E402

_SEASON = {"monsoon_months": [6, 7, 8, 9, 10],
           "monsoon": {"hi": "जलभराव", "en": "waterlogging"},
           "dry": {"hi": "स्ट्रीट लाइट", "en": "street lights"}}


def test_seasonal_term_follows_the_month_and_language():
    assert seasonal_term(_SEASON, "hi", 8) == "जलभराव" and seasonal_term(_SEASON, "hi", 11) == "स्ट्रीट लाइट"
    assert seasonal_term(_SEASON, "en", 1) == "street lights" and seasonal_term(_SEASON, "en", 6) == "waterlogging"
    assert seasonal_term(_SEASON, "ta", 8) is None                 # no term for the language -> caller keeps its default
    assert seasonal_term(None, "hi", 8) is None and seasonal_term({}, "hi", 8) is None


def test_season_term_takes_the_second_defect_slot_only_when_given():
    q = _rss.build_queries(_HI, _KW, max_lang_terms=3, season_term="स्ट्रीट लाइट")
    assert q == [('"Bhadohi" road accident', "en"), ('"Bhadohi" सड़क दुर्घटना', "hi"),
                 ('"Bhadohi" गड्ढे', "hi"), ('"Bhadohi" स्ट्रीट लाइट', "hi")]
    assert _rss.build_queries(_HI, _KW, max_lang_terms=3)[3] == ('"Bhadohi" जलभराव', "hi")   # unchanged without it
    assert len(q) == 4


def test_seasonal_query_term_is_configured_for_every_query_language():
    from pipeline import configload
    s = _json.load(open(configload.CONFIG_DIR / "config_settings.json"))["settings"]["ingestion"]["seasonal_query_term"]
    assert s["monsoon_months"] == [6, 7, 8, 9, 10]
    for lang in ("hi", "en", "mr"):
        assert s["monsoon"][lang] and s["dry"][lang]
    assert s["monsoon"]["hi"] == "जलभराव"


# ---------------------------------------------------------------- aggregate casualty totals
# 2 Nov 2026: the live headline read "1,827 deaths on record", but 1,170 of those came
# from three rows that were period/area statistics, not crashes ("Jaipur recorded 560
# road accident deaths in 10 months", stored twice; "over 50 deaths in accidents there").
# Summaries below are real narrative_summary values from production.
from pipeline.store import looks_like_aggregate_casualties  # noqa: E402

AGGREGATE_SUMMARIES = [  # (summary, fatalities, injuries) as stored
    ("Jaipur recorded 560 road accident deaths in 10 months (Jan-Oct). Traffic police identified 16 black spots city-wide.", 560, 0),
    ("MP Sanatan Pandey wrote to Union Minister Nitin Gadkari demanding an underpass on NH-24, citing over 50 deaths in accidents there.", 50, 0),
    ("Hanumangarh-Suratgarh Road is riddled with potholes. Over 20 accidents occur monthly; past 3 years saw 16+ deaths and 132+ injuries.", 16, 132),
    ("A 4 km stretch of NH-11 in Bikaner will be widened. Over 2023-2026, 41 accidents caused 16 deaths.", 16, 41),
    ("Repeated crashes on Drumandganj hill's steep slope on NH-135 in Mirzapur killed 14 people between 28 March and 6 September.", 14, 0),
    ("In 2025, Patna district recorded 756 deaths in 4,932 road accidents (Jan 2022–Dec 2025).", 756, 0),
    ("Over nine months in Moradabad district, 176 deaths occurred in road crashes.", 176, 0),
    ("Shivani Tiraha in Jhansi has seen over 125 deaths in past 8-10 years due to frequent accidents.", 125, 0),
    ("Over two and a half months, NH-123 in Dholpur district saw 22 accidents killing 13 and injuring 24.", 13, 24),
    ("Himachal Pradesh monsoon crisis over 55 days (June 30-Aug 23) caused 224 deaths.", 224, 0),
    ("Stray cattle on Madhya Pradesh roads have caused 437 deaths in the first eight months of 2026.", 437, 614),
    ("Aggregate road safety data from Nagpur city reveals 2,556 crashes causing 1,127 deaths.", 1127, 0),
    ("Monsoon rains in Himachal Pradesh since June 30 have caused 197 deaths (81 weather-related, 116 from road accidents).", 197, 313),
    ("Jaipur Range police identified 101 accident-prone zones based on a 3-year crash survey across eight districts.", 101, 0),
    ("Article discusses Mumbai's poor pedestrian infrastructure citywide, noting missing footpaths force pedestrians onto roads.", 1100, 0),
]

SINGLE_CRASH_SUMMARIES = [
    ("A truck lost control near Sheetla Mata Temple in Gwalior and struck devotees. At least 18 people were killed and 30 others injured.", 18, 30),
    ("An out-of-control truck hit devotees at 1:30 am on October 18, 2026, killing 16 people including Motiram Prajapati (78), who died 52 hours later from injuries.", 16, 3),
    ("On 20 December 2024, a truck collided with an LPG tanker taking a U-turn on Ajmer Road, Rajasthan, killing 19 people.", 19, 0),
    ("A private sleeper bus caught fire, killing 29 passengers. The article commemorates the first anniversary of this incident.", 29, 0),
    ("A motorcycle carrying two men hit a roadside tree near Khargpur village while returning from Gyanpur. The rider died.", 1, 1),
    ("A pickup carrying 32 pilgrims was hit from behind around 1 am on the Eastern Peripheral Expressway; 13 died.", 13, 19),
    # context about the spot next to ONE real victim (scan of production, 2 Nov 2026)
    ("A car lost control on a dangerous curve near Kanwarpura village on Mega Highway, killing one occupant. Villagers say over 50 accidents have occurred here.", 1, 1),
    # an ISO date is not a year range
    ("Sanjay Shukla, a motorcycle rider, died in a road crash on the Tadighat-Bara National Highway (2026-10-14).", 1, 0),
]


def test_aggregate_casualty_summaries_are_detected():
    missed = [s for s, f, i in AGGREGATE_SUMMARIES if not looks_like_aggregate_casualties(s, f, i)]
    assert not missed, missed


def test_single_crash_summaries_are_not_flagged():
    flagged = [s for s, f, i in SINGLE_CRASH_SUMMARIES if looks_like_aggregate_casualties(s, f, i)]
    assert not flagged, flagged


def test_coerce_zeroes_casualties_on_aggregate_summary():
    s, f, i = AGGREGATE_SUMMARIES[0]
    inc = coerce_incident({"fatalities": f, "injuries": i, "narrative_summary": s})
    assert inc["fatalities"] == 0 and inc["injuries"] == 0


def test_coerce_keeps_casualties_on_single_crash():
    s, f, i = SINGLE_CRASH_SUMMARIES[0]
    inc = coerce_incident({"fatalities": f, "injuries": i, "narrative_summary": s})
    assert inc["fatalities"] == 18 and inc["injuries"] == 30


def test_coerce_without_summary_keeps_casualties():
    inc = coerce_incident({"fatalities": 2, "injuries": 1})
    assert inc["fatalities"] == 2 and inc["injuries"] == 1
