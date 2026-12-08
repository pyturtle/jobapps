"""The big hackathons to apply to, in the places you name: read from the sites that list them, nothing made up.

Every row is an event that one of the sources listed, with the page it links to. Where an event is
comes from the source's own city and state (or, for Devpost, the place it prints), and an event is kept
only when that place is one of `hackathons.places` in config.yaml. The list is read once a day with the
job listings (or by `ja hackathons --refresh`, or the tab's Refresh button), and the dashboard's
Hackathons tab shows what is coming and remembers which you applied to or passed on.

The tab is a short list, so an event is shown only when it is big: `hackathons.min_size` people or more,
by a count a site publishes. That is the most of: how many took part in its last edition on Devpost
("Hack Western 12" for "Hack Western 13"), how many have signed up for this one there, and how many Luma
says are going or has room for. An event no site gives a number for is left out with the small ones;
the tab can still show those, and a name under `hackathons.always` is shown whatever its size.

The sources, each read as it publishes itself:
  cerebralvalley  the schema.org event lists on cerebralvalley.ai (its own hackathons, and the community
                  calendar for San Francisco); the events it types as a Hackathon, or that are named like one
  mlh             Major League Hacking's season page: the student hackathons, each with a city and state
  luma            a Luma city page or calendar, by its name in the address (lu.ma/sf, lu.ma/genai-sf);
                  these carry every kind of event, so only names that say hackathon are kept
  devpost         Devpost's list of in-person hackathons, searched for the words you give
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import date, datetime, timedelta
from urllib.parse import quote, urlparse

from jobapps import db, net

MAX_PAGES = 6  # of any one listing: a source that never says "no more" is not followed for ever

# Names that say hackathon, for the sources that list every kind of event. "Hacker house" and "growth
# hacking" are not: the word has to be hack, hacks, hackathon or hackfest, or a build day by another name.
HACK_NAME = re.compile(r"\bhack(athon|fest|s)?\b|\bhack ?(night|day)\b|\bbuildathon\b|\bbuild (day|weekend)\b", re.I)

# Hours from UTC, standard time, where an event's day is worked out from a UTC clock time. Summer time is
# an hour less, which only moves an event that starts in the first hour after midnight.
_UTC_OFFSET = {
    "america/los_angeles": -8, "america/vancouver": -8, "america/denver": -7, "america/phoenix": -7,
    "america/chicago": -6, "america/new_york": -5, "america/toronto": -5,
    "ca": -8, "california": -8, "wa": -8, "or": -8, "nv": -8, "bc": -8, "british columbia": -8,
    "ny": -5, "ma": -5, "on": -5, "ontario": -5, "qc": -5, "quebec": -5,
}
_MONTHS = {m: i for i, m in enumerate(("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), 1)}


# --- one shape for every source -----------------------------------------------------------

def _clean(text) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def canonical(url: str) -> str:
    """One spelling of an event's address, so the same event from two sources is one row."""
    p = urlparse(_clean(url))
    host = (p.netloc or "").lower().removeprefix("www.")
    if host == "luma.com":
        host = "lu.ma"
    return f"{host}{p.path.rstrip('/')}".lower()


def event_id(url: str) -> str:
    return hashlib.sha1(canonical(url).encode("utf-8")).hexdigest()[:12]


def _event(source: str, name: str, url: str, starts: str, ends: str = "", *, city: str = "", state: str = "",
           country: str = "", place: str = "", online: bool = False, organizer: str = "",
           facts: list[str] | None = None, size: int = 0) -> dict | None:
    """`size`: how many people the listing itself counts for this event (signed up, going, or room for); 0 = it doesn't say."""
    name, url = _clean(name), _clean(url)
    if not name or not url.startswith("http") or not starts:
        return None  # an event with no name, page or day is not one to show
    city, state = _clean(city), _clean(state)
    return {"id": event_id(url), "name": name, "url": url, "starts": starts, "ends": ends or starts,
            "city": city, "state": state, "country": _clean(country),
            "place": _clean(place) or ", ".join(x for x in (city, state) if x), "online": bool(online),
            "organizer": _clean(organizer), "sources": [source], "facts": [f for f in (facts or []) if f],
            "size": size if isinstance(size, int) and size > 0 else 0}


