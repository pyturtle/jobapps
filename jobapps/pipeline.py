"""The daily pipeline, shared by the CLI (`ja today`) and the server's scheduler.

  fetch feeds -> (optional) Claude web search, verified -> take closed postings off your list and rank it for today
  -> stage 1: metadata rank -> stage 2: deterministic resume fit + eligibility
  -> stage 3: grounded Claude screen (cached) -> pick up to N that earn a place (company cap, few stretches)
  -> rank the list again -> draft answers -> report

Your list is one running list, not a list per day: what you haven't applied to stays on it, ranked again each
day (rank_queue), until you apply or skip or the posting closes. Why each job was picked is frozen in the `picks`
table at pick time and its points as of today are in `queue`; what was filtered out (and the posting sentence
that ruled it out) is kept per day so the dashboard can show it.
"""
from __future__ import annotations

import json
import math
import re
import time
from bisect import insort
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from jobapps import db, discover, drafts, fit, forms, hackathons, llm, net, notes, picker, report, research, screen, sources
from jobapps.config import Profile, load_learned
from jobapps.forms import Field
from jobapps.picker import company_keys
from jobapps.rules import Resolver, is_canadian, towns


def fetch(conn, cfg: dict, log=print) -> None:
    log("Fetching listings...")
    listings, all_ok = sources.fetch_all(cfg["sources"], log, boards=cfg.get("boards") or [])
    if not listings:
        log("  ! no listings fetched; keeping what we had")
        return
    new, total = db.upsert_listings(conn, listings, deactivate_missing=all_ok)
    db.set_meta(conn, "last_fetch", datetime.now().isoformat(timespec="seconds"))
    stats: dict[str, dict] = {}
    for l in listings:
        name = "employer boards" if l["source"].startswith("board:") else l["source"]
        s = stats.setdefault(name, {"source": name, "active": 0, "canada": 0, "companies": set()})
        if l["active"]:
            s["active"] += 1
            s["canada"] += in_canada(l)
            s["companies"].add(l["company"])
    db.set_meta(conn, "source_stats", json.dumps({
        "fetched_at": datetime.now().isoformat(timespec="seconds"), "all_ok": all_ok,
        "sources": [{**s, "companies": len(s["companies"])} for s in sorted(stats.values(), key=lambda s: -s["active"])],
    }))
    log(f"  {total} listings, {new} new")


def maybe_fetch(conn, cfg: dict, force: bool = False, log=print) -> None:
    last = db.get_meta(conn, "last_fetch")
    if force or not last or datetime.now() - datetime.fromisoformat(last) > timedelta(hours=3):
        fetch(conn, cfg, log)


def posting_state(conn, job: dict, log=print) -> str:
    """Ask for the posting: "open" (its form was read and is stored), "closed", or "unknown" when the site can't
    be read from here. A page that merely loads counts as unknown: many still load after the job is gone."""
    try:
        form = forms.check_open(job)
    except forms.PostingClosed:
        log(f"  - closed: {job['company']} - {job['title']}")
        return "closed"
    except (net.HttpError, ValueError, KeyError, TypeError) as exc:
        log(f"  ? couldn't read {job['company']}'s form ({exc}); will read it in the browser")
        return "unknown"
    if form is None:
        return "unknown"
    db.save_form(conn, job["id"], form.ats, form.description, [f.to_dict() for f in form.fields], form.apply_url)
    if unplaced(job) and form.locations:  # Workday lists multi-city jobs as "2 Locations"; the posting has the cities
        job["locations"] = form.locations
        db.set_locations(conn, job["id"], form.locations)
    return "open"


def still_open(conn, job: dict, log=print) -> bool:
    """Confirm the posting is live; store its form when the ATS is readable."""
    return posting_state(conn, job, log) != "closed"


def _is_posting(form: dict | None, job: dict) -> bool:
    """Whether a stored form's text is the posting: not the menus of a page that loads it with JavaScript."""
    return bool(form) and (form["ats"] != "page" or job["ats"] in forms.READERS
                           or forms.looks_like_posting(form.get("description") or ""))


