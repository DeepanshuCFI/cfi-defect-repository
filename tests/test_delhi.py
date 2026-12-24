"""Delhi, the first state collected by a search list instead of by district (Dec 2026).

Covers: the search list and its season, dated backfill slices, the 429 wait, the
geocoder's tolerance for Delhi's district names, a one-state queue with a spend cap,
config read from files for a demo, and the 13-district list.

Run: python3 -m pytest tests/ -q
"""
import argparse
import csv
import json
from datetime import date, timedelta
from pathlib import Path

import httpx
import pytest

from pipeline import run as run_mod
from pipeline.collectors import rss
from pipeline.processing import geocode as g

ROOT = Path(__file__).resolve().parent.parent
ING = json.loads((ROOT / "config" / "config_settings.json").read_text())["settings"]["ingestion"]
MONSOON = ING["seasonal_query_term"]["monsoon_months"]


def _delhi_rows():
    with open(ROOT / "config" / "config_districts_master.csv") as f:
        return [r["district"] for r in csv.DictReader(f) if r["state"] == "Delhi"]


# ------------------------------------------------------------------ config
def test_delhi_is_covered_with_the_thirteen_districts_of_december_2025():
    rows = _delhi_rows()
    assert "Delhi" in ING["daily_states"]
    assert len(rows) == len(set(rows)) == 13
    assert {"Old Delhi", "Central North Delhi", "Outer North Delhi"} <= set(rows)
    assert "Shahdara" not in rows


# ------------------------------------------------------------------ search list
def test_the_search_list_follows_the_season_and_never_repeats():
    dry, entry = rss.state_queries(ING["state_queries"], "Delhi", 12, MONSOON)
    wet, _ = rss.state_queries(ING["state_queries"], "delhi", 7, MONSOON)
    assert ('"दिल्ली" गड्ढे', "hi") in dry and ('"Delhi" potholes', "en") in dry
    assert ('"Delhi" street lights', "en") in dry and ('"Delhi" street lights', "en") not in wet
    assert ('"दिल्ली" जलभराव', "hi") in wet and ('"दिल्ली" जलभराव', "hi") not in dry
    assert len(dry) == len(set(dry)) == len(wet)
    assert {lang for _, lang in dry} == {"en", "hi"}
    assert entry["replace_district_queries"] is True


def test_a_state_without_a_list_is_untouched():
    assert rss.state_queries(ING["state_queries"], "Bihar", 12, MONSOON) == ([], {})
    assert rss.state_queries(None, "Delhi", 12) == ([], {})
    assert run_mod.state_row("Bihar", ING, 12) is None
    # the note in the config block is text, not a state
    assert rss.state_queries(ING["state_queries"], "_note", 12) == ([], {})


class _Store:
    def __init__(self): self.rows = []
    def seen_url(self, url): return False
    def near_duplicate(self, *a, **kw): return False
    def insert_article(self, row): self.rows.append(row); return len(self.rows)
    def counts(self): return {}
    def close(self): pass


def _collect(monkeypatch, state, districts, **over):
    """cmd_collect with the network, the DB and the config files replaced."""
    asked, store = [], _Store()

    def fake_collect(query, lang, **kw):
        asked.append((query, lang, kw.get("window"), kw["max_items"]))
        return []
    monkeypatch.setattr(run_mod, "get_store", lambda force_jsonl=False: store)
    monkeypatch.setattr(run_mod.configload, "districts", lambda: districts)
    monkeypatch.setattr(run_mod.configload, "settings", lambda: {"ingestion": ING})
    monkeypatch.setattr(run_mod.configload, "keywords",
                        lambda: {"hi": {"crash": ["हादसा"], "query_defect": ["गड्ढे"]}})
    monkeypatch.setattr(run_mod.configload, "outlet_tiers", lambda: {})
    monkeypatch.setattr(run_mod.rss, "collect", fake_collect)
    monkeypatch.setattr(run_mod.rss, "save_cache", lambda: None, raising=False)
    args = dict(district=None, state=state, gdelt=None, timespan="1d", days=2, max_per_query=15,
                lang_terms=3, delay=0, no_fetch=False, jsonl=False, all_districts=True)
    total = run_mod.cmd_collect(argparse.Namespace(**{**args, **over}))
    return asked, total


def _district(name, state):
    return {"district": name, "state": state, "primary_language": "hi", "query_name": name,
            "starter_query_en": f'"{name}" road accident'}


def test_delhi_runs_its_list_instead_of_its_districts(monkeypatch):
    asked, _ = _collect(monkeypatch, "Delhi", [_district("Outer North Delhi", "Delhi")])
    queries, _ = rss.state_queries(ING["state_queries"], "Delhi", date.today().month, MONSOON)
    assert [(q, lang) for q, lang, _, _ in asked] == queries
    assert not any("Outer North Delhi" in q for q, *_ in asked)
    assert {m for *_, m in asked} == {60}          # not the 15 a single district gets