def _day(stamp: str, where: str = "") -> str:
    """The calendar day a UTC time falls on where the event is (`where`: a time zone's name or a state)."""
    stamp = _clean(stamp)
    if not stamp:
        return ""
    if len(stamp) <= 10:
        return stamp
    try:
        at = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return stamp[:10]
    if at.utcoffset() is None:  # a time with no zone is already the place's own
        return at.date().isoformat()
    at = at - at.utcoffset()
    return (at.replace(tzinfo=None) + timedelta(hours=_UTC_OFFSET.get(where.lower(), 0))).date().isoformat()


def parse_span(text: str) -> tuple[str, str]:
    """Devpost's dates as two days: "Jan 15 - 17, 2027", "Jan 25 - Feb 11, 2027", "Nov 21, 2026",
    "Dec 30, 2026 - Jan 02, 2027". ("", "") when it is written some other way."""
    parts = [p.strip() for p in re.split(r"\s+[-–]\s+", _clean(text))]
    if not 1 <= len(parts) <= 2:
        return "", ""

    def read(part: str, month: int | None, year: int | None) -> tuple[int | None, int | None, int | None]:
        m = re.fullmatch(r"(?:([A-Za-z]{3})[a-z]*\.?\s+)?(\d{1,2})(?:,\s*(\d{4}))?", part)
        if not m:
            return None, None, None
        mon = _MONTHS.get((m.group(1) or "").lower(), month)
        return mon, int(m.group(2)), int(m.group(3)) if m.group(3) else year

    end_m, end_d, end_y = read(parts[-1], None, None)
    if not (end_m and end_y):
        # "Jan 15 - 17, 2027": the last part has no month of its own, so it is the first part's
        first_m = _MONTHS.get(parts[0][:3].lower())
        end_m, end_d, end_y = read(parts[-1], first_m, None)
    if not (end_m and end_d and end_y):
        return "", ""
    start_m, start_d, start_y = read(parts[0], end_m, end_y)
    if not (start_m and start_d and start_y):
        return "", ""
    try:
        return date(start_y, start_m, start_d).isoformat(), date(end_y, end_m, end_d).isoformat()
    except ValueError:
        return "", ""


# --- the sources ----------------------------------------------------------------------------

_LD = re.compile(r'<script[^>]*type="application/ld\+json"[^>]*>(.*?)</script>', re.S | re.I)
CEREBRAL_VALLEY = ("https://cerebralvalley.ai/hackathons", "https://cerebralvalley.ai/events/san-francisco")


def parse_ld_events(html: str, source: str = "cerebralvalley") -> list[dict]:
    """The events a page lists as schema.org data, keeping those it types as a Hackathon or names like one."""
    out = []
    for block in _LD.findall(html or ""):
        try:
            data = json.loads(block)
        except ValueError:
            continue
        nodes = [n for top in (data if isinstance(data, list) else [data]) if isinstance(top, dict)
                 for n in (top.get("@graph") or [top]) if isinstance(n, dict)]
        for node in nodes:
            if node.get("@type") != "ItemList":
                continue
            for li in node.get("itemListElement") or []:
                item = li.get("item") if isinstance(li, dict) and isinstance(li.get("item"), dict) else li
                if not isinstance(item, dict):
                    continue
                kinds = item.get("@type")
                typed = "Hackathon" in (kinds if isinstance(kinds, list) else [kinds])
                if not typed and not HACK_NAME.search(_clean(item.get("name"))):
                    continue
                if re.match(r"https?://(www\.)?cerebralvalley\.ai/events\b", _clean(item.get("url"))):
                    continue  # it links back to a listing, not to the event's own page
                loc = item.get("location")
                loc = loc[0] if isinstance(loc, list) and loc else loc
                addr = loc.get("address") if isinstance(loc, dict) and isinstance(loc.get("address"), dict) else {}
                state = _clean(addr.get("addressRegion"))
                ev = _event(source, item.get("name"), item.get("url"), _day(item.get("startDate"), state),
                            _day(item.get("endDate"), state), city=addr.get("addressLocality"), state=state,
                            country=addr.get("addressCountry"), place=loc.get("name") if isinstance(loc, dict) else "",
                            online="Online" in _clean(item.get("eventAttendanceMode")))
                if ev:
                    out.append(ev)
    return out


_MLH_PAGE = re.compile(r'<script[^>]*data-page="app"[^>]*>(.*?)</script>', re.S)


def mlh_url(today: date) -> str:
    """Its seasons run from July: the 2027 season is the school year that ends in 2027."""
    return f"https://mlh.io/seasons/{today.year + (1 if today.month >= 7 else 0)}/events"


