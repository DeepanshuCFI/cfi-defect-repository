"""A malformed value from the model must cost that one field, never the whole story.

Seen 24-25 Dec 2026: seven stories were lost because the crash date came back as a bare
year ("2016") or the road type was not one the table allows.
"""
import pytest

from pipeline.store import coerce_incident


@pytest.mark.parametrize("given", ["2016", "2026-12", "2026-13-40", "December 2026", "yesterday", "null", "", None, 2016])
def test_a_date_that_is_not_a_full_date_becomes_unknown(given):
    assert coerce_incident({"crash_date": given})["crash_date"] is None


@pytest.mark.parametrize("given,kept", [("2026-12-20", "2026-12-20"), (" 2026-12-20 ", "2026-12-20"),
                                        ("2026-12-20T06:30:00", "2026-12-20")])
def test_a_full_date_is_kept(given, kept):
    assert coerce_incident({"crash_date": given})["crash_date"] == kept


def test_a_record_without_a_crash_date_gains_none():
    assert coerce_incident({"fatalities": 1}).get("crash_date") is None


@pytest.mark.parametrize("given,kept", [("NH", "NH"), ("urban_local", "urban_local"), ("expressway", "unknown"),
                                        ("National Highway", "unknown"), (None, "unknown")])
def test_a_road_type_the_table_does_not_allow_becomes_unknown(given, kept):
    assert coerce_incident({"road_type": given}).get("road_type") == kept
