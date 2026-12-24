#!/usr/bin/env python3
"""Pipeline CLI (Phase 2: collect).

Examples:
  python -m pipeline.run collect --district Supaul
  python -m pipeline.run collect --state Bihar --days 3 --max-per-query 10
  python -m pipeline.run collect --district Coimbatore --no-fetch     # list URLs only
  python -m pipeline.run collect --gdelt hi,en --timespan 1d
Storage: Postgres if DATABASE_URL is set, else data/source_article.jsonl (--jsonl forces file mode).
"""
import argparse
import hashlib
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pipeline import configload                       # noqa: E402
from pipeline.collectors import gdelt as gdelt_mod    # noqa: E402
from pipeline.collectors import rss                   # noqa: E402
from pipeline.fetch import fetch_article              # noqa: E402
from pipeline.store import GNEWS_LIKE, get_store      # noqa: E402


# Share of collected feed items that may end a run without a usable publisher URL before
# the run is called a failure. Unresolved items are never fetched and never extracted, so
# this is the rate at which collection is silently thrown away.
UNRESOLVED_MAX_SHARE = 0.25


def resolver_alarm(r: dict | None) -> str | None:
    """Whether the Google News resolver lost enough of this run's collection to fail it.

    Judged on how many feed items ended up with a usable publisher URL — NOT on the hit
    rate among attempts. The circuit breaker stops attempting after 25 consecutive
    failures, which pins `failed` at ~25 no matter how bad things get, so an
    ok/(ok+failed) test climbs towards 100% exactly as the run loses more articles. On
    1 Aug 2026 it read 1159/1186 = 98% while 2,618 of 5,069 items (52%) went unresolved
    and therefore unfetchable. A canary that a working circuit breaker silences is not a
    canary. (Kept pure so the arithmetic is testable without a pipeline run.)
    """
    if not isinstance(r, dict):
        return None
    got = sum(r.get(k, 0) for k in ("ok", "hit_mem", "hit_disk", "decoded_b64"))
    lost = r.get("failed", 0) + r.get("skipped_throttled", 0)
    total = got + lost
    if total < 50 or lost / total <= UNRESOLVED_MAX_SHARE:
        return None
    return (f"Google News resolver left {lost} of {total} feed items unresolved "
            f"({lost / total:.0%}) — {r.get('failed', 0)} failed, "
            f"{r.get('skipped_throttled', 0)} skipped after the breaker tripped. Those "
            f"articles cannot be fetched and are being dropped")


# The resolver canary fails the run only when the aged unresolved pile is BOTH large
# and growing. Floor: below ~2 days of arrivals the pile is routine churn. Growth
# margin: day-to-day noise in feed volume; a genuine recovery failure adds 1,000+/day.
RESOLVER_BACKLOG_FLOOR = 2000
RESOLVER_BACKLOG_GROWTH_MIN = 250
RETRY_STRANDED_LIMIT = 300    # real-URL 'new' rows retry_stranded gives a first pass per run


def stranded_ttl_due(stranded_count: int, per_run_limit: int = RETRY_STRANDED_LIMIT) -> bool:
    """Whether hygiene may expire old real-URL 'new' rows this run.

    The stranded TTL assumes retry_stranded has already given every row its first pass,
    so only rows that keep RAISING on fetch are left for it. True at steady state, false
    while a backlog exists: retry_stranded takes the NEWEST rows and the TTL would take
    every row over 30 days — on 7 Oct 2026 that was 3,544 of the 4,633 waiting, ~1,200
    of them from outlets that recover text 83% of the time — before any had been tried.
    So the TTL waits until the whole pile fits in one retry pass. (Pure for testability.)
    """
    return stranded_count <= per_run_limit


def resolver_canary(share_alarm: str | None, aged_now: int | None,
                    aged_prev: int | None) -> str | None:
    """Whether this run's resolver loss should FAIL the run, given the recovery path.

    Since 14 Aug 2026 Google hard-blocks fresh decodes from GitHub runner IPs while a
    nightly Mac-IP sweep (scheduled task defect-repo-url-sweep) recovers the refused
    items within a day. Per-run loss alone therefore reads permanently red — and a
    permanently red pipeline trains everyone to ignore real failures. So: the per-run
    loss (resolver_alarm) demotes to a stats warning, and the run fails only when the
    >48h-old unresolved pile is large AND grew since the previous run — i.e. the
    recovery path is demonstrably not keeping up. No history (first run) and DB
    hiccups get grace: this guard's job is trend judgement, not liveness — collect's
    own canaries cover liveness. (Pure for testability.)
    """
    if not share_alarm:
        return None
    if aged_now is None or aged_prev is None:
        return None
    if aged_now < RESOLVER_BACKLOG_FLOOR:
        return None
    if aged_now - aged_prev < RESOLVER_BACKLOG_GROWTH_MIN:
        return None
    return (f"{share_alarm} — AND the >48h unresolved backlog grew "
            f"{aged_prev} -> {aged_now}: the retry path is not keeping up")


def process_canary(p_stats, budget_stopped: bool) -> str | None:
    """Whether the process stage silently did nothing, which should FAIL the run.

    Reads the counters cmd_process RETURNS — until 21 Sep 2026 it returned None,
    cmd_daily's stage() recorded the string "done" instead, and the isinstance
    gate meant this canary had been dead since it was written (the same gap made
    health.extraction_alive alert daily on a coalesced 0). loaded > 0: an empty
    queue is a quiet day, not a failure — extraction_alive's fetched==0 guard,
    mirrored. (Pure for testability.)
    """
    if not isinstance(p_stats, dict):
        return None
    # A stage that stopped itself on purpose before the first article is not broken:
    # on a day whose morning run already spent past extraction's budget share, the
    # afternoon run loads the queue and the EXTRACTION BUDGET STOP fires at once. That
    # share (0.5-0.85) sits below cmd_daily's 0.9 budget_stopped line, so without this
    # the canary would read a deliberate stop as "extraction is broken" and fail the run.
    if p_stats.get("stopped_reason") in ("extraction_budget", "api_monthly_limit"):
        return None
    did_work = (p_stats.get("extracted", 0) + p_stats.get("extracted_light", 0)
                + p_stats.get("irrelevant", 0) + p_stats.get("prefiltered", 0))
    if did_work == 0 and p_stats.get("loaded", 0) > 0 and not budget_stopped:
        return ("process loaded articles but handled 0 with budget remaining "
                "(relevance/extraction is broken?)")
    return None


# ------------------------------------------------------------------ budget day
# The per-DAY LLM budget and daily.yml's self-healing guard must agree on what
# "today" is. The guard counts IST days (a success at 01:33 IST is "today's run");
# the meter used to count UTC days via Postgres current_date (the DB session is
# UTC). A run starting 18:30–24:00Z (00:00–05:30 IST) therefore inherited the
# previous IST day's spend, hit the budget stop before touching the queue, and
# still counted as the day's success — so the real morning cron went retry-only
# and nothing was extracted all day (14 Oct 2026). Both clocks now use Asia/Kolkata.
BUDGET_TZ = "Asia/Kolkata"
_IST = timezone(timedelta(hours=5, minutes=30))   # no DST in India; same offset the guard uses


def budget_day(now: datetime | None = None) -> date:
    """The calendar day the LLM budget is counted over: today in IST."""
    now = now or datetime.now(timezone.utc)
    return now.astimezone(_IST).date()


def prior_spend_today(cur, run_id: int, now: datetime | None = None) -> float:
    """USD already spent today (IST) by the OTHER pipeline_run rows, so a retry
    run can never double the daily cap.

    Each run records llm_spend_usd INCLUSIVE of the baseline it inherited (see
    llmcost.set_baseline) — the day's running total when it finished — so the
    spend so far is the MAX of those values, not their sum: summing double-counts
    as soon as a day has two earlier runs (5 + (5+3) = 13 for a real 8)."""
    cur.execute("""select (stage_stats->>'llm_spend_usd')::numeric
                     from pipeline_run
                    where (started_at at time zone %s::text)::date = %s
                      and id <> %s
                      and stage_stats->>'llm_spend_usd' is not null""",
                (BUDGET_TZ, budget_day(now), run_id))
    return max((float(v) for (v,) in cur.fetchall()), default=0.0)