def parse_mlh(html: str) -> list[dict]:
    m = _MLH_PAGE.search(html or "")
    if not m:
        raise ValueError("MLH's page has no event data where it used to")
    props = (json.loads(m.group(1)) or {}).get("props") or {}
    out = []
    for e in props.get("upcomingEvents") or []:
        addr = e.get("venueAddress") or {}
        url = e.get("websiteUrl") or (f"https://mlh.io{e['url']}" if str(e.get("url") or "").startswith("/") else e.get("url"))
        # Its times are UTC. A day whose hour isn't set yet is written 01:11:11: that is the day it says.
        state = _clean(addr.get("state"))
        day = lambda t: _clean(t)[:10] if _clean(t).endswith("T01:11:11Z") else _day(t, state)  # noqa: E731
        # Who it is for, where it says: "Women Only", "High School Students Only" (so `skip` can leave those out).
        only = [_clean(x) for x in ((e.get("customFields") or {}).get("underserved_types") or []) if _clean(x)]
        ev = _event("mlh", e.get("name"), url, day(e.get("startsAt")), day(e.get("endsAt")),
                    city=addr.get("city"), state=addr.get("state"), country=addr.get("country"), place=e.get("location"),
                    online=e.get("formatType") == "digital", organizer="Major League Hacking",
                    facts=["student hackathon (MLH)", f"MLH says it is for: {', '.join(only)}" if only else ""])
        if ev:
            out.append(ev)
    return out


def fetch_luma(slug: str) -> tuple[str, list[dict]]:
    """A Luma city page or calendar by its name in the address: what it is called, and its coming events."""
    info = net.get_json(f"https://api.lu.ma/url?url={quote(slug, safe='')}", timeout=40)
    kind, data = info.get("kind"), info.get("data") or {}
    if kind == "discover-place":
        label = (data.get("place") or {}).get("name") or slug
        base = f"https://api.lu.ma/discover/get-paginated-events?discover_place_api_id={data['place']['api_id']}"
    elif kind == "calendar":
        label = (data.get("calendar") or {}).get("name") or slug
        base = f"https://api.lu.ma/calendar/get-items?calendar_api_id={data['calendar']['api_id']}&period=future"
    else:
        raise ValueError(f"lu.ma/{slug} is not a city page or a calendar")
    entries, cursor = [], ""
    for _ in range(MAX_PAGES):
        page = net.get_json(f"{base}&pagination_limit=50" + (f"&pagination_cursor={quote(cursor, safe='')}" if cursor else ""),
                            timeout=40)
        entries += page.get("entries") or []
        cursor = page.get("next_cursor") or ""
        if not page.get("has_more") or not cursor:
            break
    return label, entries


def _luma_host(entry: dict) -> str:
    """Who runs it: the calendar it's on, or, on someone's own calendar (Luma calls those "Personal"), its hosts."""
    calendar = _clean((entry.get("calendar") or {}).get("name"))
    if calendar and calendar.lower() != "personal":
        return calendar
    names = [_clean(h.get("name")) for h in entry.get("hosts") or [] if isinstance(h, dict) and _clean(h.get("name"))]
    return " and ".join(names[:2])


def parse_luma(entries: list[dict], label: str = "") -> list[dict]:
    out = []
    for entry in entries or []:
        e = entry.get("event") or {}
        if not HACK_NAME.search(_clean(e.get("name"))):
            continue
        geo = e.get("geo_address_info") or {}
        ticket = entry.get("ticket_info") or {}
        zone = _clean(e.get("timezone"))
        # How many are going, where the host shows it, and with the places left, how many it has room for.
        going = max((n for n in (entry.get("guest_count"), entry.get("ticket_count")) if isinstance(n, int)), default=0)
        left = ticket.get("spots_remaining")
        room = going + left if going and isinstance(left, int) and left > 0 else 0
        facts = ["sold out" if ticket.get("is_sold_out") else "",
                 "the host approves who comes" if ticket.get("require_approval") else "",
                 "free" if ticket.get("is_free") else "",
                 f"room for {room:,} on Luma" if room else f"{going:,} going on Luma" if going >= 10 else ""]
        ev = _event("luma", e.get("name"), f"https://lu.ma/{e.get('url')}" if e.get("url") else "",
                    _day(e.get("start_at"), zone), _day(e.get("end_at"), zone), city=geo.get("city"),
                    state=geo.get("region_short") or geo.get("region"), country=geo.get("country_code"),
                    place=geo.get("city_state"), online=e.get("location_type") != "offline",
                    organizer=_luma_host(entry) or label, facts=facts, size=room or going)
        if ev:
            out.append(ev)
    return out


