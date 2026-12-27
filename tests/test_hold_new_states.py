"""New reports from Delhi and Haryana wait for a person (owner's decision, 27 Dec 2026).

The reports these states went live with were checked by hand and scored 48 of 50; the
automatic check alone scored 33 of 50. So a new report must not reach the public page by
any of three ways: the publish check, a merge into a published report, or the labels of
the place it lies in.
"""
from contextlib import contextmanager

import pytest

from pipeline import configload
from pipeline.processing import auto_review as ar
from pipeline.processing import dedup
from scripts.export_public import public_facts

GATE = {"extraction_confidence_min": 0.7, "geocode_confidence_min": 0.6,
        "require_infra_implicated": True, "hold_new_states": ["Delhi", "Haryana"]}


@pytest.mark.parametrize("state,held", [("Haryana", True), (" delhi", True), ("Bihar", False),
                                        ("Uttar Pradesh", False), (None, False), ("", False)])
def test_which_states_wait(state, held):
    assert ar.held_for_check(state, GATE) is held
    assert ar.held_for_check(state, {}) is False, "no list, no hold"


def test_the_shipped_config_holds_the_two_new_states_and_only_them():
    s = configload.settings()
    assert s["confidence_gate"]["hold_new_states"] == ["Delhi", "Haryana"]
    assert set(s["confidence_gate"]["hold_new_states"]) < set(s["ingestion"]["daily_states"])


class _Cur:
    """Answers the queue, the defect list and the defect check; keeps every write."""
    def __init__(self, rows):
        self.rows, self.sql, self.writes, self.rowcount = rows, "", [], 0

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        self.sql = " ".join(sql.lower().split())
        if self.sql.startswith(("update", "insert")) and "returning id" not in self.sql:
            self.writes.append((self.sql, params))

    def fetchall(self):
        if "from incident r" in self.sql:
            return self.rows
        return [("potholes_or_broken_surface", "गड्ढे")] if "from incident_defect" in self.sql else []

    def fetchone(self):
        return (1,)


def _run(monkeypatch, state):
    cur = _Cur([(7, "Hisar bypass", 0, 0, True, 0.9, 0.75, "Potholes.", "text", state)])

    @contextmanager
    def connect():
        yield type("C", (), {"cursor": lambda self: cur, "commit": lambda self: None})()

    monkeypatch.setattr("pipeline.db.connect", connect)
    monkeypatch.setattr(configload, "settings", lambda: {"confidence_gate": GATE})
    monkeypatch.setattr("pipeline.llmcost.over", lambda *a: False)
    monkeypatch.setattr(ar, "adjudicate", lambda *a: {"verdict": "confirm_publish",
                                                      "confidence": 0.95, "reason": "clear"})
    return ar.run(limit=5), cur.writes


def test_a_passed_report_from_a_held_state_goes_to_a_person(monkeypatch):
    stats, writes = _run(monkeypatch, "Haryana")
    assert (stats["auto_published"], stats["held_for_check"], stats["left_for_human"]) == (0, 1, 1)
    assert writes[0][1] == ("needs_human", 7)
    assert "wait for a person" in writes[1][1][-1], "the queue must say why it is there"


def test_other_states_publish_as_before(monkeypatch):
    stats, writes = _run(monkeypatch, "Bihar")
    assert (stats["auto_published"], stats["held_for_check"]) == (1, 0)
    assert writes[0][1] == ("auto_published", 7)


def test_the_queue_carries_the_state():
    sql = " ".join(ar.pending_query(GATE, 5)[0].lower().split())
    assert "coalesce(r.admin_state, a.state) from incident r" in sql


class _Conn:
    def __init__(self, rows):
        self.cur = _Cur(rows)
        self.cur.fetchall = lambda: rows

    def cursor(self):
        return self.cur


def test_an_unchecked_report_does_not_merge_into_a_published_one():
    # 1, 2 published and 3, 4 hidden in Haryana; 5 published and 6 hidden in Bihar
    conn = _Conn([(1, True, "haryana"), (2, True, "haryana"), (3, False, "haryana"),
                  (4, False, "haryana"), (5, True, "bihar"), (6, False, "bihar")])
    pairs = [(1, 3, 0.0), (3, 1, None), (1, 2, 5.0), (3, 4, 5.0), (5, 6, 5.0)]
    assert dedup.drop_held(conn, pairs, ["Delhi", "Haryana"]) == [(1, 2, 5.0), (3, 4, 5.0), (5, 6, 5.0)]
    assert dedup.drop_held(conn, pairs, None) == pairs


def test_a_place_shows_only_what_its_published_reports_say():
    def rep(date, road, *defects):
        return {"date": date, "road_name": road, "defects": [{"type": t, "conf": c} for t, c in defects]}
    got = public_facts([rep("2026-12-10", "NH-9", ("potholes", 0.8), ("no_lighting", 0.9)),
                        rep(None, "NH-9", ("potholes", 0.7)),
                        rep("2026-12-02", "Bypass", ("signage", 0.6), ("barrier", 0.95))])
    assert got == {"defects": ["potholes", "barrier", "no_lighting"], "first": "2026-12-02",
                   "last": "2026-12-10", "road_name": "NH-9"}
    assert public_facts([]) == {"defects": [], "first": None, "last": None, "road_name": None}
