"""Article→incident dedup (BUILD_SPEC §7.5): merge incidents describing the SAME crash.

Match rule (pure function, unit-tested): crash_date within ±1 day AND spatial distance
≤ dedup.spatial_window_m AND casualties compatible (|Δfatalities| ≤ 1, |Δinjuries| ≤ 3).
Undated or ungeocoded incidents never merge under this rule. is_same_story below covers
them, for the states listed in config dedup.same_story_states.

Merge keeps the higher-extraction-confidence incident as canonical, moves sources and
defects across (deduped by type, max confidence), and audit-logs to review_action.

Kept apart: a review_action row with action 'split' and after_json.keep_apart_from
says two incidents were un-merged on purpose. The match rule cannot tell them apart
(same day, same town), so such a pair is never offered for merging again.
"""
import json
import math
import re
from datetime import date

from pipeline import configload
from pipeline.db import connect
from pipeline.processing import placematch

NOT_DEFECTS = {"other_infrastructure", "no_infrastructure_defect_identified"}


def is_same_crash(a: dict, b: dict, dist_m: float, spatial_window_m: float = 1000,
                  date_window_days: int = 1) -> bool:
    """Pure decision rule — a/b need: crash_date (date|None), fatalities, injuries."""
    if not a.get("crash_date") or not b.get("crash_date"):
        return False
    dd = abs((a["crash_date"] - b["crash_date"]).days)
    if dd > date_window_days:
        return False
    if dist_m is None or dist_m > spatial_window_m:
        return False
    if abs((a.get("fatalities") or 0) - (b.get("fatalities") or 0)) > 1:
        return False
    if abs((a.get("injuries") or 0) - (b.get("injuries") or 0)) > 3:
        return False
    return True


# ------------------------------------------------------------ one story, many papers
# A big crash is covered by dozens of papers, and small outlets rewrite whatever a big
# one publishes. Copied text is dropped at collection (simhash); a REWRITE is a new text
# about the same event and only comparing the events can catch it. is_same_crash cannot:
# it needs a date on both sides (90% of public reports have none), and a rising toll or a
# missing pin defeats it. The Delhi bus crash of 21 Dec 2026 stood as 12 records.
STORY_DAYS = 3            # two papers on one event publish within days of each other
STORY_KM = 3.0            # pins of one place differ: village centre, road, landmark
TOLL_DRIFT = 0.34         # tolls rise as a story develops: 6 dead at noon, 8 by night
PLACE_SHARE = 0.6         # share of the shorter description's place names found in the other
_NUMBERED = re.compile(r"\b(sector|block|ward|gate|phase|pillar|pocket)\s*(?:no\.?|number)?\s*-?\s*(\d+)", re.I)
_STATUS_RANK = {"human_approved": 0, "auto_published": 1, "auto": 2, "needs_human": 3,
                "reviewed": 4, "machine_ok": 5, "archived": 6}


def _toll(r: dict) -> int:
    return (r.get("fatalities") or 0) + (r.get("injuries") or 0)


def toll_compatible(a: dict, b: dict) -> bool:
    for key, slack in (("fatalities", 1), ("injuries", 3)):
        x, y = a.get(key) or 0, b.get(key) or 0
        if abs(x - y) > max(slack, TOLL_DRIFT * max(x, y)):
            return False
    return True


def place_names(r: dict, other_towns: frozenset = frozenset()) -> frozenset:
    """The names that identify the spot; district, state and direction names are out."""
    s = placematch.stated_names(r.get("location"), r.get("road_name"), None,
                                r.get("district"), r.get("state"), other_towns)
    return frozenset((s.road | s.place) - s.weak)


def same_place(a: dict, b: dict, exact: bool = False) -> bool:
    """By name, not by pin: every village without its own pin shares its town's, so two
    different places can lie 0 m apart. a/b carry "names" (place_names) and "location".

    exact: the names must match both ways. For complaints: one paper reports ward after
    ward and lane after lane, and "Sharda Nagar, Ward 14" also fits every lane in it."""
    na, nb = a["names"], b["names"]
    if not na or not nb:
        return False
    small, large = (na, nb) if len(na) <= len(nb) else (nb, na)
    shared = [t for t in small if any(placematch.similar(t, u) for u in large)]
    if not any(not placematch._is_highway_ref(t) for t in shared):
        return False                            # "NH-27" alone is not a place
    total = len(small) + len(large) - len(shared) if exact else len(small)
    if len(shared) / total < PLACE_SHARE:
        return False
    num_a, num_b = ({(k.lower(), n) for k, n in _NUMBERED.findall(r.get("location") or "")} for r in (a, b))
    for kind in {k for k, _ in num_a} & {k for k, _ in num_b}:
        if not {x for x in num_a if x[0] == kind} & {x for x in num_b if x[0] == kind}:
            return False                        # Dwarka Sector 3 is not Dwarka Sector 13
    return True