def fetch_devpost(terms: list[str]) -> list[dict]:
    items, seen = [], set()
    for term in terms:
        for page in range(1, MAX_PAGES + 1):
            data = net.get_json("https://devpost.com/api/hackathons?challenge_type[]=in-person&status[]=upcoming"
                                f"&status[]=open&search={quote(term)}&page={page}", timeout=40)
            got = data.get("hackathons") or []
            items += [{**h, "_search": term} for h in got if h.get("id") not in seen]
            seen.update(h.get("id") for h in got)
            if len(got) < int((data.get("meta") or {}).get("per_page") or 9):
                break
    return items


def parse_devpost(items: list[dict]) -> list[dict]:
    out = []
    for h in items or []:
        starts, ends = parse_span(h.get("submission_period_dates"))
        signed = h.get("registrations_count")
        ev = _event("devpost", h.get("title"), h.get("url"), starts, ends,
                    place=(h.get("displayed_location") or {}).get("location"), organizer=h.get("organization_name"),
                    facts=["invite only" if h.get("invite_only") else "",
                           f"{signed:,} signed up on Devpost" if isinstance(signed, int) and signed >= 10 else ""],
                    size=signed if isinstance(signed, int) else 0)
        if ev:
            ev["hint"] = _clean(h.get("_search"))
            out.append(ev)
    return out


def _read(src: dict, today: date) -> list[dict]:
    kind = src.get("type")
    if kind == "cerebralvalley":
        return [e for url in (src.get("urls") or CEREBRAL_VALLEY) for e in parse_ld_events(net.get_text(url, timeout=60))]
    if kind == "mlh":
        return parse_mlh(net.get_text(src.get("url") or mlh_url(today), timeout=60))
    if kind == "luma":
        label, entries = fetch_luma(str(src["slug"]))
        return parse_luma(entries, label)
    if kind == "devpost":
        return parse_devpost(fetch_devpost([str(t) for t in src.get("search") or []]))
    raise ValueError(f"unknown hackathon source {kind!r}")


def source_name(src: dict) -> str:
    return f"luma:{src.get('slug')}" if src.get("type") == "luma" else str(src.get("type"))


# --- where it is ------------------------------------------------------------------------------

def _words(items) -> list[str]:
    return [_clean(x).lower() for x in items or [] if _clean(x)]


def _has_word(text: str, word: str) -> bool:
    return re.search(rf"(?<![a-z0-9]){re.escape(word)}(?![a-z0-9])", text) is not None


def place_of(event: dict, places: list[dict]) -> str | None:
    """Which of your places an event is in, or None. The first that fits names it, so list the small
    place (a city's area) before the large one that holds it (its state).

    A source that gives the city and state is matched on those. One that only prints a place (Devpost:
    "UC Riverside - Winston Chung Hall", "Pleasanton, CA") is matched on the words in it: a city you
    named, a state, or one of the place's `words`. A state written after a comma that is not the place's
    rules it out, so San Jose, Costa Rica is not San Jose. A state's two letters count only as they are
    written, in capitals: Ontario's "ON" is not the word "on"."""
    city, state = event.get("city", "").lower(), event.get("state", "").lower()
    printed = event.get("place", "")
    text = printed.lower()
    tail = re.search(r",\s*([a-z]{2})(?:\s*,\s*(?:usa|us|united states|canada))?\s*$", text)
    for p in places:
        states, cities, words = _words(p.get("states")), _words(p.get("cities")), _words(p.get("words"))
        if city or state:
            if states and state and state not in states:
                continue
            if (cities and city in cities) or (not cities and state in states):
                return p.get("name")
            continue
        if not text or (states and tail and tail.group(1) not in states):
            continue
        named_state = any(re.search(rf"(?<![A-Za-z0-9]){re.escape(s.upper())}(?![A-Za-z0-9])", printed) is not None
                          if len(s) <= 2 else _has_word(text, s) for s in states)
        if any(_has_word(text, w) for w in cities + words) or (not cities and named_state):
            return p.get("name")
    return None


def _same(a: dict) -> tuple[str, str]:
    return re.sub(r"[^a-z0-9]+", "", a["name"].lower()), a["starts"]


def _name_words(name: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9$,]+", name.lower()) if len(w) >= 4}