def description_for(conn, job: dict) -> str:
    """Posting text for fit checks: from the ATS API if we have it, else the page itself; '' if neither has it.
    Page text saved earlier that isn't a posting (menus of a page that loads it with JavaScript) is read again."""
    form = db.get_form(conn, job["id"])
    desc = (form or {}).get("description") or ""
    if _is_posting(form, job):
        return desc
    text = forms.page_description(job["url"])
    if text or not form or len(desc) > forms.MAX_PAGE_TEXT:  # a whole careers page isn't kept as this job's text
        db.save_form(conn, job["id"], "page", text, [], "")  # 'page' = description only, questions read live
    return text


def text_on_file(conn, job: dict) -> str:
    """The posting's text as already stored, without reading anything again: the form's description when that
    is the posting, else what a lookup found for it (research.py); '' if neither."""
    form = db.get_form(conn, job["id"])
    if _is_posting(form, job) and form.get("description"):
        return form["description"]
    return (research.cached(conn, job["id"]) or {}).get("text") or ""


GOOD = ("good", "strong")


def verdict_of(screened: dict | None, coverage: float | None) -> str:
    """How good a fit: Claude's verdict when it screened the posting, else from the share of its skills you have."""
    if screened and screened.get("fit") is not None:
        return screened["verdict"]
    return "unknown" if coverage is None else "strong" if coverage >= 0.75 else "good" if coverage >= 0.5 else "stretch"


@dataclass
class Scored:
    job: dict
    stage1: picker.Verdict
    fit: fit.FitResult
    description: str
    screen: dict | None = None
    screen_points: int = 0
    source: str = "posting"   # where the text came from: posting | research | research-unverified (see research.py)
    source_url: str = ""

    @property
    def total(self) -> int:
        return self.stage1.score + self.fit.score + self.screen_points

    @property
    def verdict(self) -> str:
        return verdict_of(self.screen, self.fit.coverage)

    def key(self):
        return (-self.total, -(self.job["date_posted"] or 0), self.job["company"].casefold(), self.job["id"])


def in_canada(job: dict) -> bool:
    """Any Canadian location (incl. 'Remote in Canada') counts: you could take it without a visa."""
    return any(is_canadian(x) for x in job.get("locations") or [])


def _exclude(excluded: list, job: dict, reason: str, quote: str = "") -> None:
    excluded.append({"id": job["id"], "company": job["company"], "title": job["title"], "reason": reason, "quote": quote})


_TERMISH = re.compile(r"\b(summer|fall|autumn|winter|spring|20\d\d|\d+[ -]?months?|\d+[ -]?mos?)\b", re.I)
_BRACKETED = re.compile(r"\(([^)]*)\)|\[([^\]]*)\]")
# Bracket text that only says when, how long or what kind of placement: "(Winter 2027, 8 months)", "(Co-op)".
_WHEN = re.compile(r"\b(?:summer|fall|autumn|winter|spring|(?:l')?[ée]t[ée]|hiver|automne|printemps|jan(?:uary)?|feb(?:ruary)?"
                   r"|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sept?(?:ember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?"
                   r"|20\d\d|\d+|months?|mos?|weeks?|co-?op|intern(?:ship)?s?|stagiaire|start|date|intake|term|contract"
                   r"|placement|on-?site|hybrid|remote|or|and|to)\b", re.I)


def company_key(name: str) -> str:
    """One canonical spelling (the shortest way of writing it) for counting a company once per list."""
    keys = company_keys(name)
    return min(keys, key=lambda k: (len(k), k)) if keys else ""


def same_job_key(company: str, title: str) -> str:
    """The same role posted twice (two career sites, two feeds, a repost): company + title without the term,
    year or length decorations ("Developer Intern (Summer 2027)" == "Developer Intern - 2027"). Brackets that
    name the team or the work stay: "Developer Intern (Payments)" is another role."""
    def bracket(m):
        text = m.group(1) or m.group(2) or ""
        return f" {text} " if re.search(r"[^\W_]", _WHEN.sub("", text)) else " "
    t = _TERMISH.sub(" ", _BRACKETED.sub(bracket, title or ""))
    return f"{company_key(company)}|{re.sub(r'[^a-z0-9]+', ' ', t.lower()).strip()}"


