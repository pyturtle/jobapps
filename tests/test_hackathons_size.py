"""Hackathons, the short list: only the big ones are for it (by a count a site publishes), a place can set its
own bar, Ontario is placed without mistaking "on" for it, and a big yearly one nobody lists yet is shown as
expected on last year's dates."""
import json
from datetime import date

from jobapps import db, hackathons, net

TODAY = date(2026, 11, 15)

PLACES = [
    {"name": "Bay Area", "states": ["CA", "California"], "cities": ["San Francisco", "Berkeley", "San Jose", "Pleasanton"],
     "words": ["silicon valley"]},
    {"name": "California", "states": ["CA", "California"], "words": ["university of california", "ucla"]},
]
ONTARIO = {"name": "Ontario", "states": ["ON", "Ontario"], "words": ["toronto", "waterloo"]}
QUIET = lambda *a: None  # noqa: E731


def test_a_series_is_the_name_without_this_editions_mark():
    key = lambda name: hackathons.series(name)[0]  # noqa: E731
    assert hackathons.series("Hack Western 13") == ("hackwestern", "Hack Western")
    assert key("Hack Western 12") == key("Hack Western 13")
    assert key("Cal Hacks 13.0") == key("Cal Hacks 12.0") == "calhacks"
    assert key("SB Hacks XII") == "sbhacks" and key("TreeHacks 2026") == "treehacks" == key("TreeHacks")
    assert key("DeveloperWeek 2027 Hackathon") == key("DeveloperWeek 2026 Hackathon")
    assert key("HackStorm 3.0: Sense, Think and Act") == "hackstorm"  # a tagline is not the name
    assert key("Hack the 6ix 2026") == "hackthe6ix" and key("hack::peel 2026") == "hackpeel"
    assert key("DeltaHacks Lite") != key("DeltaHacks 12")  # a different event by the same people


def test_ontario_is_placed_by_its_name_and_its_two_letters_only_in_capitals():
    places = PLACES + [ONTARIO]
    ev = lambda **kw: {"city": "", "state": "", "place": "", **kw}  # noqa: E731
    assert hackathons.place_of(ev(city="London", state="Ontario"), places) == "Ontario"
    assert hackathons.place_of(ev(place="Toronto, ON, Canada"), places) == "Ontario"
    assert hackathons.place_of(ev(place="Myhal Centre, University of Waterloo"), places) == "Ontario"
    assert hackathons.place_of(ev(place="Hack on Main Street"), places) is None  # "on" is a word here, not a province
    assert hackathons.place_of(ev(place="Ontario, CA"), places) == "California"  # the city of Ontario, California
    assert hackathons.place_of(ev(place="Pleasanton, CA"), places) == "Bay Area"


def test_the_listings_carry_the_numbers_the_sites_give():
    entry = {"event": {"name": "Agents Hackathon", "url": "abc", "start_at": "2026-11-21T17:00:00.000Z",
                       "end_at": "2026-11-22T01:00:00.000Z", "timezone": "America/Toronto", "location_type": "offline",
                       "geo_address_info": {"city": "Toronto", "region_short": "ON", "city_state": "Toronto, ON"}},
             "guest_count": 111, "ticket_info": {"spots_remaining": 314}}
    luma = hackathons.parse_luma([entry])[0]
    assert luma["size"] == 425 and "room for 425 on Luma" in luma["facts"]
    entry["ticket_info"] = {}
    assert hackathons.parse_luma([entry])[0]["size"] == 111
    entry["guest_count"] = 0  # a host who hides the guest list: no number, so no size
    assert hackathons.parse_luma([entry])[0]["size"] == 0
    dev = hackathons.parse_devpost([{"title": "Big Hack", "url": "https://big.devpost.com/", "registrations_count": 402,
                                     "submission_period_dates": "Jan 15 - 17, 2027"}])[0]
    assert dev["size"] == 402 and "402 signed up on Devpost" in dev["facts"]
    props = {"props": {"upcomingEvents": [
        {"name": "School Hacks", "startsAt": "2027-02-19T17:00:00Z", "endsAt": "2027-02-21T22:00:00Z", "url": "/e/s",
         "formatType": "physical", "venueAddress": {"city": "Toronto", "state": "Ontario "},
         "customFields": {"underserved_types": ["High School Students Only"]}}]}}
    mlh = hackathons.parse_mlh(f'<script data-page="app" type="application/json">{json.dumps(props)}</script>')[0]
    assert mlh["state"] == "Ontario" and "MLH says it is for: High School Students Only" in mlh["facts"]