def same_event(a: dict, b: dict) -> bool:
    """Two listings of one event: the same first day and town, and most of the shorter name's words in the
    other's (sites shorten and decorate names differently)."""
    if a["starts"] != b["starts"] or a["city"].lower() != b["city"].lower():
        return False
    x, y = _name_words(a["name"]), _name_words(b["name"])
    shared = len(x & y)
    return shared >= 3 and shared >= 0.6 * min(len(x), len(y))


def gather(cfg: dict, today: date, log=print) -> tuple[list[dict], list[dict]]:
    """Every source read, each event placed, the ones outside your places and the ones already over left
    out, and an event two sources list kept once. Says how each source went."""
    hk = cfg.get("hackathons") or {}
    places = hk.get("places") or []
    skip = _words(hk.get("skip"))
    kept: dict[str, dict] = {}
    by_name: dict[tuple[str, str], str] = {}
    report = []
    for src in hk.get("sources") or []:
        name = source_name(src)
        try:
            found = _read(src, today)
        except (net.HttpError, ValueError, KeyError, TypeError) as exc:
            log(f"  ! hackathons: {name}: {exc}")
            report.append({"source": name, "ok": False, "found": 0, "kept": 0, "error": str(exc)[:200]})
            continue
        n = 0
        for ev in found:
            ev["area"] = place_of(ev, places)
            if not ev["area"] and ev.get("hint"):
                # Devpost prints only a venue for some ("Tully Community Branch Library"): the search that found
                # it is the place, and the row says so.
                ev["area"] = place_of({"place": ev["hint"]}, places)
                if ev["area"]:
                    ev["facts"].append(f"Devpost lists it under a search for {ev['hint']}; it names only the venue")
            ev.pop("hint", None)
            words = f"{ev['name']} {ev['organizer']} {' '.join(ev['facts'])}".lower()
            if not ev["area"] or ev["ends"] < today.isoformat() or ev["online"] or any(_has_word(words, w) for w in skip):
                continue
            n += 1
            first = kept.get(ev["id"]) or kept.get(by_name.get(_same(ev), ""))                 or next((k for k in kept.values() if same_event(k, ev)), None)
            if first is None:
                kept[ev["id"]] = ev
                by_name[_same(ev)] = ev["id"]
                continue
            first["sources"] = sorted(set(first["sources"]) | set(ev["sources"]))
            first["facts"] += [f for f in ev["facts"] if f not in first["facts"]]
            first["organizer"] = first["organizer"] or ev["organizer"]
            first["size"] = max(first.get("size") or 0, ev.get("size") or 0)
        log(f"  hackathons: {name}: {len(found)} listed, {n} in your places")
        report.append({"source": name, "ok": True, "found": len(found), "kept": n, "error": ""})
    return sorted(kept.values(), key=lambda e: (e["starts"], e["name"].lower())), report


# --- how big it is ----------------------------------------------------------------------------

TURNOUT_DAYS = 30  # how long a last edition's count is kept before Devpost is asked again (7 when it had none)

# An edition's own mark at the end of a name: a number ("13", "3.0") or a Roman one ("XII"). Years go wherever they are.
_EDITION = re.compile(r"\d{1,3}(?:\.\d+)?|(?=[ivxlc]+$)x{0,3}(?:ix|iv|v?i{0,3})", re.I)
_YEAR = re.compile(r"(?:19|20)\d\d")
# Words that don't tell one event from another: a name made only of these ("AI Hackathon") is nobody's in particular.
_PLAIN = {"hack", "hacks", "hackathon", "hackfest", "hacking", "ai", "genai", "the", "a", "an", "of", "for", "and", "x",
          "at", "in", "by", "with", "night", "day", "build", "buildathon", "weekend", "agent", "agents", "global",
          "tech", "code", "dev", "open", "data", "student", "students", "university", "college", "annual"}


def series(name: str) -> tuple[str, str]:
    """An event's name without what marks this edition: ("hackwestern", "Hack Western") for "Hack Western 13",
    and the same for "Hack Western 12". What follows a colon, a bar or a spaced dash is a tagline, and goes too."""
    head = re.split(r"\s*[:|]\s+|\s+[-–—]\s+", _clean(name))[0]
    words = [w for w in head.split() if not _YEAR.fullmatch(w)]
    while len(words) > 1 and _EDITION.fullmatch(words[-1]):
        words.pop()
    base = " ".join(words)
    return re.sub(r"[^a-z0-9]+", "", base.lower()), base


