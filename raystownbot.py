#!/usr/bin/env python3
"""Raystown Events to Nostr cross-poster (NIP-52)."""
from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import hashlib
import html
import json
import logging
import os
import pathlib
import re
import subprocess
import sys
import time
from typing import Optional
from zoneinfo import ZoneInfo

import feedparser
import requests
from dateutil import rrule

RELAYS = [
    "wss://relay.ditto.pub",
    "wss://relay.damus.io",
    "wss://nos.lol",
    "wss://relay.primal.net",
]
RSS_URL = "https://raystown.org/event/rss/"
USER_AGENT = "raystown-events-bot/1.0 (+https://raystown.org)"
TZ = ZoneInfo("America/New_York")
TZ_NAME = "America/New_York"
MAX_OCCURRENCES = 60

CONFIG_DIR = pathlib.Path(os.path.expanduser("~/.config/raystownevents"))
NSEC_PATH = CONFIG_DIR / "nsec"
STATE_PATH = CONFIG_DIR / "state.json"

PROFILE = {
    "name": "Raystown Events",
    "display_name": "Raystown Events",
    "about": (
        "Events around Raystown Lake & Huntingdon County, PA. "
        "Auto-cross-posted from raystown.org. "
        "Not affiliated with the Huntingdon County Visitors Bureau."
    ),
    "website": "https://raystown.org/calendar-of-events/",
    "picture": "https://assets.simpleviewinc.com/simpleview/image/upload/c_limit,h_1200,q_75,w_1200/v1/clients/huntingdoncountypa/DSC_0010_2898a981-4248-45f0-b427-9432c99a3cb6.jpg",
}

log = logging.getLogger("raystownbot")


def http_get(url: str) -> str:
    headers = {"User-Agent": USER_AGENT}
    last_exc = None
    for attempt in range(3):
        try:
            r = requests.get(url, headers=headers, timeout=10)
            r.raise_for_status()
            return r.text
        except requests.RequestException as e:
            last_exc = e
            backoff = 2 ** attempt
            log.warning("HTTP %s failed (%s), retry in %ds", url, e, backoff)
            time.sleep(backoff)
    raise RuntimeError(f"http_get failed for {url}: {last_exc}")


def fetch_rss_items() -> list[dict]:
    feed = feedparser.parse(http_get(RSS_URL))
    items = []
    for entry in feed.entries:
        url = entry.get("link")
        if not url:
            continue
        cats = [t.term for t in entry.get("tags", []) if getattr(t, "term", None)]
        items.append({"url": url.strip(), "categories": [c.strip() for c in cats]})
    return items


JSONLD_RE = re.compile(
    r'<script[^>]+type="application/ld\+json"[^>]*>(.*?)</script>',
    re.DOTALL,
)
JSDATA_RE = re.compile(
    r'var\s+data\s*=\s*(\{.*?\});\s*\n\s*var\s+translations',
    re.DOTALL,
)
ID_FROM_URL_RE = re.compile(r'/event/[^/]+/(\d+)/?$')


def parse_jsonld(html_str: str) -> Optional[dict]:
    for m in JSONLD_RE.finditer(html_str):
        try:
            obj = json.loads(m.group(1).strip())
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and obj.get("@type") == "Event":
            return obj
    return None


def parse_jsdata(html_str: str) -> Optional[dict]:
    m = JSDATA_RE.search(html_str)
    if not m:
        return None
    try:
        return json.loads(m.group(1))
    except json.JSONDecodeError:
        return None


def extract_event_id(url: str) -> Optional[str]:
    m = ID_FROM_URL_RE.search(url.rstrip("/") + "/")
    return m.group(1) if m else None


def upgrade_image_url(url: str) -> str:
    return re.sub(
        r'/upload/c_fill,h_\d+,q_\d+,w_\d+/',
        '/upload/c_fill,h_720,q_85,w_1280/',
        url,
    )


