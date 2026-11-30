"""Resource-health watchdog (born from the 18 Jul Supabase disk-full outage).

Runs as a daily stage. Checks every measurable resource against config thresholds
and posts ONE batched Slack alert (same SLACK_WEBHOOK_URL as the site watch) when
anything crosses a line — so cliffs announce themselves weeks early instead of
arriving as provider enforcement emails. Silent when all green.

Thresholds live in config settings under "health" (config/config_settings.json).
"""
import os
import re

import httpx

from pipeline import configload
from pipeline.db import connect
from pipeline.store import GNEWS_LIKE

DEFAULTS = {
    "db_size_alert_mb": 2000,         # Pro plan, 8 GB disk; was 400 from the free-tier era and
                                      # fired daily once the 12 Oct burn took the DB past 476 MB
    # How far behind extraction is on the articles that matter, in days: the age of
    # the oldest unread defect-vocabulary article. Replaces queue_depth (a count over
    # 4,000), which had fired on every run for weeks and so told nobody anything; on
    # 14 Nov 2026 the count was 13,134 and the fact that mattered — the run was
    # reading 4 Nov arrivals — was nowhere on the alert.
    "defect_queue_max_age_days": 3,
    # 'new' articles awaiting URL resolution. Steady state since the Oct resolver fix
    # is 0, so 15,000 could not fire before weeks of total loss.
    "new_stuck_alert": 1500,
    # Real-URL 'new' rows: fetched once, no text, then stranded. Its own threshold
    # because it hid inside new_stuck for 11 weeks — 4,512 rows sat far below the
    # 15,000 alert while the Google backlog they shared a bucket with drained to 0.
    # retry_stranded terminalises 300/run, so a sustained figure here means that
    # stage is failing, not that intake is high.
    "stranded_new_alert": 600,
    # The reading queue's weight table is trained on our own verdicts and goes stale
    # as the news changes with the season. Retrain: scripts/train_queue_weights.py.
    "queue_weights_max_age_days": 45,
    "min_extracted_last_run": 1,      # 0 extractions = budget/API/collect silently dead
    "min_published_total_growth": 0,  # reserved for future use
    # Published reports per 1,000 articles the model actually READ in the last 7 days.
    # The earlier figure divided by articles that ARRIVED in the week; once the queue
    # lag passed 7 days none of them had been read, and it reported 0.0 daily while
    # real yield was at a record (about 440 per 1,000 read, 14 Nov 2026). The floor is
    # a breakage detector: even the non-defect tail of the queue yields about 70.
    "min_yield_per_1000_read_7d": 40,
    "min_read_for_yield_7d": 100,     # below this the ratio is noise — no verdict
    # Share of the week's arrivals that carry defect vocabulary: is collection still
    # aimed at the publishable class? 13% at the 16 Oct baseline, 15-22% since the
    # defect-term queries; 5% could not catch a real regression.
    "min_defect_vocab_share_7d": 0.08,
    # An adjudicator that judges this many records and publishes none is rejecting
    # everything (the 11-14 Jul freeze); fewer than this is just a small day.
    "min_reviewed_for_publish_check": 20,
}

# Keys of the current run's stage counters that the liveness verdicts read. A shape
# test holds each list against what the stage really records — the 21 Sep 2026 false
# alarm was a reader and a writer of one shape drifting apart.
PROCESS_KEYS_READ = ("extracted", "extracted_light", "irrelevant", "failed", "loaded",
                     "stopped_reason")
AUTO_REVIEW_KEYS_READ = ("reviewed", "auto_published", "errors", "stopped_reason")
# The day's ceiling counts as "already spent" when a run begins this close to it.
CEILING_SPENT_SHARE = 0.9


def yield_per_1000(pins: int, articles: int) -> float | None:
    """Published pins per 1,000 articles — None when the denominator is empty."""
    return None if not articles else round(1000.0 * pins / articles, 1)


def lag_days(oldest, now) -> float | None:
    """Age in days of the oldest waiting article; None when nothing is waiting."""
    if oldest is None:
        return None
    return round((now - oldest).total_seconds() / 86400.0, 1)


