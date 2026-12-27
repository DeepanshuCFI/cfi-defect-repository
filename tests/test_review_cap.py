"""The publish check must be stopped by the day's ceiling, never by a fixed row count.

20-29 Nov 2026: the ceiling had been raised to about 592 calls a day, and every run
still judged exactly 200 records, because `auto_review.run(limit=200)` was a default
nobody passed. About 110 approved calls a day went unused, the queue sat at ~3,150,
and a report extracted on a given day waited about 16 days to appear on the map. Two
more faults sat behind it and are held here too: the budget reserve for verdicts was
sized at the API's per-item price, and the yield alert counted the wrong week.
"""
import inspect
from pathlib import Path

import pytest

from pipeline import llm, llmcost
from pipeline.processing import auto_review as ar

REFUSED = ("Your organization has disabled Claude subscription access for Claude Code · "
           "Use an Anthropic API key instead, or ask your admin to enable access")


@pytest.fixture
def file_config(monkeypatch):
    """Config from the files in config/, no database."""
    from pipeline import configload
    monkeypatch.setattr(configload, "_db_available", lambda: False)
    configload.settings.cache_clear()
    yield configload.settings()
    configload.settings.cache_clear()


@pytest.fixture
def cli(monkeypatch, file_config):
    monkeypatch.setenv("LLM_BACKEND", "cli")
    monkeypatch.setenv("LLM_CLI_MODEL", "claude-opus-5")
    return file_config


# ------------------------------------------------------------------ the row limit
@pytest.mark.parametrize("budget,spent,per_call,ceiling,expected", [
    (40.0, 20.0, 0.06, 1000, 334),       # half the day's ceiling left
    (40.0, 40.0, 0.06, 1000, 1),         # nothing left: one row, the budget stop ends it
    (40.0, 45.0, 0.06, 1000, 1),         # overspent is not negative
    (400.0, 0.0, 0.06, 1000, 1000),      # the ceiling bounds it
    (40.0, 0.0, 0.0, 1000, 1000),        # no fixed weight known (API): the ceiling
])
def test_affordable_calls(budget, spent, per_call, ceiling, expected):
    assert llmcost.affordable_calls(budget, spent, per_call, ceiling) == expected


def test_the_row_limit_is_never_what_stops_the_stage(monkeypatch, cli):
    """After extraction has spent its half, the rows loaded must exceed what the
    other half can buy, so the budget stop is always the thing that ends the stage."""
    ceiling = cli["processing"]["llm_budget_usd_per_day_cli"]
    monkeypatch.setattr(llmcost, "_spent_usd", ceiling / 2)
    buyable = (ceiling / 2) / llmcost.call_weight_usd()
    limit = ar.default_limit()
    assert limit > buyable, f"loads {limit} rows but the budget buys {buyable:.0f}"
    assert limit > 200, "the old flat 200 would bind again"
    assert limit <= ar.MAX_PER_RUN
    # and it moves with the ceiling instead of outliving it
    monkeypatch.setattr(llmcost, "budget", lambda: ceiling * 2)
    assert ar.default_limit() > limit


def test_run_takes_its_limit_from_the_budget_unless_told(file_config, monkeypatch):
    assert inspect.signature(ar.run).parameters["limit"].default is None
    src = Path(inspect.getsourcefile(ar)).read_text()
    assert "limit = default_limit()" in src
    # cmd_daily names no limit, so the default is what production uses
    from pipeline import run as run_mod
    assert 'stage("auto_review", ar.run)' in inspect.getsource(run_mod.cmd_daily)
    monkeypatch.setenv("LLM_BACKEND", "api")
    assert ar.default_limit() == ar.MAX_PER_RUN, "no fixed call weight on the API: the bound"


# --------------------------------------------------------------- the budget reserve
def test_a_subscription_verdict_is_reserved_at_what_it_is_charged(cli):
    weight = llmcost.call_weight_usd()
    assert 0.06 < weight < 0.08, f"one call weighs ${weight:.4f}"
    assert llmcost.adjudication_cost_per_item(cli["processing"]) == weight
    assert cli["processing"]["adjudication_cost_per_item_usd"] < weight / 3


