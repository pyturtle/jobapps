"""Hackathons in your places: each site read as it publishes itself, each event placed by what the site says,
one event listed twice kept once, and the tab's list and marks on a throwaway database."""
import http.client
import json
import threading
from datetime import date

import pytest

from jobapps import db, hackathons, net, server

TODAY = date(2026, 11, 15)

PLACES = [
    {"name": "Bay Area", "states": ["CA", "California"], "cities": ["San Francisco", "Berkeley", "San Jose", "Pleasanton"],
     "words": ["silicon valley"]},
    {"name": "California", "states": ["CA", "California"], "words": ["university of california", "ucla"]},
]


def ld_page(*items):
    """A page with a schema.org list of events, as Cerebral Valley's are written."""
    data = {"@context": "https://schema.org", "@type": "ItemList",
            "itemListElement": [{"@type": "ListItem", "position": i + 1, "item": it} for i, it in enumerate(items)]}
    return f'<html><script type="application/ld+json">{json.dumps(data)}</script></html>'


def ld_event(name, url, start, end, city="San Francisco", region="CA", kinds=("Event", "Hackathon")):
    return {"@type": list(kinds), "name": name, "url": url, "startDate": start, "endDate": end,
            "eventAttendanceMode": "https://schema.org/OfflineEventAttendanceMode",
            "location": {"@type": "Place", "name": f"{city}, {region}",
                         "address": {"@type": "PostalAddress", "addressLocality": city, "addressRegion": region,
                                     "addressCountry": "US"}}}


def test_devpost_dates_read_every_way_it_writes_them():
    assert hackathons.parse_span("Jan 15 - 17, 2027") == ("2027-01-15", "2027-01-17")
    assert hackathons.parse_span("Jan 25 - Feb 11, 2027") == ("2027-01-25", "2027-02-11")
    assert hackathons.parse_span("Nov 21, 2026") == ("2026-11-21", "2026-11-21")
    assert hackathons.parse_span("Dec 30, 2026 - Jan 02, 2027") == ("2026-12-30", "2027-01-02")
    assert hackathons.parse_span("sometime soon") == ("", "")


def test_cerebral_valley_keeps_hackathons_and_reads_the_day_where_they_are():
    html = ld_page(
        ld_event("Agents Hackathon", "https://lu.ma/agents", "2026-11-21T02:00:00.000Z", "2026-11-22T05:00:00.000Z"),
        ld_event("Robot Hack Night", "https://example.com/robots", "2026-11-22T18:00:00Z", "2026-11-22T23:00:00Z",
                 kinds=("Event",)),
        ld_event("AI Conference", "https://example.com/conf", "2026-11-23T18:00:00Z", "2026-11-23T23:00:00Z", kinds=("Event",)),
        ld_event("The Big Game", "https://cerebralvalley.ai/events/san-francisco", "2026-11-23T18:00:00Z",
                 "2026-11-23T23:00:00Z"),
    )
    got = hackathons.parse_ld_events(html)
    assert [e["name"] for e in got] == ["Agents Hackathon", "Robot Hack Night"]  # typed so, or named so; never a listing page
    first = got[0]
    assert first["starts"] == "2026-11-20" and first["ends"] == "2026-11-21"  # 02:00 UTC is the evening before in California
    assert (first["city"], first["state"], first["place"]) == ("San Francisco", "CA", "San Francisco, CA")


