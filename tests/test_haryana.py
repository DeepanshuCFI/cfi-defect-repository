"""Haryana (Dec 2026): searched by district in Hindi script, 23 districts, one name each.

Run: python3 -m pytest tests/ -q
"""
import csv
import json
from pathlib import Path

import pytest

from pipeline import run as run_mod
from pipeline.collectors import rss
from pipeline.processing.geocode import _district_ok
from scripts.export_public import district_label

ROOT = Path(__file__).resolve().parent.parent
ING = json.loads((ROOT / "config" / "config_settings.json").read_text())["settings"]["ingestion"]
MONSOON = ING["seasonal_query_term"]["monsoon_months"]
HARYANA = ING["state_queries"]["Haryana"]


def _districts():
    with open(ROOT / "config" / "config_districts_master.csv") as f:
        return [r["district"] for r in csv.DictReader(f) if r["state"] == "Haryana"]


def test_haryana_is_covered_with_its_twenty_three_districts():
    rows = _districts()
    assert "Haryana" in ING["daily_states"]
    assert len(rows) == len(set(rows)) == 23
    assert {"Hansi", "Gurugram", "Nuh"} <= set(rows) and not {"Gurgaon", "Mewat"} & set(rows)


def test_every_district_is_searched_in_both_languages():
    places = HARYANA["places"]
    assert set(_districts()) <= set(places["en"])
    assert len(places["hi"]) == len(set(places["hi"])) >= 23
    assert all("\u0900" <= p[0] <= "\u097f" for p in places["hi"])


def test_every_place_is_asked_with_every_term_and_the_season_changes_one():
    dry, entry = rss.state_queries(ING["state_queries"], "Haryana", 12, MONSOON)
    wet, _ = rss.state_queries(ING["state_queries"], "Haryana", 7, MONSOON)
    for term in ("सड़क दुर्घटना", "हादसा", "गड्ढे", "टूटी सड़क", "स्ट्रीट लाइट"):
        assert ('"हिसार" ' + term, "hi") in dry
    assert ('"हिसार" जलभराव', "hi") in wet and ('"हिसार" जलभराव', "hi") not in dry
    assert ('"Hisar" road accident', "en") in dry and ('"हरियाणा" गड्ढे', "hi") in dry
    assert len(dry) == len(set(dry)) == len(wet) and entry["replace_district_queries"] is True


def test_place_lists_do_not_change_a_state_written_out_in_full():
    cfg = {"X": {"year_round": {"en": ["a", "a", "b"]}, "dry": {"hi": ["c"]}}}
    assert rss.state_queries(cfg, "X", 12, MONSOON)[0] == [("a", "en"), ("b", "en"), ("c", "hi")]


def test_the_state_runs_as_one_row():
    row = run_mod.state_row("Haryana", ING, 12)
    assert row["district"] is None and row["_replace"] and row["_max_per_query"] == 40


@pytest.mark.parametrize("said, got", [("Mewat", "Nuh"), ("Gurgaon", "Gurugram"), ("Sonepat", "Sonipat"),
                                       ("Hansi", "Hisar"), ("Yamuna Nagar", "Yamunanagar")])
def test_old_and_new_district_names_are_one_place(said, got):
    assert _district_ok(got, said) and _district_ok(said, got)


def test_a_neighbouring_district_is_still_rejected():
    assert not _district_ok("Rohtak", "Hisar") and not _district_ok("Faridabad", "Gurugram")


def test_one_public_name_per_district_and_other_states_untouched():
    names = ING["district_names"]
    assert district_label(names, "Haryana", "Gurgaon") == "Gurugram"
    assert district_label(names, "Haryana", "sonepat ") == "Sonipat"
    assert district_label(names, "Haryana", "Rohtak") == "Rohtak"
    assert district_label(names, "Uttar Pradesh", "Gurgaon") == "Gurgaon"
    assert district_label(names, "Haryana", None) is None
    assert district_label(None, "Haryana", "Gurgaon") == "Gurgaon"
    assert district_label(names, "_note", "x") == "x"
    assert set(names["Haryana"].values()) <= set(_districts())


# ------------------------------------------------------------------ highways known by name
def _pin(location, road, name, ftype="street", **ctx):
    from pipeline.processing import placematch as pm
    stated = pm.stated_names(location, road, None, "Gurugram", "Haryana", frozenset({"gurugram", "jaipur"}))
    return pm.evidence(stated, {"name": name, "ftype": ftype, "ctx": ctx})[0]


def test_a_highway_name_alone_is_not_a_pin():
    said = "IFFCO Chowk flyover, Delhi-Jaipur Highway, Gurugram, Haryana"
    assert _pin(said, "Delhi-Jaipur Highway", "Nh 48 Delhi Jaipur Highway", place="Gurugram") == "highway"
    assert _pin("Service road, Dwarka Expressway, Gurugram", "Dwarka Expressway", "Dwarka Expressway") == "highway"


def test_a_highway_inside_the_named_village_still_pins():
    said = "Near Narsinghpur, Delhi-Jaipur highway, Gurugram, Haryana"
    assert _pin(said, "Delhi-Jaipur highway", "Delhi Jaipur Expy", locality="Narsinghpur") in ("road", "locality")


