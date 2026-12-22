"""The publication line the extractor is shown.

Bug (found 22 Dec 2026 by a blind second read of 7,500 published reports):
source_article.published_at is usually a bare date stored as midnight UTC, and the
model was shown it as a timestamp, "2026-07-10 00:00:00+00:00". An article published
that Friday and saying the crash was on "Friday evening" was dated a week early,
because Friday evening cannot come before Friday 00:00. 61 published reports were
corrected by hand; these tests hold the cause shut.
"""
from datetime import date, datetime, timedelta, timezone

from pipeline.processing import extract as ex


def _line(published_at) -> str:
    return ex._content("t", "body", published_at).splitlines()[0]


def test_midnight_timestamp_is_shown_as_a_date_with_its_weekday():
    line = _line("2026-07-10 00:00:00+00:00")
    assert line == "ARTICLE PUBLISHED: 2026-07-10 (Friday)"
    assert "00:00" not in ex._content("t", "body", "2026-07-10 00:00:00+00:00")


def test_bare_date_string_and_objects_give_the_same_line():
    want = "ARTICLE PUBLISHED: 2026-11-17 (Tuesday)"
    assert _line("2026-11-17") == want
    assert _line(date(2026, 11, 17)) == want
    assert _line(datetime(2026, 11, 17, tzinfo=timezone.utc)) == want


def test_real_timestamp_is_read_in_indian_time():
    # 20:30 UTC on Friday the 10th is 02:00 on Saturday the 11th in India.
    assert _line("2026-07-10T20:30:00+00:00") == "ARTICLE PUBLISHED: 2026-07-11 (Saturday)"
    ist = timezone(timedelta(hours=5, minutes=30))
    assert _line(datetime(2026, 7, 10, 23, 0, tzinfo=ist)) == "ARTICLE PUBLISHED: 2026-07-10 (Friday)"


def test_feed_style_dates_are_understood():
    assert _line("Fri, 10 Jul 2026 04:30:00 GMT") == "ARTICLE PUBLISHED: 2026-07-10 (Friday)"
    assert _line("20260710T043000Z") == "ARTICLE PUBLISHED: 2026-07-10 (Friday)"


def test_unreadable_date_is_passed_through_and_missing_date_adds_no_line():
    assert _line("sometime in July") == "ARTICLE PUBLISHED: sometime in July"
    assert ex._content("t", "body", None).startswith("TITLE: t")
    assert ex._content("t", "body", "").startswith("TITLE: t")


def test_instruction_says_the_crash_can_be_on_the_publication_day():
    text = ex._content("t", "body", "2026-07-10 00:00:00+00:00")
    assert "can be the publication day itself" in text
    assert "never after the publication date" in text
    assert "no year" in text          # a day and month with no year: latest one not after publication


def test_batch_script_uses_the_same_content_builder():
    import pathlib
    src = pathlib.Path(__file__).resolve().parents[1] / "scripts" / "backlog_batch_api.py"
    assert "ARTICLE PUBLISHED" not in src.read_text(), "build the content with extract._content, not a copy"
