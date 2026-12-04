"""Capability Resource Planning: Talent 360i with OAC (Optimize, Automate, Consolidate).

Demand meets verified supply before anyone is hired.

  project       a leader (or HR / admin) onboards a project: client, kind (temporary / urgent / ongoing),
                dates, department, scope in and out, priority, approval mode, project manager and SME
  AI consult    Agent 8 reads the project description and drafts the skills it needs, each justified by a
                verbatim quote (the job-description drafting, reused); the leader picks and edits
  demand line   N people x allocation % x dates, with required skills (minimum level, must-have or not)
                and capabilities (minimum 1-5 score on a framework competency)
  OAC funnel    requested FTE -> after Optimize -> after Automate -> Consolidated (confirmed internal
                assignments) -> what remains to Hire (last resort); the white paper's Figure 1, live
  capacity      each employee's line manager sets the share of their time that can be released to
                projects (default 20%); OAC pool members (cross-trained, cross-vertical) default to 100%
  match         rules rank people for a demand line, every factor shown: verified skill fit (assessed or
                manager-certified levels only; CV claims shown, never counted), capability scores, free
                capacity in the dates, performance band, OAC pool and own department first
  approval      per project: "release" (leader nominates, line manager releases, the employee is told and
                may raise a concern), "direct" (the leader assigns) or "accept" (line manager releases AND
                the employee accepts)
  upskilling    a confirmed person who was "ready with upskilling" gets their gap courses booked
  ledger        every step is an append-only event; the project exports as JSON for HR / ERP systems

No model decides anything here: the AI only drafts the skills; rules compute the match; people nominate,
release and accept.
"""
from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import date, datetime, timedelta, timezone

from domain import governance
from domain.governance import sanitise_text
from services import capability, capability_taxonomy, db, engagement, lifecycle_store as store, mobility, performance, tni

OWNER_ROLES = ("leader", "hr", "admin")           # create and run projects
KINDS = {"temporary": "Temporary project", "urgent": "Urgent requirement", "ongoing": "Ongoing / BAU"}
PRIORITIES = ("high", "medium", "low")
STATUSES = ("draft", "staffing", "active", "closed", "cancelled")
APPROVAL_MODES = {"release": "Leader nominates, line manager releases",
                  "direct": "Leader assigns directly",
                  "accept": "Line manager releases and the employee accepts"}
LIVE = ("nominated", "released", "confirmed")      # assignments that hold capacity
DEFAULT_RELEASABLE = 20
POOL_RELEASABLE = 100
COST_PER_HIRE = 5475                               # US$, SHRM 2025 non-executive (white paper [8]); configurable
WEIGHTS = {"skills": 0.5, "capabilities": 0.2, "capacity": 0.15, "performance": 0.15}
BAND_SCORE = {"Exceeding": 1.0, "On track": 0.8, "Not enough data": 0.6, "At risk": 0.4, "Off track": 0.2}
UPSKILL_WEEKS_LIMIT = 12

