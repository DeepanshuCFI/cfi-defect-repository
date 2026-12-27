"""One event covered by many papers must be ONE record; two events must stay two.

Every case is modelled on real records (24 Dec 2026): the Delhi bus crash of 21 Dec
stood as 12 records, and 90% of public reports carry no crash date, so the older rule
never merged them.
"""
from datetime import date

import pytest

from pipeline.fetch import is_block_page
from pipeline.processing import dedup

D = date(2026, 12, 21)


def rec(loc, road=None, *, pub=D, crash=None, f=0, i=0, defects=(), district=None, state="Delhi", **kw):
    r = {"id": kw.pop("id", 1), "location": loc, "road_name": road, "published": pub, "crash_date": crash,
         "fatalities": f, "injuries": i, "defects": set(defects), "district": district, "state": state, **kw}
    r["names"] = dedup.place_names(r, frozenset({"hardoi", "sitapur"}))
    return r


HAMDARD = rec("near Hamdard Red Light, Sangam Vihar, Delhi", "Mehrauli Badarpur Road", crash=D, f=8, i=36)


@pytest.mark.parametrize("other,dist", [
    (rec("Near Hamdard Junction, Mehrauli-Badarpur Road, Sangam Vihar, South Delhi", crash=D, f=6, i=30), 1800),
    (rec("near Hamdard traffic signal, MB Road, Sangam Vihar, south Delhi", f=8, i=30), 400),        # no date
    (rec("MB Road near Hamdard Red Light, Sangam Vihar", crash=D, f=8, i=36), None),                 # no pin
    (rec("MB Road, Sangam Vihar, Delhi", crash=D, f=0, i=5), 1500),                                  # first report
    (rec("near Sangam Vihar, Hamdard junction, South Delhi", crash=date(2026, 11, 9), f=7, i=36), 900)])  # date misread
def test_every_version_of_the_bus_crash_is_the_same_crash(other, dist):
    assert dedup.is_same_story(HAMDARD, other, dist) and dedup.is_same_story(other, HAMDARD, dist)


@pytest.mark.parametrize("other,dist,why", [
    (rec("near Hamdard Red Light, Sangam Vihar", crash=date(2026, 12, 19), f=1), 100, "a small crash two days before"),
    (rec("near Hamdard Red Light, Sangam Vihar", f=1), 100, "a small crash with no date"),
    (rec("near Hamdard Red Light, Sangam Vihar", f=8, i=36, pub=date(2026, 12, 28)), 100, "a week later"),
    (rec("Burari, Delhi", crash=D, f=8, i=36), 200, "another place"),
    (rec("near Hamdard Red Light, Sangam Vihar", crash=D, f=8, i=36), 9000, "pins 9 km apart"),
    (rec("near Hamdard Red Light, Sangam Vihar", defects=["no_street_lighting"]), 0, "a complaint, not a crash"),
    (rec("Delhi", crash=D, f=8, i=36), None, "no place named")])
def test_other_events_stay_apart(other, dist, why):
    assert not dedup.is_same_story(HAMDARD, other, dist), why


def test_small_crashes_with_clashing_dates_stay_apart():
    a = rec("Burari Chowk", crash=D, f=1)
    assert not dedup.is_same_story(a, rec("Burari Chowk", crash=date(2026, 12, 18), f=1), 0)
    assert dedup.is_same_story(a, rec("Burari Chowk, north Delhi", f=1), 0)


def test_numbered_sectors_are_different_places():
    a = rec("Dwarka Sector 13, South West Delhi", f=1, crash=D)
    assert not dedup.is_same_story(a, rec("Dwarka Sector 3, Delhi", f=1, crash=D), 0)
    assert dedup.is_same_story(a, rec("near a school in Sector-13, Dwarka", f=1, crash=D), 0)
    assert dedup.is_same_story(a, rec("Dwarka, Delhi", f=1, crash=D), 0)


UP = dict(state="Uttar Pradesh", district="Hardoi", defects=["potholes_or_broken_surface"])


