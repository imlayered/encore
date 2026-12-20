"""Read-only calendars from iCal (.ics) links: Google's, Outlook's and iCloud's "secret address" all work.

Only what a check-in needs: events in a window, with daily/weekly/monthly/yearly repeats, exceptions and
moved or cancelled occurrences. No third-party packages.
"""
import re
import time
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx

from . import webtools

CACHE_SECONDS = 600
MAX_BYTES = 5_000_000
_cache: dict[str, tuple[float, str]] = {}

# Outlook and Exchange name zones the Windows way.
WINDOWS_ZONES = {
    "Pacific Standard Time": "America/Los_Angeles", "Mountain Standard Time": "America/Denver",
    "Central Standard Time": "America/Chicago", "Eastern Standard Time": "America/New_York",
    "US Mountain Standard Time": "America/Phoenix", "Alaskan Standard Time": "America/Anchorage",
    "Hawaiian Standard Time": "Pacific/Honolulu", "Atlantic Standard Time": "America/Halifax",
    "GMT Standard Time": "Europe/London", "Greenwich Standard Time": "Atlantic/Reykjavik",
    "W. Europe Standard Time": "Europe/Berlin", "Romance Standard Time": "Europe/Paris",
    "Central Europe Standard Time": "Europe/Budapest", "Central European Standard Time": "Europe/Warsaw",
    "E. Europe Standard Time": "Europe/Chisinau", "FLE Standard Time": "Europe/Kiev", "GTB Standard Time": "Europe/Bucharest",
    "Russian Standard Time": "Europe/Moscow", "India Standard Time": "Asia/Kolkata", "China Standard Time": "Asia/Shanghai",
    "Tokyo Standard Time": "Asia/Tokyo", "Korea Standard Time": "Asia/Seoul", "Singapore Standard Time": "Asia/Singapore",
    "AUS Eastern Standard Time": "Australia/Sydney", "E. Australia Standard Time": "Australia/Brisbane",
    "New Zealand Standard Time": "Pacific/Auckland", "UTC": "UTC", "Coordinated Universal Time": "UTC",
    "SA Pacific Standard Time": "America/Bogota", "E. South America Standard Time": "America/Sao_Paulo",
    "Arabian Standard Time": "Asia/Dubai", "Israel Standard Time": "Asia/Jerusalem", "South Africa Standard Time": "Africa/Johannesburg",
}
DAYS = ["MO", "TU", "WE", "TH", "FR", "SA", "SU"]


# ------------------------------------------------------------------ fetching
def normalize_url(url: str) -> str:
    url = (url or "").strip()
    if url.startswith("webcal://"):
        url = "https://" + url[len("webcal://"):]
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("A calendar link starts with https:// (or webcal://)")
    return url


def label(url: str) -> str:
    """What to show for a secret link: just its site."""
    try:
        return urlsplit(normalize_url(url)).hostname or "calendar"
    except ValueError:
        return "calendar"


async def fetch(url: str, *, allow_private: bool = False) -> str:
    url = normalize_url(url)
    cached = _cache.get(url)
    if cached and time.time() - cached[0] < CACHE_SECONDS:
        return cached[1]
    if not allow_private and not webtools._is_public(urlsplit(url).hostname):
        raise ValueError("That calendar is on a private address, which only admins can use")
    async with httpx.AsyncClient(timeout=20, follow_redirects=True, headers={"User-Agent": "encore-calendar"}) as client:
        async with client.stream("GET", url) as response:
            if response.status_code != 200:
                raise ValueError(f"The calendar link answered HTTP {response.status_code}")
            body = b""
            async for chunk in response.aiter_bytes():
                body += chunk
                if len(body) > MAX_BYTES:
                    raise ValueError("That calendar is too large (over 5 MB)")
    text = body.decode("utf-8", errors="replace")
    if "BEGIN:VCALENDAR" not in text[:2000]:
        raise ValueError("That link isn't an iCal calendar (look for an .ics or \"secret iCal address\" link)")
    _cache[url] = (time.time(), text)
    return text


# ------------------------------------------------------------------ parsing
def _lines(text: str):
    out = []
    for raw in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if raw[:1] in (" ", "\t") and out:
            out[-1] += raw[1:]
        elif raw:
            out.append(raw)
    return out