def unplaced(job: dict) -> bool:
    """No location to go by: none listed, or Workday's "2 Locations" (the posting itself names the cities)."""
    return not job.get("locations") or all(re.fullmatch(r"\d+ locations?", l.strip(), re.I) for l in job["locations"])


def places(job: dict) -> list[frozenset[str]]:
    """Each town the posting names (see rules.towns); empty when it could be anywhere."""
    return [t for loc in job.get("locations") or [] for part in re.split(r"[;|]", loc) if (t := towns(part))]


def is_repeat(job: dict, seen_jobs: dict[str, list]) -> bool:
    """The same role as one in `seen_jobs`: same company and title, and a town in common. A posting that names
    no town could be any of them, so it counts as the same."""
    mine = places(job)
    return any(not mine or not theirs or any(a <= b or b <= a for a in mine for b in theirs)
               for theirs in seen_jobs.get(same_job_key(job["company"], job["title"]), ()))


def ruled_out(conn) -> dict[str, str]:
    """Postings that are ruled out now, with the reason: each one's last rule-out, unless it has been checked
    again since (see recheck)."""
    out: dict[str, str] = {}
    for r in conn.execute("SELECT job_id, kind, detail FROM events WHERE kind IN ('ruled_out', 'rechecked') ORDER BY id"):
        if r["kind"] == "rechecked":
            out.pop(r["job_id"], None)
        else:
            out[r["job_id"]] = (json.loads(r["detail"] or "{}") or {}).get("reason") or ""
    return out


def ever_listed(conn) -> set[str]:
    """Postings you've had on a list, whatever came of them."""
    return db.tracked_ids(conn) | {r[0] for r in conn.execute(
        "SELECT DISTINCT job_id FROM events WHERE kind IN ('picked', 'carried', 'added', 'released')")}


def already_seen(conn) -> tuple[set[str], dict[str, list]]:
    """Postings you've had (any list, any outcome) or that are ruled out, and those roles by same-job key with the
    towns of each posting, so the same role under another link isn't read, screened or offered again."""
    ids = ever_listed(conn) | set(ruled_out(conn))
    keys: dict[str, list] = {}
    for job_id in sorted(ids):
        if job := db.get_listing(conn, job_id):
            keys.setdefault(same_job_key(job["company"], job["title"]), []).append(places(job))
    return ids, keys


def recent_companies(conn, today: date, days: int) -> set[str]:
    """Every way of writing the companies you've had in the last `days` days (see company_keys)."""
    since = (today - timedelta(days=days)).isoformat()
    rows = conn.execute("""SELECT DISTINCT l.company FROM batches b JOIN listings l ON l.id = b.job_id
                           WHERE b.date >= ? AND b.date < ?""", (since, today.isoformat())).fetchall()
    return set().union(*(company_keys(r[0]) for r in rows)) if rows else set()


GONE_DAYS = 2         # a posting its feed has stopped listing counts as closed after this long, where the site can't be asked
CHECK_HOURS = 6       # how long an answer to "is it still open?" is good for, unless a run is told to ask again
CHECK_SECONDS = 480   # the most time one run spends asking
SLOW_BOARDS = {"myworkdayjobs.com": 1.0}   # seconds to leave between two questions to a board that answers
                                            # "429 Too Many Requests" to a quick run of them (seen 2026-11-15)