def test_a_road_complaint_carried_by_two_papers_is_one_report():
    a = rec("Hardoi-Sandi road, between Sandi and Gyan Pravah, Hardoi district", **UP)
    assert dedup.is_same_story(a, rec("Sandi-Hardoi road near Gyan Pravah", pub=date(2026, 12, 20), **UP), 0)
    # Accepted miss: a bare road name also fits every other stretch of that road, so it
    # stays separate. Leaving a repeat in is better than hiding a different complaint.
    assert not dedup.is_same_story(a, rec("Sandi-Hardoi road, Hardoi district", pub=date(2026, 12, 20), **UP), 0)


def test_two_roads_pinned_to_one_town_are_two_reports():
    """Both pins are the town centre, 0 m apart. Only the names tell them apart."""
    a = rec("Katra Billa area, Sandi-Hardoi road, Hardoi district", **UP)
    assert not dedup.is_same_story(a, rec("Sandi-Shrimau road (towards Kannauj), Hardoi district", **UP), 0)
    same_road_other_defect = {**UP, "defects": ["no_street_lighting"]}
    assert not dedup.is_same_story(a, rec("Katra Billa area, Sandi-Hardoi road", **same_road_other_defect), 0)


def test_without_a_pin_a_big_state_needs_the_same_district():
    a = rec("near Rampur village", f=1, crash=D, state="Uttar Pradesh", district="Hardoi")
    b = rec("Rampur village", f=1, crash=D, state="Uttar Pradesh", district="Sitapur")
    assert not dedup.is_same_story(a, b, None)
    assert dedup.is_same_story(a, {**b, "district": "Hardoi"}, None)
    assert not dedup.is_same_story(a, {**b, "district": None}, None)


def test_two_lanes_of_one_ward_are_two_complaints():
    """Real UP pairs the first version merged (24 Dec 2026)."""
    ward = dict(state="Uttar Pradesh", defects=["potholes_or_broken_surface"])
    a = rec("Gali No. 8, Sharda Nagar, Ward No. 14, Saharanpur", district="Saharanpur", **ward)
    assert not dedup.is_same_story(a, rec("Darbari wali gali, Sharda Nagar, Ward 14, Saharanpur", district="Saharanpur", **ward), 0)
    s = rec("Panchkosi Parikrama Marg, Soron (teerth nagri), Kasganj", district="Kasganj", **ward)
    assert not dedup.is_same_story(s, rec("Soron Ji, Kasganj", district="Kasganj", **ward), 0)
    n = rec("Nadesar Chauraha (crossing), Varanasi", district="Varanasi", **ward)
    assert dedup.is_same_story(n, rec("Nadesar Chauraha, Varanasi", district="Varanasi", **ward), 0)


def _up(loc, dist, **kw):
    return rec(loc, state="Uttar Pradesh", district=dist, **kw)


@pytest.mark.parametrize("a,b", [      # real UP pairs the rule wrongly merged on 24 Dec 2026
    (_up("Lakhwa Market, Mankaiya Bhorkala, Mirzamurad police station area, Varanasi", "Varanasi", i=2),
     _up("Service road, Mirzamurad thana area, Varanasi", "Varanasi", crash=D, i=2)),
    (_up("near Jay Nagar village, Nawabganj, Bareilly district", "Bareilly", i=1),
     _up("near Labheida village, Nawabganj thana area, Bareilly district", "Bareilly", f=1, i=1)),
    (_up("Poda village, Sadabad-Raya Road, Hathras district", "Hathras", crash=D, i=2),
     _up("Agra-Aligarh National Highway, Saadabad, Hathras district", "Hathras", i=4)),
    (_up("Pal Colony, near railway gate, Ward 21, Simardha, Jhansi", "Jhansi", defects=["potholes_or_broken_surface"]),
     _up("Ward No. 21 to Durga Mata Mandir road, Simardha, Jhansi", "Jhansi", defects=["potholes_or_broken_surface"]))])