def _prop(line: str):
    """NAME;PARAM=x;PARAM2="y:z":value → (NAME, {PARAM: x}, value)."""
    in_quote, split = False, None
    for i, ch in enumerate(line):
        if ch == '"':
            in_quote = not in_quote
        elif ch == ":" and not in_quote:
            split = i
            break
    if split is None:
        return None
    head, value = line[:split], line[split + 1:]
    parts = head.split(";")
    params = {}
    for p in parts[1:]:
        if "=" in p:
            k, v = p.split("=", 1)
            params[k.upper()] = v.strip('"')
    return parts[0].upper(), params, value


def _unescape(v: str) -> str:
    return v.replace("\\n", "\n").replace("\\N", "\n").replace("\\,", ",").replace("\\;", ";").replace("\\\\", "\\")


def _zone(name: str | None, default):
    if not name:
        return default
    name = WINDOWS_ZONES.get(name, name)
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        # e.g. "/mozilla.org/20050126_1/America/New_York"
        match = re.search(r"([A-Za-z_]+/[A-Za-z_]+(?:/[A-Za-z_]+)?)$", name)
        if match:
            try:
                return ZoneInfo(match.group(1))
            except (ZoneInfoNotFoundError, ValueError):
                pass
        return default


def _when(value: str, params: dict, tz):
    """(aware datetime, all_day)."""
    value = value.strip()
    if params.get("VALUE") == "DATE" or re.fullmatch(r"\d{8}", value):
        d = datetime.strptime(value[:8], "%Y%m%d")
        return d.replace(tzinfo=tz), True
    if value.endswith("Z"):
        return datetime.strptime(value[:15], "%Y%m%dT%H%M%S").replace(tzinfo=timezone.utc), False
    return datetime.strptime(value[:15], "%Y%m%dT%H%M%S").replace(tzinfo=_zone(params.get("TZID"), tz)), False


def _duration(value: str) -> timedelta:
    m = re.fullmatch(r"([+-])?P(?:(\d+)W)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?", value.strip())
    if not m:
        return timedelta(hours=1)
    sign = -1 if m.group(1) == "-" else 1
    w, d, h, mi, s = (int(x or 0) for x in m.groups()[1:])
    return sign * timedelta(weeks=w, days=d, hours=h, minutes=mi, seconds=s)


def _events(text: str, tz):
    events, current, depth = [], None, 0
    for line in _lines(text):
        upper = line.upper()
        if upper == "BEGIN:VEVENT":
            current, depth = {"EXDATE": []}, 0
            continue
        if current is None:
            continue
        if upper.startswith("BEGIN:"):          # a VALARM inside the event
            depth += 1
            continue
        if upper.startswith("END:") and depth:
            depth -= 1
            continue
        if upper == "END:VEVENT":
            events.append(current)
            current = None
            continue
        if depth:
            continue
        parsed = _prop(line)
        if not parsed:
            continue
        name, params, value = parsed
        if name == "EXDATE":
            for part in value.split(","):
                try:
                    current["EXDATE"].append(_when(part, params, tz)[0])
                except ValueError:
                    pass
        else:
            current[name] = (params, value)
    return events