def test_mlh_page_read_from_its_page_data():
    props = {"props": {"upcomingEvents": [
        {"name": "Bay Hacks", "startsAt": "2027-02-19T17:00:00Z", "endsAt": "2027-02-21T22:00:00Z", "url": "/events/bay-hacks",
         "websiteUrl": "https://bayhacks.example", "location": "San Francisco, CA", "formatType": "physical",
         "venueAddress": {"city": "San Francisco", "state": "CA", "country": "US"}},
        {"name": "Coast Hacks", "startsAt": "2027-01-16T01:11:11Z", "endsAt": "2027-01-17T01:11:11Z", "url": "/events/coast",
         "websiteUrl": "", "location": "Los Angeles, CA", "formatType": "physical",
         "venueAddress": {"city": "Los Angeles", "state": "CA", "country": "US"}},
    ]}}
    html = f'<script data-page="app" type="application/json">{json.dumps(props)}</script>'
    a, b = hackathons.parse_mlh(html)
    assert (a["url"], a["starts"], a["ends"]) == ("https://bayhacks.example", "2027-02-19", "2027-02-21")
    assert b["url"] == "https://mlh.io/events/coast" and b["starts"] == "2027-01-16"  # 01:11:11 means only the day is set
    assert "student hackathon (MLH)" in a["facts"]
    with pytest.raises(ValueError):
        hackathons.parse_mlh("<html>a new design</html>")
    assert hackathons.mlh_url(date(2026, 11, 15)).endswith("/seasons/2027/events")
    assert hackathons.mlh_url(date(2027, 3, 1)).endswith("/seasons/2027/events")


def test_luma_keeps_only_names_that_say_hackathon():
    def entry(name, slug, sold_out=False):
        return {"event": {"name": name, "url": slug, "start_at": "2026-11-21T17:00:00.000Z", "end_at": "2026-11-22T01:00:00.000Z",
                          "timezone": "America/Los_Angeles", "location_type": "offline",
                          "geo_address_info": {"city": "San Francisco", "region_short": "CA", "country_code": "US",
                                               "city_state": "San Francisco, CA"}},
                "calendar": {"name": "Builders SF"},
                "ticket_info": {"is_free": True, "require_approval": True, "is_sold_out": sold_out}}

    got = hackathons.parse_luma([entry("Embodied AI Hackathon", "abc"), entry("Hacker House Mixer", "def"),
                                 entry("Growth hacking breakfast", "ghi"), entry("Hack Night", "jkl", sold_out=True)])
    assert [e["name"] for e in got] == ["Embodied AI Hackathon", "Hack Night"]
    assert got[0]["url"] == "https://lu.ma/abc" and got[0]["organizer"] == "Builders SF"
    assert "the host approves who comes" in got[0]["facts"] and "sold out" in got[1]["facts"]
    own = entry("Robot Hackathon", "mno")
    own["calendar"], own["hosts"] = {"name": "Personal"}, [{"name": "Ada Builder"}]
    assert hackathons.parse_luma([own])[0]["organizer"] == "Ada Builder"  # someone's own calendar: its host


def test_places_by_city_by_state_and_by_the_words_a_venue_has():
    ev = lambda **kw: {"city": "", "state": "", "place": "", **kw}  # noqa: E731
    assert hackathons.place_of(ev(city="Berkeley", state="CA"), PLACES) == "Bay Area"
    assert hackathons.place_of(ev(city="Los Angeles", state="California"), PLACES) == "California"
    assert hackathons.place_of(ev(city="San Jose", state="San José"), PLACES) is None  # Costa Rica's San José
    assert hackathons.place_of(ev(city="Seattle", state="WA"), PLACES) is None
    assert hackathons.place_of(ev(place="Pleasanton, CA"), PLACES) == "Bay Area"
    assert hackathons.place_of(ev(place="University of California - Jacobs Hall"), PLACES) == "California"
    assert hackathons.place_of(ev(place="San Jose, CR"), PLACES) is None  # a state after the comma that isn't one of ours
    assert hackathons.place_of(ev(place="Tully Community Branch Library"), PLACES) is None


def _cfg(*sources, skip=()):
    return {"hackathons": {"enabled": True, "places": PLACES, "sources": list(sources), "skip": list(skip)}}