def close_dead(conn, today: date, force: bool = False, log=print) -> int:
    """Take postings that have closed off your list. Each waiting job is asked for; where the site can't be
    asked, a posting its feed stopped listing GONE_DAYS ago counts as closed (a single day could be the feed's
    slip). The ones the feeds dropped are asked first, then the rest from the top of the list."""
    last = db.get_meta(conn, "queue_checked")
    if not force and last and datetime.now() - datetime.fromisoformat(last) < timedelta(hours=CHECK_HOURS):
        return 0
    started, closed, asked = time.monotonic(), 0, {}
    conn.execute("DELETE FROM meta WHERE key LIKE 'gone:%' AND substr(key, 6) NOT IN "
                 "(SELECT job_id FROM applications WHERE status = 'pending')")  # marks of jobs that have left the list
    jobs = [j for r in db.queue(conn) if (j := db.get_listing(conn, r["job_id"]))]
    for job in sorted(jobs, key=lambda j: j["active"]):  # stable: unlisted ones first, each group in list order
        if time.monotonic() - started > CHECK_SECONDS:
            log(f"  ! stopped asking after {CHECK_SECONDS // 60} min; the rest are asked on the next run")
            break
        board = next((b for b in SLOW_BOARDS if b in job["url"]), None)
        if board and (wait := asked.get(board, 0) + SLOW_BOARDS[board] - time.monotonic()) > 0:
            time.sleep(wait)
        state, gone = posting_state(conn, job, log), f"gone:{job['id']}"
        asked[board] = time.monotonic()
        if state == "closed":
            db.set_status(conn, job["id"], "closed", "posting closed")
        elif state == "open" or job["active"]:
            if db.get_meta(conn, gone):
                db.set_meta(conn, gone, None)
            continue
        else:  # unlisted and no way to ask. Since when: the day its feed last carried it, or the day this was first seen
            since = min(db.get_meta(conn, gone) or today.isoformat(), (job.get("last_seen") or "")[:10] or today.isoformat())
            if (today - date.fromisoformat(since)).days < GONE_DAYS:
                db.set_meta(conn, gone, since)
                continue
            log(f"  - no longer listed: {job['company']} - {job['title']}")
            db.set_status(conn, job["id"], "closed", "no longer listed")
        db.set_meta(conn, gone, None)
        closed += 1
    else:
        db.set_meta(conn, "queue_checked", datetime.now().isoformat(timespec="seconds"))
    return closed


def screen_waiting(conn, cfg: dict, profile: Profile, log=print) -> int:
    """Give the Claude screen to waiting jobs that never had one (picked on a day the screens ran out, or added
    by you) and whose text is on file. Without it they'd be ranked as if they didn't fit at all, under every
    job that was screened. At most `screen.top` a run; the result is kept, so each job costs one screen."""
    scfg = cfg.get("screen", {})
    background = drafts.background(profile) if drafts.has_material(profile) else ""
    if not (scfg.get("enabled", True) and background and llm.backend(cfg["drafts"]) != "none"):
        return 0
    items = []
    for row in db.queue(conn):
        job = db.get_listing(conn, row["job_id"])
        if not job or (db.get_pick(conn, job["id"]) or {}).get("screen") or db.latest_screen(conn, job["id"]):
            continue
        if text := text_on_file(conn, job):
            items.append((job, text))
    items = items[:int(scfg.get("top", 12))]
    if items:
        log(f"  screening {len(items)} waiting job(s) that never had a screen...")
        screen.screen_many(cfg, profile, background, items, log)
    return len(items)


def rank_queue(conn, cfg: dict, profile: Profile, today: date, log=print) -> list[dict]:
    """Score every job waiting on your list as of `today` and store the order, best first. The points are the ones
    a new posting is picked by: what the feed says (picker.points), the fit to your resume (fit.evaluate, read
    again from the stored text) and the Claude screen it was given. Worked out for today, so a posting loses its
    points for being new as it waits and gains some in the week before its deadline. One you added yourself comes
    first. One whose application deadline has passed is closed, unless you added it yourself.
    Returns the list: {job, score, added, detail}."""
    background = drafts.background(profile) if drafts.has_material(profile) else ""
    cand = fit.candidate(profile, background)
    weight = int(cfg.get("screen", {}).get("weight", 40))
    ranked = []
    for row in db.queue(conn):
        job = db.get_listing(conn, row["job_id"])
        if job is None:
            continue
        pick = db.get_pick(conn, job["id"]) or {}
        added = row["how"] == "added"
        stage1, reasons = picker.points(job, cfg, today)
        text = text_on_file(conn, job)
        if text or not pick.get("fit"):
            result = fit.evaluate(job, text, cand, cfg, today)
            late = next((b["reason"] for b in result.blockers if b["reason"].startswith("application deadline")), None)
            if late and not added:
                log(f"  - {late}: {job['company']} - {job['title']}")
                db.set_status(conn, job["id"], "closed", late)
                continue
            fitted = result.to_dict()
        else:
            fitted = pick["fit"]  # nothing stored to read again: the fit as it was when picked
        screened = pick.get("screen") or db.latest_screen(conn, job["id"])
        source = pick.get("source") or {"kind": "posting", "url": ""}
        screen_points = 0  # also for a job Claude found a hard rule against after it was on your list: yours to skip
        if screened and screened.get("fit") is not None and not screened.get("blockers"):
            trust = 0.5 if source.get("kind") == "research-unverified" else 1
            screen_points = round(weight * screened["fit"] / 100 * trust)
        total = stage1 + fitted["score"] + screen_points
        ranked.append({"job": job, "score": total, "added": added, "detail": {
            "stage1": reasons, "fit": fitted, "screen": screened, "source": source,
            "verdict": verdict_of(screened, fitted.get("coverage")), "reach": bool(pick.get("reach")),
            "screen_points": screen_points}})
    ranked.sort(key=lambda r: (not r["added"], -r["score"], -(r["job"]["date_posted"] or 0),
                               r["job"]["company"].casefold(), r["job"]["id"]))
    db.set_queue(conn, [(r["job"]["id"], r["score"], r["detail"]) for r in ranked])
    return ranked