def _own_name(base: str) -> bool:
    """A name with a word of its own in it: "Hack Western", "TreeHacks", "Hack the 6ix"; not "AI Hackathon"."""
    words = [w for w in re.findall(r"[a-z0-9]+", base.lower()) if w not in _PLAIN]
    return any(len(w) >= 4 or any(c.isdigit() for c in w) for w in words)


def devpost_last_time(name: str, organizer: str = "") -> dict | None:
    """The last edition of this event that Devpost has, with how many took part there:
    {"name": "Hack Western 12", "count": 284, "ends": "2025-11-23"}, or None when it has none.

    It is the same event when the names match once their edition marks are off, and either the name has a
    word of its own or the earlier one was run by the same organizer (so "Cal Hacks 13.0" finds "Cal Hacks
    12.0" by Cal Hacks, and an "AI Hackathon" finds nobody else's). Raises as `net` does when Devpost can't be read."""
    key, base = series(name)
    if len(key) < 5:
        return None
    squash = lambda s: re.sub(r"[^a-z0-9]+", "", _clean(s).lower())  # noqa: E731
    own, by = _own_name(base), squash(organizer)
    best = None
    for page in range(1, 4):
        data = net.get_json("https://devpost.com/api/hackathons?status[]=ended&order_by=recently-added"
                            f"&search={quote(base)}&page={page}", timeout=40)
        got = data.get("hackathons") or []
        for h in got:
            count, who = h.get("registrations_count"), squash(h.get("organization_name"))
            if series(h.get("title"))[0] != key or not isinstance(count, int):
                continue
            if not (own or who == key or (by and who == by)):
                continue
            ends = parse_span(h.get("submission_period_dates"))[1]
            if best is None or ends > best["ends"]:
                best = {"name": _clean(h.get("title")), "count": count, "ends": ends}
        if best or len(got) < int((data.get("meta") or {}).get("per_page") or 9):
            break  # newest first: once one is found the pages after it only hold older ones
    return best


def _floor(hk: dict, area: str | None) -> int:
    """How many people make an event big: the place's own `min_size` where it has one, else the list's."""
    for p in hk.get("places") or []:
        if p.get("name") == area and p.get("min_size") is not None:
            return int(p["min_size"])
    return int(hk.get("min_size") or 0)


def _always(hk: dict, name: str) -> bool:
    return any(_has_word(name.lower(), w) for w in _words(hk.get("always")))


def size_up(events: list[dict], hk: dict, last_time=None, log=print) -> None:
    """Give each event its size and say whether it is big enough for the list (`big`).

    `last_time(event)` answers with the last edition's count (see `devpost_last_time`), or None; without it
    only the numbers the listings carry are used. Where no `min_size` is set every event is big."""
    failed = 0
    for ev in events:
        last, floor = None, _floor(hk, ev.get("area"))
        if last_time and floor:
            try:
                last = last_time(ev)
            except (net.HttpError, ValueError, KeyError, TypeError) as exc:
                failed += 1
                if failed == 1:
                    log(f"  ! hackathons: Devpost's past events: {exc}")
        if last and last.get("count"):
            fact = f"{last['count']:,} took part in {last['name']} (Devpost)"
            if fact not in ev["facts"]:
                ev["facts"].append(fact)
            ev["last"] = last
        ev["size"] = max(int(ev.get("size") or 0), int((last or {}).get("count") or 0))
        ev["big"] = bool(not floor or _always(hk, ev["name"]) or ev["size"] >= floor)


# --- the ones that come round every year --------------------------------------------------------
#
# A big hackathon takes applications months before any site lists this year's edition, so the list also
# looks back: the in-person events Devpost lists as ended in your places over the last year. Those give
# each event its last turnout, and a big one whose next edition nobody lists yet is shown as expected,
# on last year's dates a year on, and says so.

REGULARS_DAYS = 7     # how often Devpost's ended events are read again
REGULARS_BACK = 400   # days back: a year of editions and a month over
PAST_PAGES = 40       # of one search


def fetch_devpost_past(terms: list[str], since: str) -> list[dict]:
    """Devpost's in-person hackathons that have ended, newest first, for each search, back to `since`."""
    items, seen = [], set()
    for term in terms:
        for page in range(1, PAST_PAGES + 1):
            data = net.get_json("https://devpost.com/api/hackathons?challenge_type[]=in-person&status[]=ended"
                                f"&order_by=recently-added&search={quote(term)}&page={page}", timeout=40)
            got = data.get("hackathons") or []
            items += [{**h, "_search": term} for h in got if h.get("id") not in seen]
            seen.update(h.get("id") for h in got)
            ends = [parse_span(h.get("submission_period_dates"))[1] for h in got]
            if not got or all(e and e < since for e in ends):
                break
    return items