def is_same_story(a: dict, b: dict, dist_m: float | None) -> bool:
    """Two reports of one event (pure). a/b need: published, crash_date, fatalities,
    injuries, defects (set), names, location. dist_m None = one of them has no pin."""
    if not a.get("published") or not b.get("published"):
        return False
    if abs((a["published"] - b["published"]).days) > STORY_DAYS:
        return False
    if dist_m is not None and dist_m > STORY_KM * 1000:
        return False
    if dist_m is None and (a.get("state") or "").lower() != "delhi":
        # no pin to compare: a big state has many villages of one name, so the district
        # must be stated and equal (Delhi is one city, and papers name its districts loosely)
        da, db_ = ((r.get("district") or "").strip().lower() for r in (a, b))
        if not da or da != db_:
            return False
    if not same_place(a, b, exact=not (_toll(a) or _toll(b))):
        return False
    ca, cb = a.get("crash_date"), b.get("crash_date")
    dates_clash = bool(ca and cb and abs((ca - cb).days) > 1)
    if bool(_toll(a)) != bool(_toll(b)):
        return False                            # a crash and a complaint about the road
    if _toll(a):
        if not toll_compatible(a, b):
            # the first report of a disaster often says "several injured": same named
            # place, same stated date, one of the two a disaster -> an early count
            return bool(ca and cb and ca == cb and
                        max(a.get("fatalities") or 0, b.get("fatalities") or 0) >= 3)
        # a misread date must not split a disaster: nobody has two crashes with three or
        # more dead at one named place reported in the same three days
        return not dates_clash or min(a.get("fatalities") or 0, b.get("fatalities") or 0) >= 3
    return not dates_clash and bool(a["defects"] & b["defects"])


def keep_order(r: dict) -> tuple:
    """Which record of a pair survives (lowest wins): the most public one, so a merge
    never hides a published report; then one with a pin; then the latest, whose toll has
    settled; then the more confident."""
    return (_STATUS_RANK.get(r.get("status"), 9), not r.get("located"),
            -(r["published"].toordinal() if r.get("published") else 0),
            -(r.get("confidence") or 0), r["id"])


def find_story_pairs(conn, states: list[str], lookback_days: int = 45) -> list[tuple]:
    """(keep_id, merge_id, dist_m or None) for `states` (config dedup.same_story_states)."""
    from pipeline.processing.geocode import _other_towns
    with conn.cursor() as cur:
        cur.execute("""
          select i.id, a.published_at::date, i.crash_date, i.fatalities, i.injuries,
                 i.location_text_best, i.road_name, i.admin_district, i.admin_state,
                 i.verification_status, i.extraction_confidence,
                 ST_Y(i.geom::geometry), ST_X(i.geom::geometry),
                 (select array_agg(d.defect_type) from incident_defect d where d.incident_id = i.id)
          from incident i join source_article a on a.id = i.primary_source_id
          where i.admin_state = any(%s) and i.verification_status <> 'rejected'
            and a.published_at > now() - make_interval(days => %s)""", (states, lookback_days))
        rows = cur.fetchall()
    recs = []
    for (iid, pub, cd, f, j, loc, road, dist, st, status, conf, lat, lon, defects) in rows:
        r = {"id": iid, "published": pub, "crash_date": cd, "fatalities": f, "injuries": j,
             "location": loc, "road_name": road, "district": dist, "state": st,
             "status": status, "confidence": conf, "lat": lat, "lon": lon,
             "located": lat is not None, "defects": set(defects or []) - NOT_DEFECTS}
        r["names"] = place_names(r, _other_towns(st))
        recs.append(r)
    recs.sort(key=lambda r: (r["published"], r["id"]))
    out = []
    for x, a in enumerate(recs):
        for b in recs[x + 1:]:
            if (b["published"] - a["published"]).days > STORY_DAYS:
                break
            if a["state"] != b["state"]:
                continue
            dist = _metres(a, b) if a["located"] and b["located"] else None
            if is_same_story(a, b, dist):
                keep, merge = sorted((a, b), key=keep_order)
                out.append((keep["id"], merge["id"], dist))
    return drop_kept_apart(out, kept_apart(conn))


def _metres(a: dict, b: dict) -> float:
    la, lb = math.radians(a["lat"]), math.radians(b["lat"])
    x = math.radians(b["lon"] - a["lon"]) * math.cos((la + lb) / 2)
    return 6371000 * math.hypot(x, lb - la)