def build_queue(conn, cfg: dict, profile: Profile, today: date, extra: int = 0, recheck_open: bool = False,
                log=print) -> None:
    """Bring your list up to date. Nothing leaves it because a day went by: a posting stays until you apply or
    skip, or until it closes. So: take off what has closed, rank what is waiting as of today, let new postings
    in (pick_new), and rank again with them. `extra` asks for that many more postings whatever the list holds."""
    closed = close_dead(conn, today, force=recheck_open, log=log)
    screen_waiting(conn, cfg, profile, log)
    waiting = rank_queue(conn, cfg, profile, today, log)
    log(f"  {len(waiting)} waiting on your list" + (f", {closed} closed and taken off" if closed else ""))
    had = db.picked_on(conn, today.isoformat())
    want = extra or max(0, int(cfg["daily_count"]) - len(had))
    if want and pick_new(conn, cfg, profile, today, want, waiting, had, asked_for=bool(extra), log=log):
        rank_queue(conn, cfg, profile, today, log)


def pick_new(conn, cfg: dict, profile: Profile, today: date, want: int, waiting: list[dict], had: list[str],
             asked_for: bool = False, log=print) -> list[str]:
    """Put up to `want` new postings on your list: the day's best that pass every rule. Once `queue_size` jobs
    are waiting, a new one also has to earn its place by outranking the last of the best `queue_size`. That way
    a strong new posting always gets in, and the days you don't apply don't bury the list under weaker ones (the
    ones passed over stay in the running for another day). Postings you asked for (`asked_for`) skip that test.
    `waiting` is the ranked list, `had` the postings already picked today."""
    key = today.isoformat()
    per_company = Counter(company_key(w["job"]["company"]) for w in waiting)
    limit = int(cfg["max_per_company"])
    chosen: list[str] = []
    seen_ids, seen_jobs = already_seen(conn)
    cooldown = recent_companies(conn, today, int(cfg.get("company_cooldown_days", 7)))
    room = int(cfg.get("queue_size", 30))
    scores = sorted(w["score"] for w in waiting)

    def bar() -> int | None:
        """The score to beat: that of the last place among the best `queue_size`, once that many are waiting."""
        return None if asked_for or len(scores) < room else scores[-room]

    def cooling(job: dict) -> bool:
        return bool(company_keys(job["company"]) & cooldown)

    # Postings outside Canada can take only so many of the day's picks, so they get the same share of the
    # shortlist and of the new screens. Otherwise both fill with postings the pick step has to pass over.
    max_abroad = cfg.get("max_outside_canada_per_day")
    abroad_used = sum(1 for job_id in had if not in_canada(db.get_listing(conn, job_id) or {}))

    def abroad_share(n: int) -> int:
        if max_abroad is None:
            return n
        return min(n, math.ceil(n * max(0, int(max_abroad) - abroad_used) / max(1, want)))

    fcfg, scfg = cfg.get("fit", {}), cfg.get("screen", {})
    background = drafts.background(profile) if drafts.has_material(profile) else ""
    cand = fit.candidate(profile, background)
    excluded: list[dict] = []

    # Stage 1: metadata ranking -> a shortlist of postings that are still open. Companies you've had lately
    # go last, as in the pick step: they only come back when there aren't enough others.
    shortlist, checked = [], 0
    size = int(fcfg.get("shortlist", 40))
    dupes, away, away_max = 0, 0, abroad_share(size)
    shortlisted = Counter()  # a company with a dozen openings gets a pick plus a spare, not a quarter of the list
    ranked = sorted(picker.rank(db.active_listings(conn), cfg, today, exclude_ids=seen_ids), key=lambda r: cooling(r[0]))
    for job, verdict in ranked:
        if len(shortlist) >= size or checked >= size * 2:
            break
        company = company_key(job["company"])
        if per_company[company] >= limit or shortlisted[company] >= 2 * limit:
            continue
        if is_repeat(job, seen_jobs):
            dupes += 1  # a role you've had, that was ruled out or that is already shortlisted, under another link
            continue
        if away >= away_max and not unplaced(job) and not in_canada(job):
            continue
        checked += 1
        if not still_open(conn, job, log):
            db.deactivate(conn, job["id"])
            continue
        if not in_canada(job):  # asked again: reading the posting can fill in where it is
            if away >= away_max:
                continue
            away += 1
        shortlist.append((job, verdict))
        shortlisted[company] += 1
        seen_jobs.setdefault(same_job_key(job["company"], job["title"]), []).append(places(job))
    log(f"  stage 1: {len(shortlist)} open postings shortlisted, {away} outside Canada ({dupes} repeats skipped)")

    # Stage 2: deterministic fit + eligibility against your resume. Postings whose text can't be read are
    # looked up by Claude first (best-ranked first, a few a day), so they're judged like the rest.
    texts = {job["id"]: description_for(conn, job) for job, _ in shortlist}
    unread = [job for job, _ in shortlist if not texts[job["id"]]]
    found = {}
    if unread and cfg.get("research", {}).get("enabled", True) and llm.backend(cfg["drafts"]) == "claude-cli":
        found = research.research_many(conn, cfg, unread, log)
    scored: list[Scored] = []
    for job, verdict in shortlist:
        desc, source, source_url = texts[job["id"]], "posting", ""
        if not desc and (r := found.get(job["id"])):
            desc, source, source_url = r["text"], "research" if r["verified"] else "research-unverified", r["url"]
        result = fit.evaluate(job, desc, cand, cfg, today)
        if not result.eligible:
            b = result.blockers[0]
            _exclude(excluded, job, b["reason"], b["quote"])
            continue
        scored.append(Scored(job, verdict, result, desc, source=source, source_url=source_url))
    scored.sort(key=Scored.key)
    log(f"  stage 2: {len(scored)} eligible, {len(excluded)} ruled out")

    # Most applications arrive in a posting's first days, so an older one is only worth it as a good fit,
    # judged by the screen when there is one (an old posting not screened yet waits; it isn't ruled out).
    screening = bool(scfg.get("enabled", True) and background and llm.backend(cfg["drafts"]) != "none")
    stale_days = int(cfg["filters"].get("stale_after_days", 21))

    def too_old(s: Scored) -> bool:
        if picker.age_days(s.job, today) <= stale_days:
            return False
        judged = not screening or (s.screen and s.screen.get("fit") is not None)
        return not judged or s.verdict not in GOOD

    # Stage 3: grounded Claude screen of the best few. A posting screened on an earlier day keeps its result
    # for free, so `top` counts only the new ones.
    top = int(scfg.get("top", 12))
    weight, min_fit = int(scfg.get("weight", 40)), int(scfg.get("min_fit", 30))
    if screening and scored:
        # Companies you haven't had lately are screened first: a posting past stale_after_days can only be picked
        # with a screen, so spending the screens on companies in their cooldown brings those companies back.
        items, new, away, away_max = [], 0, 0, abroad_share(top)
        for s in sorted(scored, key=lambda s: (cooling(s.job), s.key())):
            if not s.description:
                continue
            if not screen.cached(conn, cfg, background, s.job, s.description):
                abroad = not in_canada(s.job)
                if new >= top or (abroad and away >= away_max):
                    continue
                if (b := bar()) is not None and s.total + weight <= b:
                    continue  # a perfect screen wouldn't get it onto the list today: it keeps for another day
                new, away = new + 1, away + abroad
            items.append((s.job, s.description))
        log(f"  stage 3: screening {new} with Claude ({len(items) - new} screened on an earlier day)...")
        results = screen.screen_many(cfg, profile, background, items, log)
        kept = []
        for s in scored:
            s.screen = results.get(s.job["id"])
            if s.screen:
                if s.screen["blockers"]:
                    b = s.screen["blockers"][0]
                    _exclude(excluded, s.job, f"Claude: {b['reason']}", b["quote"])
                    continue
                if s.screen["fit"] is not None:
                    if s.screen["fit"] < min_fit:
                        _exclude(excluded, s.job, f"long shot (verified fit {s.screen['fit']}/100)")
                        continue
                    if too_old(s):
                        _exclude(excluded, s.job, f"posted {picker.age_days(s.job, today)}d ago and only a {s.verdict} fit "
                                                  f"({s.screen['fit']}/100); after {stale_days} days only good fits are picked")
                        continue
                    # half weight when the text is Claude's own copy of a page JobApps couldn't read
                    trust = 0.5 if s.source == "research-unverified" else 1
                    s.screen_points = round(weight * s.screen["fit"] / 100 * trust)
            kept.append(s)
        scored = sorted(kept, key=Scored.key)

    # Pick: best total first, company cap, at most N stretch/reach roles, at most N outside Canada, and a place
    # earned on the list. Companies you've had in the last weeks only come back when there aren't enough others.
    reach_names = set().union(*(company_keys(n) for n in cfg.get("reach_companies") or []))
    max_reach, reach_used = int(cfg.get("max_reach_per_day", 1)), 0
    fresh = [s for s in scored if not cooling(s.job)]
    outranked = 0
    for s in fresh + [s for s in scored if s not in fresh]:
        if len(chosen) >= want:
            break
        company = company_key(s.job["company"])
        if per_company[company] >= limit or too_old(s):
            continue
        reach = bool(company_keys(s.job["company"]) & reach_names) or s.verdict in ("stretch", "long shot")
        if reach and reach_used >= max_reach:
            continue
        abroad = not in_canada(s.job)
        if abroad and max_abroad is not None and abroad_used >= int(max_abroad):
            continue
        if (b := bar()) is not None and s.total <= b:
            outranked += 1
            continue
        abroad_used += abroad
        reach_used += reach
        chosen.append(s.job["id"])
        per_company[company] += 1
        insort(scores, s.total)
        db.save_pick(conn, key, s.job["id"], s.total, {
            "stage1": s.stage1.reasons, "fit": s.fit.to_dict(), "screen": s.screen,
            "source": {"kind": s.source, "url": s.source_url},
            "verdict": s.verdict, "reach": reach, "screen_points": s.screen_points,
        })
    db.add_to_list(conn, key, chosen)
    previous = json.loads(db.get_meta(conn, f"excluded:{key}") or "[]")
    for e in excluded:
        db.log_event(conn, e["id"], "ruled_out", key, {"reason": e["reason"], "quote": e["quote"]})
    db.set_meta(conn, f"excluded:{key}", json.dumps(previous + excluded))
    if outranked:
        log(f"  {len(chosen)} new posting(s) joined your list; {outranked} more passed every rule but rank below "
            f"your best {room}, so they wait for another day")
    elif len(chosen) < want:
        log(f"  only {len(chosen)} new job(s) passed (wanted {want}); loosen config.yaml filters for more")
    else:
        log(f"  {len(chosen)} new posting(s) joined your list")
    return chosen


