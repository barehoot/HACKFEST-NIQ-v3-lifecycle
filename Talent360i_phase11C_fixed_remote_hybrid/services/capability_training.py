"""The capability training catalogue, generated from the active GDO framework.

Three courses per competency (C1-C12), one per level tier:
  Foundation    L1-L2   for B2 / B3 expectations and anyone below them
  Practitioner  L3-L4   for B4 / P5 / M5
  Expert        L5-L6   for P6 / P7 / M6 / M7
Each course is built from the framework itself, so it always matches what people are gauged on:
the objectives are the hard and soft anchors of the tier's levels, the modules are the
competency's two hard skills and one soft skill, and each module's format follows the skill's
best test (a work-sample skill is learned in a hands-on lab, an interview skill through coaching).

Generation is deterministic (no model call) and idempotent per framework: a recalibrated framework
regenerates the catalogue. Courses are also written to training_catalogue and mapped in
training_skill_map to every catalogue skill placed in the same competency, so the TNI, the
learning plan and the capability cycle's development actions all offer them.
"""
from __future__ import annotations

import json

from services import capability_store as store
from services import capability_taxonomy, db

TIERS = (("F", "Foundation", 1, 2), ("P", "Practitioner", 3, 4), ("A", "Expert", 5, 6))
TOWER = "GDO"
SPOC = "GDO Capability Lead"
FORMAT = {  # best_test -> how the skill is learned
    "work_sample": ("Hands-on lab", "Do the task on a real or seeded data set; a reviewer checks the output."),
    "knowledge": ("E-learning + quiz", "Short modules with a scored knowledge check."),
    "interview": ("Coaching", "Guided reflection on your own recent work with a coach or senior."),
    "live_case": ("Case workshop", "Work a live case in a small group and defend the call."),
    "simulation": ("Simulation", "Plan and run a time-boxed simulation with injected incidents."),
    "role_play": ("Role-play workshop", "Practise the conversation with an observer and structured feedback."),
    "sjt": ("Scenario workshop", "Discuss situational dilemmas and the best and worst responses."),
    "record": ("On-the-job project", "Apply it in your own work for 4-6 weeks and record the evidence."),
}
HOURS = {"F": 6, "P": 10, "A": 14}

SCHEMA = """
CREATE TABLE IF NOT EXISTS cap_training (
    course_id TEXT PRIMARY KEY,
    framework_id TEXT NOT NULL,
    comp_id TEXT NOT NULL,
    tier TEXT NOT NULL CHECK(tier IN ('F','P','A')),
    min_level INTEGER NOT NULL,
    max_level INTEGER NOT NULL,
    title TEXT NOT NULL,
    summary TEXT NOT NULL,
    objectives_json TEXT NOT NULL,
    modules_json TEXT NOT NULL,
    assessment TEXT NOT NULL,
    duration_hours INTEGER NOT NULL,
    delivery_type TEXT NOT NULL,
    created_at TEXT NOT NULL
)
"""


def ensure_schema(conn) -> None:
    conn.execute(SCHEMA)


def pillar_for(comp_id: str) -> dict:
    """The pillar of any competency, the C3 gate included (pillar 01)."""
    number, name, verb, tagline, _ = capability_taxonomy.PILLAR_OF.get(comp_id, capability_taxonomy.PILLARS[0])
    return {"number": number, "name": name, "verb": verb, "tagline": tagline}


def course_id(comp_id: str, tier: str) -> str:
    return f"CAP-{comp_id[0]}{int(comp_id[1:]):02d}-{tier}"


def tier_for(level: int) -> str:
    return "F" if level <= 2 else ("P" if level <= 4 else "A")