def html_to_text(html_str: str) -> str:
    s = re.sub(r'<br\s*/?>', '\n', html_str, flags=re.IGNORECASE)
    s = re.sub(r'</p\s*>', '\n\n', s, flags=re.IGNORECASE)
    s = re.sub(r'<[^>]+>', '', s)
    s = html.unescape(s)
    s = re.sub(r'\n{3,}', '\n\n', s)
    return s.strip()


GEOHASH_BASE32 = "0123456789bcdefghjkmnpqrstuvwxyz"


def geohash(lat: float, lng: float, precision: int = 9) -> str:
    lat_lo, lat_hi = -90.0, 90.0
    lng_lo, lng_hi = -180.0, 180.0
    bits: list[int] = []
    target = precision * 5
    while len(bits) < target:
        if len(bits) % 2 == 0:
            mid = (lng_lo + lng_hi) / 2
            if lng > mid:
                bits.append(1)
                lng_lo = mid
            else:
                bits.append(0)
                lng_hi = mid
        else:
            mid = (lat_lo + lat_hi) / 2
            if lat > mid:
                bits.append(1)
                lat_lo = mid
            else:
                bits.append(0)
                lat_hi = mid
    out = []
    for i in range(0, len(bits), 5):
        idx = 0
        for b in bits[i:i + 5]:
            idx = (idx << 1) | b
        out.append(GEOHASH_BASE32[idx])
    return ''.join(out)


WEEKDAYS = {
    "monday": 0, "mon": 0,
    "tuesday": 1, "tue": 1, "tues": 1,
    "wednesday": 2, "wed": 2,
    "thursday": 3, "thu": 3, "thurs": 3,
    "friday": 4, "fri": 4,
    "saturday": 5, "sat": 5,
    "sunday": 6, "sun": 6,
}
WEEKDAY_RRULE = [rrule.MO, rrule.TU, rrule.WE, rrule.TH, rrule.FR, rrule.SA, rrule.SU]
WEEKDAY_NAMES = sorted(WEEKDAYS.keys(), key=len, reverse=True)

TIME_RE = re.compile(
    r'\b(0?[1-9]|1[0-2])(?::([0-5]\d))?\s*(a\.?m\.?|p\.?m\.?)\b',
    re.IGNORECASE,
)
START_CUES = re.compile(
    r'\b(starts?\s+at|start\s+time\s*[:\-]?|begins?\s+at|kickoff\s+at|tip[- ]off\s+at|show\s+at|@)\s*$',
    re.IGNORECASE,
)
END_CUES = re.compile(
    r'\b(ends?\s+at|end\s+time\s*[:\-]?|until|finish(?:es)?\s+at|through)\s*$',
    re.IGNORECASE,
)
WEEKDAY_TIME_PAT = re.compile(
    r'\b(' + '|'.join(WEEKDAY_NAMES) + r')'
    r'(?:\s*[-–—]\s*(' + '|'.join(WEEKDAY_NAMES) + r'))?'
    r'\s*[:\-]\s*'
    r'(0?[1-9]|1[0-2])(?::([0-5]\d))?\s*(a\.?m\.?|p\.?m\.?)\b',
    re.IGNORECASE,
)


def _to_24h(hh: int, mm: int, ampm: str) -> tuple[int, int]:
    ampm = ampm.lower().replace('.', '')
    if ampm == 'pm' and hh != 12:
        hh += 12
    elif ampm == 'am' and hh == 12:
        hh = 0
    return hh, mm


def _find_times(text: str) -> list[tuple[int, int, int, int]]:
    out = []
    for m in TIME_RE.finditer(text):
        hh = int(m.group(1))
        mm = int(m.group(2)) if m.group(2) else 0
        hh, mm = _to_24h(hh, mm, m.group(3))
        out.append((m.start(), hh, mm, m.end()))
    return out


@dataclasses.dataclass
class TimeSpec:
    single_start: Optional[tuple[int, int]] = None
    single_end: Optional[tuple[int, int]] = None
    weekday_times: Optional[dict[int, tuple[int, int]]] = None