def recheck(conn, cfg: dict, profile: Profile, today: date, dry_run: bool = False) -> list[dict]:
    """Give postings ruled out on an earlier day another chance under today's rules. A ruled-out posting is never
    read again, so the ones a rule stopped stay hidden after that rule is loosened. This puts back those that were
    never on a list, are still open, and that neither the filters, the fit rules nor a screen already stored for
    them would stop today. Each gets a `rechecked` event (the rule-out stays in the record) and is then read and
    screened by the next daily run like any other posting. Returns them, with the reason each had been ruled out."""
    background = drafts.background(profile) if drafts.has_material(profile) else ""
    cand = fit.candidate(profile, background)
    had, back = ever_listed(conn), []
    for job_id, reason in ruled_out(conn).items():
        job = db.get_listing(conn, job_id)
        # a low verified fit or an old posting with a weak one is a measurement, not a rule that can have misfired
        if job_id in had or not job or not job["active"] or reason.startswith(("long shot", "posted ")):
            continue
        text = (db.get_form(conn, job_id) or {}).get("description") or ""
        if not text or not picker.evaluate(job, cfg, today).eligible or not fit.evaluate(job, text, cand, cfg, today).eligible:
            continue
        if (screen.cached(conn, cfg, background, job, text) or {}).get("blockers"):
            continue
        back.append({"id": job_id, "company": job["company"], "title": job["title"], "reason": reason})
        if not dry_run:
            db.log_event(conn, job_id, "rechecked", today.isoformat(), {"was": reason})
    conn.commit()
    return back


