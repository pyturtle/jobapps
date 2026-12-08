"""Dashboard, API and daily scheduler.

Listens on 127.0.0.1 only. Other devices reach it through `tailscale serve` (HTTPS, tailnet-only):
    tailscale serve --bg --https=8443 http://127.0.0.1:8765
Requests that arrive through Tailscale Funnel (the public internet) are always refused, requests
from tailnet users must come from an allowed login, and the Host header is checked so a web page
can't reach the API through DNS rebinding.
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import mimetypes
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import traceback
import zipfile
from collections import deque
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from jobapps import config, db, drafts, fit, hackathons, llm, notes, pipeline, plan, records, sources
from jobapps.config import ROOT, load_config, load_learned, load_profile, save_learned
from jobapps.forms import Field
from jobapps.rules import Resolver, authoritative, choose_option, display, is_consent, month_year, norm, qkey, rule_source

WEB = Path(__file__).with_name("web")
EXT = Path(__file__).with_name("extension")
FILLER_JS = Path(__file__).with_name("filler.js")

# Fields the dashboard's setup form edits (dotted key, label, kind).
SETUP_FIELDS = [
    ("name.first", "First name", "text"), ("name.last", "Last name", "text"), ("email", "Email", "text"),
    ("phone", "Phone", "text"), ("location", "Location (City, Province, Country)", "text"),
    ("links.linkedin", "LinkedIn URL", "text"), ("links.github", "GitHub URL", "text"), ("links.website", "Website", "text"),
    ("education.school", "School", "text"), ("education.major", "Major", "text"),
    ("education.start_month", "University start month", "month"), ("education.start_year", "University start year", "year"),
    ("education.graduation_month", "Graduation month", "month"), ("education.graduation_year", "Graduation year", "year"),
    ("education.year_of_study", "Year of study, each way forms say it (comma-separated)", "list"), ("education.gpa", "GPA (blank to skip)", "text"),
    ("citizenship", "Citizenship(s), comma-separated", "list"),
    ("work_authorization.canada", "Authorized to work in Canada?", "bool"),
    ("work_authorization.us", "Authorized to work in the US?", "bool"),
    ("needs_sponsorship.canada", "Need visa sponsorship in Canada?", "bool"),
    ("needs_sponsorship.us", "Need visa sponsorship in the US?", "bool"),
    ("preferences.term", "Terms you want (comma-separated)", "list"),
    ("preferences.locations", "Offices you'd pick when asked (comma-separated)", "list"),
]


# Profile fields an answer you type can fill directly (so every wording of the question gets it). Legal
# yes/no answers are not here: those are set deliberately in Setup.
PROFILE_TARGETS = {
    "address.line1", "address.line2", "address.postal_code", "address.city", "address.region", "address.country",
    "phone", "links.website", "links.twitter", "name.middle", "pronouns", "education.gpa", "education.minor",
    "preferences.referrer", "preferences.salary_expectation", "preferences.start_date", "preferences.end_date",
    "experience.current_company", "experience.current_title",
}
# What a typed answer must look like to be that profile value. A form that swapped the question under a box once saved
# a city as the postal code and "Yes" as address line 2; an answer that can't be the value isn't kept anywhere.
_PROFILE_SHAPE = {"address.postal_code": re.compile(r"(?=.*\d)[a-z0-9][a-z0-9 -]{2,9}", re.I),
                  "phone": re.compile(r"(?:\D*\d){7,}\D*")}
_YES_NO = re.compile(r"^(yes|no|y|n|true|false)$", re.I)


def _fits_profile(rule: str, answer) -> bool:
    if rule not in PROFILE_TARGETS or not isinstance(answer, str):
        return True
    value = answer.strip()
    shape = _PROFILE_SHAPE.get(rule)
    return not _YES_NO.match(value) and not (shape and not shape.fullmatch(value))


# Labels naming a field inside a block (one job, one school) rather than a question: remembered, the answer for that
# block would fill the same field of every other block ("Start Date Year" = when you started university).
_BLOCK_LABEL = re.compile(r"^((start|end|from|to)( date)?( month| year)?|(employer|company)( name)?|current (role|job|position)"
                          r"|(job )?title|description|responsibilities)$")
# Not questions: a checkbox's own value, a radio option's label, a widget's placeholder.
_NOT_A_QUESTION = re.compile(r"^(on|off|yes|no|true|false|custom|other|none|n/?a|select|select\.\.\.|choose|please select)$")


def _same_answer(a, b) -> bool:
    x, y = norm(display(a)), norm(display(b))
    digits = lambda s: re.sub(r"\D", "", s)
    return x == y or (len(digits(x)) >= 7 and digits(x) == digits(y))


def remember(label: str, answer, rule: str = "", kind: str = "", source: str = "you") -> str:
    """Store an answer you gave: into profile.yaml when it's one of PROFILE_TARGETS, else learned_answers.yaml.
    Returns where it went. Not stored (see rules.AUTHORITATIVE): the legal questions your profile answers or that
    depend on the job's country, consent, and someone else's details. Nor browser placeholders like "on", block
    fields like "Start Date Year", or an answer your profile already gives (the profile stays the one place to
    change it). `source` is the company whose form asked, or "you" from the dashboard."""
    if isinstance(answer, str) and answer.strip().lower() in ("on", "off"):
        return "not stored"
    if _BLOCK_LABEL.match(norm(label)) or _NOT_A_QUESTION.match(norm(label)) or _same_answer(answer, label):
        return "not stored"
    profile = load_profile()
    asked_by = {"company": "" if source == "you" else source}
    if authoritative(rule) or authoritative(rule_source(label, profile, asked_by)) or is_consent(label):
        return "not stored"
    known = Resolver(profile).resolve(Field(key="k", label=label, type=kind or "text"))
    if known.kind == "fill" and known.source not in ("learned", "custom_answers") and _same_answer(known.value, answer):
        return "not stored"
    if not _fits_profile(rule, answer):
        return "not stored"
    # Only a typed answer becomes a profile value; a picked option ("Below $60,000") belongs to that one question.
    if rule in PROFILE_TARGETS and kind in ("text", "combobox", "") and isinstance(answer, str) and answer.strip():
        try:
            config.update_profile({rule: answer.strip()})
            return f"profile: {rule}"
        except (KeyError, ValueError):
            pass  # not in this profile.yaml's layout: keep it as a learned answer instead
    if isinstance(answer, list) and len(answer) == 1:
        answer = answer[0]
    with config.WRITE_LOCK:
        by_key = {qkey(e["label"]): e for e in load_learned()}
        by_key[qkey(label)] = {"label": label, "answer": answer, "type": kind, "learned_from": source,
                               "date": date.today().isoformat()}
        save_learned(list(by_key.values()))
    return "learned"


def unanswered_items(fields: list[dict], actions: list[dict]) -> list[dict]:
    """Questions on a page that JobApps left for you and has no answer for, so you can answer them once. Not
    essays or uploads, not what is answered on each form and never remembered (consent, the legal questions in
    rules.AUTHORITATIVE, someone else's details), and not fields inside repeated blocks like "Work Experience 2"."""
    by_id = {f["id"]: f for f in fields}
    out = []
    for a in actions:
        f = by_id.get(a["id"]) or {}
        if a.get("state") not in ("missing", "manual") or a.get("op") or not a.get("label"):
            continue
        if f.get("type") in ("file", "textarea") or a.get("rule") in ("draft", "captcha") or f.get("section"):
            continue
        if authoritative(a.get("rule") or "") or is_consent(a["label"]):
            continue
        if _NOT_A_QUESTION.match(norm(a["label"])) or len(norm(a["label"])) < 3:
            continue
        if plan.has_value(f.get("value")):
            continue
        if f.get("type") == "select" and not f.get("options"):
            continue  # its options haven't loaded yet: the extension plans it again once they have
        out.append({"qkey": qkey(a["label"]), "label": a["label"], "type": f.get("type", ""), "options": f.get("options") or [],
                    "rule": a.get("rule") or "", "required": a.get("required")})
    return out


# --- background pipeline runner -------------------------------------------------

class Runner:
    def __init__(self):
        self.lock = threading.Lock()
        self.running = False
        self.lines: deque[str] = deque(maxlen=300)
        self.last_finished: str | None = None
        self.last_error: str | None = None
        self.task = ""

    def log(self, msg: str = "") -> None:
        line = f"{datetime.now().strftime('%H:%M:%S')} {msg}"
        self.lines.append(line)
        print(line, flush=True)

    def start(self, task: str, fn) -> bool:
        with self.lock:
            if self.running:
                return False
            self.running, self.task, self.last_error = True, task, None
        threading.Thread(target=self._wrap, args=(fn,), daemon=True).start()
        return True

    def _wrap(self, fn):
        conn = None
        try:  # opening the database is inside: if that fails, the runner must not stay "running" for good
            conn = db.connect()
            fn(conn, load_config(), load_profile())
        except Exception as exc:  # surfaced in the dashboard instead of killing the thread
            self.last_error = f"{type(exc).__name__}: {exc}"
            self.log(f"! {self.last_error}")
            traceback.print_exc()
        finally:
            if conn is not None:
                conn.close()
            self.last_finished = datetime.now().isoformat(timespec="seconds")
            self.running = False
            self.log(f"done: {self.task}")

    def state(self) -> dict:
        return {"running": self.running, "task": self.task, "lines": list(self.lines)[-60:],
                "last_finished": self.last_finished, "last_error": self.last_error}


RUNNER = Runner()


def run_daily(more: int = 0, refresh: bool = False, rebuild: bool = False, backup: bool = False):
    def job(conn, cfg, profile):
        today = date.today()
        if backup:
            try:
                db.backup(keep=7, files=(config.PROFILE_PATH, config.LEARNED_PATH, config.BACKGROUND_PATH))
            except (OSError, sqlite3.Error) as exc:  # a full disk shouldn't cost you the day's update as well
                RUNNER.log(f"! backup failed: {exc}")
        if rebuild:  # the day's share of new postings is picked again by the run below
            n = db.reset_new_picks(conn, today.isoformat())
            RUNNER.log(f"re-picking today's new postings ({n} you hadn't touched are taken back)")
        pipeline.run_daily(conn, cfg, profile, today, refresh=refresh, more=more, log=RUNNER.log)
    return job


SCHEDULE = {"last_attempt": None, "next_run": None}
RETRY_MINUTES = 60


def schedule_decision(now: datetime, at, updated: bool, last_attempt: datetime | None) -> tuple[bool, datetime]:
    """(run now?, when the next run will be). `updated`: today's update of your list is done. Pure, so it can be
    tested."""
    today_at = datetime.combine(now.date(), at)
    if updated:
        return False, today_at + timedelta(days=1)
    if now < today_at:
        return False, today_at
    if last_attempt is None or last_attempt.date() != now.date() or now - last_attempt >= timedelta(minutes=RETRY_MINUTES):
        return True, now + timedelta(minutes=RETRY_MINUTES)
    return False, last_attempt + timedelta(minutes=RETRY_MINUTES)


def scheduler():
    """Update your list at server.daily_at (or as soon as the PC is awake after that): new postings in, closed
    ones off, the rest ranked for the day. If a run fails, it tries again every hour until one gets through."""
    while True:
        try:
            at = datetime.strptime(str(load_config().get("server", {}).get("daily_at", "07:30")), "%H:%M").time()
            now = datetime.now()
            conn = db.connect()
            updated = db.get_meta(conn, "queue_day") == now.date().isoformat()
            conn.close()
            due, next_run = schedule_decision(now, at, updated, SCHEDULE["last_attempt"])
            if due and not RUNNER.running:
                SCHEDULE["last_attempt"] = now
                RUNNER.start("daily run", run_daily(backup=True))
            SCHEDULE["next_run"] = next_run.isoformat(timespec="minutes")
        except Exception:
            traceback.print_exc()
        time.sleep(60)


# --- tailscale ------------------------------------------------------------------

def tailscale_exe() -> str | None:
    default = r"C:\Program Files\Tailscale\tailscale.exe"
    return shutil.which("tailscale") or (default if Path(default).exists() else None)


def tailscale_info() -> dict:
    exe = tailscale_exe()
    if not exe:
        return {}
    try:
        out = subprocess.run([exe, "status", "--json"], capture_output=True, text=True, timeout=10,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        data = json.loads(out.stdout)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return {}
    me = data.get("Self") or {}
    user = (data.get("User") or {}).get(str(me.get("UserID")), {})
    return {"dns": (me.get("DNSName") or "").rstrip("."), "ips": me.get("TailscaleIPs") or [],
            "login": user.get("LoginName", ""), "host": me.get("HostName", "")}


# --- view models ----------------------------------------------------------------

def _question(key: str, label: str, required: bool, limit: str, a: dict | None) -> dict:
    a = a or {}
    return {"qkey": key, "label": label, "required": required, "limit": limit, "answer": db.answer_text(a),
            "edited": a.get("final_answer") is not None, "checks": a.get("checks")}


def _prompt_text(path: str) -> str | None:
    p = Path(path) if path else None
    return p.read_text(encoding="utf-8").split("# User prompt", 1)[-1].strip() if p and p.exists() else None


def job_view(conn, cfg, profile, learned, row: dict, today: date, full: bool = True) -> dict | None:
    """One job on your list for the dashboard. `row` is a db.queue() or db.finished_on() row. With full=False,
    only what its row in the list shows (marked `light`): a long list is sent that way past its first part,
    and the dashboard asks for the rest of a job when you open it (api_job)."""
    job = db.get_listing(conn, row["job_id"])
    if job is None:
        return None
    form = db.get_form(conn, job["id"])
    # why it ranks where it does today while it waits; the points it was picked with once it's done
    pick = (db.ranking(conn, job["id"]) if row["status"] == "pending" else None) or db.get_pick(conn, job["id"])
    readable = bool(form and form["ats"] != "page")
    posted = datetime.fromtimestamp(job["date_posted"]).date() if job["date_posted"] else None
    view = {
        "id": job["id"], "position": row["position"], "status": row["status"], "company": job["company"],
        "title": job["title"], "locations": job["locations"], "ats": job["ats"], "source": job["source"],
        "url": (form or {}).get("apply_url") or job["url"], "posting_url": job["url"],
        "age_days": (today - posted).days if posted else None, "first_assigned": row.get("first_assigned"),
        "new": row.get("first_assigned") == today.isoformat(), "how": row.get("how") or "picked", "readable": readable,
    }
    if not full:
        badge = pick and {"verdict": pick.get("verdict"), "score": pick.get("score"),
                          "screen": {"fit": pick["screen"].get("fit")} if pick.get("screen") else None,
                          "fit": {"coverage": (pick.get("fit") or {}).get("coverage")}}
        return {**view, "pick": badge, "light": True, "questions": [], "plan": [], "prompt": None}
    answers = db.answers_for(conn, job["id"])
    resolver = Resolver(profile, job, learned, db.current_answers(answers))
    questions, plan_rows = [], []
    for f in map(Field.from_dict, (form or {}).get("fields") or []):
        res = resolver.resolve(f)
        plan_rows.append({"label": f.label, "required": f.required, "kind": res.kind,
                          "value": display(res.value) if res.kind == "fill" else Path(str(res.value)).name if res.kind == "file" else "",
                          "note": res.note or res.source})
        if res.kind == "draft":
            questions.append(_question(qkey(f.label), f.label, f.required, drafts.length_limit(f), answers.get(qkey(f.label))))
    if not readable:  # answers the extension drafted on the live form (e.g. Workday) still show and can be redrafted
        for k, a in answers.items():
            if a.get("answer") or a.get("final_answer"):
                f = Field(key=k, label=a["question"] or k, type="textarea")
                questions.append(_question(k, f.label, False, drafts.length_limit(f), a))
    # The prompt behind the first drafts; a redrafted answer shows its own prompt under it.
    firsts = [a["prompt_file"] for a in answers.values() if a.get("prompt_file") and "-redraft-" not in a["prompt_file"]]
    prompt = _prompt_text(max(set(firsts), key=firsts.count)) if firsts else None
    for q in questions:
        pf = (answers.get(q["qkey"]) or {}).get("prompt_file") or ""
        q["prompt"] = _prompt_text(pf) if "-redraft-" in pf else None
    return {**view, "pick": pick, "questions": questions, "plan": plan_rows, "prompt": prompt}


HISTORY_KEYS = ("title", "company", "location", "start", "end", "description")


def setup_view(profile) -> dict:
    cfg = load_config()
    resume = profile.file("files.resume")
    background = drafts.background(profile) if drafts.has_material(profile) else ""
    cand = fit.candidate(profile, background)
    values = {}
    for key, _, kind in SETUP_FIELDS:
        v = profile.get(key)
        values[key] = ", ".join(map(str, v)) if kind == "list" and isinstance(v, list) else v
    return {
        "missing": profile.missing(), "fields": [{"key": k, "label": l, "kind": t} for k, l, t in SETUP_FIELDS],
        "values": values, "resume": {"name": resume.name, "size": resume.stat().st_size} if resume else None,
        "skills": sorted(cand.skills), "skills_list": profile.get("skills.list") or [],
        "writing_preferences": profile.get("writing_preferences") or [],
        "history": [{k: str(j.get(k) or "") for k in HISTORY_KEYS} for j in profile.get("experience.history") or []],
        "background": drafts.notes_text() if config.BACKGROUND_PATH.exists() else "",
        "background_raw": config.BACKGROUND_PATH.read_text(encoding="utf-8") if config.BACKGROUND_PATH.exists() else "",
        "notes_sources": [{"ref": s.ref, "kind": s.kind, "status": s.status} for s in notes.sources(cfg)],
        "backend": llm.backend(cfg["drafts"]), "model": cfg["drafts"]["model"],
        "daily_at": cfg.get("server", {}).get("daily_at", "07:30"),
        "health": health(),
    }


STARTED = datetime.now().isoformat(timespec="seconds")


def health() -> dict:
    """What the dashboard shows under Setup > System: is everything that runs unattended working?"""
    conn = db.connect()
    try:
        stats = json.loads(db.get_meta(conn, "source_stats") or "null") or {}
        last_fetch = db.get_meta(conn, "last_fetch")
        last_run = db.get_meta(conn, "last_run") or RUNNER.last_finished
    finally:
        conn.close()
    backups = sorted((config.DATA_DIR / "backups").glob("jobapps-*.db")) if (config.DATA_DIR / "backups").exists() else []
    llm_status = dict(llm.STATUS)
    llm_status["failing"] = bool(llm_status["last_error_at"]) and (llm_status["last_ok"] or "") < llm_status["last_error_at"]
    return {
        "server_started": STARTED, "next_run": SCHEDULE["next_run"], "last_run": last_run,
        "last_run_error": RUNNER.last_error, "last_fetch": last_fetch,
        "sources_ok": stats.get("all_ok"), "sources": len(stats.get("sources") or []),
        "claude": llm_status, "claude_cli": llm.claude_exe(),
        "latest_backup": backups[-1].name if backups else None, "backups": len(backups),
    }


def state(conn) -> dict:
    """Your list as it stands: the jobs waiting, best first, then the ones you finished today (so they can be
    undone). `updated` says whether today's update has run: before it, the order is yesterday's."""
    cfg, profile, learned, today = load_config(), load_profile(), load_learned(), date.today()
    key = today.isoformat()
    rows = db.queue(conn) + db.finished_on(conn, key)
    ahead = int(cfg.get("queue_size", 30))  # the part of the list sent in full; the rest as rows (see job_view)
    jobs = [j for r in rows if (j := job_view(conn, cfg, profile, learned, r, today,
                                               full=r["status"] != "pending" or r["position"] <= ahead))]
    secs = db.active_seconds(conn, [j["id"] for j in jobs])
    for j in jobs:
        j["seconds"] = secs.get(j["id"], 0)
    waiting = sum(1 for j in jobs if j["status"] == "pending")
    return {
        "date": key, "today": key, "updated": db.get_meta(conn, "queue_day") == key,
        "daily_count": int(cfg["daily_count"]), "queue_size": int(cfg.get("queue_size", 30)), "next_run": SCHEDULE["next_run"],
        "jobs": jobs, "waiting": waiting, "done": len(jobs) - waiting,
        "unanswered": len(db.unanswered(conn)),
        "excluded": json.loads(db.get_meta(conn, f"excluded:{key}") or "[]"),
        "totals": db.counts(conn),
        "last_fetch": db.get_meta(conn, "last_fetch"), "run": RUNNER.state(),
        "sources": json.loads(db.get_meta(conn, "source_stats") or "null"),
        "setup": {"missing": profile.missing(), "has_material": drafts.has_material(profile),
                  "backend": llm.backend(cfg["drafts"])},
        "claude_failing": llm.STATUS["last_error"] if (llm.STATUS["last_error_at"] or "") > (llm.STATUS["last_ok"] or "") else None,
    }


# --- extension support ------------------------------------------------------------

def match_job(conn, urls: list[str]) -> dict | None:
    """The posting a page belongs to. Your list first: one posting can be in the record twice (two feeds, or the
    career site and its ATS), and the copy on your list is the one you're applying to."""
    urls = [u for u in urls if u and u.startswith("http")]
    keys = set().union(*map(sources.posting_keys, urls)) if urls else set()
    for row in db.queue(conn) + db.finished_on(conn, date.today().isoformat()):
        form = db.get_form(conn, row["job_id"]) or {}
        job = db.get_listing(conn, row["job_id"])
        if job and keys & (sources.posting_keys(job["url"]) | sources.posting_keys(form.get("apply_url") or job["url"])):
            return job
    for url in urls:
        if job := db.get_listing(conn, sources.listing_id(url)):
            return job
    return None


_TITLE_NOISE = re.compile(r"^(candidate (home|profile)|submit application for|apply( now)?( for)?|application for)\s*[-:|]?\s*", re.I)


def site_name(url: str) -> str:
    """'careers.example.com' -> 'Example', 'campuscanada-acme.icims.com' -> 'Acme', 'apply.workable.com/botco/...'
    -> 'Botco': who a page you found yourself belongs to (its title is often a step name like "Candidate Home")."""
    p = urlparse(url)
    parts = p.netloc.lower().split(":")[0].removeprefix("www.").split(".")
    first = next(iter(s for s in p.path.split("/") if s), "")
    if sources.detect_ats(url) != "other" and len(parts) > 2:
        name = first if parts[0] in ("apply", "jobs", "boards", "job-boards", "careers") and first else parts[0]
    else:
        name = parts[-2] if len(parts) >= 2 else parts[0]
    name = re.sub(r"^(careers?|jobs?|apply|campus\w*)-|-(careers?|jobs?)$", "", name)
    return name.replace("-", " ").title()[:60]


class Drafting:
    """Answers the extension asked for, drafted in the background. Drafting often takes longer than a browser
    extension may wait for one reply, so the request returns at once and the extension asks how it went
    (GET /api/ext/draft/<job id>). Questions asked while a job is still drafting are drafted right after."""

    KEEP = 3600  # seconds a finished job's result is kept for the extension to read

    def __init__(self):
        self.lock = threading.Lock()
        self.jobs: dict[str, dict] = {}

    def start(self, job_id: str, work) -> str:
        """work(): drafts one batch and returns its status dict. Returns "running" or "queued"."""
        with self.lock:
            now = time.time()
            for k in [k for k, v in self.jobs.items() if v["state"] != "running" and now - v["at"] > self.KEEP]:
                del self.jobs[k]
            cur = self.jobs.get(job_id)
            if cur and cur["state"] == "running":
                cur["queue"].append(work)
                return "queued"
            self.jobs[job_id] = {"state": "running", "error": "", "at": now, "queue": [work]}
        threading.Thread(target=self._drain, args=(job_id,), daemon=True).start()
        return "running"

    def _drain(self, job_id: str) -> None:
        errors = []
        while True:
            with self.lock:
                cur = self.jobs[job_id]
                if not cur["queue"]:
                    cur.update(state="error" if errors else "done", error="; ".join(errors), at=time.time())
                    return
                work = cur["queue"].pop(0)
            try:
                result = work() or {}
                if result.get("status") == "error":
                    errors.append(result.get("error") or "drafting failed")
            except Exception as exc:  # noqa: BLE001 - reported to the extension, logged with the traceback
                RUNNER.log(f"  ! drafting for the extension failed: {exc}\n{traceback.format_exc()}")
                errors.append(str(exc) or exc.__class__.__name__)

    def state(self, job_id: str) -> dict:
        with self.lock:
            cur = self.jobs.get(job_id)
            return {"state": cur["state"], "error": cur["error"]} if cur else {"state": "idle", "error": ""}


DRAFTING = Drafting()

EXT_STATUSES = ("applied", "skipped", "closed", "pending")  # what the extension may set (anything else breaks records)


def _minutes(timed: tuple[int, bool]) -> dict:
    return {"minutes": round(timed[0] / 60, 1), "estimated": timed[1]}


def keep_record(conn, job: dict) -> None:
    """A page you found yourself becomes a posting in your record, so what happens on it shows on the dashboard."""
    if db.get_listing(conn, job["id"]) is None:
        db.upsert_listings(conn, [{**job, "terms": [], "category": "", "sponsorship": "", "degrees": [],
                                   "date_posted": 0, "active": True}], deactivate_missing=False)


def adhoc_job(url: str, title: str) -> dict:
    return {"id": sources.listing_id(url), "company": site_name(url) or "Unknown",
            "title": (_TITLE_NOISE.sub("", title or "") or "Application")[:120], "url": url, "locations": [],
            "source": "page", "ats": sources.detect_ats(url)}


def extension_build(origin: str) -> str:
    """A fingerprint of every extension file: when it changes, a copy kept in sync by mac-setup.sh updates."""
    digest = hashlib.sha256(origin.encode() + FILLER_JS.read_bytes())
    for f in sorted(EXT.rglob("*")):
        if f.is_file():
            digest.update(f.relative_to(EXT).as_posix().encode() + f.read_bytes())
    version = json.loads((EXT / "manifest.json").read_text(encoding="utf-8"))["version"]
    return f"{version} build {digest.hexdigest()[:8]}"


def keep_copy(job_id: str) -> None:
    """Postings are taken down when they close: keep the text of every one you applied to (in the background)."""
    def work():
        conn = db.connect()
        try:
            job, form = db.get_listing(conn, job_id), db.get_form(conn, job_id)
            if job and not (form and (form.get("description") or "").strip()):
                pipeline.description_for(conn, job)
        except Exception as exc:  # the posting may already be gone; the link and your answers are still kept
            RUNNER.log(f"  couldn't save a copy of the posting {job_id}: {exc}")
        finally:
            conn.close()
    threading.Thread(target=work, daemon=True).start()


def build_extension(server_url: str) -> bytes:
    origin = server_url.rstrip("/")
    manifest = json.loads((EXT / "manifest.json").read_text(encoding="utf-8"))
    manifest["host_permissions"] = [f"{origin}/*"] + manifest.get("host_permissions", [])
    manifest["version_name"] = extension_build(origin)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("jobapps-extension/manifest.json", json.dumps(manifest, indent=2))
        z.writestr("jobapps-extension/config.js", f"const JOBAPPS_SERVER = {json.dumps(origin)};\n")
        z.write(FILLER_JS, "jobapps-extension/filler.js")
        for f in sorted(EXT.rglob("*")):
            if f.is_file() and f.name != "manifest.json":
                z.write(f, f"jobapps-extension/{f.relative_to(EXT).as_posix()}")
    return buf.getvalue()


# --- HTTP -------------------------------------------------------------------------

class Refused(Exception):
    """A request that won't be acted on: the reply is this status and message."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class Server(ThreadingHTTPServer):
    """One server per port. Python's HTTP server asks to share its address, and on Windows that lets a second
    `ja serve` start on the same port and take some of the requests."""
    allow_reuse_address = sys.platform != "win32"

    def server_bind(self):
        if sys.platform == "win32":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


class Handler(BaseHTTPRequestHandler):
    server_version = "JobApps/1.0"
    allowed_hosts: set[str] = set()
    allowed_logins: set[str] = set()

    def log_message(self, fmt, *args):  # quiet access log
        pass

    # auth --------------------------------------------------------------------
    def _allowed(self) -> bool:
        if self.headers.get("Tailscale-Funnel-Request"):
            return False  # came in over the public internet
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]").lower()
        if host not in self.allowed_hosts:
            return False
        login = self.headers.get("Tailscale-User-Login")
        if login is not None:
            return login.lower() in self.allowed_logins  # an empty list lets no one in (see set_access)
        return self.client_address[0] in ("127.0.0.1", "::1")

    # helpers -----------------------------------------------------------------
    def _send(self, code: int, body: bytes, ctype: str, extra: dict | None = None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, data, code: int = 200):
        self._send(code, json.dumps(data, default=str).encode("utf-8"), "application/json; charset=utf-8")

    def _body(self) -> bytes:
        n = int(self.headers.get("Content-Length") or 0)
        if n > 20 * 1024 * 1024:
            raise Refused(413, "upload too large")
        return self.rfile.read(n) if n else b""

    def _jbody(self) -> dict:
        raw = self._body()
        if not raw:
            return {}
        # A form on any website can post plain text or form fields here; only the dashboard's own pages and the
        # extension can send this type without the browser asking the server first.
        if (self.headers.get("Content-Type") or "").split(";")[0].strip().lower() != "application/json":
            raise Refused(415, "send JSON as application/json")
        try:
            body = json.loads(raw)
        except ValueError:
            body = None
        if not isinstance(body, dict):
            raise Refused(400, "the body must be a JSON object")
        return body

    def _cross_site(self) -> bool:
        """A change requested by some other web page (CSRF): browsers send its Origin even when the page can't read
        the reply. Only the dashboard's own origin (the name and port this request came to) and the extension's
        are fine; no Origin is a script or curl."""
        origin = self.headers.get("Origin")
        if origin is None or origin.startswith("chrome-extension://"):
            return False
        return urlparse(origin).netloc.lower() != (self.headers.get("Host") or "").lower()

    def _route(self, method: str):
        if not self._allowed() or (method != "GET" and self._cross_site()):
            return self._send(403, b"forbidden", "text/plain")
        path = urlparse(self.path).path
        try:
            for m, pattern, fn in ROUTES:
                if m == method and (match := re.fullmatch(pattern, path)):
                    return fn(self, *match.groups())
            if method == "GET":
                return self._static(path)
            self._json({"error": "not found"}, 404)
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            return  # the browser went away (page reloaded, tab closed): nothing to answer
        except Refused as exc:
            self._json({"error": str(exc)}, exc.status)
        except Exception as exc:
            traceback.print_exc()
            try:
                self._json({"error": f"{type(exc).__name__}: {exc}"}, 500)
            except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
                pass

    def _static(self, path: str):
        name = "index.html" if path in ("/", "/index.html") else path.lstrip("/")
        file = (WEB / name).resolve()
        if WEB.resolve() not in file.parents or not file.is_file():
            return self._json({"error": "not found"}, 404)
        ctype = {".js": "text/javascript", ".webmanifest": "application/manifest+json", ".svg": "image/svg+xml"}.get(
            file.suffix, mimetypes.guess_type(file.name)[0] or "application/octet-stream")
        self._send(200, file.read_bytes(), f"{ctype}; charset=utf-8" if ctype.startswith(("text", "application/json")) else ctype,
                   {"Content-Security-Policy": "default-src 'self'; style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
                                               "font-src https://fonts.gstatic.com; img-src 'self' data:"} if file.suffix == ".html" else None)

    def do_GET(self):
        self._route("GET")

    def do_POST(self):
        self._route("POST")

    def do_PUT(self):
        self._route("PUT")

    # dashboard API -------------------------------------------------------------
    def api_state(self):
        conn = db.connect()
        try:
            self._json(state(conn))
        finally:
            conn.close()

    def api_job(self, job_id):
        """One job on your list in full: what the dashboard asks for when you open a job sent as a row only."""
        conn = db.connect()
        try:
            today = date.today()
            row = next((r for r in db.queue(conn) + db.finished_on(conn, today.isoformat()) if r["job_id"] == job_id), None)
            view = row and job_view(conn, load_config(), load_profile(), load_learned(), row, today)
            if not view:
                return self._json({"error": "that job isn't on your list any more"}, 404)
            self._json({**view, "seconds": db.active_seconds(conn, [job_id]).get(job_id, 0)})
        finally:
            conn.close()

    def api_run_state(self):
        self._json(RUNNER.state())

    def api_hackathons(self):
        conn = db.connect()
        try:
            self._json(hackathons.view(conn, load_config(), date.today()))
        finally:
            conn.close()

    def api_hackathons_refresh(self):
        """Read the hackathon sites now, rather than waiting for the morning's run."""
        def job(conn, cfg, profile):
            hackathons.refresh(conn, cfg, date.today(), force=True, log=RUNNER.log)
        started = RUNNER.start("look for hackathons", job)
        self._json({"started": started, "run": RUNNER.state()})

    def api_hackathon_status(self, hackathon_id):
        status = self._jbody().get("status")
        if status not in db.HACKATHON_STATUS:
            return self._json({"error": "status is applied, passed or empty"}, 400)
        conn = db.connect()
        try:
            found = db.set_hackathon_status(conn, hackathon_id, status)
        finally:
            conn.close()
        self._json({"ok": found}, 200 if found else 404)

    def api_run(self):
        body = self._jbody()
        started = RUNNER.start("re-pick today's new postings" if body.get("rebuild") else "more jobs" if body.get("more")
                               else "refresh" if body.get("refresh") else "update your list",
                               run_daily(more=int(body.get("more") or 0), refresh=bool(body.get("refresh")),
                                         rebuild=bool(body.get("rebuild"))))
        self._json({"started": started, "run": RUNNER.state()})

    def api_status(self, job_id):
        status = self._jbody().get("status")
        if status not in ("pending", "applied", "skipped"):
            return self._json({"error": "bad status"}, 400)
        conn = db.connect()
        try:
            db.set_status(conn, job_id, status)
        finally:
            conn.close()
        if status == "applied":
            keep_copy(job_id)
        self._json({"ok": True})

    def api_answer(self, job_id):
        """Your edit of a written answer. Emptying the box is an edit too: the draft doesn't come back."""
        body = self._jbody()
        key, text = body.get("qkey"), body.get("text")
        if not isinstance(key, str) or not isinstance(text, str):
            return self._json({"error": "qkey and text are required"}, 400)
        conn = db.connect()
        try:
            a = db.answers_for(conn, job_id).get(key)
            fields = (db.get_form(conn, job_id) or {}).get("fields") or []
            label = a["question"] if a else next((f["label"] for f in fields if qkey(f.get("label") or "") == key), None)
            if label is None:
                return self._json({"error": "that question isn't on this job any more"}, 404)
            db.save_final_answer(conn, job_id, key, text if text.strip() else "", label or "")
        finally:
            conn.close()
        self._json({"ok": True})

    def api_redraft(self, job_id):
        def job(conn, cfg, profile):
            db.clear_answers(conn, job_id)
            pipeline.prepare_drafts(conn, cfg, profile, date.today(), only=[job_id], force=True, log=RUNNER.log)
        self._json({"started": RUNNER.start("redraft", job)})

    def api_redraft_one(self, job_id):
        """Redraft one answer from the dashboard, with your instruction; optionally remember it for every draft."""
        body = self._jbody()
        key, instruction = body.get("qkey") or "", str(body.get("instruction") or "").strip()[:2000]
        if body.get("remember") and instruction:
            prefs = load_profile().get("writing_preferences") or []
            if instruction not in prefs:
                config.update_profile({"writing_preferences": [*prefs, instruction]})
        conn = db.connect()
        try:
            job, a = db.get_listing(conn, job_id), db.answers_for(conn, job_id).get(key)
            if not job or not a:
                return self._json({"error": "that answer isn't on this job any more"}, 404)
            form = db.get_form(conn, job_id) or {}
            f = next((x for x in map(Field.from_dict, form.get("fields") or []) if qkey(x.label) == key),
                     Field(key=key, label=a["question"] or key, type="textarea"))
            cfg = load_config()
            try:
                result = drafts.redraft_answer(conn, cfg["drafts"], load_profile(), job, form.get("description") or "", f,
                                               instruction, db.answer_text(a), date.today())
            except llm.LLMError as exc:
                return self._json({"error": f"Claude couldn't redraft it: {exc}"}, 502)
            self._json({"ok": True, **result})
        finally:
            conn.close()

    def api_opened(self, job_id):
        """You pressed Open application on the dashboard: the clock starts."""
        conn = db.connect()
        try:
            db.log_event(conn, job_id, "opened")
            self._json({"seconds": db.add_activity(conn, job_id)})
        finally:
            conn.close()

    def _filters(self) -> dict:
        q = {k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()}
        return {"q": q.get("q", "")[:200], "status": q.get("status", "all"), "region": q.get("region", "all"),
                "active": q.get("active", "all"), "sort": q.get("sort", "newest"),
                "page": max(1, int(q["page"])) if q.get("page", "").isdigit() else 1}

    def api_postings(self):
        conn = db.connect()
        try:
            self._json(records.postings(conn, **self._filters()))
        finally:
            conn.close()

    def api_postings_csv(self):
        conn = db.connect()
        try:
            f = self._filters()
            f.pop("page")
            body = records.postings_csv(conn, **f).encode("utf-8-sig")  # BOM so Excel/Numbers read the accents
        finally:
            conn.close()
        self._send(200, body, "text/csv; charset=utf-8",
                   {"Content-Disposition": f'attachment; filename="jobapps-postings-{date.today().isoformat()}.csv"'})

    def api_add(self, job_id):
        """Put any posting on your list, at the top (you chose it): check it's open, read its form, draft."""
        def job(conn, cfg, profile):
            listing = db.get_listing(conn, job_id)
            if listing is None:
                raise ValueError("no such posting")
            db.add_to_list(conn, date.today().isoformat(), [job_id], how="added")
            RUNNER.log(f"Added {listing['company']}: {listing['title']}")
            if not pipeline.still_open(conn, listing, RUNNER.log):
                db.set_status(conn, job_id, "closed", "posting closed")
                return
            pipeline.rank_queue(conn, cfg, profile, date.today(), RUNNER.log)
            pipeline.prepare_drafts(conn, cfg, profile, date.today(), only=[job_id], log=RUNNER.log)
        self._json({"started": RUNNER.start("add to your list", job)})

    def api_memory(self):
        """Questions waiting for your answer, and every answer JobApps remembers."""
        conn = db.connect()
        try:
            open_qs = [{**q, "to_profile": q["rule"] in PROFILE_TARGETS} for q in db.unanswered(conn)]
        finally:
            conn.close()
        learned = [{**e, "qkey": qkey(e["label"])} for e in load_learned()]
        self._json({"unanswered": open_qs, "learned": learned})

    def api_memory_answer(self):
        body = self._jbody()
        label, answer = str(body.get("label") or "").strip(), body.get("answer")
        if not label or answer in (None, "", []):
            return self._json({"error": "type an answer first"}, 400)
        where = remember(label, answer, body.get("rule") or "", body.get("type") or "", "you")
        conn = db.connect()
        try:
            db.answered(conn, [qkey(label)])
        finally:
            conn.close()
        self._json({"ok": True, "where": where})

    def api_memory_forget(self):
        key = self._jbody().get("qkey") or ""
        with config.WRITE_LOCK:
            save_learned([e for e in load_learned() if qkey(e["label"]) != key])
        self._json({"ok": True})

    def api_memory_dismiss(self):
        conn = db.connect()
        try:
            db.answered(conn, [self._jbody().get("qkey") or ""], dismiss=True)
        finally:
            conn.close()
        self._json({"ok": True})

    def api_stats(self):
        conn = db.connect()
        try:
            self._json(records.stats(conn))
        finally:
            conn.close()

    def api_history(self):
        conn = db.connect()
        try:
            self._json(db.history(conn, 200))
        finally:
            conn.close()

    def api_days(self):
        conn = db.connect()
        try:
            self._json(db.days(conn))
        finally:
            conn.close()

    def api_setup(self):
        self._json(setup_view(load_profile()))

    def api_setup_profile(self):
        updates = {}
        kinds = {k: t for k, _, t in SETUP_FIELDS}
        for key, value in self._jbody().items():
            if key not in kinds:
                continue
            kind = kinds[key]
            if kind == "bool":
                value = {"true": True, "false": False}.get(str(value).lower(), "TODO")
            elif kind == "list":
                value = [v.strip() for v in str(value or "").split(",") if v.strip()]
            elif kind == "year":
                value = int(value) if str(value).isdigit() else "TODO"
            else:
                value = str(value or "").strip() or ("TODO" if key in ("phone",) else "")
            updates[key] = value
        config.update_profile(updates)
        self._json({"ok": True, "setup": setup_view(load_profile())})

    def api_setup_experience(self):
        """Work history and the skills list, edited in Setup (typed into Workday's My Experience page)."""
        body = self._jbody()
        jobs = []
        for j in body.get("history") or []:
            job = {k: str(j.get(k) or "").strip() for k in HISTORY_KEYS}
            if not (job["title"] or job["company"]):
                continue
            for k in ("start", "end"):
                if job[k] and not (month_year(job[k]) or (k == "end" and job[k].lower() == "present")):
                    return self._json({"error": f"write dates like 'June 2026' ({job['title'] or job['company']}: {job[k]})"}, 400)
            jobs.append(job)
        skills = list(dict.fromkeys(s.strip() for s in body.get("skills") or [] if s.strip()))
        config.update_profile({"experience.history": jobs, "skills.list": skills})
        self._json({"ok": True, "setup": setup_view(load_profile())})

    def api_setup_preferences(self):
        prefs = [str(x).strip()[:2000] for x in self._jbody().get("items") or [] if str(x).strip()]
        config.update_profile({"writing_preferences": prefs})
        self._json({"ok": True, "setup": setup_view(load_profile())})

    def api_setup_background(self):
        text = self._body().decode("utf-8")
        config.atomic_write(config.BACKGROUND_PATH, text)
        self._json({"ok": True, "setup": setup_view(load_profile())})

    def api_setup_resume(self):
        data = self._body()
        if not data.startswith(b"%PDF"):
            return self._json({"error": "please upload a PDF"}, 400)
        try:  # read it before it replaces the resume you have
            drafts.pdf_text(io.BytesIO(data))
        except Exception:
            return self._json({"error": "that PDF can't be read (damaged or password-protected?); your resume is unchanged"}, 400)
        config.atomic_write(ROOT / "resume.pdf", data)
        if load_profile().get("files.resume") != "resume.pdf":
            config.update_profile({"files.resume": "resume.pdf"})
        profile = load_profile()
        # Today's new postings were picked without this resume: pick them again, and rank the list by it.
        repicking = RUNNER.start("re-pick with your resume", run_daily(rebuild=True))
        self._json({"ok": True, "setup": setup_view(profile), "repicking": repicking})

    def api_mac_setup(self):
        """The one-time Mac command that keeps the extension updated: curl -fsSL <server>/mac-setup.sh | bash"""
        host = self.headers.get("Host") or "127.0.0.1:8765"
        scheme = "http" if host.startswith(("127.0.0.1", "localhost")) else "https"
        script = (ROOT / "scripts" / "mac-setup.sh").read_text(encoding="utf-8").replace("__SERVER__", f"{scheme}://{host}")
        self._send(200, script.encode("utf-8"), "text/plain; charset=utf-8")

    def _origin(self) -> str:
        host = self.headers.get("Host") or "127.0.0.1:8765"
        return f"{'http' if host.startswith(('127.0.0.1', 'localhost')) else 'https'}://{host}"

    def api_extension_build(self):
        """What mac-setup.sh's sync asks first, so it only downloads the extension when it changed."""
        self._send(200, extension_build(self._origin()).encode(), "text/plain; charset=utf-8")

    def api_extension(self):
        body = build_extension(self._origin())
        self._send(200, body, "application/zip", {"Content-Disposition": 'attachment; filename="jobapps-extension.zip"'})

    # extension API -------------------------------------------------------------
    def _job_for(self, conn, body) -> dict:
        """The page's own posting if it is one we know; else the job this tab was working on (job_id: the
        application continues on another page, e.g. the ATS a career site hands you to, or Workday's candidate home
        after you submit); else a page you found yourself."""
        found = match_job(conn, [body.get("frame_url"), body.get("url")])
        hinted = db.get_listing(conn, body["job_id"]) if body.get("job_id") else None
        return found or hinted or adhoc_job(body.get("url") or "", body.get("title") or "")

    def api_ext_plan(self):
        body = self._jbody()
        conn = db.connect()
        try:
            job = self._job_for(conn, body)
            profile = load_profile()
            resolver = Resolver(profile, job, load_learned(), db.current_answers(db.answers_for(conn, job["id"])))
            fields = body.get("fields") or []
            in_batch = db.on_list(conn, job["id"], date.today().isoformat())  # the extension's name for "on your list"
            actions = plan.actions(resolver, fields)
            if fields:
                db.note_unanswered(conn, unanswered_items(fields, actions), job["company"], job["id"])
            self._json({
                "job": {"id": job["id"], "company": job["company"], "title": job["title"], "known": job.get("source") != "page",
                        "in_batch": in_batch, "seconds": db.active_seconds(conn, [job["id"]]).get(job["id"], 0)},
                "actions": actions,
                "sections": plan.sections(resolver),
                "needs_draft": [f["id"] for f in plan.needs_draft(resolver, fields)],
                "can_draft": llm.backend(load_config()["drafts"]) != "none" and drafts.has_material(profile),
            })
        finally:
            conn.close()

    def api_ext_choose(self):
        body = self._jbody()
        options = [o.strip() for o in body.get("options") or []]
        if body.get("exact"):  # skills: only the skill itself, never a longer one that contains it
            choice = next((c for c in map(lambda v: plan.choose_exact(v, options), body.get("candidates") or []) if c), None)
        else:
            choice = choose_option(body.get("candidates") or [], options)
        if choice is None and body.get("pick_first") and options:
            choice = options[0]
        self._json({"choice": choice, "index": options.index(choice) if choice is not None else -1})

    def api_ext_draft(self):
        """Starts drafting and answers at once (202); the extension then asks GET /api/ext/draft/<job id>."""
        body = self._jbody()
        conn = db.connect()
        try:
            job = self._job_for(conn, body)
            keep_record(conn, job)  # a page you found yourself: its drafts belong to a posting the dashboard shows
            form = db.get_form(conn, job["id"]) or {}
            description = form.get("description") or (body.get("page_text") or "")[:40000]
            if not form and description:  # keep the page text so a redraft from the dashboard has the same context
                db.save_form(conn, job["id"], "page", description, [], body.get("url") or "")
        finally:
            conn.close()
        raw = body.get("fields") or []
        fields = [plan.to_field(f) for f in raw]
        maxlengths = {qkey(f["label"]): f["maxlength"] for f in raw if f.get("maxlength")}

        def work():
            c = db.connect()
            try:
                return drafts.draft_job(c, load_config()["drafts"], load_profile(), job, description, fields, date.today(),
                                        maxlengths=maxlengths, log=RUNNER.log)
            finally:
                c.close()

        self._json({"state": DRAFTING.start(job["id"], work), "job_id": job["id"]}, 202)

    def api_ext_draft_state(self, job_id):
        self._json(DRAFTING.state(job_id))

    def api_ext_learn(self):
        body = self._jbody()
        entries = [e for e in body.get("entries") or [] if e.get("label") and e.get("answer") not in (None, "", [])]
        conn = db.connect()
        try:
            job = self._job_for(conn, body)
            for e in body.get("edited_drafts") or []:
                db.save_final_answer(conn, job["id"], qkey(e["label"]), str(e["answer"]).strip(), e["label"])
        finally:
            conn.close()
        where = [remember(e["label"], e["answer"], e.get("rule") or "", e.get("type", ""), job["company"]) for e in entries]
        if entries:
            conn = db.connect()
            try:
                db.answered(conn, [qkey(e["label"]) for e in entries])
            finally:
                conn.close()
        self._json({"ok": True, "saved": sum(w != "not stored" for w in where), "where": where})

    def api_ext_status(self):
        body = self._jbody()
        status = body.get("status", "applied")
        if status not in EXT_STATUSES:
            return self._json({"error": "bad status"}, 400)
        conn = db.connect()
        try:
            job = self._job_for(conn, body)
            keep_record(conn, job)
            db.set_status(conn, job["id"], status, url=body.get("form_url") or body.get("frame_url") or body.get("url"))
        finally:
            conn.close()
        if status == "applied":
            keep_copy(job["id"])
        self._json({"ok": True})

    def api_ext_activity(self):
        """The timer: the extension reports each 30 seconds you spend working on an application page."""
        body = self._jbody()
        conn = db.connect()
        try:
            job = self._job_for(conn, body)
            self._json({"seconds": db.add_activity(conn, job["id"])})
        finally:
            conn.close()

    def api_posting(self, job_id):
        """One posting's record: links, the saved copy of its text, and its timeline."""
        conn = db.connect()
        try:
            job, form = db.get_listing(conn, job_id), db.get_form(conn, job_id) or {}
            if job is None:
                return self._json({"error": "no such posting"}, 404)
            self._json({"id": job_id, "company": job["company"], "title": job["title"], "url": job["url"],
                        "locations": job["locations"], "description": form.get("description") or "",
                        "saved_at": (form.get("fetched_at") or "")[:16], "events": db.events_for(conn, job_id),
                        "answers": [{"question": a["question"], "answer": db.answer_text(a)}
                                    for a in db.answers_for(conn, job_id).values() if db.answer_text(a)],
                        **_minutes(db.application_seconds(conn, [job_id]).get(job_id, (0, False)))})
        finally:
            conn.close()

    def api_ext_file(self, key):
        profile = load_profile()
        path = profile.file(key) if key in ("files.resume", "files.cover_letter", "files.transcript") else None
        if not path:
            return self._json({"error": "no such file"}, 404)
        self._json({"name": path.name, "type": mimetypes.guess_type(path.name)[0] or "application/pdf",
                    "b64": base64.b64encode(path.read_bytes()).decode("ascii")})


ROUTES = [
    ("GET", r"/api/state", Handler.api_state),
    ("GET", r"/api/run", Handler.api_run_state),
    ("POST", r"/api/run", Handler.api_run),
    ("GET", r"/api/job/(\w+)", Handler.api_job),
    ("POST", r"/api/job/(\w+)/status", Handler.api_status),
    ("POST", r"/api/job/(\w+)/answer", Handler.api_answer),
    ("POST", r"/api/job/(\w+)/redraft", Handler.api_redraft),
    ("POST", r"/api/job/(\w+)/redraft-one", Handler.api_redraft_one),
    ("GET", r"/api/history", Handler.api_history),
    ("GET", r"/api/postings", Handler.api_postings),
    ("GET", r"/api/postings\.csv", Handler.api_postings_csv),
    ("POST", r"/api/postings/(\w+)/add", Handler.api_add),
    ("GET", r"/api/hackathons", Handler.api_hackathons),
    ("POST", r"/api/hackathons/refresh", Handler.api_hackathons_refresh),
    ("POST", r"/api/hackathon/(\w+)/status", Handler.api_hackathon_status),
    ("POST", r"/api/job/(\w+)/opened", Handler.api_opened),
    ("GET", r"/api/stats", Handler.api_stats),
    ("GET", r"/api/memory", Handler.api_memory),
    ("POST", r"/api/memory/answer", Handler.api_memory_answer),
    ("POST", r"/api/memory/forget", Handler.api_memory_forget),
    ("POST", r"/api/memory/dismiss", Handler.api_memory_dismiss),
    ("GET", r"/api/posting/(\w+)", Handler.api_posting),
    ("POST", r"/api/ext/activity", Handler.api_ext_activity),
    ("GET", r"/api/ext/draft/(\w+)", Handler.api_ext_draft_state),
    ("GET", r"/api/days", Handler.api_days),
    ("GET", r"/api/setup", Handler.api_setup),
    ("POST", r"/api/setup/profile", Handler.api_setup_profile),
    ("PUT", r"/api/setup/background", Handler.api_setup_background),
    ("PUT", r"/api/setup/experience", Handler.api_setup_experience),
    ("PUT", r"/api/setup/preferences", Handler.api_setup_preferences),
    ("PUT", r"/api/setup/resume", Handler.api_setup_resume),
    ("GET", r"/jobapps-extension\.zip", Handler.api_extension),
    ("GET", r"/mac-setup\.sh", Handler.api_mac_setup),
    ("GET", r"/jobapps-extension\.build", Handler.api_extension_build),
    ("POST", r"/api/ext/plan", Handler.api_ext_plan),
    ("POST", r"/api/ext/choose", Handler.api_ext_choose),
    ("POST", r"/api/ext/draft", Handler.api_ext_draft),
    ("POST", r"/api/ext/learn", Handler.api_ext_learn),
    ("POST", r"/api/ext/status", Handler.api_ext_status),
    ("GET", r"/api/ext/file/([\w.]+)", Handler.api_ext_file),
]


def set_access(cfg: dict, ts: dict) -> bool:
    """Who may reach the server: this PC's own names plus server.allowed_hosts, and the logins under
    server.allowed_logins or else the Tailscale account this PC is signed in to. False while Tailscale hasn't said
    who that is; until it does, no tailnet login is let in."""
    hosts = {"127.0.0.1", "localhost", "::1", *(h.lower() for h in cfg.get("allowed_hosts") or [])}
    if ts.get("dns"):
        hosts |= {ts["dns"].lower(), ts["dns"].split(".")[0].lower(), *ts["ips"]}
    logins = cfg.get("allowed_logins") or ([ts["login"]] if ts.get("login") else [])
    Handler.allowed_hosts, Handler.allowed_logins = hosts, {l.lower() for l in logins}
    return bool(ts.get("dns") and logins)


def announce(cfg: dict, ts: dict, port: int) -> None:
    https_port = cfg.get("tailscale_https_port", 8443)
    print(f"From your other devices: https://{ts['dns']}:{https_port}  (needs: tailscale serve --bg --https={https_port} "
          f"http://127.0.0.1:{port})", flush=True)
    print(f"Allowed tailnet logins: {', '.join(sorted(Handler.allowed_logins))}", flush=True)


def wait_for_tailscale(cfg: dict, port: int) -> None:
    """A server started at logon is often up before Tailscale is: keep asking until it says who this PC is."""
    while True:
        time.sleep(60)
        ts = tailscale_info()
        if set_access(cfg, ts):
            return announce(cfg, ts, port)


def serve(port: int | None = None) -> None:
    cfg = load_config().get("server", {})
    port = port or int(cfg.get("port", 8765))
    ts = tailscale_info()
    known = set_access(cfg, ts)
    try:
        httpd = Server(("127.0.0.1", port), Handler)
    except OSError as exc:
        raise SystemExit(f"Can't listen on 127.0.0.1:{port} ({exc}). Is JobApps already running?") from None
    threading.Thread(target=scheduler, daemon=True).start()
    print(f"JobApps dashboard on http://127.0.0.1:{port}", flush=True)
    if known:
        announce(cfg, ts, port)
    elif tailscale_exe():
        print("Tailscale hasn't said who this PC is: other devices are refused until it does (asking every minute)", flush=True)
        threading.Thread(target=wait_for_tailscale, args=(cfg, port), daemon=True).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