def build_courses(framework_id: str) -> list[dict]:
    """The 36 courses for a framework, as dicts (no writes)."""
    courses = []
    for comp in store.competencies(framework_id):
        anchors = store.anchors(framework_id, comp["comp_id"])
        pillar = pillar_for(comp["comp_id"])
        for tier, tier_name, lo, hi in TIERS:
            objectives = []
            for level in range(lo, hi + 1):
                a = anchors.get(level) or {}
                if a.get("hard"):
                    objectives.append({"level": level, "kind": "hard", "text": a["hard"]})
                if a.get("soft"):
                    objectives.append({"level": level, "kind": "soft", "text": a["soft"]})
            modules = []
            for skill in comp["skills"]:
                fmt, how = FORMAT.get(skill["best_test"], ("Workshop", ""))
                target = anchors.get(hi) or {}
                modules.append({"skill_code": skill["skill_code"], "kind": skill["kind"], "name": skill["name"],
                                "format": fmt, "how": how,
                                "outcome": target.get("hard" if skill["kind"] == "hard" else "soft", "")})
            formats = sorted({m["format"] for m in modules})
            courses.append({
                "course_id": course_id(comp["comp_id"], tier), "framework_id": framework_id, "comp_id": comp["comp_id"],
                "comp_name": comp["name"], "pillar": pillar, "tier": tier, "tier_name": tier_name,
                "min_level": lo, "max_level": hi,
                "title": f"{comp['comp_id']} {comp['name']} · {tier_name} (L{lo}-L{hi})",
                "summary": f"{comp['question']} Builds the L{lo}-L{hi} behaviours of {comp['name']}: "
                           + "; ".join(s["name"].split(" (")[0] for s in comp["skills"]) + ".",
                "objectives": objectives, "modules": modules,
                "assessment": (f"Re-assessed in the next capability cycle: the L{hi} anchor, shown in real work with evidence"
                               + (" (pass / fail gate: policy and situational items)." if comp.get("is_gate") else ".")),
                "duration_hours": HOURS[tier], "delivery_type": " / ".join(formats),
            })
    return courses


def generate(framework_id: str | None = None) -> int:
    """Writes the catalogue for the framework (default: the active one). Idempotent; returns courses written."""
    fw = store.require_framework(framework_id)
    courses = build_courses(fw["framework_id"])
    conn = db.get_conn()
    try:
        ensure_schema(conn)
        existing = {r[0]: r[1] for r in conn.execute("SELECT course_id, framework_id FROM cap_training")}
        if courses and all(existing.get(c["course_id"]) == fw["framework_id"] for c in courses):
            return 0
        now = store.now()
        for c in courses:
            conn.execute(
                "INSERT INTO cap_training (course_id, framework_id, comp_id, tier, min_level, max_level, title, summary, "
                "objectives_json, modules_json, assessment, duration_hours, delivery_type, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(course_id) DO UPDATE SET "
                "framework_id = excluded.framework_id, title = excluded.title, summary = excluded.summary, "
                "objectives_json = excluded.objectives_json, modules_json = excluded.modules_json, "
                "assessment = excluded.assessment, duration_hours = excluded.duration_hours, "
                "delivery_type = excluded.delivery_type, created_at = excluded.created_at",
                (c["course_id"], c["framework_id"], c["comp_id"], c["tier"], c["min_level"], c["max_level"], c["title"],
                 c["summary"], json.dumps(c["objectives"]), json.dumps(c["modules"]), c["assessment"],
                 c["duration_hours"], c["delivery_type"], now))
        _publish(conn, courses)
        conn.commit()
    finally:
        conn.close()
    return len(courses)


def _publish(conn, courses: list[dict]) -> None:
    """Mirrors the courses into training_catalogue and maps them to the catalogue skills of the same
    competency, Practitioner first (the usual target), so the TNI and learning plans can offer them."""
    try:
        conn.execute("SELECT 1 FROM training_catalogue LIMIT 1")
        conn.execute("SELECT 1 FROM training_skill_map LIMIT 1")
    except Exception:  # noqa: BLE001 -- a bare database without the dataset tables
        return
    for c in courses:
        conn.execute("INSERT OR REPLACE INTO training_catalogue (course_id, tower, course_title, delivery_type, level_group, "
                     "risk_level, spoc_role) VALUES (?, ?, ?, ?, ?, ?, ?)",
                     (c["course_id"], TOWER, c["title"], c["delivery_type"], f"L{c['min_level']}-L{c['max_level']}",
                      "High" if c["comp_id"] == capability_taxonomy.GATE else "Medium", SPOC))
    conn.execute("DELETE FROM training_skill_map WHERE training_skill_map_id LIKE 'TSM-CAP-%'")
    try:
        skills = conn.execute("SELECT skill_id, skill, tower, capability FROM skill_master").fetchall()
    except Exception:  # noqa: BLE001
        skills = []
    order = {"P": 1, "F": 2, "A": 3}
    for s in skills:
        comp = capability_taxonomy.comp_of(s[3]) or capability_taxonomy.comp_of(capability_taxonomy.classify(s[1]))
        for c in courses:
            if c["comp_id"] != comp:
                continue
            conn.execute("INSERT OR REPLACE INTO training_skill_map (training_skill_map_id, course_id, tower, skill_id, skill, "
                         "capability, level_group, mapping_confidence) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                         (f"TSM-CAP-{s[0]}-{order[c['tier']]}{c['tier']}"[:120], c["course_id"], s[2], s[0], s[1], s[3],
                          f"L{c['min_level']}-L{c['max_level']}", "Framework"))