def test_sharing_only_the_wider_area_is_not_the_same_story(a, b):
    assert not dedup.is_same_story(a, b, 0) and not dedup.is_same_story(b, a, 0)


MOHIT = "Mohit, 35, riding a Bullet motorcycle, was hit by a speeding car. The driver fled."
CROWD = [MOHIT, "A truck overturned in fog.", "A bus hit a tree.", "A car hit a motorcycle, the driver fled."] * 5


@pytest.mark.parametrize("other,same", [
    ("Mohitt (35) was on his Bullet when an unknown car struck him and fled.", True),
    ("Vikash, 24, was returning from a family feast when a car hit his motorcycle.", False)])
def test_the_accounts_decide_between_two_crashes_in_one_area(other, same):
    a = _up("Near Ganga Bridge, Badhpur area, Farrukhabad", "Farrukhabad", crash=D, i=1, summary=MOHIT)
    b = _up("Badhpur area, Farrukhabad", "Farrukhabad", crash=D, i=1, summary=other)
    score = dedup.account_overlap(a, b, dedup.word_weights([*CROWD, other]))
    assert dedup.is_same_story(a, b, 0, score) is same, score


def test_a_disaster_needs_no_matching_account():
    """Tolls of three or more at one named place in three days: the numbers are enough."""
    other = rec("near Hamdard Red Light, Sangam Vihar", crash=D, f=6, i=30)
    assert dedup.is_same_story(HAMDARD, other, 0, 0.05)
    assert not dedup.is_same_story(HAMDARD, rec("near Hamdard Red Light, Sangam Vihar", crash=D, f=2, i=1), 0, 0.05)


def test_a_short_account_of_a_six_casualty_crash_still_matches():
    """Kalindi Kunj, 13 Dec 2026: one paper gave two lines naming only the hospitals."""
    a = rec("Kalindi Kunj, South-East Delhi", crash=date(2026, 12, 13), f=1, i=5, pub=date(2026, 12, 14))
    assert dedup.is_same_story(a, rec("Kalindi Kunj, Delhi", f=1, i=6, pub=date(2026, 12, 14)), 0, 0.05)
    assert dedup.is_same_story(a, rec("Kalindi Kunj area, Delhi", crash=date(2026, 12, 14), f=1, i=6,
                                      pub=date(2026, 12, 15)), 0, 0.2)
    assert not dedup.is_same_story(a, rec("Kalindi Kunj, Delhi", f=0, i=5, pub=date(2026, 12, 14)), 0, 0.05)


def test_one_crash_described_from_two_villages_is_still_one():
    a = _up("Shambhuganj turn, Baksha police station area, Jaunpur", "Jaunpur", crash=D, f=2, i=1)
    assert dedup.is_same_story(a, _up("near Lakhaura Bazar, west of Shambhuganj, Baksha Thana area, Jaunpur", "Jaunpur",
                                      crash=D, f=2, i=1), 900)


def test_twin_villages_and_a_bridge_beside_a_road_stay_apart():
    pit = {"defects": ["potholes"], "state": "Uttar Pradesh", "district": "Sitapur"}
    a = rec("Saraura Kala gram panchayat, Kasmanda block, Sitapur district", **pit)
    assert not dedup.is_same_story(a, rec("Saraura Khurd village, Kasmanda block, Sitapur district", **pit), 0)
    assert dedup.is_same_story(a, rec("Saraura Kalan village, Kasmanda block, Sitapur district", **pit), 0)
    w = rec("Ward No. 43, Sipri Bazaar, Jhansi", **pit)
    assert not dedup.is_same_story(w, rec("Sipri Bazar overbridge, Jhansi", **pit), 0)
    assert dedup.is_same_story(w, rec("Sipri Bazar, Ward 43, Jhansi", **pit), 0)