def extraction_verdict(p, queued: int, min_extracted: int = 1) -> tuple[bool, str]:
    """Did THIS run's process stage do its job? (Pure.)

    Judged on the current run's own counters. The earlier check read the previous
    finished run from the database, so it described yesterday, and read 0 for a
    stage that had raised."""
    if not isinstance(p, dict):
        return False, f"process stage did not complete this run ({p!r}); {queued} queued"
    done = int(p.get("extracted") or 0) + int(p.get("extracted_light") or 0)
    failed, irrelevant = int(p.get("failed") or 0), int(p.get("irrelevant") or 0)
    if p.get("api_limit_hit"):
        return False, (f"process stopped on a usage limit or network block after "
                       f"{done} extraction(s); {queued} queued")
    if failed >= 5 and failed > done + irrelevant:
        return False, (f"process failed on {failed} article(s) against {done} extracted "
                       f"and {irrelevant} judged irrelevant — the model calls are erroring")
    if (done < min_extracted and int(p.get("loaded") or 0) > 0
            and p.get("stopped_reason") != "extraction_budget"):
        return False, (f"process loaded {p.get('loaded')} article(s) and extracted {done} "
                       f"(alert below {min_extracted}); {queued} queued")
    return True, f"this run extracted {done} ({failed} failed) with {queued} queued"


def publishing_verdict(ar, waiting: int, min_reviewed: int = 20,
                       ceiling_spent_before_run: bool = False) -> tuple[bool, str]:
    """Did THIS run's adjudicator work, and did it publish anything? (Pure.)

    `waiting` = publishable records still queued after the stage. The earlier check
    passed whenever spend was under $0.10 — which is exactly what a day of refused
    calls looks like (25, 28 and 30 Oct 2026).

    `ceiling_spent_before_run`: the day's ceiling was already used up when this run
    STARTED — a second full run in one day (a manual deploy, or the evening retry
    after a failed morning). Judging nothing is then the design, not a fault. It is
    only excused when the stage itself says it stopped on the budget: the same zero
    on a run that began with budget in hand means extraction ate the reserve, which
    is the 11-14 Jul freeze this check exists to catch."""
    if not isinstance(ar, dict):
        return False, (f"auto_review did not complete this run ({ar!r}); "
                       f"{waiting} publishable record(s) waiting")
    reviewed, pub = int(ar.get("reviewed") or 0), int(ar.get("auto_published") or 0)
    errors = int(ar.get("errors") or 0)
    if ar.get("api_limit_hit"):
        return False, (f"auto_review stopped on a usage limit or network block after "
                       f"{reviewed} verdict(s); {waiting} publishable record(s) waiting")
    if errors >= 5 and errors > reviewed:
        return False, (f"auto_review errored on {errors} record(s) against {reviewed} "
                       "judged — the model calls are failing")
    if reviewed == 0 and waiting > 0:
        if ceiling_spent_before_run and ar.get("stopped_reason") == "budget":
            return True, (f"the day's ceiling was already spent when this run began; "
                          f"{waiting} publishable record(s) wait for the next run")
        return False, (f"auto_review judged 0 records with {waiting} publishable "
                       "record(s) waiting — the adjudicator is starved or broken")
    if reviewed >= min_reviewed and pub == 0:
        return False, (f"auto_review judged {reviewed} records and published none — "
                       "it is rejecting everything")
    return True, f"this run judged {reviewed} and published {pub}; {waiting} still waiting"


def weights_age_verdict(trained_on: str | None, today, max_days: int) -> tuple[bool, str]:
    """Is the reading queue's weight table fresh enough? Pure.

    No table is not an alert: the queue then runs on the vocabulary-first rule, which
    is a stated mode, not a fault. An unreadable date is an alert — a table nobody can
    date is a table nobody will retrain."""
    from datetime import date
    if trained_on is None:
        return True, "no weight table; the queue is ordered by the vocabulary-first rule"
    try:
        age = (today - date.fromisoformat(str(trained_on))).days
    except ValueError:
        return False, f"weight table has an unreadable trained_on date ({trained_on!r})"
    if age > max_days:
        return False, (f"reading-queue weight table is {age} days old (alert above "
                       f"{max_days}); retrain with scripts/train_queue_weights.py")
    return True, f"reading-queue weight table is {age} days old (retrain after {max_days})"


def defect_vocab_pattern(keywords: dict) -> str:
    """Case-insensitive regex alternation of every infra_defect term, all languages —
    the same vocabulary cmd_process uses to put defect stories first in line."""
    terms = sorted({t.lower() for lang in keywords.values() for t in lang.get("infra_defect", [])})
    return "|".join(re.escape(t) for t in terms)