# --------------------------------------------------------------- geocode queue
# Which rows the daily geocode budget (1,000/run) is spent on. 14 Oct 2026: `where
# geom is null limit N` with no order kept re-trying the ~3,000-row hard tail the Mac
# passes had already failed on (~50 located per 1,000) while fresh incidents got
# ~1-in-3 odds per run. geocode_attempted_at (migration 015) orders the queue:
# never-attempted first, newest first, then least-recently attempted — the tail is
# still revisited, just after the new work. Every row tried is stamped, hit or miss.
def geocode_pending_query(limit: int) -> tuple[str, tuple]:
    """Unlocated incidents for the main pass, with the source article's state/district
    as fallback anchors (extraction may have returned null)."""
    return ("""select i.id, i.location_text_best, i.road_name, i.admin_city,
                      coalesce(i.admin_district, a.district),
                      coalesce(i.admin_state, a.state),
                      i.admin_state is null and a.state is not null
               from incident i
               left join source_article a on a.id = i.primary_source_id
               where i.geom is null
               order by i.geocode_attempted_at nulls first, i.id desc
               limit %s""", (limit,))


def geocode_rescue_query(limit: int) -> tuple[str, tuple]:
    """Queue items stuck below the 0.6 publish bar, for the Mapbox rescue pass."""
    return ("""select i.id, i.location_text_best, i.road_name, i.admin_city,
                      coalesce(i.admin_district, a.district),
                      coalesce(i.admin_state, a.state), i.geocode_confidence,
                      i.verification_status
               from incident i
               left join source_article a on a.id = i.primary_source_id
               where i.verification_status in ('auto','needs_human','archived')
                 and (i.geocode_confidence is null or i.geocode_confidence < 0.6)
               order by i.geocode_attempted_at nulls first, i.id desc
               limit %s""", (limit,))


def mark_geocode_attempted(cur, ids) -> None:
    """Stamp every row a pass tried, located or not — one statement, not one per row."""
    ids = list(ids)
    if ids:
        cur.execute("update incident set geocode_attempted_at = now() where id = any(%s)", (ids,))


# ------------------------------------------------------------ district cadence
# 3.5-month funnel (16 Oct 2026): yield per district ranged 135 -> 0 pins per 1,000
# articles with no clean cut-off: the top-10 districts gave 19% of pins, the bottom
# half still 23%, only one district gave nothing. So districts are not pruned; they are
# queried on a cadence by recent yield: top third daily, middle third every other day,
# bottom third every third day. Each class is spread across days (hash of the district)
# so the daily query count stays even, and a district's collection window grows with
# its cadence (when:2d -> when:3d) so no story falls between two queries. Districts
# with too few recent articles to rate, new ones included, run daily.
CADENCE_WINDOW_DAYS = 60
CADENCE_MIN_ARTICLES = 100

DISTRICT_YIELD_SQL = f"""
  with a as (select state, district, count(*) n
             from source_article
             where created_at >= now() - interval '{CADENCE_WINDOW_DAYS} days'
               and processing_status in ('fetched', 'extracted', 'irrelevant')
             group by 1, 2),
       p as (select sa.state, sa.district, count(*) pins
             from incident i join source_article sa on sa.id = i.primary_source_id
             where i.verification_status in ('auto_published', 'reviewed', 'verified')
               and sa.created_at >= now() - interval '{CADENCE_WINDOW_DAYS} days'
             group by 1, 2)
  select a.state, a.district, a.n, coalesce(p.pins, 0)
  from a left join p on p.state = a.state and p.district = a.district"""


def district_yield_ranks(rows, min_articles: int = CADENCE_MIN_ARTICLES) -> dict:
    """{(state, district): rank fraction in [0, 1) by pins per article, best first;
    None for districts with fewer than min_articles recent articles (pure)."""
    rated = sorted(((s, d, pins / n) for s, d, n, pins in rows if n >= min_articles),
                   key=lambda r: -r[2])
    out = {(s, d): i / len(rated) for i, (s, d, _) in enumerate(rated)}
    for s, d, _n, _pins in rows:
        out.setdefault((s, d), None)
    return out


def district_cadence(rank_fraction: float | None) -> int:
    """Days between queries: 1 for the top third (and unrated), 2 middle, 3 bottom."""
    if rank_fraction is None or rank_fraction < 1 / 3:
        return 1
    return 2 if rank_fraction < 2 / 3 else 3


def district_due(cadence: int, day_ordinal: int, salt: str) -> bool:
    """Every district runs exactly once per cadence cycle, offset by a stable hash so
    one class does not all land on the same day."""
    if cadence <= 1:
        return True
    h = int(hashlib.sha1(salt.encode("utf-8")).hexdigest()[:8], 16)
    return (day_ordinal + h) % cadence == 0
# ------------------------------------------------------------ review-queue TTL
# 16 Oct 2026: 4,452 rows sat in needs_human against 66 human actions in 3.5 months.
# A review nobody gets to in 30 days is not going to happen; the row is archived
# (terminal, never public) with an audit row, and stays rescuable by the geocode
# rescue pass. auto_review.route_unresolved stops the unpublishable ones arriving.
REVIEW_TTL_DAYS = 30
ARCHIVE_STALE_REVIEW_SQL = f"""
  update incident set verification_status = 'archived', updated_at = now()
  where verification_status = 'needs_human'
    and updated_at < now() - interval '{REVIEW_TTL_DAYS} days'
  returning id"""


def tier_for(domain: str | None) -> str:
    if not domain:
        return "aggregator"
    dom = domain.lower().removeprefix("www.")
    if dom in configload.NATIONAL_DOMAINS:
        return "national"
    return configload.outlet_tiers().get(dom, "regional")


def collect_district(d: dict, store, args) -> dict:
    kw = configload.keywords()
    dcfg = configload.settings().get("dedup", {})
    ham_max = dcfg.get("simhash_hamming_max", 3)
    stats = {"queries": 0, "items": 0, "new": 0, "dup_url": 0, "near_dup": 0,
             "robots": 0, "errors": 0, "blocked": 0}
    # outlets measured at 3-5 pins per 1,000 articles (see rss.blocked_domain) are
    # dropped at the feed, before the resolver round-trip and the fetch
    ing = configload.settings().get("ingestion", {}) or {}
    blocked = ing.get("blocked_domains") or []
    skip = (lambda dom: rss.blocked_domain(dom, blocked)) if blocked else None
    # the second defect query slot follows the season (waterlogging Jun-Oct, lighting otherwise)
    season = rss.seasonal_term(ing.get("seasonal_query_term"), d.get("primary_language"), date.today().month)
    # a state with its own search list arrives with its queries already built (state_row)
    queries = d["_queries"] if "_queries" in d else rss.build_queries(
        d, kw, max_lang_terms=args.lang_terms, season_term=season)
    max_items = d.get("_max_per_query") or args.max_per_query
    # a dated backfill asks each query once per slice; the daily run asks it once
    asks = [(q, lang, {"window": w} if w else {}) for q, lang in queries
            for w in (getattr(args, "windows", None) or [None])]
    for query, lang, when in asks:
        stats["queries"] += 1
        try:
            before_blocked = rss.STATS.get("blocked_outlet", 0)
            items = rss.collect(query, lang, days=args.days,
                                max_items=max_items, resolve=True, skip=skip, **when)
            stats["blocked"] += rss.STATS.get("blocked_outlet", 0) - before_blocked
        except Exception as e:
            print(f"  WARN rss failed [{query}]: {e}")
            stats["errors"] += 1
            continue
        stats["items"] += len(items)
        for it in items:
            if store.seen_url(it.url):
                stats["dup_url"] += 1
                continue
            row = {"url": it.url, "outlet_name": it.source_name,
                   "outlet_tier": tier_for(it.source_domain), "language": it.language,
                   "state": d["state"], "district": d["district"],
                   "published_at": it.published_at, "raw_html": None,
                   "clean_text": None, "dedup_hash": None, "processing_status": "new"}
            # f must be (re)bound every item: a failed fetch leaves the try without
            # assigning it, and the log line below would otherwise read the previous
            # item's page — or crash unbound if the district's first fetch fails,
            # killing the whole collect stage (runs 44/46, 10-11 Aug).
            f = None
            if not args.no_fetch and it.resolved:
                try:
                    f = fetch_article(it.url, delay_s=args.delay)
                    if f.blocked_by_robots:
                        stats["robots"] += 1
                        continue
                    if f.clean_text and store.near_duplicate(
                            f.dedup_hash, district=d["district"], state=d["state"],
                            hamming_max=ham_max):
                        row["processing_status"] = "near_duplicate"
                        stats["near_dup"] += 1
                    else:
                        # 'new' means "not fetched yet". This row HAS been fetched — the
                        # Google link resolved and the page came back — so parking it at
                        # 'new' made it a lie, and one nothing could see: row.update()
                        # below replaces the redirector with the resolved publisher URL,
                        # and every 'new' consumer filters FOR the redirector. No fetch,
                        # no retry, no TTL, and health.py counted it in the same bucket
                        # as the Google backlog. 4,512 rows leaked 4 Jul-21 Sep 2026,
                        # ~72/day, 69% of them video pages that serve HTTP 200 with no
                        # article body. 'failed' is terminal and already in the
                        # vocabulary, and is exactly what cmd_retry_stranded and
                        # cmd_retry_unresolved do with the identical no-text case.
                        row["processing_status"] = (
                            "fetched" if f.clean_text else "failed")
                    # raw_html is NEVER stored: nothing in the pipeline reads it back
                    # (extraction/review/watch all use clean_text), and hoarding it blew
                    # the DB to 1.5GB and a disk-full outage (18 Jul). URLs allow
                    # re-fetching if a page is ever needed again.
                    row.update({"url": f.url, "raw_html": None,
                                "clean_text": f.clean_text, "dedup_hash": f.dedup_hash,
                                "published_at": f.published_at or it.published_at})
                except Exception as e:
                    print(f"  WARN fetch failed {it.url[:60]}: {e}")
                    stats["errors"] += 1
            if store.insert_article(row) is not None:
                stats["new"] += 1
                mark = row["processing_status"]
                print(f"  + [{mark}] ({it.language}) {(f.title if f and f.title else it.title)[:78]}")
    return stats