def test_an_ordinary_road_pins_as_before():
    assert _pin("Basai Road, Gurugram, Haryana", "Basai Road", "Basai Road", place="Gurugram") == "road"


# ------------------------------------------------------- a road pin must be near the place named
def test_named_places_leave_out_roads_directions_and_the_city():
    from pipeline.processing import placematch as pm
    got = [p for p, _ in pm.named_places("Phirni Road, Karala village, Outer Delhi, Delhi", "North West Delhi", "Delhi")]
    assert got == ["karala village"]
    got = [p for p, _ in pm.named_places("Swaroop Nagar, Grand Trunk Road, Delhi", None, "Delhi")]
    assert got == ["swaroop nagar"]


def test_a_named_place_must_match_both_ways():
    from pipeline.processing import placematch as pm
    hit = lambda name, ftype="neighborhood": {"name": name, "ftype": ftype}
    assert pm.is_named_place({"karala"}, hit("Karala"))
    assert not pm.is_named_place({"kalindi", "kunj"}, hit("Kalindi Colony"))
    assert not pm.is_named_place({"chauhan", "patti"}, hit("Chauhan Bangar"))
    assert not pm.is_named_place({"karala"}, hit("Karala Road", "street"))
    assert pm.is_named_place({"swaroop"}, hit("Saroop Nagar", "street"))
    assert not pm.is_named_place({"palam"}, hit("Palam Flyover", "street"))


def _far_road(monkeypatch, state):
    from pipeline.processing import geocode as g
    road = {"lat": 28.6732, "lon": 77.1205, "state": state, "district": "", "display": "", "span_km": 0.5,
            "name": "Phirni Road", "ftype": "street", "ctx": {}, "alts": []}
    place = {**road, "lat": 28.735, "lon": 77.032, "name": "Karala", "ftype": "locality"}
    monkeypatch.setattr(g, "_candidates", lambda q: [place] if q.startswith("karala") else [road])
    return g.geocode("Phirni Road, Karala village", "Phirni Road", None, None, state)


def test_a_road_far_from_the_named_village_gives_way_to_it(monkeypatch):
    assert _far_road(monkeypatch, "Haryana")["geocode_match"] == "Karala"


def test_the_live_states_keep_their_pins_until_the_owner_says_so(monkeypatch):
    assert _far_road(monkeypatch, "Uttar Pradesh")["geocode_match"] == "Phirni Road"


# ------------------------------------------------------- the named spot before the town centre
def _town_first(monkeypatch, location, spots, state="Haryana"):
    from pipeline.processing import geocode as g
    base = {"state": state, "district": "Gurugram", "display": "", "span_km": 0.5, "ctx": {}, "alts": []}
    town = {**base, "lat": 28.4647, "lon": 77.0296, "name": "Gurugram", "ftype": "place"}
    found = [{**base, "lat": la, "lon": lo, "name": n, "ftype": f} for n, f, la, lo in spots]
    key = spots[0][0].split()[-1].lower()
    monkeypatch.setattr(g, "_candidates", lambda q: found if key in q.lower().split(",")[0] else [town])
    monkeypatch.setattr(g, "_variants", lambda *a: [("Gurugram, Haryana", "landmark_district", .8)])
    monkeypatch.setattr(g.placematch, "evidence", lambda stated, hit: ("town", "gurugram"))
    got = g.geocode(location, None, None, "Gurugram", state)
    return got["geocode_precision"], got["geocode_match"], got["lat"]


def test_a_named_industrial_town_beats_the_city_centre(monkeypatch):
    got = _town_first(monkeypatch, "IMT Manesar industrial area, Gurugram, Haryana",
                      [("Manesar", "locality", 28.355, 76.938)])
    assert got == ("locality", "Manesar", 28.355)


def test_a_junction_filed_as_a_street_counts_only_under_its_exact_name(monkeypatch):
    from pipeline.processing import placematch as pm
    assert pm.is_same_spot({"signature", "tower"}, {"name": "Near Signature Tower", "ftype": "street"})
    assert not pm.is_same_spot({"signature", "tower"}, {"name": "DLF Tower 10th Road", "ftype": "street"})
    assert not pm.is_same_spot({"signature", "tower"}, {"name": "Tower", "ftype": "street"})


def test_two_places_of_one_name_far_apart_leave_the_town_pin(monkeypatch):
    got = _town_first(monkeypatch, "near Sultanpur village, Gurugram, Haryana",
                      [("Sultanpur", "locality", 28.461, 76.871), ("Sultanpur", "locality", 28.437, 77.100)])
    assert got[0] == "town"


def test_the_town_named_again_is_not_a_spot_in_it(monkeypatch):
    assert _town_first(monkeypatch, "Ward 9, Gurugram, Haryana", [("Gurugram", "locality", 28.40, 77.0)])[0] == "town"


def test_live_states_keep_the_town_pin_until_the_owner_says_so(monkeypatch):
    got = _town_first(monkeypatch, "IMT Manesar industrial area, Gurugram", [("Manesar", "locality", 28.355, 76.938)], "Uttar Pradesh")
    assert got[0] == "town"