def past_editions(items: list[dict], hk: dict, since: str) -> dict[str, dict]:
    """The last edition of each event series among Devpost's ended ones, for those in your places:
    {"hackwestern": {"name": "Hack Western 12", "base": "Hack Western", "count": 284, "starts", "ends", "url",
    "place", "area", "organizer"}}."""
    places, skip = hk.get("places") or [], _words(hk.get("skip"))
    out: dict[str, dict] = {}
    for h in items or []:
        name, count = _clean(h.get("title")), h.get("registrations_count")
        starts, ends = parse_span(h.get("submission_period_dates"))
        key, base = series(name)
        if len(key) < 5 or not isinstance(count, int) or not ends or ends < since:
            continue
        place = _clean((h.get("displayed_location") or {}).get("location"))
        area = place_of({"place": place}, places) or place_of({"place": _clean(h.get("_search"))}, places)
        organizer = _clean(h.get("organization_name"))
        if not area or any(_has_word(f"{name} {organizer}".lower(), w) for w in skip):
            continue
        if key not in out or ends > out[key]["ends"]:
            out[key] = {"name": name, "base": base, "count": count, "starts": starts, "ends": ends,
                        "url": _clean(h.get("url")), "place": place, "area": area, "organizer": organizer}
    return out


def expected(regulars: dict[str, dict], events: list[dict], hk: dict, today: date) -> list[dict]:
    """The big ones due within `ahead_days` that no site lists yet: one row each, on last year's dates a year
    on (364 days, so the same days of the week), marked `expected`. One that is listed is not repeated."""
    listed = {series(e["name"])[0] for e in events}
    ahead = int(hk.get("ahead_days") or 0)
    out = []
    for key, r in regulars.items():
        floor = _floor(hk, r["area"])
        if key in listed or not ahead or not (_always(hk, r["base"]) or (floor and r["count"] >= floor)):
            continue
        try:
            a, b = date.fromisoformat(r["starts"]), date.fromisoformat(r["ends"])
        except ValueError:
            continue
        while a < today:
            a, b = a + timedelta(days=364), b + timedelta(days=364)
        if (a - today).days > ahead or (b - a).days > 10:  # weeks-long online-style contests are not these
            continue
        ev = _event("devpost", r["base"], r["url"], a.isoformat(), b.isoformat(), place=r["place"], organizer=r["organizer"],
                    size=r["count"], facts=[f"{r['count']:,} took part in {r['name']} (Devpost)",
                                            f"not listed for this year yet: the dates are last time's ({when(r['starts'], r['ends'])}) a year on"])
        if ev:
            ev.update(id="x" + hashlib.sha1(f"series:{key}".encode("utf-8")).hexdigest()[:11], area=r["area"], big=True,
                      expected=True, last={"name": r["name"], "count": r["count"], "ends": r["ends"]})
            out.append(ev)
    return out


def _regulars(conn, hk: dict, today: date, log=print) -> dict[str, dict]:
    """`past_editions`, read from Devpost once in REGULARS_DAYS and kept in the database between. What was read
    last stays in use when Devpost can't be read."""
    terms = [str(t) for s in hk.get("sources") or [] if s.get("type") == "devpost" for t in s.get("search") or []]
    saved = json.loads(db.get_meta(conn, "hackathon_regulars") or "null") or {}
    fresh = saved.get("on", "") > (today - timedelta(days=REGULARS_DAYS)).isoformat() and saved.get("terms") == terms
    if not terms or fresh:
        return saved.get("series") or {} if terms else {}
    since = (today - timedelta(days=REGULARS_BACK)).isoformat()
    try:
        found = past_editions(fetch_devpost_past(terms, since), hk, since)
    except (net.HttpError, ValueError, KeyError, TypeError) as exc:
        log(f"  ! hackathons: Devpost's past events: {exc}")
        return saved.get("series") or {}
    log(f"  hackathons: Devpost's past year: {len(found)} in your places")
    db.set_meta(conn, "hackathon_regulars", json.dumps({"on": today.isoformat(), "terms": terms, "series": found}))
    return found