def test_the_next_lane_of_a_locality_is_another_complaint():
    pit = {"defects": ["potholes"], "state": "Uttar Pradesh", "district": "Pratapgarh"}
    a = rec("Garahiya village to Amargarh Bazar link road, Aspur Deosara", **pit)
    b = rec("Amargarh-Raja Bazar road, Aspur Devsara block", **pit)
    assert dedup.is_same_story(a, b, 0, 0.45) and not dedup.is_same_story(a, b, 0, 0.13)
    c = rec("Rasalganj Market Road, Ward-42, Aligarh", **{**pit, "district": "Aligarh"})
    assert dedup.is_same_story(c, rec("Rasalganj Road, Ward No. 42, Aligarh", **{**pit, "district": "Aligarh"}), 0, 0.16)


def test_a_report_printed_before_the_crash_is_about_another_crash():
    # NH-27 near the mineral barrier, Jhansi: a couple on 20 Aug, another rider on Saturday 22 Aug
    a = _up("near khanij barrier, National Highway-27, Moth", "Jhansi", pub=date(2026, 8, 20), crash=date(2026, 8, 20), f=1)
    b = _up("near khanij barrier, National Highway-27, Poonch police station area", "Jhansi", pub=date(2026, 8, 22), crash=date(2026, 8, 22), f=1)
    assert not dedup.is_same_story(a, b, 0) and not dedup.is_same_story(b, a, 0)
    assert dedup.is_same_story(a, {**b, "crash_date": date(2026, 8, 20)}, 0)


def test_a_highway_number_alone_is_not_a_place():
    a = rec("NH-27, Hardoi district", **UP)
    assert not dedup.is_same_story(a, rec("NH-27, Hardoi district", **UP), 0)


def test_the_public_record_survives_then_the_located_then_the_latest():
    base = {"published": D, "confidence": .9, "located": True, "status": "machine_ok"}
    public = {**base, "id": 5, "status": "auto_published", "confidence": .7, "located": False}
    pinned, unpinned = {**base, "id": 6}, {**base, "id": 7, "located": False}
    later = {**base, "id": 8, "published": date(2026, 12, 22), "confidence": .5}
    assert [r["id"] for r in sorted([unpinned, pinned, later, public], key=dedup.keep_order)] == [5, 8, 6, 7]


class _Cur:
    def __init__(self, rows): self.rows = rows
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def execute(self, sql, params=None): self.sql = sql
    def fetchall(self):
        if "narrative_summary from incident order by" in self.sql:
            return [("A bus overturned near the canal",), ("A truck hit a tractor in fog",), ("Potholes on the main road",)]
        return [] if "review_action" in self.sql else self.rows


def test_the_older_rule_also_keeps_the_public_record():
    row = (1, 2, 50.0, D, D, 1, 1, 0, 0, 0.95, 0.70, "machine_ok", "auto_published",
           "Ramesh Kumar, 45, died when a dumper hit his scooter", "Dumper hit scooter rider Ramesh Kumar, 45, who died",
           "Sandi Road, Hardoi", "Sandi Road, Hardoi")
    conn = type("C", (), {"cursor": lambda self: _Cur([row])})()
    assert dedup.find_pairs(conn) == [(2, 1, 50.0)]
    both_public = (*row[:11], "auto_published", "auto_published", *row[13:])
    conn = type("C", (), {"cursor": lambda self: _Cur([both_public])})()
    assert dedup.find_pairs(conn) == [(1, 2, 50.0)]          # as before: the more confident


def _row(iid, pub, crash, f, i, loc, status="machine_ok", conf=0.9, summary="", defects=None):
    return (iid, pub, crash, f, i, loc, None, "Hardoi", "Uttar Pradesh", status, conf, 27.4, 80.1, defects, summary)


def test_pairs_come_out_with_the_public_record_kept():
    text = "A sugarcane tractor trolley overturned on wedding guests returning to Bilgram, killing labourer"
    rows = [_row(1, D, D, 1, 2, "near Gyan Pravah school, Sandi-Hardoi road", summary=text),
            _row(2, D, D, 1, 2, "Gyan Pravah school, Sandi-Hardoi road", "auto_published", 0.7, text + " Ramu"),
            _row(3, date(2026, 12, 28), None, 1, 2, "near Gyan Pravah school, Sandi-Hardoi road", summary=text)]
    other = "Residents say street light number {0} on lane {0} has stayed dark since week {0}"
    rows += [_row(10 + n, D, None, 0, 0, f"Lane {n}, Ward {n}", summary=other.format(n)) for n in range(40)]
    assert [p[:2] for p in dedup.story_pairs([dedup.story_record(r) for r in rows])] == [(2, 1)]  # 3: a week later