def test_gather_keeps_one_row_an_event_two_sites_list_and_drops_what_isnt_yours(monkeypatch):
    sf = dict(city="San Francisco", state="CA")
    events = {
        "cerebralvalley": [
            hackathons._event("cerebralvalley", "Boat Hackathon", "https://luma.com/boathack", "2026-11-21", "2026-11-22", **sf),
            hackathons._event("cerebralvalley", "vs · The Big Hack Game · Boba tea & up to $10,000 in cash prizes",
                              "https://superpowerdaily.example/big", "2026-11-22", **sf),
            hackathons._event("cerebralvalley", "Old Hackathon", "https://example.com/old", "2026-11-01", "2026-11-02", **sf),
            hackathons._event("cerebralvalley", "Seattle Hackathon", "https://example.com/sea", "2026-11-25", city="Seattle", state="WA"),
            hackathons._event("cerebralvalley", "Teens Hack", "https://example.com/teens", "2026-11-25", **sf),
            hackathons._event("cerebralvalley", "Online Hack", "https://example.com/online", "2026-11-25", online=True, **sf),
        ],
        "luma": [
            hackathons._event("luma", "Boat Hackathon!", "https://lu.ma/boathack", "2026-11-21", "2026-11-22", **sf,
                              facts=["free"]),
            hackathons._event("luma", "Stanford vs Berkeley · The Big Hack Game · Up to $10,000 in cash prizes",
                              "https://lu.ma/t2598", "2026-11-22", **sf, organizer="GenAI SF"),
        ],
        "devpost": [{**hackathons._event("devpost", "Library Hack", "https://lib.devpost.com/", "2027-03-03",
                                         place="Tully Community Branch Library"), "hint": "California"}],
    }
    monkeypatch.setattr(hackathons, "_read", lambda src, today: [dict(e) for e in events[src["type"]]])
    got, report = hackathons.gather(_cfg({"type": "cerebralvalley"}, {"type": "luma", "slug": "sf"}, {"type": "devpost"},
                                         skip=["teens"]), TODAY, log=lambda *a: None)
    names = [e["name"] for e in got]
    assert names == ["Boat Hackathon", "vs · The Big Hack Game · Boba tea & up to $10,000 in cash prizes", "Library Hack"]
    boat, game, lib = got
    assert boat["sources"] == ["cerebralvalley", "luma"] and boat["facts"] == ["free"]  # lu.ma and luma.com are one page
    assert game["sources"] == ["cerebralvalley", "luma"] and game["organizer"] == "GenAI SF"  # one event under two names
    assert lib["area"] == "California" and "search for California" in lib["facts"][-1]
    assert [r["kept"] for r in report] == [2, 2, 1]


def test_a_source_that_fails_is_reported_and_the_rest_still_read(monkeypatch):
    def read(src, today):
        if src["type"] == "mlh":
            raise net.HttpError(503, "https://mlh.io/seasons/2027/events")
        return [hackathons._event("luma", "SF Hackathon", "https://lu.ma/x", "2026-11-30", city="San Francisco", state="CA")]
    monkeypatch.setattr(hackathons, "_read", read)
    got, report = hackathons.gather(_cfg({"type": "mlh"}, {"type": "luma", "slug": "sf"}), TODAY, log=lambda *a: None)
    assert [e["name"] for e in got] == ["SF Hackathon"]
    assert report[0]["ok"] is False and "503" in report[0]["error"] and report[1]["ok"] is True