def _cfg() -> dict:
    return {**DEFAULTS, **(configload.settings().get("health") or {})}


def collect_checks(current: dict | None = None) -> list[tuple[str, bool, str]]:
    """[(name, ok, detail)] — pure data; decision thresholds from config.

    `current` is the running pipeline's stage counters (cmd_daily's stats dict). The
    two liveness checks judge it; without it (health run on its own) they are skipped,
    because the only alternative is the previous run, which is yesterday's answer."""
    cfg = _cfg()
    out = []
    pat = defect_vocab_pattern(configload.keywords())
    with connect() as conn, conn.cursor() as cur:
        cur.execute("select pg_database_size(current_database()) / 1024 / 1024")
        mb = int(cur.fetchone()[0])
        out.append(("db_size", mb < cfg["db_size_alert_mb"],
                    f"database {mb}MB (alert at {cfg['db_size_alert_mb']}MB)"))

        cur.execute("""select
             count(*) filter (where processing_status = 'fetched'),
             count(*) filter (where processing_status = 'new'),
             count(*) filter (where processing_status = 'new'
                              and url not like %s)
             from source_article""", (GNEWS_LIKE,))
        fetched, new, stranded = cur.fetchone()

        # ---- extraction lag: how old is the oldest unread article that matters?
        # "Matters" is whatever the queue itself puts first. With a weight table that
        # is every article at or above the table's likely-defect line, scored by the
        # very expression the queue is ordered by; without one, the defect vocabulary.
        # (Before Nov 2026 this check matched the vocabulary case-insensitively while
        # the queue matched it case-sensitively, so it watched articles the queue was
        # never going to put first.)
        from pipeline.processing import queue_score
        table = (queue_score.load()
                 if configload.settings().get("processing", {}).get("scored_queue", True)
                 else None)
        if table:
            cur.execute(f"""select min(created_at), count(*), now()
                            from source_article
                            where processing_status = 'fetched'
                              and {queue_score.SCORE_SQL} >= %s""",
                        (table["terms"], table["weights"], table["threshold"]))
            what = f"likely-defect article (score {table['threshold']} or more)"
        else:
            cur.execute("""select min(created_at), count(*), now()
                           from source_article
                           where processing_status = 'fetched' and clean_text ~* %s""", (pat,))
            what = "defect-vocabulary article"
        oldest, defect_queued, db_now = cur.fetchone()
        lag = lag_days(oldest, db_now)
        out.append(("extraction_lag",
                    lag is None or lag <= cfg["defect_queue_max_age_days"],
                    f"oldest unread {what} is "
                    f"{'n/a' if lag is None else f'{lag} days'} old (alert above "
                    f"{cfg['defect_queue_max_age_days']}); {defect_queued} such article(s) "
                    f"waiting, {fetched} in the queue in all"))
        ok_w, detail_w = weights_age_verdict(
            (table or {}).get("meta", {}).get("trained_on") if table else None,
            db_now.date(), int(cfg["queue_weights_max_age_days"]))
        out.append(("queue_weights_age", ok_w, detail_w))
        out.append(("new_stuck", new < cfg["new_stuck_alert"],
                    f"unprocessed 'new' articles {new} (alert at {cfg['new_stuck_alert']}; "
                    f"{new - stranded} awaiting URL resolution, {stranded} stranded)"))
        out.append(("stranded_new", stranded < cfg["stranded_new_alert"],
                    f"fetched-but-textless 'new' articles {stranded} "
                    f"(alert at {cfg['stranded_new_alert']}; retry_stranded should be "
                    "draining these to a terminal status)"))

        # ---- liveness: judged on THIS run's counters, not the last finished run's
        p_now = (current or {}).get("process")
        if current is not None:
            from pipeline.processing import auto_review
            floor = getattr(auto_review, "GEOCODE_FLOOR", 0.6)   # decide()'s location bar
            cur.execute("""select count(*) from incident i
                           join source_article a on a.id = i.primary_source_id
                           where i.verification_status = 'auto'
                             and a.clean_text is not null and i.geom is not null
                             and i.geocode_confidence >= %s""", (floor,))
            waiting = int(cur.fetchone()[0])
            from pipeline import llmcost
            spent_before = (float(current.get("llm_spend_at_start_usd") or 0)
                            >= CEILING_SPENT_SHARE * llmcost.budget())
            ok, detail = publishing_verdict(current.get("auto_review"), waiting,
                                            cfg["min_reviewed_for_publish_check"],
                                            ceiling_spent_before_run=spent_before)
            out.append(("publishing_alive", ok, detail))
            ok, detail = extraction_verdict(p_now, fetched, cfg["min_extracted_last_run"])
            out.append(("extraction_alive", ok, detail))

        # ---- yield: of the articles the model READ this week, how many became
        # published reports? Denominator = the daily runs' own process counters
        # (finished runs from pipeline_run, plus this run's). Numerator = incidents
        # created inside those runs' time windows and since published — so a one-off
        # backlog burn outside the daily run inflates neither side.
        cur.execute("""select coalesce(sum(
                                coalesce((stage_stats->'process'->>'extracted')::int, 0)
                              + coalesce((stage_stats->'process'->>'extracted_light')::int, 0)
                              + coalesce((stage_stats->'process'->>'irrelevant')::int, 0)), 0)
                       from pipeline_run
                       where finished_at is not null
                         and started_at >= now() - interval '7 days'
                         and jsonb_typeof(stage_stats->'process') = 'object'""")
        read7 = int(cur.fetchone()[0])
        if isinstance(p_now, dict):
            read7 += sum(int(p_now.get(k) or 0)
                         for k in ("extracted", "extracted_light", "irrelevant"))
        # Numerator: records the publish check APPROVED this week, during a pipeline
        # run. It used to count published records CREATED this week, which reads 0
        # whenever the publish check is more than 7 days behind — every day from 23 Nov
        # 2026, while about 150 records a run were being published (the same mistake
        # as 14 Nov, one stage later: a cohort window shorter than the lag). Tying the
        # verdict to a run window still keeps a one-off backlog burn out of it.
        cur.execute("""select count(*) from review_action ra
                       where ra.entity_type = 'incident'
                         and ra.reviewer = 'pipeline:auto_review' and ra.action = 'approve'
                         and ra.created_at >= now() - interval '7 days'
                         and exists (select 1 from pipeline_run pr
                                     where pr.started_at >= now() - interval '7 days'
                                       and ra.created_at >= pr.started_at
                                       and ra.created_at <= coalesce(pr.finished_at, now()))""")
        pins7 = int(cur.fetchone()[0])
        y = yield_per_1000(pins7, read7) if read7 >= cfg["min_read_for_yield_7d"] else None
        out.append(("yield_7d", y is None or y >= cfg["min_yield_per_1000_read_7d"],
                    f"{'n/a' if y is None else y} published reports per 1,000 articles read "
                    f"this week ({pins7} published / {read7} read; alert below "
                    f"{cfg['min_yield_per_1000_read_7d']})"))

        # ---- is collection aimed at the publishable class? (16 Oct 2026 funnel)
        cur.execute("""select count(*),
                              count(*) filter (where clean_text ~* %s)
                       from source_article
                       where created_at >= now() - interval '7 days'
                         and processing_status in ('fetched', 'extracted', 'irrelevant')""",
                    (pat,))
        arts7, vocab7 = cur.fetchone()
        share = None if not arts7 else vocab7 / arts7
        out.append(("defect_vocab_share_7d",
                    share is None or share >= cfg["min_defect_vocab_share_7d"],
                    f"{'n/a' if share is None else f'{share:.0%}'} of this week's {arts7} "
                    f"articles carry defect vocabulary (alert below "
                    f"{cfg['min_defect_vocab_share_7d']:.0%}; 13% at the 16 Oct baseline)"))
    return out


def run(current: dict | None = None) -> dict:
    checks = collect_checks(current)
    bad = [c for c in checks if not c[1]]
    for name, ok, detail in checks:
        print(f"  {'OK  ' if ok else 'ALERT'} {name}: {detail}")
    if bad:
        hook = os.environ.get("SLACK_WEBHOOK_URL", "").strip()
        if hook:
            lines = ["⚠️ *Pipeline health — thresholds crossed*"] + [
                f"• *{n}*: {d}" for n, _, d in bad]
            lines.append("_Early warning — act before the provider enforces it._")
            try:
                httpx.post(hook, json={"text": "\n".join(lines)}, timeout=20)
            except Exception as e:
                print(f"  WARN health alert failed to send: {e}")
        else:
            print("  WARN health alerts have no SLACK_WEBHOOK_URL — console only")
    return {"checks": len(checks), "alerts": len(bad),
            "alert_names": [n for n, _, _ in bad]}