def test_a_merge_logs_enough_to_undo_it():
    seen = []

    class Cur(_Cur):
        def execute(self, sql, params=None): seen.append((sql, params))
        def fetchone(self): return [{"id": 2, "merged_defects": [{"defect_type": "potholes"}]}]
    conn = type("C", (), {"cursor": lambda self: Cur([]), "commit": lambda self: None})()
    dedup.merge_incident(conn, 1, 2)
    assert all(k in seen[0][0] for k in ("merged_defects", "merged_sources", "kept_defects_before"))
    assert seen[0][1] == (1, 2) and "delete" not in seen[0][0]           # read before anything moves
    assert '"merged_defects"' in seen[-1][1][1] and "review_action" in seen[-1][0]


def test_the_older_rule_reads_the_two_accounts():
    # 24 Dec 2026, real records: one shared pin for the whole colony of Sangam Vihar
    pothole = "A delivery worker riding a motorcycle fell into an open, uncovered sewer on poorly maintained road late Sunday night"
    crash = "A 25-year-old woman, Muskan, was killed and her six-year-old daughter critically injured when a DTC electric bus struck their auto"
    again = "Muskan, 25, was killed and her daughter, six, critically injured as an electric DTC bus struck the auto at a red light"
    visit = "Four members of one family died; a former MLA visited the mortuary"

    def pairs(f1, i1, t1, f2, i2, t2):
        row = (1, 2, 0.0, D, D, f1, f2, i1, i2, 0.9, 0.8, "auto", "machine_ok", t1, t2, "Sangam Vihar, Delhi", "Sangam Vihar, Delhi")
        return dedup.find_pairs(type("C", (), {"cursor": lambda self: _Cur([row])})())
    assert pairs(0, 0, pothole, 1, 1, crash) == []              # a death swallowed by a pothole story
    assert pairs(1, 1, again, 1, 1, crash) == [(1, 2, 0.0)]
    assert pairs(4, 0, visit, 4, 0, crash) == [(1, 2, 0.0)]     # same large toll: few words needed


def test_a_merge_moves_watched_place_alerts_before_deleting():
    # 24 Dec 2026: the clean-up stopped at #24661, a crash near a watched toll plaza
    seen = []

    class Cur(_Cur):
        def execute(self, sql, params=None): seen.append(" ".join(sql.split()))
        def fetchone(self): return [{"id": 2}]
    conn = type("C", (), {"cursor": lambda self: Cur([]), "commit": lambda self: None})()
    dedup.merge_incident(conn, 1, 2)
    at = lambda start: next(i for i, q in enumerate(seen) if q.startswith(start))
    assert "merged_watch_hits" in seen[0]
    assert at("update watch_hit") < at("delete from watch_hit") < at("delete from incident where")


def test_the_rule_is_on_only_for_states_whose_pairs_were_read():
    import json
    import pathlib
    cfg = json.loads((pathlib.Path(__file__).parent.parent / "config/config_settings.json").read_text())
    assert cfg["settings"]["dedup"]["same_story_states"] == ["Uttar Pradesh", "Bihar", "Rajasthan", "Delhi", "Haryana"]


def test_refusal_pages_are_not_articles():
    assert is_block_page("Access Denied\nYou don't have permission to access \"http://x/city/delhi-bus-accident\"")
    assert is_block_page("Checking your browser\nThis is a one-time check") and not is_block_page("")
    assert not is_block_page("Access denied to residents as road caves in. " + "Officials said. " * 120)
    assert not is_block_page("Eight people were killed after a bus hit pedestrians in Delhi.")