def test_other_states_are_collected_exactly_as_before(monkeypatch):
    asked, _ = _collect(monkeypatch, "Bihar",
                        [_district("Patna", "Bihar"), _district("Agra", "Uttar Pradesh")])
    assert asked[0] == ('"Patna" road accident', "en", None, 15)
    assert len(asked) >= 3 and all('"Patna"' in q for q, *_ in asked)
    assert {w for _, _, w, _ in asked} == {None}


def test_a_city_wide_article_claims_no_district(monkeypatch):
    item = rss.FeedItem(url="https://x.example/a", google_url="g", title="t", published_at=None,
                        source_name="X", source_domain="x.example", query="q", language="en",
                        resolved=False)
    monkeypatch.setattr(run_mod.configload, "settings", lambda: {"ingestion": ING})
    monkeypatch.setattr(run_mod.configload, "keywords", lambda: {})
    monkeypatch.setattr(run_mod.configload, "outlet_tiers", lambda: {})
    monkeypatch.setattr(run_mod.rss, "collect", lambda *a, **kw: [item])
    store = _Store()
    run_mod.collect_district(
        {**run_mod.state_row("Delhi", ING, 12), "_queries": [("q", "en")]}, store,
        argparse.Namespace(lang_terms=3, days=2, max_per_query=15, delay=0, no_fetch=False))
    assert store.rows[0]["state"] == "Delhi" and store.rows[0]["district"] is None


# ------------------------------------------------------------------ dated backfill
def test_slices_cover_every_day_once_newest_first():
    start, end = date(2026, 11, 24), date(2026, 12, 24)
    ws = rss.date_windows(start, end, 5)
    days = [a + timedelta(days=i) for a, b in ws for i in range((b - a).days)]
    assert sorted(days) == [start + timedelta(days=i) for i in range(31)]     # no gap, no overlap
    assert ws[0][1] == date(2026, 12, 25) and ws[-1][0] == start               # `before` is exclusive
    assert rss.date_windows(end, end, 5) == [(end, date(2026, 12, 25))]
    with pytest.raises(ValueError):
        rss.date_windows(end, start, 5)


def test_a_dated_query_replaces_the_rolling_window():
    url = rss.rss_url('"Delhi" potholes', "en", window=(date(2026, 12, 1), date(2026, 12, 6)))
    assert "after%3A2026-12-01%20before%3A2026-12-06" in url and "when" not in url
    assert "when%3A2d" in rss.rss_url('"Delhi" potholes', "en", days=2)


def test_backfill_asks_each_query_once_per_slice(monkeypatch):
    asked, _ = _collect(monkeypatch, "Delhi", [_district("New Delhi", "Delhi")],
                        date_from=date(2026, 12, 15), date_to=date(2026, 12, 24), slice_days=5)
    queries, _ = rss.state_queries(ING["state_queries"], "Delhi", date.today().month, MONSOON)
    assert len(asked) == 2 * len(queries)
    assert {w for _, _, w, _ in asked} == set(rss.date_windows(date(2026, 12, 15), date(2026, 12, 24), 5))


def _responses(monkeypatch, codes):
    slept, left = [], list(codes)
    monkeypatch.setattr(rss, "_feed_giveups", 0)
    monkeypatch.setattr(rss.time, "sleep", slept.append)
    monkeypatch.setattr(rss.httpx, "get", lambda url, **kw: httpx.Response(
        left.pop(0), text="<rss/>", request=httpx.Request("GET", url)))
    return slept, left


def test_a_429_on_the_feed_is_waited_out(monkeypatch):
    slept, left = _responses(monkeypatch, [429, 200])
    assert rss._get_feed("https://news.google.com/x").status_code == 200
    assert slept == [rss.FEED_RETRY_WAITS_S[0]] and not left


def test_the_429_wait_is_bounded_for_the_run(monkeypatch):
    """A Google block must not turn 360 daily queries into hours of waiting."""
    per = len(rss.FEED_RETRY_WAITS_S)
    slept, _ = _responses(monkeypatch, [429] * 100)
    for _ in range(10):
        with pytest.raises(httpx.HTTPStatusError):
            rss._get_feed("https://news.google.com/x")
    assert len(slept) == per * rss.FEED_GIVEUP_TRIP


# ------------------------------------------------------------------ geocoder
@pytest.mark.parametrize("said,got", [
    ("Delhi", "South East Delhi"), ("New Delhi", "Shahdara"),         # the city, not a district
    ("Old Delhi", "Central Delhi"), ("Outer North Delhi", "North West Delhi"),
    ("Outer Delhi", "West Delhi"), ("Dwarka", "South West Delhi"),
    ("South-East Delhi", "South East Delhi"), ("Shahdara", "East Delhi"),
    ("East Delhi district", "Shahdara"), ("South Delhi", "South Delhi"),
    ("Southeast Delhi", "South East Delhi"), ("Northwest Delhi", "North West Delhi"),
    ("North West", "North West Delhi"), ("North Delhi", "North East Delhi")])
def test_what_the_news_calls_an_area_matches_the_geocoder(said, got):
    assert g._district_ok(got, said)