def test_who_it_is_for_can_be_skipped(monkeypatch):
    ev = hackathons._event("mlh", "School Hacks", "https://s.example", "2026-12-01", city="Toronto", state="Ontario",
                           facts=["MLH says it is for: High School Students Only"])
    monkeypatch.setattr(hackathons, "_read", lambda src, today: [dict(ev)])
    cfg = {"hackathons": {"places": [ONTARIO], "sources": [{"type": "mlh"}], "skip": ["high school"]}}
    assert hackathons.gather(cfg, TODAY, log=QUIET)[0] == []


def test_only_the_big_ones_are_for_the_list():
    hk = {"min_size": 300, "always": ["MakeUofT"],
          "places": [{"name": "Bay Area", "min_size": 400}, {"name": "Ontario"}]}

    def ev(name, area, size=0):
        return {**hackathons._event("mlh", name, f"https://{name.split()[0].lower()}.example", "2027-01-15"), "area": area, "size": size}

    events = [ev("UofTHacks", "Ontario"), ev("Hackville 2027", "Ontario"), ev("MakeUofT", "Ontario"), ev("Tiny Hack Night", "Ontario", 40),
              ev("SF Agents Hackathon", "Bay Area", 350), ev("Speech Hackathon", "Bay Area", 405), ev("Nobody Knows Hack", "Ontario")]
    last = {"uofthacks": {"name": "UofTHacks 13", "count": 520, "ends": "2026-01-18"},
            "hackville": {"name": "Hackville 2026", "count": 153, "ends": "2026-01-18"},
            "makeuoft": {"name": "MakeUofT 2026", "count": 264, "ends": "2026-02-15"}}
    hackathons.size_up(events, hk, lambda e: last.get(hackathons.series(e["name"])[0]), log=QUIET)
    big = {e["name"]: e["big"] for e in events}
    assert big == {"UofTHacks": True, "Hackville 2027": False, "MakeUofT": True,  # 520; 153; 264 but always listed
                   "Tiny Hack Night": False, "SF Agents Hackathon": False,       # 350 is under the Bay Area's own 400
                   "Speech Hackathon": True, "Nobody Knows Hack": False}         # no number anywhere: left out
    assert events[0]["size"] == 520 and "520 took part in UofTHacks 13 (Devpost)" in events[0]["facts"]
    hackathons.size_up(events, {"min_size": 0}, None, log=QUIET)  # no bar: the list is every hackathon
    assert all(e["big"] for e in events)


def test_a_failed_lookup_leaves_the_event_out_and_says_so_once():
    def down(event):
        raise net.HttpError(503, "https://devpost.com/api/hackathons")

    said = []
    events = [{**hackathons._event("mlh", f"Some Hacks {i}", f"https://h{i}.example", "2027-01-15"), "area": "Ontario"} for i in (1, 2)]
    hackathons.size_up(events, {"min_size": 300}, down, log=said.append)
    assert [e["big"] for e in events] == [False, False] and len(said) == 1 and "503" in said[0]


def test_last_times_turnout_is_the_same_event_by_the_same_name(monkeypatch):
    pages = {
        "Cal Hacks": [
            {"title": "AI Hackathon 2026 by Cal Hacks", "registrations_count": 425, "submission_period_dates": "Oct 17 - 18, 2026",
             "organization_name": "Cal Hacks"},
            {"title": "Cal Hacks 12.0", "registrations_count": 2156, "submission_period_dates": "Oct 24 - 26, 2025",
             "organization_name": "Cal Hacks"},
            {"title": "Cal Hacks 13.0", "registrations_count": 1918, "submission_period_dates": "Oct 23 - 25, 2026",
             "organization_name": "Cal Hacks"},
            {"title": "Cal Hacks", "registrations_count": 12, "submission_period_dates": "Mar 01, 2026",
             "organization_name": "A School Club"}],
        "AI Hackathon": [{"title": "AI Hackathon 2025", "registrations_count": 4000, "submission_period_dates": "May 01, 2025",
                          "organization_name": "Somebody Else"}],
    }
    asked = []

    def get_json(url, **kw):
        asked.append(url)
        term = next(t for t in pages if f"search={hackathons.quote(t)}&" in url)
        return {"hackathons": pages[term], "meta": {"per_page": 9}}

    monkeypatch.setattr(net, "get_json", get_json)
    assert hackathons.devpost_last_time("Cal Hacks 14.0") == {"name": "Cal Hacks 13.0", "count": 1918, "ends": "2026-10-25"}
    assert "status[]=ended" in asked[0]
    assert hackathons.devpost_last_time("AI Hackathon", "Our Lab") is None  # a name anyone could use, run by someone else
    assert hackathons.devpost_last_time("Hack") is None and len(asked) == 2  # too short to look up


