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


def same_account(a: dict, b: dict, weights: dict[str, float]) -> bool:
    """is_same_crash trusts pins, and records without a pin of their own share their town's:
    on 24 Dec 2026 three deaths in the Sangam Vihar bus crash were merged into the pothole
    video from the same colony. The summaries must tell one event, or both report the same
    large toll (a condolence visit and a crash report share few words)."""
    return big_toll_matches(a, b) or account_overlap(a, b, weights) >= SAME_ACCOUNT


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


# "Saraura Kala" and "Saraura Khurd" are two villages: the greater and the lesser
_TWIN = {"kala": "greater", "kalan": "greater", "buzurg": "greater", "bujurg": "greater",
         "khurd": "lesser", "khurda": "lesser"}
_STRUCTURE = re.compile(r"\b(over\s?bridge|fly\s?over|under\s?pass|bridge|culvert|pulia|setu|rob)\b", re.I)


def _twins(r: dict) -> set:
    return {_TWIN[w] for w in re.findall(r"[a-z]+", (r.get("location") or "").lower()) if w in _TWIN}


def same_place(a: dict, b: dict, exact: bool = False) -> bool:
    """By name, not by pin: every village without its own pin shares its town's, so two
    different places can lie 0 m apart. a/b carry "names" (place_names) and "location".

    exact: the names must match both ways. For complaints: one paper reports ward after
    ward and lane after lane, and "Sharda Nagar, Ward 14" also fits every lane in it."""
    na, nb = a["names"], b["names"]
    if not na or not nb:
        return False
    if _twins(a) and _twins(b) and not _twins(a) & _twins(b):
        return False
    if exact and bool(_STRUCTURE.search(a.get("location") or "")) != bool(_STRUCTURE.search(b.get("location") or "")):
        return False                            # the overbridge is not the ward road beside it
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


# "Badhpur area", "Mirzamurad thana area": a police-station area holds dozens of villages
_AREA = re.compile(r"([\w\u0900-\u097f-]+(?:\s+[\w\u0900-\u097f-]+)?)\s+(?:police station|thana|kotwali|"
                   r"tehsil|block|area)\b", re.I)
_FILLER = {"near", "the", "of", "to", "and", "in", "on", "at", "from", "off", "area", "road", "marg", "main",
           "village", "district", "ward", "no", "front", "city", "police", "station", "thana", "uttar", "pradesh",
           "delhi", "new", "india"}


def _split_names(r: dict) -> tuple[set, set]:
    """(names of the spot itself, names that are only the surrounding area)."""
    words = {w.lower() for m in _AREA.findall(r.get("location") or "") for w in re.split(r"[\s-]+", m)}
    area = {n for n in r["names"] if any(placematch.similar(n, w) for w in words)}
    return set(r["names"]) - area, area


def _left_over(x: set, y: set) -> set:
    return {t for t in x if not any(placematch.similar(t, u) for u in y)}


def small_crash_place_ok(a: dict, b: dict) -> bool:
    """Same village or same police-station area is not the same spot. When each report names
    a spot the other does not, only an identical date and toll makes them one crash."""
    (sa, _), (sb, _) = _split_names(a), _split_names(b)
    same_day = bool(a.get("crash_date") and a.get("crash_date") == b.get("crash_date"))
    same_toll = ((a.get("fatalities") or 0) == (b.get("fatalities") or 0)
                 and abs((a.get("injuries") or 0) - (b.get("injuries") or 0)) <= 1)
    shared_spot = sa - _left_over(sa, sb)
    if not shared_spot:                         # only the wider area is shared
        return not (sa and sb) and same_day and same_toll
    if _left_over(sa, sb) and _left_over(sb, sa):
        return same_day and same_toll
    return True


def same_wording(a: dict, b: dict) -> bool:
    """For complaints: compare every word of the address, also the ones the place matcher
    ignores (colony, temple, gate). Two spots in one ward share the ward and little else."""
    skip = [w for r in (a, b) for w in re.split(r"[\s-]+", (r.get("district") or "").lower())]
    wa, wb = ({w for w in re.findall(r"[^\W\d_]{3,}", (r.get("location") or "").lower())
               if w not in _FILLER and w not in skip} for r in (a, b))
    if not wa or not wb:
        return False
    shared = len(wa) - len(_left_over(wa, wb))
    return shared / (len(wa) + len(wb) - shared) >= 0.4


