"""The publication date stored for an article must be the article's own.

24 Dec 2026: 605 Amar Ujala reports from August to December 2026 were stored with other
dates, many from October to December 2021. Each was published after midnight in India and
fetched before midnight UTC, so the page's own date was "tomorrow" by the server's clock.
trafilatura rejects dates after max_date (the server's today), then went on to pick up any
older date on the page. Live Hindustan got the first of the month the same way. Pages with
no article at all ("Checking your browser") got 1 January of some year.

Run: python3 -m pytest tests/test_article_date.py -q
"""
import time
import types
from datetime import datetime, timezone

import pytest
import trafilatura.settings

from pipeline import fetch

BODY = "<p>" + "सड़क पर गड्ढे के कारण बाइक फिसली और दो लोग घायल हो गए। " * 30 + "</p>"
NIGHT = datetime(2026, 12, 21, 20, 10, tzinfo=timezone.utc)      # 01:40 on 22 Dec in India
DAY = datetime(2026, 12, 22, 8, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _restore_timezone():
    yield
    time.tzset()                      # monkeypatch has put TZ back by now


def _fetch(monkeypatch, html, url="https://example.in/hadsa-news", now=NIGHT, status=200):
    monkeypatch.setattr(fetch, "robots_allowed", lambda u: True)
    monkeypatch.setattr(fetch, "_rate_limit", lambda u, delay_s: None)
    monkeypatch.setattr(fetch, "_utcnow", lambda: now)
    # The library's default limit is the server's own calendar day; GitHub runs on UTC.
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()

    class ServerClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)
    monkeypatch.setattr(trafilatura.settings, "datetime", ServerClock)
    monkeypatch.setattr(fetch.httpx, "get", lambda u, **kw: types.SimpleNamespace(
        text=html, url=u, status_code=status))
    return fetch.fetch_article(url, delay_s=0).published_at


def _page(head="", foot=""):
    return (f"<html><head><title>Hadsa</title>{head}</head><body><article>{BODY}</article>"
            f"<footer>{foot}</footer></body></html>")


LD = '''<script type="application/ld+json">{"@type":"NewsArticle","headline":"Hadsa",
"datePublished":"2026-12-22T00:49:16+05:30"}</script>'''
OLD_STORY = "<div><a href='/x'>Purani khabar</a> <span>12 October 2021</span></div>"


@pytest.mark.parametrize("now", [NIGHT, DAY])
def test_story_published_after_midnight_in_india_keeps_its_own_date(monkeypatch, now):
    assert _fetch(monkeypatch, _page(LD, OLD_STORY), now=now) == "2026-12-22"


def test_date_in_the_web_address_is_used_after_midnight_in_india(monkeypatch):
    url = "https://www.amarujala.com/uttar-pradesh/deoria/hadsa-news-c-208-1-199545-2026-12-22"
    page = _page(f'<link rel="canonical" href="{url}">', OLD_STORY)
    assert _fetch(monkeypatch, page, url=url) == "2026-12-22"


def test_a_copyright_year_is_not_a_publication_date(monkeypatch):
    # None lets the caller keep the date the news feed gave.
    page = ("<html><head><title>Checking your browser</title></head><body><p>This is a "
            "one-time security check.</p><footer>Copyright © 2022 Example</footer></body></html>")
    assert _fetch(monkeypatch, page) is None


def test_a_really_old_story_keeps_its_old_date(monkeypatch):
    head = '<meta property="article:published_time" content="2019-03-21T09:37:24+05:30">'
    assert _fetch(monkeypatch, _page(head)) == "2019-03-21"


def test_a_date_after_today_in_india_is_still_refused(monkeypatch):
    head = '<meta property="article:published_time" content="2027-03-21T09:37:24+05:30">'
    assert _fetch(monkeypatch, _page(head)) is None