def state_row(state: str, ing: dict, month: int) -> dict | None:
    """The one collection row for a state with its own search list, or None (pure).

    It carries no district: a city-wide search says nothing about where in the city the
    story is, and the extractor reads that from the article."""
    queries, entry = rss.state_queries(
        ing.get("state_queries"), state, month,
        (ing.get("seasonal_query_term") or {}).get("monsoon_months"))
    if not queries:
        return None
    return {"state": state, "district": None, "primary_language": "mixed",
            "_queries": queries, "_max_per_query": entry.get("max_per_query"),
            "_replace": bool(entry.get("replace_district_queries"))}


def cmd_collect(args) -> None:
    store = get_store(force_jsonl=args.jsonl)
    try:
        if args.gdelt:
            for lang in args.gdelt.split(","):
                items = gdelt_mod.collect(lang.strip(), timespan=args.timespan)
                fresh = [i for i in items if i.url and not store.seen_url(i.url)]
                print(f"GDELT [{lang}]: {len(items)} items, {len(fresh)} new")
                for it in fresh[:args.max_per_query]:
                    store.insert_article({
                        "url": it.url, "outlet_name": it.source_domain,
                        "outlet_tier": tier_for(it.source_domain),
                        "language": it.language, "state": None, "district": None,
                        "published_at": it.published_at, "raw_html": None,
                        "clean_text": None, "dedup_hash": None,
                        "processing_status": "new"})
            print("counts:", store.counts())
            return

        rows = configload.districts()
        if args.district:
            rows = [r for r in rows if r["district"].lower() == args.district.lower()]
        elif args.state:
            rows = [r for r in rows if r["state"].lower() == args.state.lower()]
        if not rows:
            raise SystemExit("no matching district/state in config_districts_master")
        start = getattr(args, "date_from", None)
        if start:
            end = getattr(args, "date_to", None) or date.today()
            args.windows = rss.date_windows(start, end, args.slice_days)
            print(f"dated backfill {start}..{end}: {len(args.windows)} slice(s) per query")
        own = None
        if args.state and not args.district:
            own = state_row(rows[0]["state"], configload.settings().get("ingestion", {}) or {},
                            date.today().month)
            if own and own["_replace"]:
                rows = []
        skipped = 0
        if rows and not args.district and not getattr(args, "all_districts", False) and not args.jsonl:
            # cadence by recent yield (see district_cadence); --all-districts bypasses it
            from pipeline.db import connect
            with connect() as conn, conn.cursor() as cur:
                cur.execute(DISTRICT_YIELD_SQL)
                ranks = district_yield_ranks(cur.fetchall())
            today = date.today().toordinal()
            due = []
            for d in rows:
                cad = district_cadence(ranks.get((d["state"], d["district"])))
                if district_due(cad, today, f"{d['state']}/{d['district']}"):
                    due.append({**d, "_cadence": cad})
                else:
                    skipped += 1
            print(f"cadence: {len(due)} of {len(rows)} district(s) due today; "
                  f"{skipped} lower-yield district(s) wait for their turn")
            rows = due
        if own:
            print(f"{own['state']}: own search list, {len(own['_queries'])} queries"
                  + (" in place of its district searches" if own["_replace"] else ""))
            rows = [own, *rows]
        print(f"collecting {len(rows)} place(s), window {args.days}d…")
        total: dict = {}
        for d in rows:
            print(f"\n== {d['district'] or 'whole state'}, {d['state']} ({d['primary_language']})"
                  + (f" [every {d['_cadence']} days]" if d.get("_cadence", 1) > 1 else ""))
            d_args = argparse.Namespace(**vars(args))
            d_args.days = max(args.days, d.get("_cadence", 1))   # the window covers the gap
            st = collect_district(d, store, d_args)
            print(f"   {st}")
            for k, v in st.items():
                total[k] = total.get(k, 0) + v
        total["districts_skipped"] = skipped
        print(f"\nTOTAL {total}")
        print(f"resolver: {rss.STATS}")
        print("store counts:", store.counts())
        rss.save_cache()
        return total
    finally:
        store.close()


def cmd_retry_unresolved(args) -> dict:
    """Recover articles whose Google News link was left unresolved by the throttle.

    Nothing used to retry these: collect() stores them 'new' with the google URL, and
    every later stage reads 'fetched'. They simply accumulated (19,831 by 31 Jul 2026,
    ~800-1300/day). Resolution is free of LLM budget, so this runs every day; it stops
    early once the resolver trips its breaker rather than burning the run on calls
    Google is already refusing."""
    store = get_store(force_jsonl=args.jsonl)
    ham_max = configload.settings().get("dedup", {}).get("simhash_hamming_max", 3)
    stats = {"tried": 0, "resolved": 0, "fetched": 0, "dup_url": 0, "near_dup": 0,
             "no_text": 0, "robots": 0, "errors": 0, "still_unresolved": 0}
    try:
        # collect() may have tripped the breaker minutes ago; give the sweep its own
        # chance. Being wrong costs FAILURE_STREAK_TRIP failed calls, then it stops.
        rss.reset_breaker()
        rows = store.unresolved_articles(limit=args.limit)
        print(f"retrying {len(rows)} unresolved article(s)…")
        for a in rows:
            if rss.throttled():
                print("  resolver throttled — stopping; the rest wait for the next run")
                break
            stats["tried"] += 1
            url, ok = rss.resolve_url(a["url"])
            if not ok:
                stats["still_unresolved"] += 1
                continue
            stats["resolved"] += 1
            if store.seen_url(url):        # a sibling google link already resolved here
                store.set_article_status(a["id"], "near_duplicate")
                stats["dup_url"] += 1
                continue
            try:
                f = fetch_article(url, delay_s=args.delay)
            except Exception as e:
                print(f"  WARN fetch failed {url[:60]}: {e}")
                stats["errors"] += 1
                continue
            if f.blocked_by_robots:
                store.set_article_status(a["id"], "failed")
                stats["robots"] += 1
                continue
            if not f.clean_text:
                # resolved but nothing extractable — record the publisher URL and retire
                # it, so no later sweep re-spends a Google call on the same dead end
                store.update_article_fetch(a["id"], f.url, "", "", f.published_at,
                                           "failed")
                stats["no_text"] += 1
                continue
            status = "fetched"
            if store.near_duplicate(f.dedup_hash, district=a.get("district"),
                                    state=a.get("state"), hamming_max=ham_max):
                status = "near_duplicate"
                stats["near_dup"] += 1
            else:
                stats["fetched"] += 1
            store.update_article_fetch(a["id"], f.url, f.clean_text, f.dedup_hash,
                                       f.published_at, status)
        rss.save_cache()
        print(f"DONE {stats} · resolver {rss.STATS}")
        return stats
    finally:
        store.close()


