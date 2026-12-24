"""Google News RSS collector (BUILD_SPEC §6.1).

Query matrix: per district — the English starter query + primary-language crash terms.
RSS URL shape:
  https://news.google.com/rss/search?q=<query>+when:<N>d&hl=<hl>&gl=IN&ceid=IN:<lang>

Google News article links are redirectors; resolve_url() tries (a) the base64-encoded
publisher URL embedded in /rss/articles/ ids, (b) an HTTP redirect follow. Unresolved
links keep the google URL and are flagged so fetch can retry later.
"""
import base64
import json
import re
import socket
import threading
import time
import urllib.parse
from dataclasses import dataclass
from datetime import date, timedelta

import feedparser
import httpx

from pipeline.settings import ROOT

HL = {"en": "en-IN", "hi": "hi-IN", "mr": "mr-IN", "ta": "ta-IN", "te": "te-IN",
      "bn": "bn-IN", "kn": "kn-IN", "gu": "gu-IN", "ml": "ml-IN", "pa": "pa-IN",
      "or": "or-IN", "as": "as-IN", "ur": "ur-IN"}

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")


@dataclass
class FeedItem:
    url: str            # resolved publisher URL (or google URL if unresolved)
    google_url: str
    title: str
    published_at: str | None
    source_name: str | None
    source_domain: str | None
    query: str
    language: str
    resolved: bool


DEFECT_QUERY_SLOTS = 2   # of the max_lang_terms primary-language slots, how many carry defect terms


def seasonal_term(cfg: dict | None, lang: str, month: int) -> str | None:
    """The defect query term for this month and language, or None when the config has
    none for the language (the caller then keeps its year-round default).

    Waterlogging reports ran 691 / 1,089 / 1,038 / 285 a month from July to October 2026
    and fade through the dry months, when unlit roads and visibility take over. Asking
    every district for waterlogging in January buys nothing; config ingestion.
    seasonal_query_term names the monsoon months and one term per season per language."""
    if not cfg:
        return None
    season = "monsoon" if month in (cfg.get("monsoon_months") or []) else "dry"
    return (cfg.get(season) or {}).get(lang) or None


def build_queries(district_row: dict, kw: dict[str, dict[str, list[str]]],
                  max_lang_terms: int = 3,
                  defect_slots: int = DEFECT_QUERY_SLOTS,
                  season_term: str | None = None) -> list[tuple[str, str]]:
    """[(query, lang)] — English starter, then primary-language terms: crash terms in
    the first (max_lang_terms - defect_slots) slots, DEFECT terms in the rest.

    Until 16 Oct 2026 every slot was a crash term. The 3.5-month funnel showed the
    collection was aimed at the wrong class: articles carrying road-defect vocabulary
    were 13% of what we collected but 68% of all published pins (pin rate 48% vs 7%),
    and 87% of pins are casualty-free defect reports — stories the crash queries only
    found when they happened to mention a crash word. Two of the three slots now carry
    the per-language `query_defect` terms (falling back to the head of `infra_defect`),
    so the query count per district — and the Google throttle profile — is unchanged.
    English-primary districts get the English defect terms after their starter.
    season_term, when given, takes the last defect slot (17 Oct 2026)."""
    q: list[tuple[str, str]] = []
    starter = district_row["starter_query_en"].strip()
    if starter:
        q.append((starter, "en"))
    lang = district_row["primary_language"]
    name = district_row["query_name"]
    terms = kw.get(lang, {})
    defect = list((terms.get("query_defect") or terms.get("infra_defect", []))[:defect_slots])
    if season_term:
        # the LAST defect slot follows the season (see seasonal_term)
        if len(defect) >= defect_slots:
            defect[-1] = season_term
        else:
            defect.append(season_term)
    if lang != "en":
        for term in terms.get("crash", [])[:max(0, max_lang_terms - len(defect))]:
            q.append((f'"{name}" {term}', lang))
    for term in defect:
        q.append((f'"{name}" {term}', lang))
    return q