def big_toll_matches(a: dict, b: dict) -> bool:
    """A toll too large to occur twice at one named place in three days, so a two-line
    account needs no matching detail: three or more dead in both, or five or more
    casualties with the same dead and nearly the same injured."""
    fa, fb, ia, ib = (r.get(k) or 0 for k in ("fatalities", "injuries") for r in (a, b))
    return (min(fa, fb) >= 3 and toll_compatible(a, b)) or (
        min(fa + ia, fb + ib) >= 5 and fa == fb and abs(ia - ib) <= 1)


def _words(text: str) -> set[str]:
    return set(re.findall(r"[^\W_]{2,}", (text or "").lower()))


def word_weights(summaries: list[str]) -> dict[str, float]:
    """Rare words (a victim's name, an age) identify a crash; "motorcycle" does not."""
    df: dict[str, int] = {}
    for s in summaries:
        for w in _words(s):
            df[w] = df.get(w, 0) + 1
    return {w: max(0.0, math.log(len(summaries) / (1 + n))) for w, n in df.items()}


def account_overlap(a: dict, b: dict, weights: dict[str, float]) -> float:
    """0-1: how far the two summaries tell the same event. Address words are left out:
    two crashes on one road share those. Names are matched across spellings."""
    place = _words(a.get("location")) | _words(b.get("location"))
    wa, wb = (_words(r.get("summary")) - place for r in (a, b))
    small = min(sum(weights.get(w, 0) for w in s) for s in (wa, wb))
    if small <= 0:
        return 0.0
    shared = 0.0
    for w in wa:
        if w in wb:
            shared += weights.get(w, 0)
        elif len(w) > 4 and any(abs(len(u) - len(w)) < 3 and placematch.similar(w, u) for u in wb):
            shared += 0.8 * weights.get(w, 0)
    return shared / small


# 30 hand-read UP crash pairs, 24 Dec 2026: every true repeat scored 0.27 or more, five of
# the six false ones 0.15 or less.
SAME_ACCOUNT = 0.25
# Complaints: one paper works through a locality lane by lane, in the same week and much the
# same words. 45 least-alike of 216 public merges hand-read, 24 Dec 2026: four of the five
# wrong ones scored under 0.30 AND one report named a spot the other did not. Identical
# names may score low (a follow-up is a new text), so the score alone is not enough.
SAME_COMPLAINT = 0.30


def is_same_story(a: dict, b: dict, dist_m: float | None, overlap: float | None = None) -> bool:
    """Two reports of one event (pure). a/b need: published, crash_date, fatalities,
    injuries, defects (set), names, location. dist_m None = one of them has no pin.
    overlap = account_overlap of the two summaries, None when not measured."""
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
        if overlap is not None and overlap < SAME_ACCOUNT and not big_toll_matches(a, b):
            return False                        # same road, same week, another crash
        if not toll_compatible(a, b):
            # the first report of a disaster often says "several injured": same named
            # place, same stated date, one of the two a disaster -> an early count
            return bool(ca and cb and ca == cb and
                        max(a.get("fatalities") or 0, b.get("fatalities") or 0) >= 3)
        small = max(a.get("fatalities") or 0, b.get("fatalities") or 0) < 3 and not big_toll_matches(a, b)
        if small and not small_crash_place_ok(a, b):
            return False
        big = min(a.get("fatalities") or 0, b.get("fatalities") or 0) >= 3
        if not big and ((ca and ca > b["published"]) or (cb and cb > a["published"])):
            return False                        # printed before the other crash happened
        # a misread date must not split a disaster: nobody has two crashes with three or
        # more dead at one named place reported in the same three days
        return not dates_clash or big
    if overlap is not None and overlap < SAME_COMPLAINT:
        (sa, _), (sb, _) = _split_names(a), _split_names(b)
        if _left_over(sa, sb) or _left_over(sb, sa):
            return False                        # the next lane, not the same one
    return not dates_clash and bool(a["defects"] & b["defects"]) and same_wording(a, b)


def keep_order(r: dict) -> tuple:
    """Which record of a pair survives (lowest wins): the most public one, so a merge
    never hides a published report; then one with a pin; then the latest, whose toll has
    settled; then the more confident."""
    return (_STATUS_RANK.get(r.get("status"), 9), not r.get("located"),
            -(r["published"].toordinal() if r.get("published") else 0),
            -(r.get("confidence") or 0), r["id"])