def cmd_retry_stranded(args) -> dict:
    """Give real-URL 'new' rows a fetch retry, then a terminal status either way.

    These are articles cmd_collect resolved and fetched but got no clean_text from, and
    left at 'new' under the resolved publisher URL (see the comment in collect_district).
    unresolved_articles/expire_stale_unresolved/aged_unresolved_count all filter FOR the
    Google redirector, so nothing ever touched them again.

    Every row gets a terminal status on its first pass here — 'fetched' when text now
    comes back, 'failed' when it does not. That is deliberately self-cleaning: the
    dominant cohort (bhaskar.com /video/ pages, 64% of the pile) returns HTTP 200 with an
    empty body forever, so a domain blocklist would be both brittle and unnecessary —
    one pass retires them and the queue never offers them again. Costs no LLM budget.

    Measured on the live pile 21 Sep 2026: 22% of a random 40 recovered text (83% of the
    non-video remainder), which is ~1,100 articles of real signal — from the vernacular
    long tail (indiatv, deshajtimes, bhaskardigital, thenewsmill, ~170 outlets), NOT from
    bhaskar, whose stranded rows are 0-for-41 because the pages hold no article at all."""
    store = get_store(force_jsonl=args.jsonl)
    ham_max = configload.settings().get("dedup", {}).get("simhash_hamming_max", 3)
    stats = {"tried": 0, "fetched": 0, "near_dup": 0, "no_text": 0, "robots": 0,
             "errors": 0}
    try:
        rows = store.stranded_articles(limit=args.limit)
        kind = "would retry" if args.dry_run else "retrying"
        print(f"{kind} {len(rows)} stranded article(s) (real publisher URL, 'new')…")
        for a in rows:
            stats["tried"] += 1
            try:
                f = fetch_article(a["url"], delay_s=args.delay)
            except Exception as e:
                # left at 'new' on purpose: a transport error is not evidence about the
                # page. expire_stale_stranded is the backstop if it never recovers.
                print(f"  WARN fetch failed {a['url'][:60]}: {e}")
                stats["errors"] += 1
                continue
            if f.blocked_by_robots:
                stats["robots"] += 1
                if not args.dry_run:
                    store.set_article_status(a["id"], "failed")
                continue
            if not f.clean_text:
                stats["no_text"] += 1
                if not args.dry_run:
                    store.set_article_status(a["id"], "failed")
                continue
            status = "fetched"
            if store.near_duplicate(f.dedup_hash, district=a.get("district"),
                                    state=a.get("state"), hamming_max=ham_max):
                status = "near_duplicate"
                stats["near_dup"] += 1
            else:
                stats["fetched"] += 1
            if not args.dry_run:
                store.update_article_fetch(a["id"], f.url, f.clean_text, f.dedup_hash,
                                           f.published_at, status)
        if args.dry_run:
            print(f"DRY RUN — nothing written. {stats}")
        else:
            print(f"DONE {stats}")
        return stats
    finally:
        store.close()


def _api_limit_hit(e: Exception) -> bool:
    """A usage refusal — treat as 'stop for today', never as a per-article failure
    (2026-07-13: 424 good articles were WARN'd through it). Covers the API's monthly
    spend limit and, on LLM_BACKEND=cli, the subscription's rate limit: same meaning,
    same handling, and unfinished articles keep their status so the next run resumes."""
    from pipeline.llm import RateLimited
    if isinstance(e, RateLimited):
        return True
    return "reached your specified api usage limits" in str(e).lower()


def limit_canary(stage_name: str) -> str:
    """The run-failing message for a stage that stopped on a usage limit or an
    outlasting network block. Backend-aware: on the subscription there is no console
    limit to raise and the token is fine. (Pure for testability.)"""
    from pipeline import llm
    if llm.backend() == "cli":
        return (f"{stage_name} stopped early: the Claude subscription refused calls "
                "(usage limit, subscription access refused for the account, or a network "
                "block that outlasted the retries). The token is fine — do NOT refresh "
                "it. Unfinished items resume next run")
    return (f"{stage_name} stopped early: Anthropic monthly spend limit was hit — "
            "raise the console limit or the pipeline stalls until month end")


class ApiCredentialError(RuntimeError):
    """A dead/revoked/forbidden API key. Must be RUN-FATAL, never per-article: a
    silently-invalid key produced green runs that collected articles and extracted
    nothing (audit finding, 19 Jul)."""


def _raise_if_credential_error(e: Exception) -> None:
    # CLI backend: llm._cli classifies the CLI's error text itself. Run 36 (2 Aug)
    # proved the gap — a revoked oauth token arrived as BackendError and was WARN'd
    # per article, 887 times, while the run stayed green.
    from pipeline.llm import CredentialError
    if isinstance(e, CredentialError):
        raise ApiCredentialError(f"cli credential refused: {str(e)[:200]}") from e
    # API backend: the SDK raises typed exceptions with a status code.
    name = type(e).__name__
    if name in ("AuthenticationError", "PermissionDeniedError"):
        raise ApiCredentialError(f"{name}: {str(e)[:200]}") from e
    if getattr(e, "status_code", None) in (401, 403):
        raise ApiCredentialError(f"HTTP {e.status_code}: {str(e)[:200]}") from e


# ------------------------------------------------------------ queue prefilter sweep
# The free vocabulary prefilter used to run only inside the process loop, on the
# articles the loop reached. The loop loads 1,000 defect-vocabulary-first rows and
# stops on its daily ceiling after about 80, so it never reached the articles that
# fail the filter: `prefiltered: 0` on every run, while 6,047 of the 14,086 queued
# articles (16 Nov 2026) were ones the filter would discard at no cost. They sat in
# the queue, inflated every count of it, and hid what was actually waiting.
PREFILTER_SWEEP_PAGE = 1000
PREFILTER_SWEEP_MAX_ROWS = 60_000     # a bound, not a target: ~4x today's queue


def prefilter_sweep(store, passes, page: int = PREFILTER_SWEEP_PAGE,
                    max_rows: int = PREFILTER_SWEEP_MAX_ROWS) -> dict:
    """Walk the whole 'fetched' queue once and retire every article the free
    prefilter rejects. No model call; the test is `passes`, the very function the
    process loop applies, so the sweep changes WHEN an article is discarded, never
    WHETHER. Blank articles are left for the loop, which marks them 'failed'.

    The status write is guarded on 'fetched', so an article another process picked
    up in the meantime is left alone."""
    scanned = swept = 0
    after = 0
    while scanned < max_rows:
        rows = store.articles_page("fetched", after_id=after, limit=page)
        if not rows:
            break
        after = rows[-1]["id"]
        scanned += len(rows)
        reject = [r["id"] for r in rows
                  if (r.get("clean_text") or "").strip() and not passes(r["clean_text"])]
        if reject:
            swept += store.set_articles_status(reject, "irrelevant", only_if="fetched")
    return {"scanned": scanned, "swept": swept}


def _count_read(stats: dict, article_id, random_ids: set) -> None:
    """One article the model has given a scope verdict on, filed under the slice of
    the queue it came from."""
    if article_id in random_ids:
        stats["read_random"] += 1
        stats["random_ids"].append(article_id)
    else:
        stats["read_ranked"] += 1