def _remembered(conn, today: date, regulars: dict[str, dict] | None = None):
    """An event's last turnout: from the past year's editions where it is among them, else `devpost_last_time`
    by its name, asked once per event series and kept in the database for TURNOUT_DAYS."""
    def look(ev: dict) -> dict | None:
        key = series(ev["name"])[0]
        if len(key) < 5:
            return None
        if key in (regulars or {}):
            return {k: regulars[key][k] for k in ("name", "count", "ends")}
        saved = json.loads(db.get_meta(conn, f"hackathon_turnout:{key}") or "null")
        if saved:
            keep = TURNOUT_DAYS if saved.get("found") else 7
            if saved.get("on", "") > (today - timedelta(days=keep)).isoformat():
                return saved.get("found")
        organizer = "" if ev.get("organizer") == "Major League Hacking" else ev.get("organizer", "")
        found = devpost_last_time(ev["name"], organizer)
        db.set_meta(conn, f"hackathon_turnout:{key}", json.dumps({"on": today.isoformat(), "found": found}))
        return found
    return look


def refresh(conn, cfg: dict, today: date, force: bool = False, log=print) -> bool:
    """Read the sources, once a day unless forced. True when it looked."""
    hk = cfg.get("hackathons") or {}
    if not hk.get("enabled", True) or not hk.get("sources") or not hk.get("places"):
        return False
    if not force and db.get_meta(conn, "hackathons_day") == today.isoformat():
        return False
    log("Looking for hackathons...")
    events, report = gather(cfg, today, log)
    regulars = _regulars(conn, hk, today, log)
    size_up(events, hk, _remembered(conn, today, regulars), log)
    due = expected(regulars, events, hk, today)
    events = sorted(events + due, key=lambda e: (e["starts"], e["name"].lower()))
    log(f"  hackathons: {sum(1 for e in events if e['big'])} big enough for the list ({len(due)} of them expected, "
        f"not listed yet), {sum(1 for e in events if not e['big'])} left out")
    # A mark you put on an expected row goes to the real listing when it comes.
    marks = {series(r["name"])[0]: r for r in db.hackathons(conn) if r.get("expected") and r["status"]}
    db.upsert_hackathons(conn, events, read={r["source"].split(":")[0] for r in report if r["ok"]})
    if marks:
        now_marked = {r["id"]: r["status"] for r in db.hackathons(conn)}
        for e in events:
            was = marks.get(series(e["name"])[0])
            if was and not e.get("expected") and not now_marked.get(e["id"]):
                db.set_hackathon_status(conn, e["id"], was["status"])
                db.set_hackathon_status(conn, was["id"], "")
    db.set_meta(conn, "hackathons_day", today.isoformat())
    db.set_meta(conn, "hackathons_report", json.dumps({"at": db.now(), "sources": report}))
    return True


# --- what the dashboard shows -----------------------------------------------------------------

SOURCE_LABEL = {"cerebralvalley": "Cerebral Valley", "mlh": "MLH", "luma": "Luma", "devpost": "Devpost"}


def when(starts: str, ends: str) -> str:
    """"Fri Nov 20 to Sun Nov 22, 2026", or the one day."""
    try:
        a, b = date.fromisoformat(starts), date.fromisoformat(ends or starts)
    except ValueError:
        return starts
    one = f"{a:%a %b} {a.day}"
    return f"{one}, {a.year}" if b <= a else f"{one} to {b:%a %b} {b.day}, {b.year}"


def view(conn, cfg: dict, today: date) -> dict:
    hk = cfg.get("hackathons") or {}
    rows = []
    for r in db.hackathons(conn):
        # One that has begun is too late to apply to; one you applied to stays until it's over.
        if r["ends"] < today.isoformat() or (r["starts"] < today.isoformat() and r["status"] != "applied"):
            continue
        try:
            days = (date.fromisoformat(r["starts"]) - today).days
        except ValueError:
            days = None
        # `big`: big enough for the short list. A row from before sizes were kept has none, and stays shown.
        about = "around " if r.get("expected") else ""
        rows.append({**r, "when": about + when(r["starts"], r["ends"]), "days": days, "big": bool(r.get("big", True)),
                     "expected": bool(r.get("expected")), "size": int(r.get("size") or 0),
                     "sources": [SOURCE_LABEL.get(s, s) for s in r["sources"]]})
    report = json.loads(db.get_meta(conn, "hackathons_report") or "{}")
    return {"enabled": bool(hk.get("enabled", True) and hk.get("sources") and hk.get("places")),
            "places": [p.get("name") for p in hk.get("places") or []], "rows": rows,
            "min_size": int(hk.get("min_size") or 0),
            "fetched": report.get("at"), "sources": report.get("sources") or []}