def prepare_drafts(conn, cfg: dict, profile: Profile, today: date, only: list[str] | None = None,
                   force: bool = False, log=print) -> None:
    """Draft the written answers for the jobs in `only`, or for the best `queue_size` on your list: the ones you
    can get to soon. A job further down gets its drafts when it moves up, or when you open its form (the
    extension asks for them there)."""
    learned = load_learned()
    rows = db.queue(conn)
    rows = [r for r in rows if r["job_id"] in only] if only else rows[:int(cfg.get("queue_size", 30))]
    items = []
    for row in rows:
        job, form = db.get_listing(conn, row["job_id"]), db.get_form(conn, row["job_id"])
        if not job or not form or not form["fields"]:
            continue
        resolver = Resolver(profile, job, learned, {})
        questions = [f for f in map(Field.from_dict, form["fields"]) if resolver.resolve(f).kind == "draft"]
        if questions:
            items.append((job, form["description"], questions))
    if not items:
        return
    dcfg = dict(cfg["drafts"])
    kind = llm.backend(dcfg)
    if kind != "none" and not drafts.has_material(profile):
        log("Skipping drafts: add your resume or fill in background.md first.")
        dcfg["backend"] = kind = "none"
    log("Writing prompts only (no drafting backend)." if kind == "none"
        else f"Drafting answers for {len(items)} job(s) with {kind} ({dcfg['model']})...")
    results = drafts.draft_many(dcfg, profile, items, today, force=force, log=log)
    for job, _, _ in items:
        r = results.get(job["id"], {})
        if r.get("status") == "drafted":
            log(f"  {job['company']}: {r['count']} answer(s)")
        elif r.get("status") == "error":
            log(f"  {job['company']}: failed - {r['error']}")