def cmd_process(args) -> dict:
    """Phase 3: fetched -> relevance -> extraction -> incident.

    Must return the counters dict: cmd_daily's stage() records it in
    pipeline_run.stage_stats->'process', where health.extraction_alive and the
    did-work canary read it. Returning None stores the string "done" instead —
    both checks then coalesce to 0 and extraction_alive cries wolf every day
    the queue is non-empty (fired daily until fixed, 21 Sep 2026)."""
    from pipeline import configload
    from pipeline.processing import extract as ex
    from pipeline.processing import prefilter
    from pipeline.processing import relevance as rel
    proc_cfg = configload.settings().get("processing", {})
    store = get_store(force_jsonl=args.jsonl)
    try:
        # budget goes to the mission-critical class first: defect-vocabulary stories are
        # processed before behaviour-only crash reports, so a budget stop cuts the
        # lowest-value tail (owner: ok to miss a few entries to stay under $2/day).
        # The ranking MUST happen in the store, across the WHOLE queue: sorting the rows
        # after loading only re-orders the oldest `limit` of them, which quietly undid the
        # whole mechanism once the backlog outgrew the window (31 Jul 2026 — 580 of 601
        # defect articles sat outside it while the budget chewed the 18-20 Jul tail).
        defect_terms = [t for lang in configload.keywords().values()
                        for t in lang.get("infra_defect", [])]
        sweep = {"scanned": 0, "swept": 0}
        if proc_cfg.get("body_prefilter", True):
            try:
                sweep = prefilter_sweep(store, prefilter.passes)
                print(f"prefilter sweep: {sweep['swept']} of {sweep['scanned']} queued "
                      f"article(s) retired without a model call")
            except Exception as e:      # housekeeping must never cost the day's extraction
                print(f"  WARN prefilter sweep failed (queue left as it was): {e}")
        # Reading order. With a weight table (config/queue_weights.json) the queue is
        # ranked by score across its whole length, and a fixed share of the reads is
        # drawn at random so next month's table is not trained only on this month's
        # top picks. Without a table, or with processing.scored_queue=false, the
        # vocabulary-first rule below still applies.
        from pipeline.processing import queue_score
        table = queue_score.load() if proc_cfg.get("scored_queue", True) else None
        random_ids: set = set()
        if table:
            arts = store.articles_by_status("fetched", limit=args.limit, weights=table)
            share = queue_score.random_share(proc_cfg)
            n_random = int(round(len(arts) * share))
            extra = store.articles_random("fetched", limit=n_random) if n_random else []
            arts, random_ids = queue_score.interleave(arts, extra, share)
            n_likely = sum(1 for a in arts
                           if a.get("queue_score", float("-inf")) >= table["threshold"])
            print(f"processing {len(arts)} fetched article(s) in score order "
                  f"({n_likely} at or above the likely-defect line "
                  f"{table['threshold']}; {len(random_ids)} drawn at random)…")
        else:
            arts = store.articles_by_status("fetched", limit=args.limit,
                                            priority_terms=defect_terms)
            n_priority = sum(1 for a in arts if any(
                t in (a.get("clean_text") or "") for t in defect_terms))
            print(f"processing {len(arts)} fetched article(s) "
                  f"({n_priority} defect-vocabulary, first in line)…")
        # prefilter_swept is deliberately its own key: the did-work canary counts
        # `prefiltered` (the in-loop filter) as work, and a sweep that retires a few
        # hundred junk articles must not make a day of refused model calls look busy.
        stats = {"prefiltered": 0, "irrelevant": 0, "extracted": 0, "extracted_light": 0,
                 "skipped_pure_crash": 0, "failed": 0, "snippets_dropped": 0,
                 "prefilter_swept": sweep["swept"], "prefilter_scanned": sweep["scanned"],
                 "model_calls": 0,
                 # The standing experiment: how often a read turns out to implicate
                 # the road, for score-ordered reads and for the random slice.
                 "queue_mode": "scored" if table else "vocabulary",
                 "read_ranked": 0, "read_random": 0,
                 "infra_ranked": 0, "infra_random": 0, "random_ids": []}
        stopped_reason = None                 # why the loop broke early, if it did
        from pipeline import llm, llmcost
        # One call per article on the subscription backend: every call there carries
        # the same fixed overhead, so a separate screening call halved what a day's
        # allowance could read. The API backend keeps the cheap screen + tiered models.
        single = ex.single_call_enabled(proc_cfg, llm.backend())
        stats["single_call"] = single
        print(f"  reading mode: {'one call per article' if single else 'relevance call, then extraction call'}")
        # Extraction may spend only its SHARE of the daily budget; the rest is reserved
        # for adjudication (which gates publication) — without a reserve, extraction ate
        # 100% and nothing published (11-14 Jul map freeze). The reserve is now SIZED TO
        # DEMAND rather than a flat 50%, which was leaving ~35% of the budget unspent
        # while the extraction queue grew (measured 19-20 Jul).
        pending_adj = 0
        try:
            from pipeline.db import connect as _c
            with _c() as _conn, _conn.cursor() as _cur:
                # Count what auto_review will actually judge: records below the
                # location bar are archived without a call (auto_review.pending_query),
                # so reserving budget for them starved extraction for nothing.
                from pipeline.processing.auto_review import GEOCODE_FLOOR
                _cur.execute("""select count(*) from incident i
                                join source_article a on a.id = i.primary_source_id
                                where i.verification_status = 'auto'
                                  and a.clean_text is not null
                                  and i.geom is not null
                                  and i.geocode_confidence >= %s""", (GEOCODE_FLOOR,))
                pending_adj = int(_cur.fetchone()[0])
        except Exception as e:            # jsonl/no-DB mode: fall back to the flat split
            print(f"  (reserve sizing unavailable: {e}; using configured share)")
            pending_adj = -1
        if pending_adj >= 0:
            ext_share = llmcost.extraction_share(
                pending_adj + int(proc_cfg.get("adjudication_new_allowance", 30)),
                llmcost.budget(),
                llmcost.adjudication_cost_per_item(proc_cfg),
                float(proc_cfg.get("adjudication_reserve_floor", 0.15)),
                float(proc_cfg.get("adjudication_reserve_cap", 0.5)))
            print(f"  budget split: {pending_adj} adjudications pending -> extraction "
                  f"gets {ext_share*100:.0f}% (${llmcost.budget()*ext_share:.2f})")
        else:
            ext_share = float(proc_cfg.get("extraction_budget_share", 0.5))
        for n_done, a in enumerate(arts):
            if llmcost.over(ext_share):
                print(f"  EXTRACTION BUDGET STOP: ${llmcost.spent():.2f} >= "
                      f"${llmcost.budget() * ext_share:.2f} (adjudication reserve kept) — "
                      f"{len(arts) - n_done} article(s) stay queued for tomorrow")
                stopped_reason = "extraction_budget"
                break
            text = a.get("clean_text") or ""
            if not text.strip():
                store.set_article_status(a["id"], "failed")
                stats["failed"] += 1
                continue
            if proc_cfg.get("body_prefilter", True) and not prefilter.passes(text):
                store.set_article_status(a["id"], "irrelevant")
                stats["prefiltered"] += 1
                continue                      # zero tokens spent
            title = text.split("\n", 1)[0][:140]
            pub = str(a.get("published_at") or "") or None
            skip_pure = proc_cfg.get("skip_pure_crashes", False)
            if single:
                stats["model_calls"] += 1
                try:
                    cls, inc, dropped = ex.read_article(title, text, published_at=pub)
                except Exception as e:
                    _raise_if_credential_error(e)
                    if _api_limit_hit(e):
                        print(f"  USAGE LIMIT or network block — stopping; queue waits for the "
                              f"next run ({str(e)[:120]})")
                        stats["api_limit_hit"] = True
                        stopped_reason = "api_monthly_limit"
                        break
                    print(f"  WARN read failed #{a['id']}: {e}")
                    store.set_article_status(a["id"], "failed")
                    stats["failed"] += 1
                    continue
                _count_read(stats, a["id"], random_ids)
                if not cls["in_scope"]:
                    store.set_article_status(a["id"], "irrelevant")
                    stats["irrelevant"] += 1
                    print(f"  - irrelevant #{a['id']} ({cls['kind']}): {cls['reason'][:60]}")
                    continue
                if cls["kind"] == "crash" and skip_pure:
                    store.set_article_status(a["id"], "irrelevant")
                    stats["skipped_pure_crash"] += 1
                    continue
                light = False
            else:
                stats["model_calls"] += 1
                try:
                    cls = rel.classify(title, text)
                except Exception as e:
                    _raise_if_credential_error(e)
                    if _api_limit_hit(e):
                        print(f"  USAGE LIMIT or network block — stopping; queue waits for the "
                              f"next run ({str(e)[:120]})")
                        stats["api_limit_hit"] = True
                        stopped_reason = "api_monthly_limit"
                        break
                    print(f"  WARN relevance failed #{a['id']}: {e}")
                    stats["failed"] += 1
                    continue
                _count_read(stats, a["id"], random_ids)
                if not cls.get("in_scope"):
                    store.set_article_status(a["id"], "irrelevant")
                    stats["irrelevant"] += 1
                    print(f"  - irrelevant #{a['id']} ({cls.get('kind')}): {cls.get('reason','')[:60]}")
                    continue
                pure_crash = cls.get("kind") == "crash"
                if pure_crash and skip_pure:
                    # defect-focus max-savings mode: don't extract behaviour-only crashes.
                    # NOTE: weakens the >=3-in-6mo escalation counter — off by default.
                    store.set_article_status(a["id"], "irrelevant")
                    stats["skipped_pure_crash"] += 1
                    continue
                light = pure_crash and proc_cfg.get("tiered_extraction", True)
                stats["model_calls"] += 1
                try:
                    inc, dropped = ex.extract(title, text, published_at=pub, light=light)
                except Exception as e:
                    _raise_if_credential_error(e)
                    if _api_limit_hit(e):
                        print(f"  USAGE LIMIT or network block — stopping; queue waits for the "
                              f"next run ({str(e)[:120]})")
                        stats["api_limit_hit"] = True
                        stopped_reason = "api_monthly_limit"
                        break
                    print(f"  WARN extraction failed #{a['id']}: {e}")
                    store.set_article_status(a["id"], "failed")
                    stats["failed"] += 1
                    continue
            stats["snippets_dropped"] += len(dropped)
            if dropped:
                print(f"    ! dropped non-verbatim snippets: {dropped}")
            inc["location_text_raw"] = inc.get("location_text_best")
            inc["primary_source_id"] = a["id"]
            defects = inc.pop("defects", [])
            try:
                iid = store.insert_incident(inc, defects, a["id"])
            except Exception as e:
                # one poisoned extraction must never kill the whole daily run
                print(f"  WARN insert failed #{a['id']}: {e}")
                store.set_article_status(a["id"], "failed")
                stats["failed"] += 1
                continue
            store.set_article_status(a["id"], "extracted")
            if inc["infra_implicated"]:
                stats["infra_random" if a["id"] in random_ids else "infra_ranked"] += 1
            if not inc["infra_implicated"]:
                # crash-only record: keep for the >=3-in-6mo frequency counter, but it
                # can never publish — no human queue, no paid second-pass adjudication.
                store.set_incident_status(iid, "machine_ok",
                    "crash-only at extraction (infra_implicated=false) -> machine_ok; "
                    "kept for crash-frequency counts")
            stats["extracted_light" if light else "extracted"] += 1
            dstr = ",".join(d["defect_type"] for d in defects) or "-"
            print(f"  + incident #{iid} <- art #{a['id']} [{cls.get('kind')}] "
                  f"F{inc['fatalities']}/I{inc['injuries']} conf={inc['extraction_confidence']:.2f} "
                  f"infra={inc['infra_implicated']} defects={dstr}")
            print(f"      loc: {inc.get('location_text_best','')[:90]}")
        print(f"\nDONE {stats} · llm spend so far ${llmcost.spent():.2f}"
              f" (budget ${llmcost.budget():.2f})")
        # attached after the DONE line so the CLI's printed stats stay as they were
        stats["loaded"] = len(arts)
        stats["stopped_reason"] = stopped_reason
        return stats
    except Exception as exc:
        # A run-fatal error (dead credential) must not erase what the stage had
        # already done: cmd_daily's stage() files these under process_partial.
        done = locals().get("stats")
        if isinstance(done, dict):
            exc.partial_stats = dict(done)
        raise
    finally:
        store.close()