def find_story_pairs(conn, states: list[str], lookback_days: int = 45) -> list[tuple]:
    """(keep_id, merge_id, dist_m or None) for `states` (config dedup.same_story_states)."""
    with conn.cursor() as cur:
        cur.execute("""
          select i.id, a.published_at::date, i.crash_date, i.fatalities, i.injuries,
                 i.location_text_best, i.road_name, i.admin_district, i.admin_state,
                 i.verification_status, i.extraction_confidence,
                 ST_Y(i.geom::geometry), ST_X(i.geom::geometry),
                 (select array_agg(d.defect_type) from incident_defect d where d.incident_id = i.id),
                 i.narrative_summary
          from incident i join source_article a on a.id = i.primary_source_id
          where i.admin_state = any(%s) and i.verification_status <> 'rejected'
            and a.published_at > now() - make_interval(days => %s)""", (states, lookback_days))
        recs = [story_record(row) for row in cur.fetchall()]
    return drop_kept_apart(story_pairs(recs), kept_apart(conn))


def story_record(row: tuple) -> dict:
    """One row of the query above, with the names that identify its spot."""
    from pipeline.processing.geocode import _other_towns
    (iid, pub, cd, f, j, loc, road, dist, st, status, conf, lat, lon, defects, summary) = row
    r = {"id": iid, "published": pub, "crash_date": cd, "fatalities": f, "injuries": j,
         "location": loc, "road_name": road, "district": dist, "state": st,
         "status": status, "confidence": conf, "lat": lat, "lon": lon,
         "summary": summary, "located": lat is not None, "defects": set(defects or []) - NOT_DEFECTS}
    r["names"] = place_names(r, _other_towns(st))
    return r


def story_pairs(recs: list[dict]) -> list[tuple]:
    """Every pair of records that is one story (pure): (keep_id, merge_id, dist_m or None)."""
    recs = sorted(recs, key=lambda r: (r["published"], r["id"]))
    weights = word_weights([r["summary"] or "" for r in recs])
    out = []
    for x, a in enumerate(recs):
        for b in recs[x + 1:]:
            if (b["published"] - a["published"]).days > STORY_DAYS:
                break
            if a["state"] != b["state"]:
                continue
            dist = _metres(a, b) if a["located"] and b["located"] else None
            if is_same_story(a, b, dist) and is_same_story(a, b, dist, account_overlap(a, b, weights)):
                keep, merge = sorted((a, b), key=keep_order)
                out.append((keep["id"], merge["id"], dist))
    return out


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


_PUBLIC = ("auto_published", "reviewed", "verified", "disputed")


def drop_held(conn, pairs: list[tuple], states) -> list[tuple]:
    """In a state whose new reports wait for a person (config confidence_gate.
    hold_new_states), a published report does not take over an unchecked one: the merge
    would put its defects, quotes and source on the public page. The pair joins on the
    first run after the new report is published."""
    if not pairs or not states:
        return pairs
    with conn.cursor() as cur:
        cur.execute("""select id, verification_status = any(%s), lower(coalesce(admin_state, ''))
                       from incident where id = any(%s)""",
                    (list(_PUBLIC), sorted({i for p in pairs for i in p[:2]})))
        info = {i: (pub, st) for i, pub, st in cur.fetchall()}
    held = {s.lower() for s in states}
    return [p for p in pairs if not any(
        info.get(x, (False, ""))[0] and info[x][1] in held and not info.get(y, (False, ""))[0]
        for x, y in (p[:2], p[1::-1]))]