def _row(r) -> dict:
    out = dict(r)
    out["objectives"] = json.loads(out.pop("objectives_json") or "[]")
    out["modules"] = json.loads(out.pop("modules_json") or "[]")
    out["pillar"] = pillar_for(out["comp_id"])
    out["tier_name"] = next(name for t, name, _, _ in TIERS if t == out["tier"])
    return out


def courses(comp_id: str | None = None, tier: str | None = None) -> list[dict]:
    conn = db.get_conn()
    try:
        ensure_schema(conn)
        sql, params = "SELECT * FROM cap_training WHERE 1 = 1", []
        if comp_id:
            sql += " AND comp_id = ?"
            params.append(comp_id)
        if tier:
            sql += " AND tier = ?"
            params.append(tier)
        rows = conn.execute(sql + " ORDER BY CAST(substr(comp_id, 2) AS INTEGER), min_level", params).fetchall()
    finally:
        conn.close()
    return [_row(r) for r in rows]


def get_course(course_id_: str) -> dict | None:
    found = [c for c in courses() if c["course_id"] == course_id_]
    return found[0] if found else None


def course_for(comp_id: str, level: int) -> dict | None:
    """The course that builds a competency up to this expected level."""
    found = courses(comp_id, tier_for(int(level or 1)))
    return found[0] if found else None


def by_pillar(items: list[dict]) -> list[dict]:
    out: list[dict] = []
    for number, name, verb, tagline, comps in capability_taxonomy.PILLARS:
        members = [c for c in items if c["comp_id"] in comps]
        if members:
            out.append({"number": number, "name": name, "verb": verb, "tagline": tagline, "courses": members})
    return out


def recommended(user_id: str) -> list[dict]:
    """Courses for this person: their latest decided cycle's blocking skills, else every competency
    of their grade where they have no evidence yet at the expected level tier (DEEP first)."""
    fw = store.active_framework()
    band = store.get_band(user_id)
    if not fw or not band:
        return []
    expect = store.expectations(fw["framework_id"], band)
    picks: dict[str, dict] = {}
    decided = [c for c in store.list_cycles(user_ids=[user_id], statuses=("decided",))]
    if decided:
        latest = max(decided, key=lambda c: c.get("decided_at") or "")
        verdict = json.loads(latest.get("verdict_json") or "{}")
        for s in verdict.get("blocking") or []:
            course = course_for(s["comp_id"], s.get("expected_level") or 1)
            if course and course["course_id"] not in picks:
                picks[course["course_id"]] = {**course, "why": f"{s['comp_id']} {s['skill_code']} scored {s.get('score')} "
                                                                f"(grade {latest['target_band']} needs more)"}
        if verdict.get("gate_passed") is False:
            course = course_for(capability_taxonomy.GATE, expect.get(capability_taxonomy.GATE, {}).get("expected_level", 2))
            if course:
                picks.setdefault(course["course_id"], {**course, "why": "The C3 Responsible-AI gate was not passed"})
    if not picks:
        for comp_id, exp in sorted(expect.items(), key=lambda kv: (kv[1]["depth"] != "DEEP", int(kv[0][1:]))):
            course = course_for(comp_id, exp["expected_level"])
            if course:
                picks.setdefault(course["course_id"], {**course, "why": f"Grade {band} expects L{exp['expected_level']} "
                                                                        f"({exp['depth'].replace('_', ' ').lower()})"})
            if len(picks) >= 6:
                break
    return list(picks.values())