def kept_apart(conn) -> set[frozenset]:
    """Pairs un-merged on purpose: {frozenset({id_a, id_b}), ...}."""
    with conn.cursor() as cur:
        cur.execute("""
          select entity_id, after_json->>'keep_apart_from' from review_action
          where entity_type = 'incident' and action = 'split'
            and jsonb_exists(after_json, 'keep_apart_from')""")
        out = set()
        for a, b in cur.fetchall():
            try:
                out.add(frozenset((int(a), int(b))))
            except (TypeError, ValueError):
                continue                        # a marker we cannot read blocks nothing
        return out


def drop_kept_apart(pairs: list[tuple], apart: set[frozenset]) -> list[tuple]:
    return [p for p in pairs if frozenset(p[:2]) not in apart]


def find_pairs(conn) -> list[tuple[int, int, float]]:
    """Candidate (keep_id, merge_id, dist_m) pairs, keep = higher confidence."""
    cfg = configload.settings()["dedup"]
    with conn.cursor() as cur:
        cur.execute("""
          select a.id, b.id, ST_Distance(a.geom, b.geom),
                 a.crash_date, b.crash_date, a.fatalities, b.fatalities,
                 a.injuries, b.injuries, a.extraction_confidence, b.extraction_confidence,
                 a.verification_status, b.verification_status
          from incident a
          join incident b on a.id < b.id
            and a.crash_date is not null and b.crash_date is not null
            and abs(a.crash_date - b.crash_date) <= %s
            and a.geom is not null and b.geom is not null
            and ST_DWithin(a.geom, b.geom, %s)""",
            (cfg["date_window_days"], cfg["spatial_window_m"]))
        out = []
        for (ida, idb, dist, da, db_, fa, fb, ia, ib, ca, cb, sa, sb) in cur.fetchall():
            a = {"crash_date": da, "fatalities": fa, "injuries": ia}
            b = {"crash_date": db_, "fatalities": fb, "injuries": ib}
            if is_same_crash(a, b, dist, cfg["spatial_window_m"], cfg["date_window_days"]):
                # the public record survives a merge with a hidden one; then confidence.
                # (Two published reports vanished into hidden records before 22 Dec 2026.)
                pub_a, pub_b = (s in ("human_approved", "auto_published") for s in (sa, sb))
                keep, merge = (ida, idb) if (pub_a, ca or 0) >= (pub_b, cb or 0) else (idb, ida)
                out.append((keep, merge, dist))
    return drop_kept_apart(out, kept_apart(conn))


def merge_incident(conn, keep_id: int, merge_id: int) -> None:
    with conn.cursor() as cur:
        cur.execute("select row_to_json(i) from incident i where id=%s", (merge_id,))
        before = cur.fetchone()[0]
        # sources across (match_confidence 0.9 = auto-merged)
        cur.execute("""
          insert into incident_source (incident_id, source_article_id, match_confidence)
          select %s, source_article_id, 0.9 from incident_source where incident_id=%s
          on conflict do nothing""", (keep_id, merge_id))
        # defects across, then dedupe by type keeping max confidence
        cur.execute("update incident_defect set incident_id=%s where incident_id=%s",
                    (keep_id, merge_id))
        cur.execute("""
          delete from incident_defect a using incident_defect b
          where a.incident_id=b.incident_id and a.defect_type=b.defect_type
            and (a.defect_confidence < b.defect_confidence
                 or (a.defect_confidence = b.defect_confidence and a.id > b.id))
            and a.incident_id=%s""", (keep_id,))
        cur.execute("delete from incident where id=%s", (merge_id,))
        cur.execute("""
          insert into review_action (entity_type, entity_id, reviewer, action, before_json, note)
          values ('incident', %s, 'pipeline:dedup', 'merge', %s::jsonb, %s)""",
            (keep_id, json.dumps(before, default=str),
             f"auto-merged incident #{merge_id} into #{keep_id}"))
    conn.commit()


def run(max_rounds: int = 4) -> dict:
    """Merge until stable. Pairs are recomputed each round because merges are
    transitive (A~B, B~C: after B->A, C must re-pair against A, not the dead B)."""
    merged = found = 0
    with connect() as conn:
        states = configload.settings()["dedup"].get("same_story_states") or []
        for _ in range(max_rounds):
            pairs = find_pairs(conn)
            if states:
                pairs += find_story_pairs(conn, states)
            found += len(pairs)
            if not pairs:
                break
            gone: set[int] = set()
            progressed = False
            for keep, merge, dist in pairs:
                if keep in gone or merge in gone:
                    continue                    # references an id merged this round
                print(f"  merging #{merge} -> #{keep} "
                      f"({'one has no pin' if dist is None else f'{dist:.0f} m apart'})")
                merge_incident(conn, keep, merge)
                gone.add(merge)
                merged += 1
                progressed = True
            if not progressed:
                break
    return {"pairs_found": found, "merged": merged}