@pytest.mark.parametrize("said,got", [
    ("East Delhi", "South West Delhi"), ("Dwarka", "Shahdara"), ("Old Delhi", "South Delhi"),
    ("North East Delhi", "West Delhi"),
    ("Delhi", "Ghaziabad"), ("New Delhi", "Gurugram"),                # a neighbour, not Delhi
    ("Gopalganj", "Nawada"), ("Dwarka", "Devbhumi Dwarka"),           # the general rule still holds
    ("Rohini", "Sant Kabir Nagar")])
def test_the_wrong_side_of_the_city_is_still_rejected(said, got):
    assert not g._district_ok(got, said)


def test_dwarka_is_a_place_in_delhi_and_a_direction_elsewhere(monkeypatch):
    monkeypatch.setattr(g, "_district_towns", lambda: frozenset({"dwarka", "sitapur"}))
    assert g._other_towns("Delhi") == g._other_towns("New Delhi") == {"sitapur"}
    assert g._other_towns("Gujarat") == g._other_towns(None) == {"dwarka", "sitapur"}


def test_a_shared_word_for_a_kind_of_place_is_not_evidence():
    """'Maharishi Dayanand Park' was pinned to 'Mukherjee Park Extension', 8 km away."""
    from pipeline.processing import placematch as pm
    said = pm.stated_names("Maharishi Dayanand Park area, Keshavpuram", None, None,
                           "North West Delhi", "Delhi")
    hit = {"name": "Mukherjee Park Extension", "ftype": "neighborhood", "ctx": {}}
    assert pm.evidence(said, hit) == (None, None)
    assert pm.evidence(said, {**hit, "name": "Keshavpuram"})[0] == "locality"


def test_the_capital_goes_by_several_state_names():
    assert g._state_ok("Delhi", "New Delhi")
    assert g._state_ok("National Capital Territory of Delhi", "Delhi")
    assert not g._state_ok("Haryana", "Delhi") and not g._state_ok("Delhi", "Uttar Pradesh")


def test_every_official_district_has_a_geocoder_equivalent():
    known = set(g._DELHI_AREAS) | g._DELHI_WHOLE_CITY
    assert all(d.lower() in known for d in _delhi_rows())


def test_lookups_carry_no_personal_address():
    assert "@" not in (ROOT / "pipeline" / "processing" / "geocode.py").read_text().split("UA = ", 1)[1].split("\n", 1)[0]


# ------------------------------------------------------------------ one-state queue
def test_the_batch_queue_can_be_limited_to_one_state():
    from pipeline import store as st
    s = st.JsonlStore.__new__(st.JsonlStore)
    s._rows = [{"id": i, "processing_status": "fetched", "clean_text": "x",
                "state": "Delhi" if i % 3 == 0 else "Bihar"} for i in range(9)]
    assert [a["id"] for a in s.articles_by_status("fetched", limit=50, state="Delhi")] == [0, 3, 6]
    assert len(s.articles_by_status("fetched", limit=50)) == 9


def test_every_branch_of_the_sql_queue_filters_by_state():
    """Placeholders and parameters must stay paired in all three orderings."""
    from pipeline import store as st
    calls = []

    class Cur:
        description = []
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def execute(self, sql, params): calls.append((sql, params))
        def fetchall(self): return []

    s = st.DBStore.__new__(st.DBStore)
    s.conn = type("C", (), {"cursor": lambda self: Cur()})()
    for kw in ({}, {"priority_terms": ["गड्ढे"]}, {"weights": {"terms": ["a"], "weights": [1.0]}}):
        s.articles_by_status("fetched", limit=5, state="Delhi", **kw)
        s.articles_by_status("fetched", limit=5, **kw)
    assert len(calls) == 6
    for i, (sql, params) in enumerate(calls):
        assert sql.count("%s") == len(params)
        assert ("and state = %s" in sql) == (i % 2 == 0) == ("Delhi" in params)


def test_a_batch_over_the_cap_is_refused():
    from scripts.backlog_batch_api import _check_cap
    _check_cap(4.99, 5.0)
    _check_cap(400.0, None)                 # no cap given: behaves as before
    with pytest.raises(SystemExit, match="REFUSED"):
        _check_cap(5.01, 5.0)


# ------------------------------------------------------------------ config from files
def test_config_can_be_read_from_the_checkout_while_a_db_is_configured(monkeypatch):
    from pipeline import configload
    from scripts import export_public as ex
    monkeypatch.setattr(configload, "DATABASE_URL", "postgres://live")
    monkeypatch.setattr(configload, "CONFIG_FROM_FILES", False)
    assert configload._db_available()
    monkeypatch.setattr(configload, "CONFIG_FROM_FILES", True)
    configload.settings.cache_clear(); configload.districts.cache_clear()
    try:
        assert not configload._db_available()
        assert "Delhi" in ex.config_value(None, "ingestion")["daily_states"]     # no cursor needed
        assert ex.covered_district_count(None, ["Delhi"]) == 13
    finally:
        configload.settings.cache_clear(); configload.districts.cache_clear()