def test_a_big_yearly_one_nobody_lists_yet_is_shown_as_expected():
    hk = {"min_size": 300, "ahead_days": 150, "skip": ["high school"], "places": [ONTARIO, PLACES[1]]}

    def past(title, count, dates, where, **more):
        return {"title": title, "url": f"https://{hackathons.series(title)[0]}.devpost.com/", "registrations_count": count,
                "submission_period_dates": dates, "displayed_location": {"location": where}, **more}

    items = [
        past("GenAI Genesis 2026", 809, "Mar 13 - 15, 2026", "University of Toronto", organization_name="GenAI Genesis"),
        past("GenAI Genesis 2025", 617, "Mar 21 - 23, 2025", "University of Toronto"),
        past("UofTHacks 13", 520, "Jan 17 - 18, 2026", "Myhal Centre", _search="Toronto"),  # only a venue: placed by its search
        past("Hack the North 2026", 1030, "Sep 18 - 20, 2026", "University of Waterloo"),
        past("Hackville 2026", 153, "Jan 17 - 18, 2026", "Toronto, ON"),
        past("Big High School Hacks", 900, "Feb 07, 2026", "Toronto, ON"),
        past("Seattle Hacks 2026", 700, "Feb 07, 2026", "Seattle, WA"),
    ]
    found = hackathons.past_editions(items, hk, "2025-10-01")
    assert sorted(found) == ["genaigenesis", "hackthenorth", "hackville", "uofthacks"]  # in your places, not skipped
    assert found["genaigenesis"]["name"] == "GenAI Genesis 2026" and found["uofthacks"]["area"] == "Ontario"
    listed = [hackathons._event("mlh", "UofTHacks", "https://uofthacks.com", "2027-01-15")]
    due = hackathons.expected(found, listed, hk, TODAY)
    assert [e["name"] for e in due] == ["GenAI Genesis"]  # UofTHacks is listed, Hackville is small, Hack the North is ten months off
    row = due[0]
    assert (row["starts"], row["ends"]) == ("2027-03-12", "2027-03-14") and row["expected"] and row["big"]  # the same Friday to Sunday
    assert row["size"] == 809 and row["url"] == "https://genaigenesis.devpost.com/" and "not listed for this year yet" in row["facts"][1]
    assert hackathons.expected(found, listed, {**hk, "ahead_days": 0}, TODAY) == []


def test_the_tab_says_which_are_big_and_a_mark_moves_to_the_real_listing(tmp_path, monkeypatch):
    conn = db.connect(tmp_path / "t.db")
    hk = {"enabled": True, "places": [ONTARIO], "min_size": 300, "ahead_days": 150,
          "sources": [{"type": "mlh"}, {"type": "devpost", "search": ["Toronto"]}]}
    cfg = {"hackathons": hk}
    found = {"genaigenesis": {"name": "GenAI Genesis 2026", "base": "GenAI Genesis", "count": 809, "starts": "2026-03-13",
                              "ends": "2026-03-15", "url": "https://genai-genesis-2026.devpost.com/", "place": "University of Toronto",
                              "area": "Ontario", "organizer": "GenAI Genesis"}}
    monkeypatch.setattr(hackathons, "_regulars", lambda conn, hk, today, log=print: found)
    monkeypatch.setattr(hackathons, "devpost_last_time", lambda name, organizer="": None)
    listed = [hackathons._event("mlh", "Small Hacks", "https://small.example", "2026-12-05", city="Toronto", state="ON")]
    monkeypatch.setattr(hackathons, "gather", lambda cfg, today, log: (
        [dict(e, area="Ontario", facts=list(e["facts"])) for e in listed],
        [{"source": "mlh", "ok": True}, {"source": "devpost", "ok": True}]))
    hackathons.refresh(conn, cfg, TODAY, force=True, log=QUIET)
    v = hackathons.view(conn, cfg, TODAY)
    assert [(r["name"], r["big"], r["expected"]) for r in v["rows"]] == [("Small Hacks", False, False), ("GenAI Genesis", True, True)]
    assert v["rows"][1]["when"] == "around Fri Mar 12 to Sun Mar 14, 2027" and v["min_size"] == 300
    db.set_hackathon_status(conn, v["rows"][1]["id"], "applied")
    listed.append(hackathons._event("mlh", "GenAI Genesis 2027", "https://genaigenesis.ca", "2027-03-19", "2027-03-21",
                                    city="Toronto", state="ON"))
    hackathons.refresh(conn, cfg, TODAY, force=True, log=QUIET)
    rows = {r["name"]: r for r in hackathons.view(conn, cfg, TODAY)["rows"]}
    assert sorted(rows) == ["GenAI Genesis 2027", "Small Hacks"]  # the guess gives way to the listing
    real = rows["GenAI Genesis 2027"]
    assert real["status"] == "applied" and real["big"] and real["size"] == 809