def cmd_geocode(args) -> None:
    """Phase 4: resolve location_text_best -> lat/lon + confidence + method."""
    import json as _json

    from pipeline.processing.geocode import geocode as geo
    from pipeline.settings import DATABASE_URL, ROOT
    use_db = not args.jsonl and DATABASE_URL and "REPLACE_ME" not in DATABASE_URL
    dist: dict[str, int] = {}
    if use_db:
        from pipeline.db import connect
        with connect() as conn, conn.cursor() as cur:
            # Fall back to the SOURCE ARTICLE's state/district when extraction returned
            # null: the collector always knows them (the district query that found the
            # article). Without this the geocoder is unanchored and can match a village
            # homonym in any state (#276: Hathras UP -> Odisha).
            cur.execute(*geocode_pending_query(args.limit))
            rows = cur.fetchall()
            print(f"geocoding {len(rows)} incident(s)…")
            for iid, loc, road, city, distr, state, used_fallback in rows:
                g = geo(loc or "", road, city, distr, state)
                if g["lat"] is None and g.get("geocode_precision"):
                    # highway-only: the right road and no meaningful point on it. No
                    # pin, but the class and the highway are worth keeping.
                    cur.execute("""update incident set geocode_precision=%s,
                                   geocode_match=%s where id=%s""",
                                (g["geocode_precision"], g.get("geocode_match"), iid))
                if g["lat"] is not None:
                    cur.execute(
                        """update incident set geom=ST_GeogFromText(%s),
                           geocode_confidence=%s, geocode_method=%s,
                           geocode_qualifier=%s, geocode_precision=%s,
                           geocode_match=%s where id=%s""",
                        (f"POINT({g['lon']} {g['lat']})", g["geocode_confidence"],
                         g["geocode_method"], g.get("geocode_qualifier"),
                         g.get("geocode_precision"), g.get("geocode_match"), iid))
                    if used_fallback:
                        # the hit passed _state_ok against this state, so labelling the
                        # record with it is consistent with where it was actually placed
                        cur.execute("""update incident set admin_state=coalesce(admin_state,%s),
                                       admin_district=coalesce(admin_district,%s) where id=%s""",
                                    (state, distr, iid))
                        cur.execute("""insert into review_action (entity_type, entity_id,
                                       reviewer, action, note) values
                                       ('incident',%s,'pipeline:rule','edit',%s)""",
                                    (iid, f"admin_state/district backfilled from source "
                                          f"article ({state}/{distr}) — extraction returned null"))
                dist[g["geocode_method"] or "unresolved"] = dist.get(g["geocode_method"] or "unresolved", 0) + 1
                print(f"  #{iid} {g['geocode_method'] or 'UNRESOLVED'} "
                      f"conf={g['geocode_confidence']} {(g['display_name'] or '')[:70]}")
            mark_geocode_attempted(cur, (r[0] for r in rows))
            conn.commit()

            # RESCUE PASS (Mapbox only): re-geocode queue items stuck below the 0.6
            # publish bar. Improvements update in place; items crossing the bar flip
            # needs_human -> auto so the auto-reviewer re-judges them once — this is
            # how the geocode-blocked queue melts without humans.
            from pipeline.settings import MAPBOX_TOKEN
            if MAPBOX_TOKEN:
                cur.execute(*geocode_rescue_query(args.limit))
                rescue = cur.fetchall()
                print(f"\nrescue pass: re-geocoding {len(rescue)} low-confidence item(s)…")
                saved = 0
                for iid, loc, road, city, distr, state, old_conf, status in rescue:
                    g = geo(loc or "", road, city, distr, state)
                    if g["lat"] is None or (g["geocode_confidence"] or 0) <= (old_conf or 0):
                        continue
                    cur.execute(
                        """update incident set geom=ST_GeogFromText(%s),
                           geocode_confidence=%s, geocode_method=%s,
                           geocode_qualifier=%s, geocode_precision=%s,
                           geocode_match=%s where id=%s""",
                        (f"POINT({g['lon']} {g['lat']})", g["geocode_confidence"],
                         g["geocode_method"], g.get("geocode_qualifier"),
                         g.get("geocode_precision"), g.get("geocode_match"), iid))
                    if g["geocode_confidence"] >= 0.6 and status in ("needs_human", "archived"):
                        cur.execute("update incident set verification_status='auto' "
                                    "where id=%s", (iid,))
                        cur.execute("""insert into review_action (entity_type, entity_id,
                                       reviewer, action, note) values
                                       ('incident',%s,'pipeline:rule','edit',%s)""",
                                    (iid, f"geocode improved {old_conf} -> "
                                          f"{g['geocode_confidence']} (mapbox rescue); "
                                          "requeued for auto-review"))
                    saved += 1
                    print(f"  rescued #{iid}: {old_conf} -> {g['geocode_confidence']} "
                          f"({g['geocode_method']})")
                mark_geocode_attempted(cur, (r[0] for r in rescue))
                conn.commit()
                print(f"rescue pass: {saved} improved")
    else:
        path = ROOT / "data" / "incident.jsonl"
        rows = [_json.loads(l) for l in path.read_text().splitlines()] if path.exists() else []
        todo = [r for r in rows if r.get("lat") is None][:args.limit]
        print(f"geocoding {len(todo)} incident(s)…")
        for r in todo:
            g = geo(r.get("location_text_best") or "", r.get("road_name"),
                    r.get("admin_city"), r.get("admin_district"), r.get("admin_state"))
            r.update(g)
            dist[g["geocode_method"] or "unresolved"] = dist.get(g["geocode_method"] or "unresolved", 0) + 1
            print(f"  #{r['id']} {g['geocode_method'] or 'UNRESOLVED'} conf={g['geocode_confidence']}")
            print(f"     loc: {(r.get('location_text_best') or '')[:76]}")
            print(f"     got: {(g['display_name'] or '-')[:76]}  ({g['lat']}, {g['lon']})")
        with open(path, "w") as f:
            for r in rows:
                f.write(_json.dumps(r, ensure_ascii=False) + "\n")
    print(f"\nmethod distribution: {dist}")