def test_the_table_keeps_your_marks_and_puts_away_only_what_a_site_that_was_read_dropped(tmp_path, monkeypatch):
    conn = db.connect(tmp_path / "t.db")
    a = hackathons._event("luma", "A Hackathon", "https://lu.ma/a", "2026-11-30", city="San Francisco", state="CA")
    b = hackathons._event("mlh", "B Hacks", "https://b.example", "2026-12-05", city="Berkeley", state="CA")
    db.upsert_hackathons(conn, [a, b], read={"luma", "mlh"})
    assert db.set_hackathon_status(conn, a["id"], "applied") is True
    assert db.set_hackathon_status(conn, "nope", "applied") is False
    with pytest.raises(ValueError):
        db.set_hackathon_status(conn, a["id"], "maybe")
    # MLH couldn't be read today: B stays. Luma was, and no longer lists A: put away, but your mark keeps it shown.
    db.upsert_hackathons(conn, [], read={"luma"})
    rows = {r["name"]: r for r in db.hackathons(conn)}
    assert rows["B Hacks"]["listed"] is True
    assert rows["A Hackathon"]["listed"] is False and rows["A Hackathon"]["status"] == "applied"
    db.upsert_hackathons(conn, [a], read={"luma"})  # and back again, with the mark it had
    assert {r["name"]: r["status"] for r in db.hackathons(conn)}["A Hackathon"] == "applied"
    begun = hackathons._event("luma", "Begun Hackathon", "https://lu.ma/begun", "2026-11-14", "2026-11-16", city="Berkeley", state="CA")
    db.upsert_hackathons(conn, [a, begun], read={"luma"})
    v = hackathons.view(conn, _cfg({"type": "luma", "slug": "sf"}), TODAY)
    assert [r["when"] for r in v["rows"]] == ["Mon Nov 30, 2026", "Sat Dec 5, 2026"]  # one under way is too late to apply to
    assert [r["days"] for r in v["rows"]] == [15, 20] and v["rows"][0]["sources"] == ["Luma"]


def test_refresh_once_a_day_unless_asked(tmp_path, monkeypatch):
    conn = db.connect(tmp_path / "t.db")
    calls = []
    monkeypatch.setattr(hackathons, "gather", lambda cfg, today, log: calls.append(today) or ([], []))
    cfg = _cfg({"type": "mlh"})
    assert hackathons.refresh(conn, cfg, TODAY, log=lambda *a: None) is True
    assert hackathons.refresh(conn, cfg, TODAY, log=lambda *a: None) is False
    assert hackathons.refresh(conn, cfg, TODAY, force=True, log=lambda *a: None) is True
    assert hackathons.refresh(conn, {"hackathons": {"enabled": True, "places": [], "sources": [{"type": "mlh"}]}}, TODAY,
                              force=True) is False  # no places: nothing to look for
    assert len(calls) == 2


@pytest.fixture
def api(tmp_path, monkeypatch):
    path = tmp_path / "t.db"
    real = db.connect
    monkeypatch.setattr(db, "connect", lambda p=path: real(p))
    monkeypatch.setattr(server, "load_config", lambda: _cfg({"type": "luma", "slug": "sf"}))
    monkeypatch.setattr(server.Handler, "allowed_hosts", {"127.0.0.1"})
    httpd = server.Server(("127.0.0.1", 0), server.Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    port = httpd.server_address[1]

    def call(method, url, body=None):
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        c.request(method, url, body=json.dumps(body) if body is not None else None,
                  headers={"Host": f"127.0.0.1:{port}", "Content-Type": "application/json"})
        r = c.getresponse()
        return r.status, json.loads(r.read() or b"{}")

    yield call, path
    httpd.shutdown()


def test_the_tab_reads_the_list_and_saves_a_mark(api):
    call, path = api
    far = date.today().replace(year=date.today().year + 1).isoformat()
    ev = hackathons._event("luma", "Next Year Hackathon", "https://lu.ma/next", far, city="San Francisco", state="CA")
    db.upsert_hackathons(db.connect(path), [ev], read={"luma"})
    status, v = call("GET", "/api/hackathons")
    assert status == 200 and v["enabled"] and [r["name"] for r in v["rows"]] == ["Next Year Hackathon"]
    assert call("POST", f"/api/hackathon/{ev['id']}/status", {"status": "passed"}) == (200, {"ok": True})
    assert call("GET", "/api/hackathons")[1]["rows"][0]["status"] == "passed"
    assert call("POST", f"/api/hackathon/{ev['id']}/status", {"status": "maybe"})[0] == 400
    assert call("POST", "/api/hackathon/abc123/status", {"status": "applied"})[0] == 404