# ------------------------------------------------------------------ repeats
def _nth_weekday(year, month, weekday, n):
    if n > 0:
        first = date(year, month, 1)
        day = first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (n - 1))
    else:
        last = (date(year + month // 12, month % 12 + 1, 1) - timedelta(days=1))
        day = last - timedelta(days=(last.weekday() - weekday) % 7 + 7 * (-n - 1))
    return day if day.month == month else None


def _occurrences(start: datetime, rule: str, window_end: datetime, tz):
    """Start times of a repeating event, in order, up to window_end (and the rule's COUNT/UNTIL)."""
    r = dict(p.split("=", 1) for p in rule.split(";") if "=" in p)
    freq = r.get("FREQ", "").upper()
    interval = max(1, int(r.get("INTERVAL", 1) or 1))
    count = int(r["COUNT"]) if r.get("COUNT", "").isdigit() else None
    until = None
    if r.get("UNTIL"):
        try:
            until = _when(r["UNTIL"], {}, start.tzinfo)[0]
        except ValueError:
            pass
    byday = [(int(m.group(1) or 0), DAYS.index(m.group(2))) for m in
             (re.fullmatch(r"([+-]?\d+)?(MO|TU|WE|TH|FR|SA|SU)", d.strip().upper()) for d in r.get("BYDAY", "").split(",") if d) if m]
    bymonthday = [int(d) for d in r.get("BYMONTHDAY", "").split(",") if re.fullmatch(r"-?\d+", d)]
    bymonth = [int(d) for d in r.get("BYMONTH", "").split(",") if d.isdigit()]
    wall = start.replace(tzinfo=None)
    zone = start.tzinfo

    def at(d: date):
        return datetime.combine(d, wall.time()).replace(tzinfo=zone)

    produced = 0
    for k in range(5000):
        if freq == "DAILY":
            days = [wall.date() + timedelta(days=k * interval)]
            if byday:
                days = [d for d in days if d.weekday() in {wd for _, wd in byday}]
        elif freq == "WEEKLY":
            week = wall.date() - timedelta(days=wall.weekday()) + timedelta(weeks=k * interval)
            days = sorted(week + timedelta(days=wd) for _, wd in byday) if byday else [wall.date() + timedelta(weeks=k * interval)]
        elif freq == "MONTHLY":
            month0 = wall.month - 1 + k * interval
            y, m = wall.year + month0 // 12, month0 % 12 + 1
            days = []
            if byday:
                for n, wd in byday:
                    if n:
                        days.append(_nth_weekday(y, m, wd, n))
                    else:
                        d = date(y, m, 1)
                        while d.month == m:
                            if d.weekday() == wd:
                                days.append(d)
                            d += timedelta(days=1)
            else:
                for md in bymonthday or [wall.day]:
                    try:
                        last = (date(y + m // 12, m % 12 + 1, 1) - timedelta(days=1)).day
                        days.append(date(y, m, md if md > 0 else last + 1 + md))
                    except ValueError:
                        pass
            days = sorted(d for d in days if d)
        elif freq == "YEARLY":
            y = wall.year + k * interval
            days = []
            for m in bymonth or [wall.month]:
                try:
                    days.append(date(y, m, wall.day))
                except ValueError:
                    pass
        else:
            yield start
            return
        for d in days:
            when = at(d)
            if when < start:
                continue
            if until and when > until:
                return
            if when > window_end:
                return
            produced += 1
            if count is not None and produced > count:
                return
            yield when


def events_between(text: str, start: datetime, end: datetime, tz, calendar: str = "") -> list[dict]:
    """The events overlapping [start, end), sorted, each {title, start, end, all_day, location, calendar}."""
    out, moved = [], set()
    events = _events(text, tz)
    for e in events:
        if "RECURRENCE-ID" in e and "UID" in e:
            try:
                moved.add((e["UID"][1], _when(e["RECURRENCE-ID"][1], e["RECURRENCE-ID"][0], tz)[0].timestamp()))
            except ValueError:
                pass
    for e in events:
        if "DTSTART" not in e or e.get("STATUS", ({}, ""))[1].upper() == "CANCELLED":
            continue
        try:
            first, all_day = _when(e["DTSTART"][1], e["DTSTART"][0], tz)
            if "DTEND" in e:
                length = _when(e["DTEND"][1], e["DTEND"][0], tz)[0] - first
            elif "DURATION" in e:
                length = _duration(e["DURATION"][1])
            else:
                length = timedelta(days=1) if all_day else timedelta(0)
        except ValueError:
            continue
        uid = e.get("UID", ({}, ""))[1]
        excluded = {x.timestamp() for x in e["EXDATE"]}
        if "RRULE" in e and "RECURRENCE-ID" not in e:
            starts = _occurrences(first, e["RRULE"][1], end, tz)
        else:
            starts = [first]
        for s in starts:
            if s.timestamp() in excluded or ("RECURRENCE-ID" not in e and (uid, s.timestamp()) in moved):
                continue
            if s + length <= start or s >= end:
                continue
            out.append({"title": _unescape(e.get("SUMMARY", ({}, "(no title)"))[1]).strip() or "(no title)",
                        "start": s, "end": s + length, "all_day": all_day,
                        "location": _unescape(e.get("LOCATION", ({}, ""))[1]).strip(), "calendar": calendar})
    return sorted(out, key=lambda ev: ev["start"])


def describe(events: list[dict], tz, limit: int = 40) -> str:
    """One line per event, in the user's time zone."""
    lines = []
    for ev in events[:limit]:
        s = ev["start"].astimezone(tz)
        when = s.strftime("%a %b %d") + (" (all day)" if ev["all_day"] else s.strftime(" %H:%M") + "–" + ev["end"].astimezone(tz).strftime("%H:%M"))
        lines.append(f"- {when}: {ev['title']}" + (f" @ {ev['location']}" if ev["location"] else "")
                     + (f" [{ev['calendar']}]" if ev["calendar"] else ""))
    if len(events) > limit:
        lines.append(f"- …and {len(events) - limit} more")
    return "\n".join(lines) or "(no events)"