def cmd_recompute(args) -> None:
    """Phase 5+6 nightly job: dedup incidents, rebuild hotspots, rescore."""
    from pipeline.processing import cluster as cl
    from pipeline.processing import dedup as dd
    from pipeline.processing import score as sc
    print("1/3 dedup…")
    print("   ", dd.run(story_days=getattr(args, "story_days", 45)))
    print("2/3 cluster…")
    print("   ", cl.run())
    print("3/3 score…")
    print("   ", sc.run())
    from pipeline.db import connect
    with connect() as conn, conn.cursor() as cur:
        cur.execute("""
          select h.id, h.priority_score, h.score_breakdown->>'tier', h.escalation_candidate,
                 h.incident_count, h.fatality_count, h.injury_count,
                 coalesce(h.road_name,'?'), coalesce(h.admin_district,'?'), coalesce(h.admin_state,'?'),
                 array_to_string(h.dominant_defects,',')
          from hotspot h order by h.priority_score desc nulls last limit 15""")
        print("\nTOP HOTSPOTS")
        for (hid, score, t, esc, n, f, i, road, dist, st, dom) in cur.fetchall():
            flag = " ⚑ESCALATE" if esc else ""
            print(f"  #{hid:>3} {score:5.1f} [{t:^8}]{flag} n={n} F{f}/I{i}  "
                  f"{road[:34]} · {dist}, {st}  [{dom or '-'}]")


def cmd_daily(args) -> None:
    """The cron entrypoint: collect -> process -> geocode -> recompute -> export,
    with telemetry to pipeline_run (surfaced on /qa). States from config
    ingestion.daily_states (default ['Bihar'])."""
    import json as _json
    import traceback

    from pipeline.db import connect
    states = configload.settings().get("ingestion", {}).get("daily_states", ["Bihar"])
    with connect() as conn, conn.cursor() as cur:
        cur.execute("insert into pipeline_run (note) values (%s) returning id",
                    (f"daily: {', '.join(states)}",))
        run_id = cur.fetchone()[0]
        conn.commit()
    stats, ok = {}, True

    # Each stage is independently guarded: a failure is recorded but never blocks the
    # later stages — in particular export ALWAYS runs, so the site deploys whatever is
    # committed instead of going stale (run #9 postmortem, 2026-07-10).
    def stage(name, fn):
        nonlocal ok
        try:
            stats[name] = fn() or "done"
        except Exception as exc:
            ok = False
            stats[name] = "FAILED"
            # Counters the stage reached before it raised. 13 Nov 2026: auto_review
            # published 33 records, then one refused call failed the stage and the
            # run recorded only the string "FAILED".
            partial = getattr(exc, "partial_stats", None)
            if isinstance(partial, dict):
                stats[f"{name}_partial"] = partial
            err = f"{name}: " + traceback.format_exc()[-800:]
            stats.setdefault("errors", []).append(err)
            print(f"STAGE FAILED ({err})")

    def _collect():
        agg: dict = {}
        for st in states:
            t = cmd_collect(argparse.Namespace(
                district=None, state=st, gdelt=None, timespan="1d",
                days=args.days, max_per_query=15, lang_terms=3,
                delay=2.0, no_fetch=False, jsonl=False)) or {}
            for k, v in t.items():
                agg[k] = agg.get(k, 0) + v
        # resolver counters are module-level and cumulative across the three states
        agg["resolver"] = dict(rss.STATS)
        return agg

    from pipeline import llmcost
    from pipeline.processing import auto_review as ar
    from scripts.export_public import main as export_main

    # per-DAY budget: seed the meter with what earlier runs already spent today —
    # today on the IST calendar, the same one the workflow guard uses (budget_day) —
    # so a retry run can never double the daily cap.
    with connect() as conn, conn.cursor() as cur:
        prior = prior_spend_today(cur, run_id)
    # Recorded so the health stage can tell "the ceiling was already spent when this
    # run began" (a second run in one day: nothing to judge, by design) from "this run
    # spent it all on extraction" (the 11-14 Jul freeze: a fault).
    stats["llm_spend_at_start_usd"] = round(float(prior or 0), 2)
    if prior:
        llmcost.set_baseline(prior)
        print(f"budget: ${prior:.2f} already spent today (IST) by earlier runs "
              f"(daily cap ${llmcost.budget():.2f})")

    from pipeline.processing import watch

    def _watch():
        store = get_store()
        try:
            return watch.run(store)
        finally:
            store.close()

    stage("collect", _collect)
    # Runs AFTER collect so fresh articles get the unthrottled quota first, and before
    # process so anything recovered is extractable in the same run. Costs no LLM budget.
    stage("retry_unresolved", lambda: cmd_retry_unresolved(argparse.Namespace(
        limit=300, delay=2.0, jsonl=False)))
    # Same slot, the other half of the 'new' class: rows already fetched once that
    # yielded no text. Every row it touches becomes terminal, so this drains rather
    # than churns — 300/run against ~72/day of accrual clears the 4,512-row backlog
    # in ~3 weeks and then idles at the arrival rate. No LLM budget.
    stage("retry_stranded", lambda: cmd_retry_stranded(argparse.Namespace(
        limit=RETRY_STRANDED_LIMIT, delay=2.0, jsonl=False, dry_run=False)))
    stage("process", lambda: cmd_process(argparse.Namespace(limit=1000, jsonl=False)))
    stage("geocode", lambda: cmd_geocode(argparse.Namespace(limit=1000, jsonl=False)))
    stage("watch", _watch)
    stage("auto_review", ar.run)
    def _hygiene():
        # raw_html has no purpose once an article is terminal; keeping it blew the DB
        # past the Supabase free quota (1.5GB, 20 Jul). Plain VACUUM keeps the freed
        # space reusable so the table stops growing.
        with connect() as conn, conn.cursor() as cur:
            # belt-and-suspenders: raw_html should never be stored at all now
            cur.execute("""update source_article set raw_html = null
                           where raw_html is not null""")
            purged = cur.rowcount
            # TTL: 'new' rows still on a Google redirector after 30 days are dead —
            # feed ids rot and retries only burn resolver quota. 'expired' is terminal
            # but keeps the URL row for seen_url dedup (migration 014).
            cur.execute("""update source_article set processing_status='expired'
                           where processing_status='new' and url like %s
                             and created_at < now() - interval '30 days'""",
                        (GNEWS_LIKE,))
            expired = cur.rowcount
            # Same TTL for real-URL 'new' rows. retry_stranded terminalises on first
            # pass, so this only sweeps rows that kept RAISING on fetch. Adds no new
            # vocabulary term ('expired' is already in migration 014), so there is no
            # CHECK to widen and no migration owed.
            # …but only once the pile fits in one retry pass; see stranded_ttl_due.
            cur.execute("""select count(*) from source_article
                           where processing_status='new' and url not like %s""",
                        (GNEWS_LIKE,))
            stranded_waiting = cur.fetchone()[0]
            expired_stranded = 0
            if stranded_ttl_due(stranded_waiting):
                cur.execute("""update source_article set processing_status='expired'
                               where processing_status='new' and url not like %s
                                 and created_at < now() - interval '30 days'""",
                            (GNEWS_LIKE,))
                expired_stranded = cur.rowcount
            else:
                print(f"  stranded TTL deferred: {stranded_waiting} real-URL 'new' rows still "
                      f"waiting for a first retry pass (> {RETRY_STRANDED_LIMIT}/run)")
            # review-queue TTL — see ARCHIVE_STALE_REVIEW_SQL
            cur.execute(ARCHIVE_STALE_REVIEW_SQL)
            archived_ids = [row[0] for row in cur.fetchall()]
            if archived_ids:
                cur.execute("""insert into review_action (entity_type, entity_id, reviewer,
                               action, note)
                               select 'incident', unnest(%s::int[]), 'pipeline:hygiene', 'edit', %s""",
                            (archived_ids, f"needs_human for over {REVIEW_TTL_DAYS} days with no "
                                           "human action -> archived (rescue pass can requeue it)"))
                print(f"  review TTL: {len(archived_ids)} stale needs_human row(s) archived")
            conn.commit()
        vc = connect()
        vc.autocommit = True
        vc.execute("vacuum source_article")
        vc.close()
        return {"raw_html_purged": purged, "expired_unresolved": expired,
                "expired_stranded": expired_stranded, "stranded_waiting": stranded_waiting,
                "archived_stale_review": len(archived_ids)}

    from pipeline.processing import health
    stage("recompute", lambda: cmd_recompute(argparse.Namespace()))
    stage("export", export_main)
    stage("hygiene", _hygiene)
    stage("health", lambda: health.run(stats))    # judges THIS run's counters
    stats["llm_spend_usd"] = round(llmcost.spent(), 2)
    # What the subscription calls really used, beside the notional figure above
    # (which charges a fixed weight per call and so only counts calls).
    from pipeline import llm
    if llm.backend() == "cli":
        stats["llm_usage"] = llm.usage_snapshot()
        u = stats["llm_usage"]
        print(f"model usage: {u['calls']} call(s), {u['input_per_call']} input and "
              f"{u['output_per_call']} output tokens a call "
              f"({'lean' if u['lean'] else 'full'} calls; {u['cache_read_input_tokens']} "
              f"input tokens read from cache)")

    # CANARIES (audit finding, 19 Jul): a run that collects nothing, extracts nothing,
    # or exports nothing used to exit 0 with a green check — the failure mode that hid
    # the 13 Jul API-limit trip and would hide blocked RSS or a dead decoder. Any
    # canary tripping flips ok=False, which raises SystemExit(1) -> GitHub failure email.
    canaries = []
    c_stats = stats.get("collect")
    if isinstance(c_stats, dict) and c_stats.get("new", 0) == 0:
        canaries.append("collect produced 0 new articles (RSS blocked / decoder dead?)")

    # The 'new == 0' canary above could never catch the throttle: collect kept producing
    # ~1,400 rows/day while over half of them were unresolved and therefore unfetchable.
    # Judge the resolver on how much of the collection it loses (31 Jul, fixed 1 Aug) —
    # but since the nightly Mac-IP sweep (14 Aug), fail the run only when the aged
    # backlog shows the recovery path failing; see resolver_canary.
    alarm = resolver_alarm((c_stats or {}).get("resolver")
                           if isinstance(c_stats, dict) else None)
    aged_now = aged_prev = None
    if alarm:
        try:
            with connect() as conn, conn.cursor() as cur:
                cur.execute("""select count(*) from source_article
                               where processing_status='new' and url like %s
                                 and created_at < now() - interval '48 hours'""",
                            (GNEWS_LIKE,))
                aged_now = cur.fetchone()[0]
                cur.execute("""select (stage_stats->'collect_backlog'
                                       ->>'unresolved_aged_48h')::int
                               from pipeline_run
                               where finished_at is not null
                                 and stage_stats ? 'collect_backlog'
                               order by id desc limit 1""")
                row = cur.fetchone()
                aged_prev = row[0] if row else None
        except Exception as e:                      # grace = trend unknown, not healthy
            print(f"WARN resolver backlog reading failed: {e}")
        stats["collect_backlog"] = {"unresolved_aged_48h": aged_now}
        verdict = resolver_canary(alarm, aged_now, aged_prev)
        if verdict:
            canaries.append(verdict)
        else:
            stats["resolver_warning"] = alarm
            print(f"WARNING (not run-fatal): {alarm}")

    p_stats = stats.get("process")
    if isinstance(p_stats, dict):
        budget_stopped = llmcost.over(0.9) or bool(p_stats.get("api_limit_hit"))
        p_verdict = process_canary(p_stats, budget_stopped)
        if p_verdict:
            canaries.append(p_verdict)
        if p_stats.get("api_limit_hit"):
            canaries.append(limit_canary("process"))

    ar_stats = stats.get("auto_review")
    if isinstance(ar_stats, dict) and ar_stats.get("api_limit_hit"):
        canaries.append(limit_canary("auto_review"))

    if stats.get("export") == "FAILED":
        canaries.append("export failed — the deployed site may be stale or empty")

    if canaries:
        ok = False
        stats["canaries"] = canaries
        for c in canaries:
            print(f"CANARY: {c}")
    with connect() as conn, conn.cursor() as cur:
        cur.execute("""update pipeline_run set finished_at=now(), ok=%s,
                       stage_stats=%s::jsonb where id=%s""",
                    (ok, _json.dumps(stats), run_id))
        conn.commit()
    print(f"daily run #{run_id} ok={ok}")
    if not ok:
        raise SystemExit(1)