_READY: set[str] = set()
SCHEMA = (
    """CREATE TABLE IF NOT EXISTS rp_project (
        project_id TEXT PRIMARY KEY, name TEXT NOT NULL, client TEXT, kind TEXT NOT NULL, description TEXT,
        scope_in TEXT, scope_out TEXT, dept_id TEXT, tower TEXT, priority TEXT NOT NULL DEFAULT 'medium',
        start_date TEXT NOT NULL, end_date TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'staffing',
        approval_mode TEXT NOT NULL DEFAULT 'release', owner_id TEXT NOT NULL, pm_id TEXT, sme_id TEXT,
        oac_json TEXT, ai_json TEXT, created_by TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT)""",
    """CREATE TABLE IF NOT EXISTS rp_demand (
        demand_id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES rp_project(project_id), title TEXT NOT NULL,
        role_id TEXT, people INTEGER NOT NULL DEFAULT 1, allocation_pct INTEGER NOT NULL DEFAULT 100,
        start_date TEXT NOT NULL, end_date TEXT NOT NULL, skills_json TEXT NOT NULL DEFAULT '[]',
        caps_json TEXT NOT NULL DEFAULT '[]', notes TEXT, status TEXT NOT NULL DEFAULT 'open', created_at TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS rp_assignment (
        assignment_id TEXT PRIMARY KEY, project_id TEXT NOT NULL, demand_id TEXT NOT NULL, user_id TEXT NOT NULL,
        allocation_pct INTEGER NOT NULL, start_date TEXT NOT NULL, end_date TEXT NOT NULL, status TEXT NOT NULL,
        match_json TEXT, nominated_by TEXT, released_by TEXT, note TEXT, concern TEXT, upskill_booked INTEGER DEFAULT 0,
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS ix_rp_assignment_user ON rp_assignment(user_id, status)",
    """CREATE TABLE IF NOT EXISTS rp_capacity (
        user_id TEXT PRIMARY KEY, releasable_pct INTEGER NOT NULL, oac_pool INTEGER NOT NULL DEFAULT 0,
        home_vertical TEXT, note TEXT, set_by TEXT NOT NULL, updated_at TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS rp_event (
        event_id TEXT PRIMARY KEY, project_id TEXT, assignment_id TEXT, actor_id TEXT NOT NULL, action TEXT NOT NULL,
        detail_json TEXT, created_at TEXT NOT NULL)""",
)


class PlannerError(ValueError):
    pass


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:10].upper()}"


def conn() -> sqlite3.Connection:
    key = str(db.DB_PATH)
    c = db.get_conn()
    if key not in _READY:
        for statement in SCHEMA:
            c.execute(statement)
        c.commit()
        _READY.add(key)
    return c


def _rows(cursor) -> list[dict]:
    return [dict(r) for r in cursor.fetchall()]


def _event(c, actor: str, action: str, project_id: str | None = None, assignment_id: str | None = None, **detail) -> None:
    """The append-only ledger: every planning step, who did it and when."""
    c.execute("INSERT INTO rp_event (event_id, project_id, assignment_id, actor_id, action, detail_json, created_at) "
              "VALUES (?, ?, ?, ?, ?, ?, ?)", (_id("RPE"), project_id, assignment_id, actor, action, json.dumps(detail), _now()))


def _date(value, field: str) -> str:
    try:
        return date.fromisoformat(str(value)[:10]).isoformat()
    except ValueError:
        raise PlannerError(f"{field}: enter a date as YYYY-MM-DD.") from None


def _overlaps(a_start: str, a_end: str, b_start: str, b_end: str) -> bool:
    return a_start <= b_end and b_start <= a_end


# ---------------------------------------------------------------------------
# Projects
# ---------------------------------------------------------------------------

def can_own(user: dict) -> bool:
    return user["role"] in OWNER_ROLES


def can_run(project: dict, user: dict) -> bool:
    """Nominate and edit: the owner, the project manager, HR and admin, and any leader."""
    return user["role"] in OWNER_ROLES or user["id"] in (project["owner_id"], project.get("pm_id"))


def create_project(form: dict, user: dict) -> str:
    if not can_own(user):
        raise PermissionError("Access restricted")
    name = sanitise_text(form.get("name"), 120)
    if len(name) < 3:
        raise PlannerError("Give the project a name.")
    kind = form.get("kind") if form.get("kind") in KINDS else "temporary"
    start, end = _date(form.get("start_date"), "Start date"), _date(form.get("end_date"), "End date")
    if end < start:
        raise PlannerError("The end date is before the start date.")
    mode = form.get("approval_mode") if form.get("approval_mode") in APPROVAL_MODES else "release"
    try:
        requested = max(0.0, min(500.0, float(form.get("requested_fte") or 0)))
    except ValueError:
        raise PlannerError("Requested FTE must be a number, e.g. 2 or 1.5.") from None
    dept_id = sanitise_text(form.get("dept_id"), 40) or None
    tower = sanitise_text(form.get("tower"), 20) or None
    project_id = _id("PRJ")
    c = conn()
    try:
        c.execute("INSERT INTO rp_project (project_id, name, client, kind, description, scope_in, scope_out, dept_id, tower, "
                  "priority, start_date, end_date, status, approval_mode, owner_id, pm_id, sme_id, oac_json, created_by, "
                  "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'staffing', ?, ?, ?, ?, ?, ?, ?, ?)",
                  (project_id, name, sanitise_text(form.get("client"), 120), kind, sanitise_text(form.get("description"), 4000),
                   sanitise_text(form.get("scope_in"), 1500), sanitise_text(form.get("scope_out"), 1500), dept_id, tower,
                   form.get("priority") if form.get("priority") in PRIORITIES else "medium", start, end, mode, user["id"],
                   sanitise_text(form.get("pm_id"), 40) or None, sanitise_text(form.get("sme_id"), 40) or None,
                   json.dumps({"requested": requested}), user["id"], _now(), _now()))
        _event(c, user["id"], "project_created", project_id, name=name, kind=kind, requested_fte=requested, mode=mode)
        c.commit()
    finally:
        c.close()
    governance.record_audit(user["id"], user["role"], "rp_project_created", f"/rp/projects/{project_id}")
    return project_id


def get_project(project_id: str) -> dict | None:
    c = conn()
    try:
        row = c.execute("SELECT p.*, o.full_name AS owner_name, pm.full_name AS pm_name, s.full_name AS sme_name, "
                        "d.name AS dept_name FROM rp_project p LEFT JOIN users o ON o.user_id = p.owner_id "
                        "LEFT JOIN users pm ON pm.user_id = p.pm_id LEFT JOIN users s ON s.user_id = p.sme_id "
                        "LEFT JOIN departments d ON d.dept_id = p.dept_id WHERE p.project_id = ?",
                        (sanitise_text(project_id, 40),)).fetchone()
    except sqlite3.OperationalError:  # no departments table yet (a bare database)
        row = c.execute("SELECT * FROM rp_project WHERE project_id = ?", (sanitise_text(project_id, 40),)).fetchone()
    finally:
        c.close()
    if not row:
        return None
    p = dict(row)
    p["oac"] = json.loads(p.pop("oac_json") or "{}") or {}
    p["ai"] = json.loads(p.pop("ai_json") or "{}") or {}
    return p


def list_projects(statuses=None) -> list[dict]:
    c = conn()
    try:
        rows = _rows(c.execute("SELECT project_id FROM rp_project ORDER BY CASE status WHEN 'staffing' THEN 0 "
                               "WHEN 'active' THEN 1 WHEN 'draft' THEN 2 ELSE 3 END, start_date"))
    finally:
        c.close()
    out = [get_project(r["project_id"]) for r in rows]
    return [p for p in out if p and (not statuses or p["status"] in statuses)]


def update_project(project_id: str, form: dict, user: dict) -> None:
    project = _project(project_id)
    if not can_run(project, user):
        raise PermissionError("Access restricted")
    sets, detail = {}, {}
    if form.get("status") in STATUSES:
        sets["status"] = form["status"]
    if form.get("approval_mode") in APPROVAL_MODES:
        sets["approval_mode"] = form["approval_mode"]
    for key in ("pm_id", "sme_id"):
        if key in form:
            value = sanitise_text(form.get(key), 40) or None
            if value and not db.get_user(value):
                raise PlannerError("Choose someone from the list.")
            sets[key] = value
    oac = dict(project["oac"])
    for key in ("requested", "after_optimize", "after_automate"):
        if str(form.get(key) or "").strip():
            try:
                oac[key] = max(0.0, min(500.0, float(form[key])))
            except ValueError:
                raise PlannerError("FTE values must be numbers, e.g. 1.5.") from None
    for key in ("optimize_note", "automate_note"):
        if key in form:
            oac[key] = sanitise_text(form.get(key), 400)
    if oac != project["oac"]:
        sets["oac_json"] = json.dumps(oac)
        detail["oac"] = {k: oac.get(k) for k in ("requested", "after_optimize", "after_automate")}
    if not sets:
        return
    sets["updated_at"] = _now()
    c = conn()
    try:
        c.execute("UPDATE rp_project SET " + ", ".join(f"{k} = ?" for k in sets) + " WHERE project_id = ?",  # nosec B608 -- fixed keys
                  (*sets.values(), project["project_id"]))
        _event(c, user["id"], "project_updated", project["project_id"], **{k: v for k, v in sets.items() if k != "oac_json"}, **detail)
        c.commit()
    finally:
        c.close()
    for key, label in (("pm_id", "project manager"), ("sme_id", "SME")):
        if sets.get(key) and sets[key] != project.get(key):
            engagement.notify([sets[key]], "projects", f"You are the {label} for {project['name']}",
                              f"{user['name']} added you to the project team.", f"/rp/projects/{project['project_id']}")


def _project(project_id: str) -> dict:
    project = get_project(project_id)
    if not project:
        raise PlannerError("Unknown project.")
    return project


# ---------------------------------------------------------------------------
# AI consult: Agent 8 drafts the skills a project needs from its description
# ---------------------------------------------------------------------------

def ai_consult(project_id: str, user: dict) -> dict:
    """Reuses the job-description drafting: every skill the agent proposes must quote the project text;
    catalogue skills first. Stored on the project for the leader to pick from."""
    from services import jd_intake

    project = _project(project_id)
    if not can_run(project, user):
        raise PermissionError("Access restricted")
    text = "\n".join(t for t in (project["name"], project.get("client") or "", project.get("description") or "",
                                  "In scope: " + (project.get("scope_in") or ""), "Out of scope: " + (project.get("scope_out") or "")) if t)
    if len(text) < 60:
        raise PlannerError("Describe the project (what the work is, the processes and tools) so the AI has something to read.")
    fields, rows = jd_intake._draft({"jd_text": text, "basic_skills": [], "band_id": None, "tower": project.get("tower"),
                                     "role_name": project["name"]})
    caps: dict[str, int] = {}
    for r in rows:
        if r.get("comp_id"):
            caps[r["comp_id"]] = 3
    ai = {"generated_by": fields.get("generated_by"), "summary": fields.get("ai_summary") or fields.get("summary"),
          "skills": [{"skill": r["skill"], "level": r["target_level"], "must": bool(r["is_critical"] or r.get("must_have")),
                      "comp_id": r.get("comp_id"), "quote": r.get("jd_quote"), "rationale": r.get("rationale")} for r in rows],
          "capabilities": [{"comp_id": k, "min_score": v} for k, v in caps.items()], "at": _now()}
    c = conn()
    try:
        c.execute("UPDATE rp_project SET ai_json = ?, updated_at = ? WHERE project_id = ?", (json.dumps(ai), _now(), project_id))
        _event(c, user["id"], "ai_consulted", project_id, skills=len(ai["skills"]), generated_by=ai["generated_by"])
        c.commit()
    finally:
        c.close()
    return ai


# ---------------------------------------------------------------------------
# Demand lines
# ---------------------------------------------------------------------------

def _parse_skills(form: dict) -> list[dict]:
    """skill_<n>, level_<n>, must_<n> rows (blank names skipped)."""
    out, seen = [], set()
    for n in range(40):
        name = sanitise_text(form.get(f"skill_{n}"), 100)
        if not name or name.lower() in seen:
            continue
        seen.add(name.lower())
        raw = str(form.get(f"level_{n}") or "3")
        level = int(raw) if raw.isdigit() and 1 <= int(raw) <= 5 else 3
        out.append({"skill": name, "min_level": level, "must": bool(form.get(f"must_{n}")),
                    "comp_id": capability_taxonomy.comp_of(capability_taxonomy.classify(name))})
    return out


def _parse_caps(form: dict) -> list[dict]:
    out = []
    for cid, _ in capability_taxonomy.COMPETENCIES:
        raw = str(form.get(f"cap_{cid}") or "")
        if raw.isdigit() and 1 <= int(raw) <= 5:
            out.append({"comp_id": cid, "min_score": int(raw)})
    return out


def add_demand(project_id: str, form: dict, user: dict) -> str:
    project = _project(project_id)
    if not can_run(project, user):
        raise PermissionError("Access restricted")
    title = sanitise_text(form.get("title"), 120)
    if len(title) < 2:
        raise PlannerError("Name the role needed on the project (e.g. 'Retail data analyst').")
    try:
        people = max(1, min(200, int(form.get("people") or 1)))
        alloc = max(5, min(100, int(form.get("allocation_pct") or 100)))
    except ValueError:
        raise PlannerError("People and allocation must be whole numbers.") from None
    start = _date(form.get("start_date") or project["start_date"], "Start date")
    end = _date(form.get("end_date") or project["end_date"], "End date")
    if end < start:
        raise PlannerError("The end date is before the start date.")
    skills = _parse_skills(form)
    if not skills:
        raise PlannerError("Add at least one skill the role needs (or use the AI consult to draft them).")
    demand_id = _id("DEM")
    c = conn()
    try:
        c.execute("INSERT INTO rp_demand (demand_id, project_id, title, role_id, people, allocation_pct, start_date, end_date, "
                  "skills_json, caps_json, notes, status, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?)",
                  (demand_id, project["project_id"], title, sanitise_text(form.get("role_id"), 40) or None, people, alloc, start, end,
                   json.dumps(skills), json.dumps(_parse_caps(form)), sanitise_text(form.get("notes"), 600), _now()))
        _event(c, user["id"], "demand_added", project["project_id"], demand_id=demand_id, title=title, people=people,
               allocation_pct=alloc, skills=len(skills))
        c.commit()
    finally:
        c.close()
    return demand_id


def demands(project_id: str) -> list[dict]:
    c = conn()
    try:
        rows = _rows(c.execute("SELECT * FROM rp_demand WHERE project_id = ? AND status != 'cancelled' ORDER BY created_at",
                               (project_id,)))
    finally:
        c.close()
    for r in rows:
        r["skills"] = json.loads(r.pop("skills_json") or "[]")
        r["caps"] = json.loads(r.pop("caps_json") or "[]")
        r["fte"] = round(r["people"] * r["allocation_pct"] / 100, 2)
    return rows


def get_demand(demand_id: str) -> dict:
    c = conn()
    try:
        row = c.execute("SELECT project_id FROM rp_demand WHERE demand_id = ?", (sanitise_text(demand_id, 40),)).fetchone()
    finally:
        c.close()
    if not row:
        raise PlannerError("Unknown demand line.")
    return next(d for d in demands(row["project_id"]) if d["demand_id"] == demand_id)


def cancel_demand(demand_id: str, user: dict) -> None:
    demand = get_demand(demand_id)
    project = _project(demand["project_id"])
    if not can_run(project, user):
        raise PermissionError("Access restricted")
    c = conn()
    try:
        c.execute("UPDATE rp_demand SET status = 'cancelled' WHERE demand_id = ?", (demand_id,))
        _event(c, user["id"], "demand_cancelled", project["project_id"], demand_id=demand_id)
        c.commit()
    finally:
        c.close()


# ---------------------------------------------------------------------------
# Capacity and workload
# ---------------------------------------------------------------------------

def capacity_settings(user_ids) -> dict[str, dict]:
    c = conn()
    try:
        rows = {r["user_id"]: dict(r) for r in c.execute(
            "SELECT * FROM rp_capacity WHERE user_id IN (SELECT value FROM json_each(?))", (json.dumps(list(user_ids)),))}
    finally:
        c.close()
    return rows


def can_set_capacity(target: dict, user: dict) -> bool:
    return user["role"] in ("hr", "admin") or (user["role"] == "manager" and target.get("manager_id") == user["id"]) \
        or (user["role"] == "leader" and mobility.in_scope(user, target["user_id"]))


def set_capacity(user_id: str, releasable: int, oac_pool: bool, note: str, user: dict) -> None:
    target = db.get_user(sanitise_text(user_id, 80))
    if not target or target["role"] != "employee":
        raise PlannerError("Choose an employee.")
    if not can_set_capacity(target, user):
        raise PermissionError("Access restricted")
    releasable = max(0, min(100, int(releasable)))
    before = capacity([target["user_id"]], date.today().isoformat(), date.today().isoformat())[target["user_id"]]
    if oac_pool and not before["oac_pool"] and releasable == before["releasable"]:
        releasable = POOL_RELEASABLE  # joining the OAC pool without touching the % = the pool default
    c = conn()
    try:
        c.execute("INSERT INTO rp_capacity (user_id, releasable_pct, oac_pool, home_vertical, note, set_by, updated_at) "
                  "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(user_id) DO UPDATE SET releasable_pct = excluded.releasable_pct, "
                  "oac_pool = excluded.oac_pool, note = excluded.note, set_by = excluded.set_by, updated_at = excluded.updated_at",
                  (target["user_id"], releasable, 1 if oac_pool else 0, (tni.current_role(target["user_id"]) or {}).get("tower"),
                   sanitise_text(note, 300), user["id"], _now()))
        _event(c, user["id"], "capacity_set", None, user_id=target["user_id"], releasable_pct=releasable, oac_pool=bool(oac_pool))
        c.commit()
    finally:
        c.close()


def _assignments(where: str = "1=1", params=()) -> list[dict]:
    c = conn()
    try:
        return _rows(c.execute(
            "SELECT a.*, p.name AS project_name, p.kind, p.client, p.approval_mode, d.title AS demand_title, "
            "u.full_name AS person_name, u.manager_id FROM rp_assignment a JOIN rp_project p ON p.project_id = a.project_id "
            "JOIN rp_demand d ON d.demand_id = a.demand_id JOIN users u ON u.user_id = a.user_id "
            f"WHERE {where} ORDER BY a.start_date, a.created_at", params))  # nosec B608 -- fixed fragments
    finally:
        c.close()


def capacity(user_ids, start: str, end: str, *, exclude_assignment: str | None = None) -> dict[str, dict]:
    """Per person, for a date window: the releasable share, what live assignments already take (confirmed /
    tentative) and what is free."""
    user_ids = list(user_ids)
    settings = capacity_settings(user_ids)
    taken: dict[str, dict] = {uid: {"confirmed": 0, "tentative": 0} for uid in user_ids}
    for a in _assignments("a.status IN ('nominated', 'released', 'confirmed') AND a.user_id IN (SELECT value FROM json_each(?))",
                          (json.dumps(user_ids),)):
        if a["assignment_id"] == exclude_assignment or not _overlaps(a["start_date"], a["end_date"], start, end):
            continue
        taken[a["user_id"]]["confirmed" if a["status"] == "confirmed" else "tentative"] += a["allocation_pct"]
    out = {}
    for uid in user_ids:
        s = settings.get(uid) or {}
        pool = bool(s.get("oac_pool"))
        releasable = s.get("releasable_pct", POOL_RELEASABLE if pool else DEFAULT_RELEASABLE)
        t = taken[uid]
        out[uid] = {"releasable": releasable, "oac_pool": pool, "confirmed": t["confirmed"], "tentative": t["tentative"],
                    "free": max(0, releasable - t["confirmed"] - t["tentative"]), "set": bool(s),
                    "over": t["confirmed"] + t["tentative"] > releasable}
    return out


def workload(user_ids, weeks: int = 12, today: date | None = None) -> dict:
    """Allocation % per person per week (Mondays), confirmed and tentative, for the heatmap."""
    today = today or date.today()
    monday = today - timedelta(days=today.weekday())
    cols = [monday + timedelta(weeks=i) for i in range(weeks)]
    user_ids = list(user_ids)
    people = {u["user_id"]: u for u in store.users_by_ids(user_ids)}
    settings = capacity(user_ids, monday.isoformat(), (cols[-1] + timedelta(days=6)).isoformat())
    live = _assignments("a.status IN ('nominated', 'released', 'confirmed') AND a.user_id IN (SELECT value FROM json_each(?))",
                        (json.dumps(user_ids),))
    rows = []
    for uid in user_ids:
        mine = [a for a in live if a["user_id"] == uid]
        cells = []
        for col in cols:
            week_end = (col + timedelta(days=6)).isoformat()
            confirmed = sum(a["allocation_pct"] for a in mine if a["status"] == "confirmed" and _overlaps(a["start_date"], a["end_date"], col.isoformat(), week_end))
            tentative = sum(a["allocation_pct"] for a in mine if a["status"] != "confirmed" and _overlaps(a["start_date"], a["end_date"], col.isoformat(), week_end))
            cells.append({"confirmed": confirmed, "tentative": tentative, "total": confirmed + tentative,
                          "over": confirmed + tentative > settings[uid]["releasable"]})
        rows.append({"user_id": uid, "name": (people.get(uid) or {}).get("full_name", uid),
                     "job_title": (people.get(uid) or {}).get("job_title"), "capacity": settings[uid], "cells": cells,
                     "projects": sorted({a["project_name"] for a in mine})})
    return {"weeks": [c.isoformat() for c in cols], "rows": rows}


def scope_people(viewer: dict) -> list[str]:
    """Whose workload the viewer sees: a manager's reports; a leader's departments; HR / admin everyone."""
    if viewer["role"] == "manager":
        return store.employee_ids(viewer["id"])
    if viewer["role"] == "leader":
        depts = store.departments_led_by(viewer["id"])
        if depts:
            return [uid for uid, p in store.profiles_for(store.employee_ids()).items() if p.get("dept_id") in depts]
    if viewer["role"] in ("leader", "hr", "admin"):
        return store.employee_ids()
    return []


# ---------------------------------------------------------------------------
# The match: rules rank people for a demand line, every factor shown
# ---------------------------------------------------------------------------

CANDIDATE_LIMIT = 400


def candidates(demand_id: str, viewer: dict, *, limit: int = 40) -> dict:
    demand = get_demand(demand_id)
    project = _project(demand["project_id"])
    if not can_run(project, viewer):
        raise PermissionError("Access restricted")
    users = [u for u in store.users_by_ids(store.employee_ids()[:CANDIDATE_LIMIT]) if u["role"] == "employee"]
    uids = [u["user_id"] for u in users]
    plans = tni.plans_for(users)
    certs: dict[str, list[dict]] = {}
    for record in db.list_certifications(uids, basis=None):
        certs.setdefault(record["user_id"], []).append(record)
    claims = store.cv_claims(uids)
    caps_free = capacity(uids, demand["start_date"], demand["end_date"])
    statuses = store.status_rows(uids)
    profiles = store.profiles_for(uids)
    taken = {a["user_id"] for a in _assignments("a.demand_id = ? AND a.status IN ('nominated', 'released', 'confirmed')",
                                                (demand_id,))}
    courses = mobility._courses([{"skill": s["skill"]} for s in demand["skills"]])
    out = []
    for user in users:
        uid = user["user_id"]
        if uid in taken:
            continue
        levels = mobility.levels_for(uid, plan=plans.get(uid), certs=certs.get(uid, []), claims=claims.get(uid, []))
        out.append(_score(demand, project, user, levels, caps_free[uid], statuses.get(uid) or {},
                          (profiles.get(uid) or {}).get("dept_id"), viewer, courses))
    order = {"Ready now": 0, "Ready with upskilling": 1, "Short on capacity": 2, "Not a fit": 3}
    out.sort(key=lambda r: (order[r["category"]], -r["score"], r["name"]))
    counts = {k: sum(1 for r in out if r["category"] == k) for k in order}
    return {"demand": demand, "project": project, "candidates": out[:limit], "counts": counts, "weights": WEIGHTS}


def _score(demand, project, user, levels, cap, status_row, dept_id, viewer, courses) -> dict:
    total_w = earned = 0.0
    rows, missing_must, weeks = [], [], 0.0
    for req in demand["skills"]:
        known = levels.get(req["skill"].strip().lower()) or {}
        verified = known.get("level") if known.get("source") in ("validated", "assessed") else None
        w = 2.0 if req["must"] else 1.0
        total_w += w
        earned += w * min(1.0, (verified or 0) / req["min_level"])
        gap = max(req["min_level"] - (verified or 0), 0)
        if gap:
            weeks += mobility._weeks(gap, req["must"])
            if req["must"]:
                missing_must.append(req["skill"])
        rows.append({"skill": req["skill"], "need": req["min_level"], "must": req["must"], "level": verified,
                     "validated": known.get("source") == "validated", "cv_level": known.get("cv_level") if known.get("source") == "cv" or known.get("cv_level") else None,
                     "gap": gap, "course": courses.get(req["skill"].strip().lower()) if gap else None})
    skill_fit = earned / total_w if total_w else 1.0
    scores = {}
    try:
        cs = capability.competency_scores(user["user_id"])
        scores = {cid: r["score"] for cid, r in (cs or {}).get("rows", {}).items() if r["score"] is not None}
    except Exception:  # noqa: BLE001 -- no framework loaded: capabilities don't count
        scores = {}
    cap_rows = [{"comp_id": c["comp_id"], "need": c["min_score"], "score": scores.get(c["comp_id"]),
                 "met": (scores.get(c["comp_id"]) or 0) >= c["min_score"]} for c in demand["caps"]]
    cap_fit = (sum(1 for c in cap_rows if c["met"]) / len(cap_rows)) if cap_rows else 1.0
    cap_fit_shown = cap_fit if cap_rows else None
    capacity_fit = min(1.0, cap["free"] / demand["allocation_pct"]) if demand["allocation_pct"] else 1.0
    in_scope = mobility.in_scope(viewer, user["user_id"])
    band = status_row.get("band") or "Not enough data"
    perf = BAND_SCORE.get(band, 0.6)
    bonus, reasons = 0.0, []
    if cap["oac_pool"]:
        bonus += 0.08 if project["kind"] in ("temporary", "urgent") else 0.04
        reasons.append("OAC pool")
    if project.get("dept_id") and dept_id == project["dept_id"]:
        bonus += 0.04
        reasons.append("same department")
    score = round(100 * min(1.0, WEIGHTS["skills"] * skill_fit + WEIGHTS["capabilities"] * cap_fit
                            + WEIGHTS["capacity"] * capacity_fit + WEIGHTS["performance"] * perf + bonus))
    if cap["free"] < demand["allocation_pct"] and skill_fit >= 0.6:
        category = "Short on capacity"
    elif not missing_must and all(r["gap"] == 0 for r in rows) and capacity_fit >= 1:
        category = "Ready now"
    elif weeks <= UPSKILL_WEEKS_LIMIT and capacity_fit >= 1 and skill_fit >= 0.4:
        category = "Ready with upskilling"
    else:
        category = "Not a fit"
    return {"user_id": user["user_id"], "name": user["full_name"], "job_title": user["job_title"],
            "manager_id": user["manager_id"], "score": score, "category": category, "upskill_weeks": round(weeks, 1),
            "factors": {"skills": round(100 * skill_fit), "capabilities": round(100 * cap_fit_shown) if cap_fit_shown is not None else None,
                        "capacity": round(100 * capacity_fit), "performance": round(100 * perf) if in_scope else None},
            "band": band if in_scope else None, "skills": rows, "caps": cap_rows, "capacity": cap,
            "bonus": reasons, "missing_must": missing_must,
            "cv_only": [r["skill"] for r in rows if r["level"] is None and r["cv_level"]]}


# ---------------------------------------------------------------------------
# Nominate -> release -> accept -> confirmed
# ---------------------------------------------------------------------------

def nominate(demand_id: str, user_id: str, viewer: dict, note: str = "") -> dict:
    demand = get_demand(demand_id)
    project = _project(demand["project_id"])
    if not can_run(project, viewer):
        raise PermissionError("Access restricted")
    pool = candidates(demand_id, viewer, limit=CANDIDATE_LIMIT)
    match = next((c for c in pool["candidates"] if c["user_id"] == user_id), None)
    if not match:
        raise PlannerError("That person isn't available for this demand line (already on it, or not an employee).")
    if match["capacity"]["free"] < demand["allocation_pct"]:
        raise PlannerError(f"{match['name']} has {match['capacity']['free']}% free in these dates; the line needs "
                           f"{demand['allocation_pct']}%. Ask their manager to release more, or lower the allocation.")
    mode = project["approval_mode"]
    status = "confirmed" if mode == "direct" else "nominated"
    assignment_id = _id("ASG")
    c = conn()
    try:
        c.execute("INSERT INTO rp_assignment (assignment_id, project_id, demand_id, user_id, allocation_pct, start_date, end_date, "
                  "status, match_json, nominated_by, note, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                  (assignment_id, project["project_id"], demand_id, user_id, demand["allocation_pct"], demand["start_date"],
                   demand["end_date"], status, json.dumps({k: match[k] for k in ("score", "category", "factors", "upskill_weeks",
                                                                                   "missing_must")}),
                   viewer["id"], sanitise_text(note, 600), _now(), _now()))
        _event(c, viewer["id"], "nominated" if status == "nominated" else "assigned", project["project_id"], assignment_id,
               user_id=user_id, score=match["score"], category=match["category"], mode=mode)
        c.commit()
    finally:
        c.close()
    if status == "confirmed":
        _on_confirmed(assignment_id, viewer)
    else:
        manager = match["manager_id"]
        if manager:
            engagement.notify([manager], "projects", f"Release {match['name']} to {project['name']}?",
                              f"{viewer['name']} nominated them for {demand['title']} at {demand['allocation_pct']}% from "
                              f"{demand['start_date']} to {demand['end_date']}.", "/rp/approvals")
    governance.record_audit(viewer["id"], viewer["role"], f"rp_{status}", f"/rp/projects/{project['project_id']}",
                            details={"user_id": user_id, "score": match["score"]})
    return {"assignment_id": assignment_id, "status": status}


def get_assignment(assignment_id: str) -> dict:
    found = _assignments("a.assignment_id = ?", (sanitise_text(assignment_id, 40),))
    if not found:
        raise PlannerError("Unknown assignment.")
    a = found[0]
    a["match"] = json.loads(a.pop("match_json") or "{}") or {}
    return a


def _set_status(a: dict, status: str, actor: dict, action: str, **fields) -> None:
    c = conn()
    try:
        sets = {"status": status, "updated_at": _now(), **fields}
        cur = c.execute("UPDATE rp_assignment SET " + ", ".join(f"{k} = ?" for k in sets) +  # nosec B608 -- fixed keys
                        " WHERE assignment_id = ? AND status = ?", (*sets.values(), a["assignment_id"], a["status"]))
        if not cur.rowcount:
            raise PlannerError("Someone changed this a moment ago. Reload to see it.")
        _event(c, actor["id"], action, a["project_id"], a["assignment_id"], status=status)
        c.commit()
    finally:
        c.close()


def release(assignment_id: str, approve: bool, note: str, viewer: dict) -> str:
    """The line manager (or HR / admin) releases the person's capacity, or declines with a reason."""
    a = get_assignment(assignment_id)
    if a["status"] != "nominated":
        raise PlannerError("This nomination isn't waiting for a release.")
    if not (viewer["id"] == a["manager_id"] or viewer["role"] in ("hr", "admin")):
        raise PermissionError("Only the person's line manager releases their time.")
    if viewer["id"] == a["user_id"]:
        raise PermissionError("You can't release yourself.")
    note = sanitise_text(note, 600)
    if not approve:
        if len(note) < 5:
            raise PlannerError("Say why you can't release them (the project owner sees it).")
        _set_status(a, "declined", viewer, "release_declined", released_by=viewer["id"], note=note)
        engagement.notify([a["nominated_by"]], "projects", f"Release declined: {a['person_name']}",
                          note, f"/rp/projects/{a['project_id']}")
        return "declined"
    status = "released" if a["approval_mode"] == "accept" else "confirmed"
    _set_status(a, status, viewer, "released", released_by=viewer["id"])
    if status == "released":
        engagement.notify([a["user_id"]], "projects", f"You're asked to join {a['project_name']}",
                          f"{a['demand_title']} at {a['allocation_pct']}% from {a['start_date']} to {a['end_date']}. "
                          "Accept or raise a concern.", "/rp/mine")
    else:
        _on_confirmed(a["assignment_id"], viewer)
    return status


def respond(assignment_id: str, accept: bool, note: str, viewer: dict) -> str:
    """The employee accepts (in 'accept' mode) or raises a concern (any mode; it never blocks on its own)."""
    a = get_assignment(assignment_id)
    if viewer["id"] != a["user_id"]:
        raise PermissionError("Access restricted")
    note = sanitise_text(note, 600)
    if accept:
        if a["status"] != "released":
            raise PlannerError("There is nothing to accept on this assignment.")
        _set_status(a, "confirmed", viewer, "accepted")
        _on_confirmed(a["assignment_id"], viewer)
        return "confirmed"
    if len(note) < 5:
        raise PlannerError("Write your concern so the project owner and your manager can respond.")
    c = conn()
    try:
        c.execute("UPDATE rp_assignment SET concern = ?, updated_at = ? WHERE assignment_id = ?", (note, _now(), a["assignment_id"]))
        _event(c, viewer["id"], "concern_raised", a["project_id"], a["assignment_id"])
        c.commit()
    finally:
        c.close()
    engagement.notify([x for x in (a["nominated_by"], a["manager_id"]) if x], "projects",
                      f"{a['person_name']} raised a concern about {a['project_name']}", note, f"/rp/projects/{a['project_id']}")
    return "concern"


def withdraw(assignment_id: str, note: str, viewer: dict) -> None:
    a = get_assignment(assignment_id)
    project = _project(a["project_id"])
    if not can_run(project, viewer):
        raise PermissionError("Access restricted")
    if a["status"] not in LIVE:
        raise PlannerError("This assignment is already closed.")
    _set_status(a, "withdrawn", viewer, "withdrawn", note=sanitise_text(note, 600) or a.get("note"))
    engagement.notify([a["user_id"]], "projects", f"You were released from {a['project_name']}",
                      sanitise_text(note, 300) or "The project no longer needs this role.", "/rp/mine")


def _on_confirmed(assignment_id: str, actor: dict) -> None:
    """Confirmed: the person is told, and a 'ready with upskilling' match gets its gap courses booked."""
    a = get_assignment(assignment_id)
    engagement.notify([a["user_id"]], "projects", f"You're on {a['project_name']}",
                      f"{a['demand_title']} at {a['allocation_pct']}% from {a['start_date']} to {a['end_date']}.", "/rp/mine")
    demand = get_demand(a["demand_id"])
    levels = mobility.levels_for(a["user_id"])
    gaps = []
    for req in demand["skills"]:
        known = levels.get(req["skill"].strip().lower()) or {}
        verified = known.get("level") if known.get("source") in ("validated", "assessed") else None
        if (verified or 0) < req["min_level"]:
            gaps.append(req)
    if not gaps:
        return
    courses = mobility._courses([{"skill": g["skill"]} for g in gaps])
    from services import schedule
    day = schedule.add_business_days(date.today() + timedelta(days=1), 0)
    booked = 0
    for g in gaps:
        course = courses.get(g["skill"].strip().lower())
        if not course:
            continue
        db.create_event(event_type="training", title=course.get("course_title") or course.get("title") or g["skill"],
                        event_date=day.isoformat(), start_time="10:00", duration_minutes=60, user_id=a["user_id"],
                        skill=g["skill"][:120], course_id=course.get("course_id"),
                        notes=f"Upskilling for {a['project_name']} · {g['skill']} to L{g['min_level']}", created_by=actor["id"])
        booked += 1
        day = schedule.add_business_days(day + timedelta(days=7), 0)
    if booked:
        c = conn()
        try:
            c.execute("UPDATE rp_assignment SET upskill_booked = ? WHERE assignment_id = ?", (booked, assignment_id))
            _event(c, actor["id"], "upskilling_booked", a["project_id"], assignment_id, courses=booked)
            c.commit()
        finally:
            c.close()


def pending_releases(viewer: dict, *, enrich: bool = False) -> list[dict]:
    """Nominations waiting on a release: the viewer's reports (HR / admin: everyone). enrich adds what the
    manager needs to decide: who nominated, the match, and the person's capacity in those dates without it."""
    if viewer["role"] in ("hr", "admin"):
        rows = _assignments("a.status = 'nominated'")
    else:
        rows = _assignments("a.status = 'nominated' AND u.manager_id = ?", (viewer["id"],))
    if not enrich:
        return rows
    nominators = {u["user_id"]: u["full_name"] for u in store.users_by_ids(sorted({r["nominated_by"] for r in rows if r["nominated_by"]}))}
    for r in rows:
        r["match"] = json.loads(r.pop("match_json") or "{}") or {}
        r["nominated_by_name"] = nominators.get(r["nominated_by"], r["nominated_by"])
        r["capacity"] = capacity([r["user_id"]], r["start_date"], r["end_date"], exclude_assignment=r["assignment_id"])[r["user_id"]]
    return rows


def my_assignments(user_id: str) -> list[dict]:
    rows = _assignments("a.user_id = ? AND a.status NOT IN ('withdrawn')", (user_id,))
    for r in rows:
        r["match"] = json.loads(r.pop("match_json") or "{}") or {}
    return rows


def team_projects(user_id: str) -> list[dict]:
    """Projects the person manages (PM) or advises (SME): how a manager or SME who isn't a leader finds them."""
    c = conn()
    try:
        ids = [r[0] for r in c.execute("SELECT project_id FROM rp_project WHERE (pm_id = ? OR sme_id = ?) "
                                       "AND status NOT IN ('closed', 'cancelled') ORDER BY start_date", (user_id, user_id))]
    finally:
        c.close()
    out = []
    for pid in ids:
        p = get_project(pid)
        if p:
            p["team_role"] = "Project manager" if p.get("pm_id") == user_id else "SME"
            out.append(p)
    return out


def project_assignments(project_id: str) -> list[dict]:
    rows = _assignments("a.project_id = ?", (project_id,))
    for r in rows:
        r["match"] = json.loads(r.pop("match_json") or "{}") or {}
    return rows


# ---------------------------------------------------------------------------
# OAC funnel, shortages, dashboard, export
# ---------------------------------------------------------------------------

def funnel(project: dict, lines: list[dict], assigned: list[dict]) -> dict:
    """Requested -> Optimize -> Automate -> Consolidate (confirmed internal FTE) -> Hire (what remains)."""
    oac = project["oac"]
    demand_fte = round(sum(d["fte"] for d in lines), 2)
    requested = float(oac.get("requested") or demand_fte or 0)
    after_opt = float(oac["after_optimize"]) if oac.get("after_optimize") is not None else requested
    after_auto = float(oac["after_automate"]) if oac.get("after_automate") is not None else after_opt
    need = max(after_auto, 0.0)
    consolidated = round(sum(a["allocation_pct"] for a in assigned if a["status"] == "confirmed") / 100, 2)
    tentative = round(sum(a["allocation_pct"] for a in assigned if a["status"] in ("nominated", "released")) / 100, 2)
    hire = round(max(need - consolidated, 0.0), 2)
    hires_avoided = max(0, round(requested - hire))
    return {"requested": round(requested, 2), "after_optimize": round(after_opt, 2), "after_automate": round(after_auto, 2),
            "consolidated": consolidated, "tentative": tentative, "hire": hire, "demand_fte": demand_fte,
            "net_gained": round(requested - hire, 2), "hires_avoided": hires_avoided,
            "avoided_cost": hires_avoided * COST_PER_HIRE,
            "optimize_note": oac.get("optimize_note"), "automate_note": oac.get("automate_note")}


def project_view(project_id: str, viewer: dict) -> dict:
    project = _project(project_id)
    if not (can_run(project, viewer) or viewer["id"] == project.get("sme_id")):
        raise PermissionError("Access restricted")
    lines = demands(project_id)
    assigned = project_assignments(project_id)
    for d in lines:
        mine = [a for a in assigned if a["demand_id"] == d["demand_id"]]
        d["assigned"] = [a for a in mine if a["status"] in LIVE]
        d["filled"] = sum(1 for a in mine if a["status"] == "confirmed")
        d["open"] = max(d["people"] - len(d["assigned"]), 0)
    c = conn()
    try:
        events = _rows(c.execute("SELECT e.*, u.full_name AS actor_name FROM rp_event e LEFT JOIN users u ON u.user_id = e.actor_id "
                                 "WHERE e.project_id = ? ORDER BY e.created_at DESC LIMIT 60", (project_id,)))
    finally:
        c.close()
    names = {a["user_id"]: a["person_name"] for a in assigned}
    for e in events:
        e["detail"] = json.loads(e.pop("detail_json") or "{}") or {}
        e["person"] = names.get(e["detail"].get("user_id")) or next(
            (a["person_name"] for a in assigned if a["assignment_id"] == e.get("assignment_id")), None)
    return {"project": project, "demands": lines, "assignments": assigned, "funnel": funnel(project, lines, assigned),
            "events": events, "can_run": can_run(project, viewer)}


def shortages(projects: list[dict]) -> list[dict]:
    """Skills demanded on open lines, with how many people are verified at the level: what to train or hire."""
    need: dict[str, dict] = {}
    for p in projects:
        if p["status"] not in ("staffing", "active"):
            continue
        for d in demands(p["project_id"]):
            for s in d["skills"]:
                row = need.setdefault(s["skill"].lower(), {"skill": s["skill"], "min_level": s["min_level"], "projects": set(),
                                                           "must": False})
                row["min_level"] = max(row["min_level"], s["min_level"])
                row["projects"].add(p["name"])
                row["must"] = row["must"] or s["must"]
    if not need:
        return []
    ids = store.employee_ids()[:CANDIDATE_LIMIT]
    users = store.users_by_ids(ids)
    plans = tni.plans_for(users)
    certs: dict[str, list[dict]] = {}
    for record in db.list_certifications(ids, basis=None):
        certs.setdefault(record["user_id"], []).append(record)
    verified: dict[str, int] = {k: 0 for k in need}
    for u in users:
        levels = mobility.levels_for(u["user_id"], plan=plans.get(u["user_id"]), certs=certs.get(u["user_id"], []), claims=[])
        for key, row in need.items():
            known = levels.get(key) or {}
            if known.get("source") in ("validated", "assessed") and (known.get("level") or 0) >= row["min_level"]:
                verified[key] += 1
    out = [{**row, "projects": sorted(row["projects"]), "verified": verified[key]} for key, row in need.items()]
    return sorted(out, key=lambda r: (r["verified"], not r["must"], r["skill"]))


def dashboard(viewer: dict) -> dict:
    projects = list_projects()
    rows = []
    totals = {"requested": 0.0, "consolidated": 0.0, "hire": 0.0, "avoided_cost": 0, "hires_avoided": 0}
    for p in projects:
        lines = demands(p["project_id"])
        assigned = project_assignments(p["project_id"])
        f = funnel(p, lines, assigned)
        rows.append({**p, "funnel": f, "lines": len(lines), "people_needed": sum(d["people"] for d in lines),
                     "people_live": sum(1 for a in assigned if a["status"] in LIVE),
                     "people_confirmed": sum(1 for a in assigned if a["status"] == "confirmed")})
        if p["status"] in ("staffing", "active"):
            for k in totals:
                totals[k] += f[k]
    people = scope_people(viewer)
    cap = capacity(people, date.today().isoformat(), (date.today() + timedelta(days=30)).isoformat()) if people else {}
    users = {u["user_id"]: u for u in store.users_by_ids(people)}
    bench = sorted(({"user_id": uid, "name": users[uid]["full_name"], "job_title": users[uid]["job_title"], **c}
                    for uid, c in cap.items() if uid in users and c["free"] >= 20), key=lambda r: (-r["free"], r["name"]))
    over = [{"user_id": uid, "name": users[uid]["full_name"], **c} for uid, c in cap.items() if uid in users and c["over"]]
    return {"projects": rows, "totals": {k: round(v, 2) if isinstance(v, float) else v for k, v in totals.items()},
            "bench": bench[:25], "over": over, "pool": sum(1 for c in cap.values() if c["oac_pool"]),
            "shortages": shortages(projects)[:15], "pending": len(pending_releases(viewer)) if viewer["role"] in ("hr", "admin") else None}


def export(project_id: str, viewer: dict) -> dict:
    """The project as an integration payload (HR / ERP resource-management systems)."""
    view = project_view(project_id, viewer)
    p = view["project"]
    return {"schema": "talent360i.resource-plan/1", "exported_at": _now(),
            "project": {k: p.get(k) for k in ("project_id", "name", "client", "kind", "priority", "status", "start_date", "end_date",
                                              "approval_mode", "owner_id", "pm_id", "sme_id", "dept_id", "tower")},
            "oac_funnel": view["funnel"],
            "demand": [{k: d[k] for k in ("demand_id", "title", "role_id", "people", "allocation_pct", "fte", "start_date",
                                         "end_date", "skills", "caps", "status")} for d in view["demands"]],
            "assignments": [{k: a[k] for k in ("assignment_id", "demand_id", "user_id", "allocation_pct", "start_date", "end_date",
                                              "status", "nominated_by", "released_by")} for a in view["assignments"]]}