def find_pairs(conn) -> list[tuple[int, int, float]]:
    """Candidate (keep_id, merge_id, dist_m) pairs, keep = higher confidence."""
    cfg = configload.settings()["dedup"]
    with conn.cursor() as cur:
        cur.execute("""
          select a.id, b.id, ST_Distance(a.geom, b.geom),
                 a.crash_date, b.crash_date, a.fatalities, b.fatalities,
                 a.injuries, b.injuries, a.extraction_confidence, b.extraction_confidence,
                 a.verification_status, b.verification_status,
                 a.narrative_summary, b.narrative_summary,
                 a.location_text_best, b.location_text_best
          from incident a
          join incident b on a.id < b.id
            and a.crash_date is not null and b.crash_date is not null
            and abs(a.crash_date - b.crash_date) <= %s
            and a.geom is not null and b.geom is not null
            and ST_DWithin(a.geom, b.geom, %s)""",
            (cfg["date_window_days"], cfg["spatial_window_m"]))
        rows = cur.fetchall()
        if not rows:
            return []
        # how telling each word is, from recent reports: "bus" says little, a name says a lot
        cur.execute("select narrative_summary from incident order by id desc limit 5000")
        # the pairs' own texts count too: an unknown word would weigh nothing
        weights = word_weights([t or "" for (t,) in cur.fetchall()]
                               + list({t or "" for r in rows for t in r[13:15]}))
        out = []
        for (ida, idb, dist, da, db_, fa, fb, ia, ib, ca, cb, sa, sb, ta, tb, la, lb) in rows:
            a = {"crash_date": da, "fatalities": fa, "injuries": ia, "summary": ta, "location": la}
            b = {"crash_date": db_, "fatalities": fb, "injuries": ib, "summary": tb, "location": lb}
            if (is_same_crash(a, b, dist, cfg["spatial_window_m"], cfg["date_window_days"])
                    and same_account(a, b, weights)):
                # the public record survives a merge with a hidden one; then confidence.
                # (Two published reports vanished into hidden records before 22 Dec 2026.)
                pub_a, pub_b = (s in ("human_approved", "auto_published") for s in (sa, sb))
                keep, merge = (ida, idb) if (pub_a, ca or 0) >= (pub_b, cb or 0) else (idb, ida)
                out.append((keep, merge, dist))
    return drop_kept_apart(out, kept_apart(conn))


def merge_incident(conn, keep_id: int, merge_id: int) -> None:
    with conn.cursor() as cur:
        # everything needed to undo the merge: the record, its defects, sources and alerts, and
        # the defects the surviving record had before it took these over
        cur.execute("""
          select to_jsonb(i) || jsonb_build_object(
            'merged_defects', (select coalesce(jsonb_agg(to_jsonb(d)), '[]') from incident_defect d
                               where d.incident_id = i.id),
            'merged_sources', (select coalesce(jsonb_agg(to_jsonb(s)), '[]') from incident_source s
                               where s.incident_id = i.id),
            'merged_watch_hits', (select coalesce(jsonb_agg(to_jsonb(w)), '[]') from watch_hit w
                                  where w.incident_id = i.id),
            'kept_defects_before', (select coalesce(jsonb_agg(to_jsonb(d)), '[]') from incident_defect d
                                    where d.incident_id = %s))
          from incident i where i.id = %s""", (keep_id, merge_id))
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
        # watched-place alerts follow the report; one the surviving record already has is dropped
        cur.execute("""
          update watch_hit w set incident_id=%s where w.incident_id=%s and not exists (
            select 1 from watch_hit k where k.incident_id=%s and k.site_id=w.site_id
              and k.article_id is not distinct from w.article_id and k.match_kind=w.match_kind)""",
                    (keep_id, merge_id, keep_id))
        cur.execute("delete from watch_hit where incident_id=%s", (merge_id,))
        cur.execute("delete from incident where id=%s", (merge_id,))
        cur.execute("""
          insert into review_action (entity_type, entity_id, reviewer, action, before_json, note)
          values ('incident', %s, 'pipeline:dedup', 'merge', %s::jsonb, %s)""",
            (keep_id, json.dumps(before, default=str),
             f"auto-merged incident #{merge_id} into #{keep_id}"))
    conn.commit()


def run(max_rounds: int = 4, story_days: int = 45) -> dict:
    """Merge until stable. Pairs are recomputed each round because merges are
    transitive (A~B, B~C: after B->A, C must re-pair against A, not the dead B).
    story_days: how far back the same-story rule looks; the nightly 45 is enough once
    older records have been through it (recompute --story-days N, once per new state)."""
    merged = found = 0
    with connect() as conn:
        cfg = configload.settings()
        states = cfg["dedup"].get("same_story_states") or []
        hold = (cfg.get("confidence_gate") or {}).get("hold_new_states")
        for _ in range(max_rounds):
            pairs = find_pairs(conn)
            if states:
                pairs += find_story_pairs(conn, states, story_days)
            pairs = drop_held(conn, pairs, hold)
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