def main() -> None:
    p = argparse.ArgumentParser(prog="pipeline.run")
    sub = p.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("collect", help="Phase 2 ingestion")
    c.add_argument("--all-districts", action="store_true",
                   help="ignore the yield cadence and query every district today")
    c.add_argument("--district")
    c.add_argument("--state")
    c.add_argument("--gdelt", help="comma-separated langs, e.g. en,hi")
    c.add_argument("--timespan", default="1d", help="GDELT timespan (e.g. 1d, 12h)")
    c.add_argument("--days", type=int, default=7, help="RSS recency window")
    c.add_argument("--from", dest="date_from", type=date.fromisoformat, metavar="YYYY-MM-DD",
                   help="backfill: collect articles dated from this day (replaces --days)")
    c.add_argument("--to", dest="date_to", type=date.fromisoformat, metavar="YYYY-MM-DD",
                   help="backfill: last day, inclusive (default today)")
    c.add_argument("--slice-days", type=int, default=5,
                   help="backfill: ask each query once per this many days")
    c.add_argument("--max-per-query", type=int, default=30)
    c.add_argument("--lang-terms", type=int, default=3)
    c.add_argument("--delay", type=float, default=2.0, help="per-domain fetch delay (s)")
    c.add_argument("--no-fetch", action="store_true", help="list/insert URLs, skip body fetch")
    c.add_argument("--jsonl", action="store_true", help="force file storage (no DB)")
    c.set_defaults(func=cmd_collect)

    ru = sub.add_parser("retry-unresolved",
                        help="re-resolve + fetch articles the Google throttle left 'new'")
    ru.add_argument("--limit", type=int, default=300)
    ru.add_argument("--delay", type=float, default=2.0, help="per-domain delay (s)")
    ru.add_argument("--jsonl", action="store_true", help="force file storage (no DB)")
    ru.set_defaults(func=cmd_retry_unresolved)

    rs = sub.add_parser("retry-stranded",
                        help="re-fetch 'new' rows that already hold a real publisher "
                             "URL, then retire them terminally either way")
    rs.add_argument("--limit", type=int, default=300)
    rs.add_argument("--delay", type=float, default=2.0)
    rs.add_argument("--dry-run", action="store_true",
                    help="report what would happen; write nothing")
    rs.add_argument("--jsonl", action="store_true")
    rs.set_defaults(func=cmd_retry_stranded)

    pr = sub.add_parser("process", help="Phase 3: relevance + extraction")
    pr.add_argument("--limit", type=int, default=50)
    pr.add_argument("--jsonl", action="store_true", help="force file storage (no DB)")
    pr.set_defaults(func=cmd_process)

    g = sub.add_parser("geocode", help="Phase 4: geocode incidents lacking geom")
    g.add_argument("--limit", type=int, default=100)
    g.add_argument("--jsonl", action="store_true", help="force file storage (no DB)")
    g.set_defaults(func=cmd_geocode)

    rc = sub.add_parser("recompute",
                        help="Phase 5+6: dedup -> cluster -> score (the nightly job)")
    rc.add_argument("--story-days", type=int, default=45,
                    help="how far back to merge repeats of one story (longer once per new state)")
    rc.set_defaults(func=cmd_recompute)

    arv = sub.add_parser("autoreview", help="2nd-pass AI adjudication of the review queue")
    arv.add_argument("--limit", type=int, default=200)
    arv.set_defaults(func=lambda a: print(__import__('pipeline.processing.auto_review',
        fromlist=['run']).run(a.limit)))

    dl = sub.add_parser("daily", help="cron: collect->process->geocode->autoreview->recompute->export")
    dl.add_argument("--days", type=int, default=2, help="RSS window (steady-state)")
    dl.set_defaults(func=cmd_daily)

    args = p.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