def state_queries(cfg: dict | None, state: str, month: int,
                  monsoon_months=()) -> tuple[list[tuple[str, str]], dict]:
    """([(query, lang)], entry) for a state with its own search list, else ([], {}).

    Some places are not written about by district. Delhi news says "Delhi", "outer
    Delhi" or "Dwarka"; '"Central North Delhi" गड्ढे' finds nothing. Such a state carries
    a list in config ingestion.state_queries (see the note there), matched by name
    without regard to case."""
    entry = next((v for k, v in (cfg or {}).items()
                  if isinstance(v, dict) and k.lower() == state.lower()), None)
    if not entry:
        return [], {}
    season = "monsoon" if month in (monsoon_months or ()) else "dry"
    out: list[tuple[str, str]] = []
    places, terms = entry.get("places") or {}, entry.get("place_terms") or {}
    for part in ("year_round", season):
        for lang, queries in (entry.get(part) or {}).items():
            out += [(q, lang) for q in queries]
        for lang, words in (terms.get(part) or {}).items():       # every place x every term
            out += [(f'"{p}" {w}', lang) for w in words for p in places.get(lang, ())]
    return list(dict.fromkeys(out)), entry


def date_windows(start: date, end: date, slice_days: int) -> list[tuple[date, date]]:
    """[(after, before)] covering start..end inclusive, newest first (pure).

    One Google News feed stops at about 100 items, so a busy query asked for a whole
    month returns the month's top 100. Asked in 5-day slices, '"Delhi" road accident'
    gave 368 distinct articles against 98 (24 Dec 2026). `before` is exclusive."""
    if slice_days < 1 or end < start:
        raise ValueError(f"bad window: {start}..{end} in {slice_days}-day slices")
    out, before = [], end + timedelta(days=1)
    while before > start:
        after = max(start, before - timedelta(days=slice_days))
        out.append((after, before))
        before = after
    return out


def rss_url(query: str, lang: str, days: int = 7,
            window: tuple[date, date] | None = None) -> str:
    """window (after, before) replaces the rolling when:<N>d recency filter."""
    recency = f"after:{window[0]} before:{window[1]}" if window else f"when:{days}d"
    qq = urllib.parse.quote(f"{query} {recency}")
    hl = HL.get(lang, "en-IN")
    return f"https://news.google.com/rss/search?q={qq}&hl={hl}&gl=IN&ceid=IN:{lang}"


def _decode_gnews_id(url: str) -> str | None:
    """Publisher URL is often embedded base64 in /rss/articles/<id>."""
    m = re.search(r"/(?:rss/)?articles/([^?/]+)", url)
    if not m:
        return None
    token = m.group(1)
    try:
        raw = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
    except Exception:
        return None
    # URL appears as a length-prefixed string inside the protobuf; grab http(s)://…
    m2 = re.search(rb"https?://[\x20-\x7e]+", raw)
    if not m2:
        return None
    cand = m2.group(0).decode("ascii", "ignore")
    # trim trailing protobuf noise
    cand = re.split(r"[\x00-\x1f\xd2\xc2]", cand)[0].rstrip("\\")
    return cand if re.match(r"https?://[\w.-]+\.\w{2,}/", cand + "/") else None


# ------------------------------------------------------------------ URL resolution
# Resolving a Google News link costs a batchexecute round-trip, and Google throttles
# that hard partway through a large run. Measured 31 Jul 2026: deciles 1-4 of the daily
# run resolved 100%, decile 5 partially, deciles 6-10 resolved 0% — so ~800-1300
# articles/day were stored unresolved as 'new', never fetched and never retried
# (19,831 had piled up, 94% of that pile). Two things made it that bad:
#   1. collect() resolves EVERY feed item, before the caller's dup-URL check, so ~73%
#      of the ~5,100 daily round-trips re-resolved articles already in the DB. The disk
#      cache below makes those free, leaving the throttle budget for genuinely new ones.
#   2. the failure was swallowed silently by a bare `except Exception: pass` — no
#      counter, no log — so a run losing over half its collection still reported green.
# Failures are NEVER written to the disk cache: a cached miss would permanently poison
# the entry (the same trap geocode.py documents for stale Nominatim Nones).
CACHE_PATH = ROOT / "data" / "gnews_url_cache.json"
CACHE_MAX = 100_000          # Google News `when:Nd` bounds the working set to ~a week
SAVE_EVERY = 50
FAILURE_STREAK_TRIP = 25     # consecutive failures before we stop asking for this run
DECODE_TIMEOUT_S = 30.0      # socket default during a decode (honoured by urllib-style callers)
DECODE_DEADLINE_S = 90.0     # hard wall-clock bound on the whole decode call, library-agnostic

STATS = {"hit_disk": 0, "hit_mem": 0, "decoded_b64": 0, "ok": 0,
         "failed": 0, "skipped_throttled": 0, "blocked_outlet": 0}

_resolve_cache: dict[str, tuple[str, bool]] = {}
_disk: dict[str, str] | None = None
_pending_writes = 0
_fail_streak = 0
_throttled = False