def test_the_api_keeps_its_own_per_item_figure(monkeypatch, file_config):
    monkeypatch.setenv("LLM_BACKEND", "api")
    assert llmcost.call_weight_usd() == 0.0
    assert llmcost.adjudication_cost_per_item(file_config["processing"]) == 0.015


def test_a_normal_days_arrivals_get_enough_reserve_to_be_judged(cli):
    """About 200 publishable records arrive a day. Reserved at the API price they got
    the 15% floor (about 89 verdicts); the queue would have re-formed."""
    proc, ceiling = cli["processing"], cli["processing"]["llm_budget_usd_per_day_cli"]
    pending = 200 + int(proc.get("adjudication_new_allowance", 30))
    share = llmcost.extraction_share(pending, ceiling,
                                     llmcost.adjudication_cost_per_item(proc),
                                     float(proc.get("adjudication_reserve_floor", 0.15)),
                                     float(proc.get("adjudication_reserve_cap", 0.5)))
    verdicts_affordable = ceiling * (1 - share) / llmcost.call_weight_usd()
    assert verdicts_affordable >= 200, f"only {verdicts_affordable:.0f} verdicts reserved"
    then = 40.0                                     # the ceiling when this was found
    old = llmcost.extraction_share(pending, then, 0.015, 0.15, 0.5)
    assert then * (1 - old) / llmcost.call_weight_usd() < 100, "the fault this replaces"


# ------------------------------------------------- the refusal seen on 24 Nov 2026
def test_a_refusal_of_subscription_access_stops_the_stage_not_the_article():
    assert llm.classify_cli_error(REFUSED) == "rate_limit"
    with pytest.raises(llm.RateLimited):
        llm._raise_classified(REFUSED)
    # still told apart from a dead token and from an ordinary bad reply
    assert llm.classify_cli_error("Failed to authenticate. API Error: 401") == "credential"
    assert llm.classify_cli_error("no JSON object in reply") is None


def test_the_run_failing_message_names_it(monkeypatch):
    from pipeline.run import limit_canary
    monkeypatch.setenv("LLM_BACKEND", "cli")
    msg = limit_canary("process")
    assert "subscription access refused" in msg and "do NOT refresh" in msg


def test_the_ci_ping_names_it_before_calling_it_a_usage_limit():
    wf = (Path(__file__).resolve().parents[1] / ".github/workflows/daily.yml").read_text()
    access, limit = wf.index("'subscription access' in result.lower()"), wf.index("'limit' in result.lower()")
    assert access < limit
    assert "token invalid server-side" in wf[limit:], "a real dead token is still named"


# ------------------------------------------------------------------ the yield alert
def test_yield_counts_this_weeks_verdicts_not_this_weeks_new_records(monkeypatch):
    """23-29 Nov 2026 it read '0 published' while 150 records a run were going out:
    it counted published records CREATED in the last 7 days, and the publish check
    was 16 days behind."""
    from tests.test_health_checks import GOOD_PROCESS, GOOD_REVIEW, NOW, _checks
    from datetime import timedelta
    answers = [(625,), (13134, 0, 0), (NOW - timedelta(days=10), 1394, NOW),
               (428,), (484,), (250,), (5775, 866)]
    checks, cur = _checks(monkeypatch, answers, {"process": GOOD_PROCESS,
                                                 "auto_review": GOOD_REVIEW})
    q = next(s for s in cur.sql if "review_action" in s)
    assert "ra.reviewer = 'pipeline:auto_review' and ra.action = 'approve'" in q
    assert "ra.created_at >= now() - interval '7 days'" in q
    # tied to run windows, so a one-off backlog burn outside a run cannot inflate it
    assert "exists (select 1 from pipeline_run" in q and "ra.created_at >= pr.started_at" in q
    assert not any("i.created_at >= now() - interval '7 days'" in s and "auto_published" in s
                   for s in cur.sql), "the creation-date cohort is gone"
    assert "250 published" in checks["yield_7d"][1]