def _parse_weekday_times(text: str) -> Optional[dict[int, tuple[int, int]]]:
    matches = list(WEEKDAY_TIME_PAT.finditer(text))
    if not matches:
        return None
    out: dict[int, tuple[int, int]] = {}
    for m in matches:
        d1 = WEEKDAYS[m.group(1).lower()]
        d2 = WEEKDAYS[m.group(2).lower()] if m.group(2) else d1
        hh = int(m.group(3))
        mm = int(m.group(4)) if m.group(4) else 0
        hh, mm = _to_24h(hh, mm, m.group(5))
        i = d1
        for _ in range(7):
            out[i] = (hh, mm)
            if i == d2:
                break
            i = (i + 1) % 7
    return out if len(out) >= 2 else None


def parse_event_time(description: str) -> Optional[TimeSpec]:
    if not description:
        return None
    text = description

    weekday_times = _parse_weekday_times(text)
    if weekday_times:
        return TimeSpec(weekday_times=weekday_times)

    times = _find_times(text)
    if not times:
        return None

    start_hhmm: Optional[tuple[int, int]] = None
    end_hhmm: Optional[tuple[int, int]] = None

    for idx, (pos, hh, mm, end_idx) in enumerate(times):
        before = text[max(0, pos - 30):pos]
        if START_CUES.search(before):
            start_hhmm = (hh, mm)
            for pos2, hh2, mm2, _ in times[idx + 1:]:
                between = text[end_idx:pos2]
                if END_CUES.search(text[max(0, pos2 - 20):pos2]) or re.search(
                    r'(?:to|–|—|-)\s*$', between.rstrip()
                ):
                    end_hhmm = (hh2, mm2)
                    break
            break

    if start_hhmm is None:
        for i in range(len(times) - 1):
            pos1, hh1, mm1, end1 = times[i]
            pos2, hh2, mm2, _ = times[i + 1]
            between = text[end1:pos2].strip()
            if re.fullmatch(r'(?:to|–|—|-)', between):
                start_hhmm = (hh1, mm1)
                end_hhmm = (hh2, mm2)
                break

    if start_hhmm is None and len(times) == 1:
        pos, hh, mm, end_idx = times[0]
        sent_start = max(
            text.rfind('.', 0, pos),
            text.rfind('!', 0, pos),
            text.rfind('?', 0, pos),
            0,
        )
        sent_end_candidates = [text.find(c, end_idx) for c in '.!?']
        sent_end_candidates = [x for x in sent_end_candidates if x >= 0]
        sent_end = min(sent_end_candidates) if sent_end_candidates else len(text)
        sentence_len = sent_end - sent_start
        before = text[max(0, pos - 20):pos].lower()
        if 'door' in before:
            return None
        if sentence_len <= 120:
            start_hhmm = (hh, mm)

    if start_hhmm is None:
        return None
    return TimeSpec(single_start=start_hhmm, single_end=end_hhmm)


RECURRENCE_DAILY = re.compile(r'recurring\s+daily', re.IGNORECASE)
RECURRENCE_WEEKLY = re.compile(r'recurring\s+weekly\s+on\s+([a-z]+)', re.IGNORECASE)


def expand_recurrence(
    recurrence: str,
    start_date: dt.date,
    end_date: dt.date,
) -> Optional[list[dt.date]]:
    if not recurrence:
        return None
    dtstart = dt.datetime.combine(start_date, dt.time.min)
    until = dt.datetime.combine(end_date, dt.time.max)
    if RECURRENCE_DAILY.search(recurrence):
        rule = rrule.rrule(rrule.DAILY, dtstart=dtstart, until=until)
    else:
        m = RECURRENCE_WEEKLY.search(recurrence)
        if not m or m.group(1).lower() not in WEEKDAYS:
            return None
        wd = WEEKDAYS[m.group(1).lower()]
        rule = rrule.rrule(
            rrule.WEEKLY, byweekday=WEEKDAY_RRULE[wd],
            dtstart=dtstart, until=until,
        )
    return [d.date() for d in rule]