def _load_disk() -> dict[str, str]:
    global _disk
    if _disk is None:
        try:
            _disk = json.loads(CACHE_PATH.read_text()) if CACHE_PATH.exists() else {}
        except Exception:                     # corrupt cache must never kill a run
            _disk = {}
    return _disk


def save_cache() -> None:
    global _disk, _pending_writes
    d = _load_disk()
    if len(d) > CACHE_MAX:                    # dicts keep insertion order -> drop oldest
        d = _disk = dict(list(d.items())[-CACHE_MAX:])
    CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
    CACHE_PATH.write_text(json.dumps(d, ensure_ascii=False))
    _pending_writes = 0


def reset_breaker() -> None:
    """Give the resolver a fresh chance. Worth doing once between stages — minutes pass
    between collect and the retry sweep, and the cost of being wrong is bounded by
    FAILURE_STREAK_TRIP seconds before the breaker trips again."""
    global _fail_streak, _throttled
    _fail_streak, _throttled = 0, False


def reset_run_state() -> None:
    """Clear per-run counters, caches and the breaker (the disk cache survives)."""
    global _feed_giveups
    _feed_giveups = 0
    reset_breaker()
    _resolve_cache.clear()
    for k in list(STATS):
        STATS[k] = 0 if isinstance(STATS[k], int) else STATS[k]


def throttled() -> bool:
    return _throttled


def resolve_url(google_url: str, client: httpx.Client | None = None) -> tuple[str, bool]:
    global _fail_streak, _throttled
    if google_url in _resolve_cache:          # same article surfaces in several queries
        STATS["hit_mem"] += 1
        return _resolve_cache[google_url]
    hit = _load_disk().get(google_url)        # resolved on an earlier day — free
    if hit:
        STATS["hit_disk"] += 1
        _resolve_cache[google_url] = (hit, True)
        return hit, True
    # Old-format ids sometimes carry the URL in base64 — free, try before the network.
    dec = _decode_gnews_id(google_url)
    if dec and "news.google.com" not in dec:
        STATS["decoded_b64"] += 1
        _remember(google_url, dec)
        return dec, True
    if _throttled:
        # Google is already refusing us; every further call burns ~1s to fail. Leave
        # the article unresolved — cmd_retry_unresolved picks it up on a later run.
        STATS["skipped_throttled"] += 1
        return google_url, False
    # Current format (AU_yq… ids) needs Google's batchexecute round-trip.
    out = (google_url, False)
    try:
        from googlenewsdecoder import gnewsdecoder
        # googlenewsdecoder 0.1.7 makes every `requests` call with NO timeout, so a single
        # Google connection that stops answering blocks the process for good: on 7 Oct 2026
        # a drain sat 3h09m in one SSL read, and the 27-30 Aug nightly sweep ran three days
        # for the same reason. 0.2.1 has its own 10 s httpx timeout. Setting the socket
        # default only for the duration of the call bounds every version's sockets without
        # touching DB (libpq) or fetch (httpx, explicit timeouts) connections made elsewhere;
        # the pipeline is single-threaded, so nothing else creates sockets in that window.
        prev = socket.getdefaulttimeout()
        socket.setdefaulttimeout(DECODE_TIMEOUT_S)
        try:
            r = _call_with_deadline(gnewsdecoder, DECODE_DEADLINE_S, google_url, interval=1)
        finally:
            socket.setdefaulttimeout(prev)
        # googlenewsdecoder <=0.1.7 reports success as `status`; 0.2.1 (20 Sep 2026)
        # renamed it `success`. Reading only the old key turned every successful
        # decode into a counted failure, tripped the breaker 25 calls in, and left CI
        # at 0 recoveries/run for 16 days (runs 94-122) while the logs blamed a
        # Google throttle. Accept both; tests/test_resolver.py pins the contract.
        if (r.get("status") or r.get("success")) and r.get("decoded_url"):
            out = (r["decoded_url"], True)
    except Exception as e:
        STATS.setdefault("last_error", str(e)[:200])
    if out[1]:
        STATS["ok"] += 1
        _fail_streak = 0
        _remember(google_url, out[0])
    else:
        STATS["failed"] += 1
        _fail_streak += 1
        if _fail_streak >= FAILURE_STREAK_TRIP:
            _throttled = True
            print(f"  RESOLVER THROTTLED after {_fail_streak} consecutive failures — "
                  f"skipping resolution for the rest of this run")
        _resolve_cache[google_url] = out      # in-process only; never persisted
    return out


