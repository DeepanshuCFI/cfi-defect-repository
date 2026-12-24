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