def run_daily(conn, cfg: dict, profile: Profile, today: date, refresh: bool = False, more: int = 0,
              draft: bool = True, fetch_listings: bool = True, log=print):
    if fetch_listings:
        maybe_fetch(conn, cfg, force=refresh, log=log)
        notes.refresh(cfg, force=refresh, today=today, log=log)
        try:  # the hackathons tab's list: a failure there mustn't cost the day's jobs
            hackathons.refresh(conn, cfg, today, force=refresh, log=log)
        except Exception as exc:  # noqa: BLE001
            log(f"  ! hackathons: {type(exc).__name__}: {exc}")
    key = today.isoformat()
    if db.get_meta(conn, f"discovered:{key}") is None:
        background = drafts.background(profile) if drafts.has_material(profile) else ""
        discover.run(conn, cfg, profile, fit.candidate(profile, background).skills, log)
        db.set_meta(conn, f"discovered:{key}", datetime.now().isoformat(timespec="seconds"))
    log("Updating your list...")
    build_queue(conn, cfg, profile, today, extra=more, recheck_open=refresh, log=log)
    if draft:
        prepare_drafts(conn, cfg, profile, today, log=log)
    db.set_meta(conn, "last_run", datetime.now().isoformat(timespec="seconds"))
    db.set_meta(conn, "queue_day", key)  # the day's update is done: the scheduler waits for tomorrow
    return report.build(conn, cfg, profile, today)