def _call_with_deadline(fn, seconds: float, *args, **kwargs):
    """Run fn in a daemon thread and give up after `seconds`.

    The socket default alone is not a bound: `requests` (googlenewsdecoder <=0.1.7, the
    Mac's version) passes timeout=None explicitly, which REPLACES the global default with
    a fully blocking socket — measured 12 Oct 2026: with setdefaulttimeout(3) a urllib
    call raised at once while requests.get(url) sat on a silent socket indefinitely. So a
    Google tarpit still froze the Mac drain on 9-10 Oct until its own watchdog fired.
    A thread that never returns is abandoned (daemon) and reported as a failed decode;
    FAILURE_STREAK_TRIP bounds how many such threads a run can accumulate."""
    box: dict = {}

    def run():
        try:
            box["r"] = fn(*args, **kwargs)
        except BaseException as e:          # re-raised on the caller's thread below
            box["e"] = e

    th = threading.Thread(target=run, daemon=True)
    th.start()
    th.join(seconds)
    if th.is_alive():
        raise TimeoutError(f"decode exceeded {seconds:.0f}s — connection stalled, abandoned")
    if "e" in box:
        raise box["e"]
    return box["r"]


def _remember(google_url: str, publisher_url: str) -> None:
    """Record a SUCCESSFUL resolution in both caches."""
    global _pending_writes
    _resolve_cache[google_url] = (publisher_url, True)
    _load_disk()[google_url] = publisher_url
    _pending_writes += 1
    if _pending_writes >= SAVE_EVERY:
        save_cache()


def blocked_domain(domain: str | None, blocklist) -> bool:
    """True when a feed item's source domain is, or sits under, a blocked domain.

    Outlet blocklist (16 Oct 2026, config ingestion.blocked_domains): 3.5-month yield
    showed a handful of outlets at 3-5 pins per 1,000 articles against 40 overall —
    3.9% of the collection for 0.4% of the pins. Blocked items are dropped at the feed,
    before the Google URL resolver round-trip and the fetch, so the saving is resolver
    quota and fetch time as well as LLM budget."""
    if not domain:
        return False
    d = domain.lower().removeprefix("www.")
    for b in blocklist or ():
        b = b.lower().removeprefix("www.")
        if d == b or d.endswith("." + b):
            return True
    return False


FEED_RETRY_WAITS_S = (20, 60)   # after a 429 on the feed itself
FEED_GIVEUP_TRIP = 3            # queries lost to 429 before we stop waiting for the run
_feed_giveups = 0


def _get_feed(url: str) -> httpx.Response:
    """GET a feed, waiting out a short 429. A backfill asks many feeds in a row and
    Google answers some with 'Too Many Requests'; without a retry that query's articles
    are simply missing. The wait is bounded for the whole run: once FEED_GIVEUP_TRIP
    queries have failed after every retry, later 429s fail at once, as before."""
    global _feed_giveups
    waits = FEED_RETRY_WAITS_S if _feed_giveups < FEED_GIVEUP_TRIP else ()
    for wait in (*waits, None):
        # Google blocks feedparser's own fetcher — fetch with a browser UA, parse the text.
        r = httpx.get(url, timeout=20, follow_redirects=True, headers={"User-Agent": UA})
        if r.status_code != 429 or wait is None:
            break
        time.sleep(wait)
    if r.status_code == 429:
        _feed_giveups += 1
    r.raise_for_status()
    return r


def collect(query: str, lang: str, days: int = 7, max_items: int = 30,
            resolve: bool = True, skip=None,
            window: tuple[date, date] | None = None) -> list[FeedItem]:
    """skip: optional predicate on the item's source domain; True drops the item before
    it is resolved (counted in STATS['blocked_outlet']). window: see rss_url."""
    r = _get_feed(rss_url(query, lang, days, window))
    feed = feedparser.parse(r.text)
    items: list[FeedItem] = []
    client = httpx.Client(follow_redirects=True, timeout=15,
                          headers={"User-Agent": UA}) if resolve else None
    try:
        for e in feed.entries[:max_items]:
            gurl = e.get("link", "")
            src = e.get("source", {}) or {}
            domain = urllib.parse.urlparse(src.get("href", "")).netloc or None
            if skip is not None and skip(domain):
                STATS["blocked_outlet"] = STATS.get("blocked_outlet", 0) + 1
                continue
            url, ok = resolve_url(gurl, client) if resolve else (gurl, False)
            items.append(FeedItem(
                url=url, google_url=gurl, title=e.get("title", ""),
                published_at=e.get("published"),
                source_name=src.get("title"),
                source_domain=domain,
                query=query, language=lang, resolved=ok))
    finally:
        if client is not None:
            client.close()
    return items