def slugify_tag(s: str) -> str:
    return re.sub(r'[^a-z0-9]+', '', s.lower())


@dataclasses.dataclass
class NostrEvent:
    kind: int
    d_tag: str
    title: str
    tags: list[tuple[str, str]]
    content: str

    def canonical_hash(self) -> str:
        payload = json.dumps(
            {
                "kind": self.kind,
                "d": self.d_tag,
                "tags": sorted(self.tags),
                "content": self.content,
            },
            sort_keys=True,
            ensure_ascii=False,
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def build_events(
    rss_categories: list[str],
    page_html: str,
    *,
    no_time_parse: bool = False,
) -> list[NostrEvent]:
    jsonld = parse_jsonld(page_html) or {}
    jsdata = parse_jsdata(page_html) or {}

    url = jsonld.get("url") or ""
    eid = extract_event_id(url) or ""
    if not eid:
        log.warning("could not extract event id from %s", url)
        return []

    title = jsdata.get("title") or jsonld.get("name") or "Untitled Event"
    description_html = jsdata.get("description") or jsonld.get("description") or ""
    description_text = html_to_text(description_html)
    summary = description_text.split("\n", 1)[0][:200].strip() if description_text else ""

    start_date_str = jsonld.get("startDate")
    end_date_str = jsonld.get("endDate", start_date_str)
    if not start_date_str:
        log.warning("no startDate for %s, skipping", url)
        return []
    start_date = dt.date.fromisoformat(start_date_str[:10])
    end_date = dt.date.fromisoformat(end_date_str[:10]) if end_date_str else start_date

    images: list[str] = []
    for m in (jsdata.get("media_raw") or []):
        u = m.get("mediaurl")
        if u and u not in images:
            images.append(u)
    if not images:
        ld_img = jsonld.get("image")
        if isinstance(ld_img, str) and ld_img:
            images.append(upgrade_image_url(ld_img))

    locations: list[str] = []
    loc = jsonld.get("location") or {}
    addr = loc.get("address") or {}
    place = loc.get("name") or jsdata.get("hostname") or ""
    region_zip = f"{addr.get('addressRegion', '')} {addr.get('postalCode', '')}".strip()
    parts = [
        place,
        addr.get("streetAddress"),
        addr.get("addressLocality"),
        region_zip if region_zip else None,
    ]
    loc_str = ", ".join(p for p in parts if p)
    if loc_str:
        locations.append(loc_str)

    geo = (loc.get("geo") or {}) if loc else {}
    lat = geo.get("latitude") or jsdata.get("latitude")
    lng = geo.get("longitude") or jsdata.get("longitude")
    geohash_str: Optional[str] = None
    if isinstance(lat, (int, float)) and isinstance(lng, (int, float)):
        geohash_str = geohash(float(lat), float(lng), 9)

    hashtag_set: set[str] = set()
    for c in rss_categories:
        s = slugify_tag(c)
        if s:
            hashtag_set.add(s)
    for c in (jsdata.get("categories") or []):
        for k in ("catName", "subcatName"):
            if c.get(k):
                s = slugify_tag(c[k])
                if s:
                    hashtag_set.add(s)
    hashtag_set.add("raystown")
    hashtag_set.add("huntingdoncountypa")
    hashtags = sorted(hashtag_set)

    refs = [url]
    link_url = jsdata.get("linkUrl")
    if link_url and link_url != url:
        refs.append(link_url)

    recurrence = jsdata.get("recurrence") or ""
    timespec: Optional[TimeSpec] = None
    occurrences: Optional[list[dt.date]] = None
    if not no_time_parse:
        timespec = parse_event_time(description_text)
        occurrences = expand_recurrence(recurrence, start_date, end_date)
        if occurrences and len(occurrences) > MAX_OCCURRENCES:
            log.info("event %s has %d occurrences, falling back to single 31922", eid, len(occurrences))
            occurrences = None
            timespec = None

    base_kwargs = dict(
        title=title,
        summary=summary,
        images=images,
        locations=locations,
        geohash_str=geohash_str,
        hashtags=hashtags,
        refs=refs,
        description_text=description_text,
    )

    if timespec is None:
        return [_build_31922(eid, start_date, end_date, **base_kwargs)]

    if timespec.weekday_times:
        events = []
        d = start_date
        idx = 0
        while d <= end_date and idx < MAX_OCCURRENCES:
            wd = d.weekday()
            if wd in timespec.weekday_times:
                hh, mm = timespec.weekday_times[wd]
                start_dt = dt.datetime(d.year, d.month, d.day, hh, mm, tzinfo=TZ)
                events.append(_build_31923(eid, d, start_dt, None, **base_kwargs))
                idx += 1
            d += dt.timedelta(days=1)
        return events or [_build_31922(eid, start_date, end_date, **base_kwargs)]

    if occurrences and timespec.single_start:
        hh, mm = timespec.single_start
        end_h, end_m = timespec.single_end if timespec.single_end else (None, None)
        events = []
        for d in occurrences[:MAX_OCCURRENCES]:
            start_dt = dt.datetime(d.year, d.month, d.day, hh, mm, tzinfo=TZ)
            end_dt = (
                dt.datetime(d.year, d.month, d.day, end_h, end_m, tzinfo=TZ)
                if end_h is not None else None
            )
            events.append(_build_31923(eid, d, start_dt, end_dt, **base_kwargs))
        return events

    if timespec.single_start:
        hh, mm = timespec.single_start
        start_dt = dt.datetime(start_date.year, start_date.month, start_date.day, hh, mm, tzinfo=TZ)
        end_dt = None
        if timespec.single_end:
            eh, em = timespec.single_end
            end_dt = dt.datetime(end_date.year, end_date.month, end_date.day, eh, em, tzinfo=TZ)
        elif end_date != start_date:
            end_dt = dt.datetime(end_date.year, end_date.month, end_date.day, hh, mm, tzinfo=TZ)
        return [_build_31923(eid, None, start_dt, end_dt, **base_kwargs)]

    return [_build_31922(eid, start_date, end_date, **base_kwargs)]


def _common_tags(
    *,
    title: str,
    summary: str,
    images: list[str],
    locations: list[str],
    geohash_str: Optional[str],
    hashtags: list[str],
    refs: list[str],
) -> list[tuple[str, str]]:
    tags: list[tuple[str, str]] = [("title", title)]
    if summary:
        tags.append(("summary", summary))
    for img in images:
        tags.append(("image", img))
    for loc in locations:
        tags.append(("location", loc))
    if geohash_str:
        tags.append(("g", geohash_str))
    for ht in hashtags:
        tags.append(("t", ht))
    for r in refs:
        tags.append(("r", r))
    return tags


def _build_31922(
    eid: str,
    start_date: dt.date,
    end_date: dt.date,
    *,
    description_text: str,
    **common,
) -> NostrEvent:
    tags = [("title", common["title"]), ("start", start_date.isoformat())]
    if end_date and end_date > start_date:
        tags.append(("end", end_date.isoformat()))
    tags.extend(_common_tags(**common)[1:])
    return NostrEvent(
        kind=31922,
        d_tag=f"raystown-{eid}",
        title=common["title"],
        tags=tags,
        content=description_text,
    )


def _build_31923(
    eid: str,
    occurrence_date: Optional[dt.date],
    start_dt: dt.datetime,
    end_dt: Optional[dt.datetime],
    *,
    description_text: str,
    **common,
) -> NostrEvent:
    tags: list[tuple[str, str]] = [
        ("title", common["title"]),
        ("start", str(int(start_dt.timestamp()))),
    ]
    if end_dt:
        tags.append(("end", str(int(end_dt.timestamp()))))
    tags.append(("start_tzid", TZ_NAME))
    if end_dt:
        tags.append(("end_tzid", TZ_NAME))
    tags.extend(_common_tags(**common)[1:])
    d_tag = f"raystown-{eid}"
    if occurrence_date:
        d_tag = f"raystown-{eid}-{occurrence_date.strftime('%Y%m%d')}"
    return NostrEvent(
        kind=31923,
        d_tag=d_tag,
        title=common["title"],
        tags=tags,
        content=description_text,
    )


def load_nsec() -> str:
    if not NSEC_PATH.exists():
        raise SystemExit(f"nsec not found at {NSEC_PATH}. Run setup.sh first.")
    return NSEC_PATH.read_text().strip()


def publish_event(ev: NostrEvent, *, nsec: str) -> bool:
    content = ev.content
    if content.startswith("@"):
        content = " " + content
    cmd = [
        "nak", "event",
        "-k", str(ev.kind),
        "-d", ev.d_tag,
        "-c", content,
    ]
    for k, v in ev.tags:
        if k == "title":
            continue
        cmd.extend(["-t", f"{k}={v}"])
    cmd.append("-t")
    cmd.append(f"title={ev.title}")
    cmd.extend(RELAYS)
    try:
        result = subprocess.run(
            cmd, capture_output=True, text=True,
            env={**os.environ, "NOSTR_SECRET_KEY": nsec},
            timeout=60,
        )
    except subprocess.TimeoutExpired:
        log.error("publish timed out for %s", ev.d_tag)
        return False
    if result.returncode != 0:
        log.error("publish failed for %s: %s", ev.d_tag, result.stderr.strip())
        return False
    log.info("published kind %d %s (%s)", ev.kind, ev.d_tag, ev.title[:60])
    return True


def load_state() -> dict:
    if STATE_PATH.exists():
        try:
            return json.loads(STATE_PATH.read_text())
        except json.JSONDecodeError:
            log.warning("state.json is corrupt, starting fresh")
    return {}


def save_state(state: dict) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(json.dumps(state, indent=2, sort_keys=True))


def cmd_sync(*, dry_run: bool, no_time_parse: bool) -> int:
    nsec = "" if dry_run else load_nsec()
    state = {} if dry_run else load_state()
    items = fetch_rss_items()
    log.info("RSS returned %d items", len(items))
    n_published = 0
    n_skipped = 0
    n_failed = 0
    for item in items:
        try:
            page = http_get(item["url"])
            events = build_events(item["categories"], page, no_time_parse=no_time_parse)
        except Exception:
            log.exception("failed to build events for %s", item["url"])
            n_failed += 1
            continue
        for ev in events:
            h = ev.canonical_hash()
            prev = state.get(ev.d_tag)
            if not dry_run and prev and prev.get("hash") == h:
                n_skipped += 1
                continue
            if dry_run:
                _dump_event(ev)
                continue
            if publish_event(ev, nsec=nsec):
                state[ev.d_tag] = {
                    "hash": h,
                    "last_published": dt.datetime.now(dt.timezone.utc).isoformat(),
                    "kind": ev.kind,
                }
                n_published += 1
            else:
                n_failed += 1
    if not dry_run:
        save_state(state)
    log.info("sync complete: published=%d skipped=%d failed=%d", n_published, n_skipped, n_failed)
    return 0 if n_failed == 0 else 1


def _dump_event(ev: NostrEvent) -> None:
    obj = {
        "kind": ev.kind,
        "d": ev.d_tag,
        "tags": [list(t) for t in ev.tags],
        "content_preview": ev.content[:300] + ("..." if len(ev.content) > 300 else ""),
    }
    print(json.dumps(obj, indent=2, ensure_ascii=False))


def cmd_publish_profile() -> int:
    nsec = load_nsec()
    content = json.dumps(PROFILE, ensure_ascii=False)
    cmd = ["nak", "event", "-k", "0", "-c", content, *RELAYS]
    result = subprocess.run(
        cmd, capture_output=True, text=True,
        env={**os.environ, "NOSTR_SECRET_KEY": nsec}, timeout=60,
    )
    if result.returncode != 0:
        log.error("profile publish failed: %s", result.stderr)
        return 1
    log.info("published profile metadata (kind 0)")
    return 0


def cmd_fetch(*, no_time_parse: bool) -> int:
    items = fetch_rss_items()
    for item in items:
        try:
            page = http_get(item["url"])
            events = build_events(item["categories"], page, no_time_parse=no_time_parse)
        except Exception as e:
            print(f"# ERROR {item['url']}: {e}", file=sys.stderr)
            continue
        for ev in events:
            print(f"--- {ev.kind} {ev.d_tag} :: {ev.title}")
            for k, v in ev.tags:
                if k in ("start", "end", "start_tzid", "end_tzid", "location", "g", "summary", "image", "r", "t"):
                    print(f"    {k}: {v[:120]}")
            print()
    return 0


def self_test() -> int:
    cases: list[tuple[str, Optional[dict]]] = [
        ("BINGO every Sunday! Doors open at 12:30 pm and starts at 2:00 pm.",
         {"single_start": (14, 0)}),
        ("Show at 7 PM. All ages welcome.",
         {"single_start": (19, 0)}),
        ("8pm sharp.",
         {"single_start": (20, 0)}),
        ("Join Shaver's Creek naturalists Doug Wentzel for a leisurely hike.",
         None),
        ("In the 1900s, this area was farmland. We will discuss its history at the museum.",
         None),
        ("Open from 2:00 pm to 5:00 pm.",
         {"single_start": (14, 0), "single_end": (17, 0)}),
        ("Tuesday: 6 p.m. Wednesday: 11 a.m. Thursday-Sunday: 6 p.m.",
         {"weekday_times": {1: (18, 0), 2: (11, 0), 3: (18, 0), 4: (18, 0), 5: (18, 0), 6: (18, 0)}}),
        ("Doors open at 7pm.",
         None),
    ]
    failures = 0
    for desc, expected in cases:
        actual = parse_event_time(desc)
        ok = _matches_expected(actual, expected)
        status = "OK" if ok else "FAIL"
        print(f"[{status}] {desc[:60]!r}\n        actual={actual}\n        expected={expected}")
        if not ok:
            failures += 1
    gh = geohash(40.5725693, -78.0469497, 9)
    print(f"[geohash] (40.57,-78.05) -> {gh}")
    if not gh.startswith("dr"):
        print("        unexpected geohash prefix (central PA should be 'dr*')")
        failures += 1
    print(f"--- {failures} failure(s)")
    return 1 if failures else 0


def _matches_expected(actual: Optional[TimeSpec], expected) -> bool:
    if expected is None:
        return actual is None or (
            actual.single_start is None and actual.weekday_times is None
        )
    if actual is None:
        return False
    if "single_start" in expected and actual.single_start != expected["single_start"]:
        return False
    if "single_end" in expected and actual.single_end != expected.get("single_end"):
        return False
    if "weekday_times" in expected and actual.weekday_times != expected["weekday_times"]:
        return False
    return True


def main(argv: list[str]) -> int:
    p = argparse.ArgumentParser(prog="raystownbot")
    p.add_argument("--debug", action="store_true")
    p.add_argument("--self-test", action="store_true", dest="self_test")
    sub = p.add_subparsers(dest="cmd")

    sp = sub.add_parser("sync")
    sp.add_argument("--dry-run", action="store_true")
    sp.add_argument("--no-time-parse", action="store_true")

    sub.add_parser("publish-profile")

    fp = sub.add_parser("fetch")
    fp.add_argument("--no-time-parse", action="store_true")

    args = p.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.debug else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )

    if args.self_test:
        return self_test()
    if args.cmd == "sync":
        return cmd_sync(dry_run=args.dry_run, no_time_parse=args.no_time_parse)
    if args.cmd == "publish-profile":
        return cmd_publish_profile()
    if args.cmd == "fetch":
        return cmd_fetch(no_time_parse=args.no_time_parse)
    p.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
