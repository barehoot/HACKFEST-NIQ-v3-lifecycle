"""The GDO capability framework in the portal: band readiness, capability cycles, Tier 1,
the Tier 2 structured interview, assessor confirmation, double-scoring and the team views.

A person is READY for a band only when (deck slide 34):
  every DEEP skill scores 3 or more, no AI INTERVIEW or AUTOMATED skill scores 1, and the C3 gate is passed.

band_readiness() computes that verdict from stored scores with NO model call. Agents only produce
inputs (Tier 1 results, Tier 2 drafts); a person confirms every DEEP and AI INTERVIEW score. When a
cycle is decided its Readiness is frozen into cap_cycle.verdict_json, so a later recalibration
(a new framework) never changes a past decision.

Cycle state machine (design 4.8):
  tier1 -> tier2       Tier 1 submitted and the C3 gate decided (pass or fail; a fail doesn't stop the cycle)
  tier2 -> confirming  every AI_INTERVIEW and DEEP interview closed, drafted or failed
  confirming -> decided  decide_cycle() by the assessor, only when complete
  any open -> cancelled  with a reason of 10+ characters
"""
from __future__ import annotations

import hashlib
import json
import random
import threading
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Literal

from domain import governance
from domain.governance import sanitise_text
from services import agent_modules, api_client, db, engagement, lifecycle_store, role_grants
from services import capability_store as store
from services.backend_api import BackendAPIError
from services.capability_store import CapabilityError

Depth = Literal["DEEP", "AI_INTERVIEW", "AUTOMATED", "GATE"]
SKILL_CODES = ("H1", "H2", "S1")
STARTERS = ("manager", "leader", "hr", "admin")
ASSESSOR_ROLES = ("manager", "leader", "hr")
MAX_PROBES = 3
NON_DEEP_REASON = "no AI INTERVIEW or AUTOMATED skill may score 1"


@dataclass(frozen=True)
class SkillResult:
    comp_id: str
    skill_code: str
    kind: Literal["hard", "soft"]
    depth: Depth
    expected_level: int
    score: int | None
    source: str | None
    passed: bool
    reason: str
    name: str = ""


@dataclass(frozen=True)
class Readiness:
    cap_cycle_id: str
    band_id: str
    framework_id: str
    complete: bool
    ready: bool
    gate_passed: bool | None
    blocking: tuple = ()
    missing: tuple = ()
    next_band_evidence: tuple = ()
    gates: tuple = ()
    skills: tuple = field(default_factory=tuple)

    def to_dict(self) -> dict:
        return asdict(self)


# ---------------------------------------------------------------------------
# Pure rules
# ---------------------------------------------------------------------------

def observed_level(score: int, expected_level: int) -> int:
    """1-2 -> one level below expected; 3-4 -> at expected; 5 -> one above. Clamped to 0..7."""
    offset = -1 if score <= 2 else (1 if score >= 5 else 0)
    return max(0, min(7, expected_level + offset))


def final_score(rows: list[dict], depth: str) -> tuple[int | None, str | None]:
    """Score precedence (design 4.2): the newest live row from the first allowed source.
    DEEP / AI_INTERVIEW: assessor only. AUTOMATED: assessor (override), else auto. ai_draft and
    second_scorer are never final."""
    order = ("assessor",) if depth in ("DEEP", "AI_INTERVIEW") else ("assessor", "auto")
    for source in order:
        candidates = [r for r in rows if r["source"] == source and not r.get("superseded_by")]
        if candidates:
            newest = max(candidates, key=lambda r: (r["created_at"], r.get("score_id", "")))
            return int(newest["score"]), source
    return None, None


def proposed_score(rows: list[dict], depth: str) -> tuple[int | None, str | None]:
    """What the AI filled in, until a person confirms or changes it: the final score if there is one,
    else the newest AI draft, else the newest Tier 1 (auto) score."""
    score, source = final_score(rows, depth)
    if score is not None:
        return score, source
    for source in ("ai_draft", "auto"):
        candidates = [r for r in rows if r["source"] == source and not r.get("superseded_by")]
        if candidates:
            newest = max(candidates, key=lambda r: (r["created_at"], r.get("score_id", "")))
            return int(newest["score"]), "ai" if source == "ai_draft" else "auto"
    return None, None


def judge(depth: str, score: int | None) -> tuple[bool, str]:
    if score is None:
        return False, "not yet scored"
    if depth == "DEEP":
        return score >= 3, "" if score >= 3 else f"DEEP needs 3+, scored {score}"
    return score != 1, "" if score != 1 else NON_DEEP_REASON


def pct_to_score(pct: float, cut: dict) -> int:
    score = 1
    for threshold, mapped in cut.get("pct_to_score") or [[0, 1], [40, 2], [60, 3], [75, 4], [90, 5]]:
        if pct + 1e-9 >= threshold:
            score = mapped
    return int(score)


def double_score_selected(cycle_id: str, comp_id: str, pct: int) -> bool:
    """Deterministic, auditable selection of a competency for a second scorer."""
    return int(hashlib.sha256((cycle_id + comp_id).encode()).hexdigest()[:8], 16) % 100 < pct


def agreement(pairs) -> dict:
    """pairs: (first score, second score or None). Agreement = |first - second| <= 1 over the
    second-scored ones; selected-but-not-double-scored items are counted separately, never as agreement."""
    scored = [(a, b) for a, b in pairs if b is not None]
    within = sum(1 for a, b in scored if abs(a - b) <= 1)
    exact = sum(1 for a, b in scored if a == b)
    return {"n": len(scored), "pct": round(100 * within / len(scored)) if scored else None,
            "exact_pct": round(100 * exact / len(scored)) if scored else None,
            "not_double_scored": sum(1 for _, b in pairs if b is None)}


# ---------------------------------------------------------------------------
# Readiness
# ---------------------------------------------------------------------------

def _comp_order(framework_id: str) -> dict[str, int]:
    return {c["comp_id"]: c["sort_order"] for c in store.competencies(framework_id)}


def band_readiness(cap_cycle_id: str, *, proposed: bool = False) -> Readiness:
    """proposed=True: the picture with the AI's filled-in scores standing wherever no person has scored
    yet (shown before the review; the frozen decision always uses confirmed scores)."""
    cycle = store.get_cycle(cap_cycle_id)
    if not cycle:
        raise CapabilityError("CAP_UNKNOWN", "Unknown capability cycle.", 404)
    fw = store.require_framework(cycle["framework_id"])
    comps = store.competencies(fw["framework_id"])
    expect = store.expectations(fw["framework_id"], cycle["target_band"])
    rows = store.scores(cap_cycle_id)
    by_skill: dict[tuple[str, str], list[dict]] = {}
    for r in rows:
        by_skill.setdefault((r["comp_id"], r["skill_code"]), []).append(r)
    order = {c["comp_id"]: c["sort_order"] for c in comps}
    results = []
    for comp in comps:
        exp = expect.get(comp["comp_id"])
        if not exp or exp["depth"] == "GATE":
            continue
        for skill in comp["skills"]:
            score, source = (proposed_score if proposed else final_score)(
                by_skill.get((comp["comp_id"], skill["skill_code"]), []), exp["depth"])
            passed, reason = judge(exp["depth"], score)
            results.append(SkillResult(comp["comp_id"], skill["skill_code"], skill["kind"], exp["depth"], exp["expected_level"],
                                       score, source, passed, reason, skill["name"]))
    gate = store.get_gate(cap_cycle_id)
    gate_passed = None if gate is None else bool(gate["passed"])
    missing = tuple((s.comp_id, s.skill_code) for s in results if s.score is None)
    blocking = tuple(sorted((s for s in results if s.score is not None and not s.passed),
                            key=lambda s: (s.depth != "DEEP", order.get(s.comp_id, 99), s.skill_code)))
    complete = not missing and gate_passed is not None
    evidence = store.evidence_comp_counts(cycle["user_id"]) if cycle["current_band"] != cycle["target_band"] else {}
    gates = tuple({"statement": g["statement"], "comp_ids": g["comp_ids"], "lateral": bool(g["lateral"]),
                   "evidence": sum(evidence.get(c, 0) for c in g["comp_ids"])}
                  for g in store.readiness_gates(fw["framework_id"], cycle["current_band"], cycle["target_band"]))
    return Readiness(
        cap_cycle_id=cap_cycle_id, band_id=cycle["target_band"], framework_id=fw["framework_id"], complete=complete,
        ready=complete and not blocking and gate_passed is True, gate_passed=gate_passed, blocking=blocking, missing=missing,
        next_band_evidence=tuple((s.comp_id, s.skill_code) for s in results if s.depth == "DEEP" and s.score == 5),
        gates=gates, skills=tuple(results))


def verdict_text(r: Readiness | dict) -> str:
    data = r.to_dict() if isinstance(r, Readiness) else r
    band = data["band_id"]
    decision = data.get("decision")  # set by the manager's review
    if decision == "sent_back":
        return "Sent back for a retake" + (" (assessment-integrity record)" if data.get("integrity_hold") else "")
    if decision == "rejected":
        return "Not yet: gap training assigned"
    if decision == "approved" and not data["ready"]:
        return f"Approved: skill levels certified, level-up training assigned (not yet ready for {band})"
    if data["ready"]:
        return f"Ready for {band}" + (": level-up training assigned" if decision == "approved" else "")
    if data.get("integrity_hold"):
        return "Not yet: held for a high-risk assessment-integrity record (a retake opens after the cool-off)"
    if data["gate_passed"] is False:
        return f"Not yet: the C3 Responsible AI gate was not passed (it can't be offset)"
    blocking = data["blocking"]
    if blocking:
        first = blocking[0]
        first = first if isinstance(first, dict) else asdict(first)
        kind = "hard" if first["kind"] == "hard" else "soft"
        rule = "DEEP needs 3" if first["depth"] == "DEEP" else "may not score 1"
        more = f" (+{len(blocking) - 1} more)" if len(blocking) > 1 else ""
        return f"Not yet: {first['comp_id']} {kind} = {first['score']} ({rule}){more}"
    if data["missing"]:
        return f"In progress: {len(data['missing'])} skill score(s) still to come"
    return "In progress: the C3 gate is not decided yet"


# ---------------------------------------------------------------------------
# Access
# ---------------------------------------------------------------------------

def _holds(user: dict, *roles) -> bool:
    return bool(set(user.get("roles") or [user["role"]]) & set(roles))


def can_view(cycle: dict, user: dict) -> bool:
    if user["id"] in (cycle["user_id"], cycle.get("assessor_id")) or user["role"] in ("admin", "hr", "leader"):
        return True
    return user["role"] == "manager" and cycle.get("manager_id") == user["id"]


def can_manage(cycle_or_user: dict, user: dict) -> bool:
    """Start / cancel / set band for this person: their line manager, a leader, HR or an admin."""
    if user["role"] in ("leader", "hr", "admin"):
        return True
    return user["role"] == "manager" and cycle_or_user.get("manager_id") == user["id"]


def people_in_scope(user: dict) -> list[dict]:
    users = db.list_users()
    if user["role"] in ("leader", "hr", "admin"):
        return [u for u in users if u["role"] != "admin"]
    if user["role"] == "manager":
        return [u for u in users if u.get("manager_id") == user["id"]]
    return []


def assessor_options(subject_id: str | None = None) -> list[dict]:
    ids = set()
    for role in ASSESSOR_ROLES:
        ids |= set(lifecycle_store.user_ids_with_role(role))
    return [u for u in db.list_users() if u["user_id"] in ids and u["user_id"] != subject_id]


# ---------------------------------------------------------------------------
# Bands and cycle start
# ---------------------------------------------------------------------------

def set_band(target_id: str, band_id: str, user: dict) -> None:
    fw = store.require_framework()
    target = db.get_user(target_id)
    if not target:
        raise CapabilityError("CAP_UNKNOWN", "Unknown person.", 404)
    if not can_manage(target, user):
        raise PermissionError("Access restricted")
    if not store.band(fw["framework_id"], band_id):
        raise CapabilityError("CAP_BAND", "Choose a grade: B2, B3, B4, P5, P6, P7 or M5, M6, M7.")
    store.set_band(target_id, band_id, user["id"])
    governance.record_audit(user["id"], user["role"], "band_set", f"/people/{target_id}/band", details={"band": band_id})


def reachable(framework_id: str, current: str, target: str) -> str | None:
    """The purpose when target is a valid next step from current, else None."""
    if current == target:
        return "baseline"
    a, b = store.band(framework_id, current), store.band(framework_id, target)
    if not a or not b:
        return None
    if a["track"] == b["track"] and b["rank"] == a["rank"] + 1:
        return "promotion"
    gate = store.readiness_gates(framework_id, current, target)
    if gate:
        return "lateral" if gate[0]["lateral"] or a["rank"] >= b["rank"] else "promotion"
    return None


def _seed_for(cycle_id: str) -> int:
    return int(hashlib.sha256(cycle_id.encode()).hexdigest()[:8], 16)


def _seeded_covers(band_id: str, framework_id: str) -> set[tuple[str, str]]:
    b = store.band(framework_id, band_id) or {}
    covers = {("C1", "H1")}
    if b.get("track") == "M" or b.get("rank", 0) >= 3:  # B4 and above (and the M track)
        covers.add(("C8", "H1"))
    return covers


def build_paper(cycle_id: str, framework_id: str, band_id: str, user_id: str | None = None) -> dict:
    """Tier 1 paper for the target band: the person's job-skill questions (SME-approved bank, per job
    profile), knowledge / SJT items per (competency, skill), the C3 policy + SJT set, one seeded-error
    pack and the work tasks. Only SME-approved items are used."""
    expect = store.expectations(framework_id, band_id)
    items = store.cap_items(status="approved")
    rng = random.Random(cycle_id)
    by_skill: dict[tuple[str, str], list[dict]] = {}
    for item in items:
        by_skill.setdefault((item["comp_id"], item["skill_code"]), []).append(item)
    chosen, needs = [], []
    seeded = _seeded_covers(band_id, framework_id)
    for comp_id, exp in sorted(expect.items(), key=lambda kv: int(kv[0][1:])):
        if exp["depth"] == "GATE":
            continue
        for code in SKILL_CODES:
            pool = [i for i in by_skill.get((comp_id, code), []) if i["item_type"] in ("mcq", "sjt")]
            pool.sort(key=lambda i: i["question_id"])
            rng.shuffle(pool)
            chosen += [i["question_id"] for i in pool[:3]]
            if not pool and (comp_id, code) not in seeded and exp["depth"] == "AUTOMATED":
                needs.append([comp_id, code])
    policy = sorted((i for i in items if i["comp_id"] == "C3" and i["item_type"] == "policy"), key=lambda i: i["question_id"])
    c3_sjt = sorted((i for i in items if i["comp_id"] == "C3" and i["item_type"] == "sjt"), key=lambda i: i["question_id"])
    if not policy or not c3_sjt:
        raise CapabilityError("CAP_NO_ITEMS", "The C3 Responsible-AI gate needs SME-approved policy and SJT items before a "
                                              "cycle can start. Ask an SME to approve some in Capability Items.")
    rng.shuffle(policy)
    rng.shuffle(c3_sjt)
    chosen += [i["question_id"] for i in policy[:8]] + [i["question_id"] for i in c3_sjt[:4]]
    role, skill_items, job_skills = pick_skill_items(user_id) if user_id else (None, [], [])
    # The seeded-error data pack only where the work is data-heavy (or C1 is DEEP at the grade). Elsewhere C1 is
    # gauged by its questions above and a planted inconsistency in one simulation scenario.
    pack_id = None
    if not user_id or needs_data_pack(job_skills, expect):
        seeded_mod = agent_modules.seeded_error()
        rows, key = seeded_mod.build_pack(band_id, _seed_for(cycle_id))
        pack_id = store.save_pack(band_id=band_id, seed=_seed_for(cycle_id), rows=rows, key=key)
    return {"items": chosen, "pack_id": pack_id, "needs_items": needs,
            "seeded_covers": sorted(map(list, seeded)) if pack_id else [],
            "tasks": pick_work_tasks(cycle_id, framework_id, band_id, coding=needs_coding(job_skills)),
            "role": role, "skill_items": skill_items, "job_skills": job_skills}


DATA_SKILL_WORDS = ("reconcil", "report", "data", "analy", "validation", "quality", "variance", "forecast",
                    "consolidation", "audit", "controls", "close", "journal", "statement")


def needs_data_pack(job_skills: list[dict] | None, expect: dict) -> bool:
    if (expect.get("C1") or {}).get("depth") == "DEEP":
        return True
    names = " ".join(f" {str(s.get('skill') or '').lower()} " for s in job_skills or [])
    return any(word in names for word in DATA_SKILL_WORDS)


# A coding / SQL task only when the job profile asks for that kind of skill.
CODING_SKILL_WORDS = ("sql", "python", "coding", "programming", "script", "automation", "automate", "power query",
                      "rpa", "macro", "vba", "data wrangling", "machine learning", "low-code", "low code", "dax")


def needs_coding(job_skills: list[dict] | None) -> bool:
    names = " ".join(f" {str(s.get('skill') or '').lower()} " for s in job_skills or [])
    return any(word in names for word in CODING_SKILL_WORDS)


# ---------------------------------------------------------------------------
# Job skills inside the capability assessment. One assessment gauges both: Tier 1 Part A asks the
# person's job-profile skill questions (SME-approved bank), each skill sitting in its pillar and
# competency; Tier 2 grounds the interview in those skills; Tier 3 the assessor confirms each skill's
# level; Tier 4 the decision writes them to the skill record (TNI).
# ---------------------------------------------------------------------------

SKILL_ITEMS = 10  # job-skill questions per Tier 1


def _seen_skill_items(user_id: str) -> set[str]:
    seen = set()
    for cyc in store.list_cycles(user_ids=[user_id], limit=200):
        seen |= {i["bank_question_id"] for i in (_paper(cyc).get("skill_items") or [])}
    try:
        seen |= db.seen_bank_questions(user_id)
    except Exception:  # noqa: BLE001 -- no legacy assessment tables: nothing seen there
        pass
    return seen


def pick_skill_items(user_id: str) -> tuple[dict | None, list[dict], list[dict]]:
    """(job profile, the Part A questions, every job skill with its competency). Unassessed skills first,
    one question per skill before any gets a second, fresh questions before ones seen before."""
    from services import capability_taxonomy, question_bank, tni

    try:
        role = tni.current_role(user_id)
        plan = tni.employee_tni(user_id)
    except Exception:  # noqa: BLE001 -- a person with no job profile: capability items only
        return None, [], []
    if not role:
        return None, [], []
    skills = plan["skills"] if plan and plan.get("role_id") == role["role_id"] else []
    job_skills = [{"skill": s["skill"], "comp_id": capability_taxonomy.comp_of(capability_taxonomy.normalise(s.get("capability"), s["skill"])),
                   "target": s.get("target"), "current": s.get("current") if s.get("assessed") else None,
                   "is_critical": bool(s.get("is_critical"))} for s in skills]
    focus = [s["skill"] for s in skills if not s.get("assessed")]
    selection = question_bank.select_questions(role["role_id"], SKILL_ITEMS, None, focus, avoid=_seen_skill_items(user_id))
    items = [{"bank_question_id": q["question_id"], "skill": q["skill"], "target_level": int(q["target_level"] or 3),
              "is_critical": bool(q["is_critical"])} for q in selection["selected"]]
    db.mark_bank_questions_used([i["bank_question_id"] for i in items])
    return {"role_id": role["role_id"], "role_name": role["role_name"]}, items, job_skills


def score_job_skills(cycle: dict, paper: dict, answers: dict[str, str], risk: str | None) -> list[dict]:
    """Part A, per skill: % correct (medium integrity risk: points off, as in the skill assessment), the
    level the questions tested, whether it was demonstrated and the level proposed for the assessor."""
    from services import capability_taxonomy, integrity, progression, tni

    bank = {i["bank_question_id"]: db.get_bank_question(i["bank_question_id"]) for i in paper.get("skill_items") or []}
    per_skill: dict[str, dict] = {}
    for item in paper.get("skill_items") or []:
        question = bank.get(item["bank_question_id"])
        if not question:
            continue
        row = per_skill.setdefault(item["skill"], {"correct": 0, "total": 0, "tested": 0, "critical": False})
        row["total"] += 1
        row["tested"] = max(row["tested"], item["target_level"])
        row["critical"] = row["critical"] or item["is_critical"]
        given = (answers.get(item["bank_question_id"]) or "").strip().upper()[:1]
        row["correct"] += int(bool(given) and given == (question.get("correct_option") or "").strip().upper()[:1])
    try:
        plan = tni.employee_tni(cycle["user_id"]) or {"skills": []}
    except Exception:  # noqa: BLE001
        plan = {"skills": []}
    mine = {s["skill"].strip().lower(): s for s in plan["skills"]}
    points = integrity.MEDIUM_MCQ_PENALTY if risk == "medium" else 0
    out = []
    for skill, row in per_skill.items():
        pct = round(100 * row["correct"] / row["total"], 1)
        judged = max(pct - points, 0)
        demonstrated = judged >= progression.PASS_PCT and risk != "high"
        tested = max(row["tested"], 1)
        known = mine.get(skill.strip().lower())
        out.append({"skill": skill, "comp_id": capability_taxonomy.comp_of(capability_taxonomy.normalise(
                        (known or {}).get("capability"), skill)),
                    "correct": row["correct"], "total": row["total"], "pct": pct, "judged": judged if points else None,
                    "tested_level": tested, "demonstrated": demonstrated, "is_critical": row["critical"],
                    "proposed_level": tested if demonstrated else progression._shown_level(tested, judged, None),
                    "previous_level": known["current"] if known and known.get("assessed") else None,
                    "target_level": (known or {}).get("target")})
    return sorted(out, key=lambda r: (r["comp_id"] or "", r["skill"]))


# ---------------------------------------------------------------------------
# Work tasks (Tier 1, Part C): a communication task and a coding task, auto-assigned by the
# expected level of C10 and C2 at the target grade, scored by Agent 4 against the level anchors.
# ---------------------------------------------------------------------------

WORK_TASKS_PATH = Path(__file__).resolve().parents[2] / "data" / "capability" / "work_tasks.json"
WORK_KINDS = (("communication", "C10", "H1"), ("coding", "C2", "H2"))
MAX_WORK_CHARS = 8000


def work_task_bank() -> list[dict]:
    try:
        return json.loads(WORK_TASKS_PATH.read_text(encoding="utf-8")).get("tasks") or []
    except (OSError, ValueError):
        return []


def pick_work_tasks(cycle_id: str, framework_id: str, band_id: str, *, coding: bool = False) -> list[dict]:
    """The coding / SQL task when the job profile needs it, at the expected level; deterministic per cycle.
    Written communication is part of the Tier 2 simulation (a scenario asks for the message), not a task."""
    expect = store.expectations(framework_id, band_id)
    bank = work_task_bank()
    rng = random.Random(f"work:{cycle_id}")
    picked = []
    for kind, comp_id, code in WORK_KINDS:
        if kind != "coding" or not coding:
            continue
        exp = expect.get(comp_id)
        if not exp:
            continue
        level = exp["expected_level"]
        fits = sorted((t for t in bank if t.get("kind") == kind and t.get("comp_id") == comp_id
                       and t.get("min_level", 0) <= level <= t.get("max_level", 7)), key=lambda t: t["task_id"])
        if not fits:
            continue
        task = dict(rng.choice(fits))
        anchors = store.anchors(framework_id, comp_id)
        task.update(skill_code=code, expected_level=level, depth=exp["depth"],
                    anchor=(anchors.get(level) or {}).get("hard", ""))
        picked.append(task)
    return picked


def work_score(average: float | None) -> int | None:
    """Rubric average (1-5, 3 = the expected level) to a 1-3-5 band-relative skill score."""
    if average is None:
        return None
    for limit, score in ((1.75, 1), (2.5, 2), (3.5, 3), (4.25, 4)):
        if average < limit:
            return score
    return 5


def _anchor_text(framework_id: str, comp_id: str, level: int) -> str:
    anchors = store.anchors(framework_id, comp_id)
    lines = []
    for lv, label in ((level, "expected, score 3"), (level - 1, "one below, score 1-2"), (level + 1, "one above, score 5")):
        if (anchors.get(lv) or {}).get("hard"):
            lines.append(f"L{lv} ({label}): {anchors[lv]['hard']}")
    return "\n".join(lines)


def _clean_work(text: str) -> str:
    """Keeps indentation and line breaks (code), drops control characters, caps the length."""
    text = str(text or "").replace("\r\n", "\n")
    return "".join(ch for ch in text if ch in "\n\t" or ch >= " ")[:MAX_WORK_CHARS].strip("\n")


def _review_work(task: dict, text: str, language: str, framework_id: str) -> dict:
    anchors = _anchor_text(framework_id, task["comp_id"], task["expected_level"])
    try:
        if task["kind"] == "coding":
            challenge = {"title": task["title"], "prompt": task["prompt"], "language": language,
                         "rubric": f"{task.get('rubric', '')}\nLevel anchors (score 3 = meets the expected level):\n{anchors}"[:3000],
                         "starter_code": task.get("starter_code") or "", "difficulty": f"L{task['expected_level']}"}
            return api_client.backend_code_review(challenge, text, language) or {}
        return api_client.backend_written_review({"title": task["title"], "prompt": task["prompt"],
                                                  "rubric": task.get("rubric", ""), "anchors": anchors}, text) or {}
    except BackendAPIError:
        return {"generated_by": "unavailable", "summary": "The AI reviewer is unavailable; the assessor scores this work."}


def score_work(cycle_id: str, framework_id: str, tasks: list[dict], work: dict) -> dict:
    """Reviews every assigned task (in parallel) and stores its score: 'auto' when the competency is
    AUTOMATED at the target grade, otherwise an 'ai_draft' the assessor confirms. Unanswered = 1."""
    from concurrent.futures import ThreadPoolExecutor

    jobs = {}
    for task in tasks:
        answer = work.get(task["task_id"]) or {}
        text = _clean_work(answer.get("text"))
        language = answer.get("language") if answer.get("language") in (task.get("languages") or []) else \
            ((task.get("languages") or ["python"])[0] if task["kind"] == "coding" else "")
        jobs[task["task_id"]] = (task, text, language)
    results: dict[str, dict] = {}
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = {tid: pool.submit(_review_work, task, text, lang, framework_id)
                   for tid, (task, text, lang) in jobs.items() if text}
        for tid, future in futures.items():
            results[tid] = future.result()
    out = {}
    for tid, (task, text, language) in jobs.items():
        review = results.get(tid) or {"generated_by": "static", "average": 1.0, "summary": "Not attempted."}
        score = work_score(review.get("average")) if review.get("generated_by") in ("agent", "static") else None
        source = "auto" if task["depth"] == "AUTOMATED" else "ai_draft"
        if score is not None:
            store.add_score(cycle_id, task["comp_id"], task["skill_code"], score, source, scored_by="work_task",
                            rationale=f"Work task {task['task_id']} ({task['title']}): {sanitise_text(review.get('summary'), 300)}",
                            evidence_refs=[{"kind": "work_task", "task_id": tid, "average": review.get("average"),
                                            "verdict": review.get("verdict")}])
        out[tid] = {"task_id": tid, "kind": task["kind"], "comp_id": task["comp_id"], "skill_code": task["skill_code"],
                    "title": task["title"], "expected_level": task["expected_level"], "language": language, "text": text,
                    "score": score, "source": source if score is not None else None,
                    "review": {k: review.get(k) for k in ("generated_by", "scores", "average", "verdict", "summary",
                                                          "strengths", "issues", "flags")}}
    return out


def start_cycle(*, user_id: str, target_band: str | None, assessor_id: str | None, user: dict) -> str:
    if user["role"] not in STARTERS:
        raise PermissionError("Access restricted")
    fw = store.require_framework()
    person = db.get_user(user_id)
    if not person:
        raise CapabilityError("CAP_UNKNOWN", "Unknown person.", 404)
    if not can_manage(person, user):
        raise PermissionError("Access restricted")
    current = store.get_band(user_id)
    if not current:
        raise CapabilityError("CAP_NO_BAND", "Set this person's band first.")
    target = target_band or current
    purpose = reachable(fw["framework_id"], current, target)
    if not purpose:
        raise CapabilityError("CAP_TARGET", f"{target} isn't the next step from {current}.")
    # The person's line manager reviews the completed assessment (as in the MVP's validation queue); the
    # assessor chosen at start reviews only when there's no line manager.
    if person.get("manager_id") and person["manager_id"] != user_id:
        assessor_id = person["manager_id"]
    if not assessor_id:
        raise CapabilityError("CAP_ASSESSOR", "This person has no line manager: choose who will review the assessment.")
    if assessor_id not in {u["user_id"] for u in assessor_options()}:
        raise CapabilityError("CAP_ASSESSOR", "The assessor must be a manager, leader or HR partner.")
    if assessor_id == user_id:
        # Scoring yourself is blocked in every SoD mode: a self-scored verdict has no value.
        raise role_grants.SoDError("You can't assess yourself. Choose another assessor.")
    open_cycles = store.list_cycles(user_ids=[user_id], statuses=("tier1", "tier2", "confirming"))
    if open_cycles:
        raise CapabilityError("CAP_OPEN_CYCLE", f"{person['full_name']} already has an open cycle ({open_cycles[0]['cap_cycle_id']}).")
    from services import integrity
    opens = integrity.cap_cool_off_until(user_id, store.list_cycles(user_ids=[user_id], limit=50))
    if opens:
        raise CapabilityError("CAP_COOL_OFF", f"{person['full_name']}'s last assessment had a high-risk integrity record. "
                                              f"A new one opens on {opens.isoformat()}.")
    cycle_id = store.insert_cycle(user_id=user_id, framework_id=fw["framework_id"], current_band=current, target_band=target,
                                  purpose=purpose, assessor_id=assessor_id, created_by=user["id"])
    try:
        paper = build_paper(cycle_id, fw["framework_id"], target, user_id=user_id)
    except CapabilityError:
        store.update_cycle(cycle_id, status="cancelled", cancel_reason="No C3 gate items were available at start.")
        raise
    store.update_cycle(cycle_id, tier1_json=json.dumps({"paper": paper}))
    governance.record_audit(user["id"], user["role"], "cap_cycle_started", f"/cap/cycles/{cycle_id}",
                            details={"subject": user_id, "target": target, "purpose": purpose, "assessor": assessor_id})
    engagement.notify([user_id], "capability", f"Capability assessment for {target}",
                      "Your capability assessment is ready: start with the Tier 1 test.", f"/cap/cycles/{cycle_id}")
    engagement.notify([assessor_id], "capability", f"You assess {person['full_name']} for {target}",
                      "You'll confirm their Tier 2 scores once the interview is done.", f"/cap/cycles/{cycle_id}")
    return cycle_id


def cancel_cycle(cycle_id: str, reason: str, user: dict) -> None:
    cycle = _cycle(cycle_id)
    if not can_manage(cycle, user) and user["id"] != cycle["created_by"]:
        raise PermissionError("Access restricted")
    reason = sanitise_text(reason, 400)
    if len(reason) < 10:
        raise CapabilityError("CAP_REASON", "Give a reason (10+ characters).")
    if not store.update_cycle(cycle_id, expect_status=("tier1", "tier2", "confirming"), status="cancelled", cancel_reason=reason):
        raise CapabilityError("CAP_STATUS", "This cycle is already closed.", 409)
    governance.record_audit(user["id"], user["role"], "cap_cycle_cancelled", f"/cap/cycles/{cycle_id}", details={"reason": reason})


def _cycle(cycle_id: str) -> dict:
    cycle = store.get_cycle(sanitise_text(cycle_id, 40))
    if not cycle:
        raise CapabilityError("CAP_UNKNOWN", "Unknown capability cycle.", 404)
    return cycle


def _paper(cycle: dict) -> dict:
    return (json.loads(cycle.get("tier1_json") or "{}") or {}).get("paper") or {}


# ---------------------------------------------------------------------------
# Tier 1
# ---------------------------------------------------------------------------

def tier1_paper(cycle_id: str, user: dict) -> dict:
    cycle = _cycle(cycle_id)
    if user["id"] != cycle["user_id"]:
        raise PermissionError("Access restricted")
    if cycle["status"] != "tier1":
        raise CapabilityError("CAP_TIER1_TWICE", "Your answers were already submitted.", 409)
    paper = _paper(cycle)
    items = {i["question_id"]: i for i in store.cap_items(status=None)}
    questions = []
    for qid in paper.get("items", []):
        item = items.get(qid)
        if not item:
            continue
        # Never the key: only the stem and the options leave the server.
        questions.append({"question_id": qid, "item_type": item["item_type"], "comp_id": item["comp_id"],
                          "stem": item["question_text"],
                          "options": [item["option_a"], item["option_b"], item["option_c"], item["option_d"]]})
    pack = store.get_pack(paper["pack_id"]) if paper.get("pack_id") else None
    seeded_mod = agent_modules.seeded_error()
    tasks = [{k: t.get(k) for k in ("task_id", "kind", "comp_id", "skill_code", "title", "prompt", "languages", "starter_code",
                                    "expected_level", "anchor")} for t in paper.get("tasks") or []]
    comp_of_skill = {s["skill"]: s.get("comp_id") for s in paper.get("job_skills") or []}
    skill_questions = []
    for item in paper.get("skill_items") or []:
        q = db.get_bank_question(item["bank_question_id"])
        if q:  # never the key
            skill_questions.append({"question_id": item["bank_question_id"], "skill": item["skill"],
                                    "comp_id": comp_of_skill.get(item["skill"]), "level": item["target_level"],
                                    "stem": q["question_text"], "options": [q["option_a"], q["option_b"], q["option_c"], q["option_d"]]})
    for q in skill_questions:
        q["seconds"] = item_seconds("skill", q["level"])
    for q in questions:
        q["seconds"] = item_seconds(q["item_type"])
    for t in tasks:
        t["seconds"] = task_seconds(t["kind"], t.get("expected_level") or 3)
    rows = pack["rows"] if pack else []
    timing = {"questions": sum(q["seconds"] for q in skill_questions + questions),
              "pack": max(PACK_MIN_SECONDS, PACK_ROW_SECONDS * len(rows)) if rows else 0,
              "tasks": sum(t["seconds"] for t in tasks)}
    started = _tier1_started(cycle)
    # One question set: job-skill and capability questions mixed in a fixed per-cycle order, with nothing
    # telling the person which is which (the scoring knows).
    mixed = ([{"name": f"s_{q['question_id']}", "stem": q["stem"], "options": q["options"], "seconds": q["seconds"],
               "sjt": False} for q in skill_questions]
             + [{"name": f"q_{q['question_id']}", "stem": q["stem"], "options": q["options"], "seconds": q["seconds"],
                 "sjt": q["item_type"] == "sjt"} for q in questions])
    random.Random(f"order:{cycle['cap_cycle_id']}").shuffle(mixed)
    return {"cycle": cycle, "questions": questions, "pack_rows": rows, "items": mixed,
            "pack_columns": seeded_mod.COLUMNS, "flag_choices": seeded_mod.FLAG_CHOICES, "tasks": tasks,
            "role": paper.get("role"), "skill_questions": skill_questions, "timing": timing,
            "elapsed": max(0, int((datetime.now(timezone.utc) - started).total_seconds()))}


# Time budgets: the test is time bound, by how much each item asks of the person.
SKILL_ITEM_SECONDS = {1: 60, 2: 60, 3: 75, 4: 90, 5: 120}
CAP_ITEM_SECONDS = {"mcq": 75, "sjt": 120, "policy": 60}
PACK_ROW_SECONDS, PACK_MIN_SECONDS = 20, 240
TASK_MINUTES = {"communication": ((2, 10), (4, 15), (7, 20)), "coding": ((2, 12), (4, 20), (7, 25))}
TIME_GRACE_SECONDS = 120


def item_seconds(item_type: str, level: int | None = None) -> int:
    if item_type == "skill":
        return SKILL_ITEM_SECONDS.get(max(1, min(5, int(level or 3))), 75)
    return CAP_ITEM_SECONDS.get(item_type, 75)


def task_seconds(kind: str, level: int) -> int:
    return 60 * next(minutes for top, minutes in TASK_MINUTES.get(kind, TASK_MINUTES["communication"]) if level <= top)


def _tier1_started(cycle: dict) -> datetime:
    """When the person first opened Tier 1 (stored once), so a reload doesn't restart the clock."""
    tier1 = json.loads(cycle.get("tier1_json") or "{}") or {}
    if not tier1.get("started_at"):
        tier1["started_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        store.update_cycle(cycle["cap_cycle_id"], tier1_json=json.dumps(tier1))
    return datetime.fromisoformat(tier1["started_at"])


def _item_credit(item: dict, answer: str | None) -> float:
    answer = (answer or "").strip().upper()[:1]
    if item["item_type"] == "sjt":
        meta = item.get("item") or {}
        best = (meta.get("best_key") or item.get("correct_option") or "").upper()
        worst = (meta.get("worst_key") or "").upper()
        if not answer:
            return 0.0
        return 1.0 if answer == best else (0.0 if answer == worst else 0.5)
    return 1.0 if answer and answer == (item.get("correct_option") or "").upper() else 0.0


def submit_tier1(cycle_id: str, answers: dict[str, str], flags: list[dict], user: dict, integrity: dict | None = None,
                 work: dict | None = None, skill_answers: dict[str, str] | None = None) -> dict:
    from services import integrity as proctoring

    cycle = _cycle(cycle_id)
    if user["id"] != cycle["user_id"]:
        raise PermissionError("Access restricted")
    if cycle["status"] != "tier1" or store.get_attempt(cycle_id):
        raise CapabilityError("CAP_TIER1_TWICE", "Your answers were already submitted.", 409)
    fw = store.require_framework(cycle["framework_id"])
    cut = fw["cut_scores"]
    paper = _paper(cycle)
    # The proctoring record so far decides the penalty, exactly as in the skill assessment:
    # medium risk -> points off every question score; high risk -> held at the decision (Tier 4).
    record = proctoring.summary(cycle_id)
    risk = record["risk"] if record and record.get("proctored") else None
    points = proctoring.MEDIUM_MCQ_PENALTY if risk == "medium" else 0
    job_skills = score_job_skills(cycle, paper, skill_answers or {}, risk)
    items = {i["question_id"]: i for i in store.cap_items(status=None)}
    groups: dict[tuple[str, str], list[float]] = {}
    policy, c3_sjt = [], []
    for qid in paper.get("items", []):
        item = items.get(qid)
        if not item:
            continue
        credit = _item_credit(item, answers.get(qid))
        if item["comp_id"] == "C3":
            (policy if item["item_type"] == "policy" else c3_sjt).append(credit)
        else:
            groups.setdefault((item["comp_id"], item["skill_code"]), []).append(credit)
    seeded_mod = agent_modules.seeded_error()
    pack = store.get_pack(paper["pack_id"]) if paper.get("pack_id") else None
    attempt = None
    if pack:
        attempt = seeded_mod.score_attempt(pack["key"], flags, cut.get("seeded") or {})
        store.save_attempt(pack_id=pack["pack_id"], cycle_id=cycle_id, flags=flags, result=attempt)
    summary = {}
    expect = store.expectations(fw["framework_id"], cycle["target_band"])
    for (comp_id, code), credits in groups.items():
        if comp_id not in expect:
            continue
        pct = 100 * sum(credits) / len(credits)
        score = pct_to_score(max(pct - points, 0), cut)
        penalty = f", {points} points off for the integrity record" if points else ""
        store.add_score(cycle_id, comp_id, code, score, "auto", scored_by="tier1",
                        rationale=f"Tier 1: {pct:.0f}% on {len(credits)} item(s) ({cut.get('source', 'cut-scores')}){penalty}",
                        evidence_refs=[{"kind": "tier1", "items": len(credits), "pct": round(pct, 1)}])
        summary[f"{comp_id}/{code}"] = {"pct": round(pct, 1), "score": score}
    if attempt:
        for comp_id, code in paper.get("seeded_covers") or [["C1", "H1"]]:
            if comp_id in expect:
                store.add_score(cycle_id, comp_id, code, attempt["score"], "auto", scored_by="tier1",
                                rationale=f"Seeded-error pack: caught {attempt['caught']} of {attempt['caught'] + attempt['missed']}, "
                                          f"{attempt['false_flags']} false flag(s)",
                                evidence_refs=[{"kind": "attempt", "pack_id": pack["pack_id"], **attempt}])
                summary[f"{comp_id}/{code}"] = {"seeded": attempt}
    # Part C after the items: a work sample is stronger evidence, so its score is the newer row.
    work_results = score_work(cycle_id, fw["framework_id"], [t for t in paper.get("tasks") or [] if t.get("comp_id") in expect],
                              work or {})
    policy_pct = 100 * sum(policy) / len(policy) if policy else 0.0
    sjt_pct = 100 * sum(c3_sjt) / len(c3_sjt) if c3_sjt else 0.0
    gate_cut = cut.get("gate") or {"policy_pct": 80, "sjt_pct": 70}
    passed = bool(policy) and bool(c3_sjt) and policy_pct >= gate_cut["policy_pct"] and sjt_pct >= gate_cut["sjt_pct"]
    store.set_gate(cycle_id, policy_pct, sjt_pct, passed)
    # Tier 2 is the workplace simulation (built when the person opens it), covering every AI_INTERVIEW and
    # DEEP competency inside job-skill scenarios.
    tier1 = json.loads(cycle.get("tier1_json") or "{}")
    tier1["result"] = {"groups": summary, "gate": {"policy_pct": round(policy_pct, 1), "sjt_pct": round(sjt_pct, 1), "passed": passed},
                       "integrity": {k: int(v) for k, v in (integrity or {}).items() if str(v).isdigit()},
                       "proctoring": {"risk": risk, "points": points},
                       "answered": sum(1 for v in answers.values() if v) + sum(1 for v in (skill_answers or {}).values() if v),
                       "skills": {"demonstrated": sum(r["demonstrated"] for r in job_skills), "total": len(job_skills)},
                       "work": {tid: {k: w[k] for k in ("title", "kind", "comp_id", "skill_code", "score")}
                                for tid, w in work_results.items()}}
    tier1["work"] = work_results
    tier1["skills"] = job_skills
    if tier1.get("started_at"):  # time used against the budget (the page ends each part when its time runs out)
        used = int((datetime.now(timezone.utc) - datetime.fromisoformat(tier1["started_at"])).total_seconds())
        rows = len((store.get_pack(paper["pack_id"]) or {}).get("rows") or []) if paper.get("pack_id") else 0
        budget = (sum(item_seconds("skill", i["target_level"]) for i in paper.get("skill_items") or [])
                  + sum(item_seconds((items.get(q) or {}).get("item_type", "mcq")) for q in paper.get("items", []))
                  + (max(PACK_MIN_SECONDS, PACK_ROW_SECONDS * rows) if rows else 0)
                  + sum(task_seconds(t["kind"], t.get("expected_level") or 3) for t in paper.get("tasks") or []))
        tier1["result"]["time"] = {"used_seconds": used, "budget_seconds": budget,
                                   "late_seconds": max(0, used - budget - TIME_GRACE_SECONDS)}
    if not store.update_cycle(cycle_id, expect_status="tier1", status="tier2", tier1_json=json.dumps(tier1)):
        raise CapabilityError("CAP_TIER1_TWICE", "Your answers were already submitted.", 409)
    governance.record_audit(user["id"], user["role"], "cap_tier1_submitted", f"/cap/cycles/{cycle_id}/tier1",
                            details={"gate_passed": passed})
    return tier1["result"]


# ---------------------------------------------------------------------------
# Tier 2: Agent 4 structured interview
# ---------------------------------------------------------------------------

def _comp(framework_id: str, comp_id: str) -> dict:
    comp = next((c for c in store.competencies(framework_id) if c["comp_id"] == comp_id), None)
    if not comp:
        raise CapabilityError("CAP_UNKNOWN", "Unknown competency.", 404)
    return comp


def _interview_payload(cycle: dict, comp_id: str) -> dict:
    fw = store.require_framework(cycle["framework_id"])
    comp = _comp(fw["framework_id"], comp_id)
    exp = store.expectations(fw["framework_id"], cycle["target_band"])[comp_id]
    level = exp["expected_level"]
    all_anchors = store.anchors(fw["framework_id"], comp_id)
    band = store.band(fw["framework_id"], cycle["target_band"]) or {}
    # The person's own job skills placed in this competency: the interview's workplace scenarios use them.
    job_skills = [s["skill"] for s in _paper(cycle).get("job_skills") or [] if s.get("comp_id") == comp_id][:12]
    return {
        "comp": {"comp_id": comp_id, "name": comp["name"], "question": comp["question"],
                 "skills": [{"skill_code": s["skill_code"], "kind": s["kind"], "name": s["name"]} for s in comp["skills"]],
                 "job_skills": job_skills},
        "band": {"band_id": band.get("band_id", cycle["target_band"]), "title": band.get("title", ""),
                 "scope": band.get("scope", ""), "expected_level": level, "depth": exp["depth"]},
        "anchors": {str(lv): all_anchors[lv] for lv in (level - 1, level, level + 1) if lv in all_anchors},
    }


def interview_targets(cycle: dict) -> list[dict]:
    fw = store.require_framework(cycle["framework_id"])
    expect = store.expectations(fw["framework_id"], cycle["target_band"])
    comps = {c["comp_id"]: c for c in store.competencies(fw["framework_id"])}
    ivs = store.interviews(cycle["cap_cycle_id"])
    out = []
    for comp_id, exp in sorted(expect.items(), key=lambda kv: comps[kv[0]]["sort_order"]):
        if exp["depth"] in ("DEEP", "AI_INTERVIEW"):
            out.append({"comp_id": comp_id, "name": comps[comp_id]["name"], "depth": exp["depth"],
                        "expected_level": exp["expected_level"], "interview": ivs.get(comp_id)})
    return out


def _advance_if_interviews_done(cycle_id: str) -> bool:
    ivs = store.interviews(cycle_id)
    if ivs and all(iv["status"] != "open" for iv in ivs.values()):
        return store.update_cycle(cycle_id, expect_status="tier2", status="confirming")
    return False


def interview_view(cycle_id: str, comp_id: str, user: dict) -> dict:
    cycle = _cycle(cycle_id)
    if user["id"] != cycle["user_id"]:
        raise PermissionError("Access restricted")
    if cycle["status"] != "tier2":
        raise CapabilityError("CAP_STATUS", "The interview stage is not open for this cycle.", 409)
    iv = store.get_interview(cycle_id, comp_id)
    if not iv:
        raise CapabilityError("CAP_UNKNOWN", "No interview for that competency in this cycle.", 404)
    notice = None
    if iv["status"] == "open" and not iv["transcript"]:
        notice = _agent_turn(cycle, comp_id, iv)
        iv = store.get_interview(cycle_id, comp_id)
    payload = _interview_payload(cycle, comp_id)
    budget = interview_seconds(payload["band"]["expected_level"])
    opened = next((t.get("at") for t in iv["transcript"] if t.get("at")), None)
    used = int((datetime.now(timezone.utc) - datetime.fromisoformat(opened)).total_seconds()) if opened else 0
    return {"cycle": cycle, "interview": iv, "comp": payload["comp"], "band": payload["band"], "notice": notice,
            "targets": interview_targets(cycle), "budget": budget, "seconds_left": max(0, budget - used)}


def interview_seconds(expected_level: int) -> int:
    """Time for one competency's interview: more for a higher expected level (6 + level minutes, max 12)."""
    return 60 * min(12, 6 + int(expected_level or 3))


def _agent_turn(cycle: dict, comp_id: str, iv: dict) -> str | None:
    """Asks Agent 4 for the next question (or completion). Returns a user-facing notice or None."""
    payload = _interview_payload(cycle, comp_id)
    probes_left = MAX_PROBES - iv["probes_used"]
    opening = not iv["transcript"]
    try:
        result = api_client.backend_cap_interview_turn({**payload, "transcript": iv["transcript"],
                                                         "probes_left": probes_left}) or {}
    except BackendAPIError:
        store.save_interview(cycle["cap_cycle_id"], comp_id, status="failed")
        _advance_if_interviews_done(cycle["cap_cycle_id"])
        return "The AI interviewer is unavailable. The assessor will score this competency directly."
    question = sanitise_text(result.get("question"), 800)
    if result.get("done") and not opening or not question:
        return _close_interview(cycle, comp_id)
    transcript = iv["transcript"] + [{"role": "agent", "text": question, "at": store.now()}]
    store.save_interview(cycle["cap_cycle_id"], comp_id, transcript=transcript,
                         probes_used=iv["probes_used"] + (0 if opening else 1),
                         generated_by="agent" if result.get("generated_by") == "agent" else "rules")
    return None


def interview_answer(cycle_id: str, comp_id: str, answer: str, user: dict, *, finish: bool = False,
                     timed_out: bool = False) -> str | None:
    """timed_out: the competency's time ran out; whatever was typed is kept and the interview closes
    (with no answer at all, the assessor scores it directly)."""
    if timed_out:
        cycle = _cycle(cycle_id)
        if user["id"] != cycle["user_id"]:
            raise PermissionError("Access restricted")
        iv = store.get_interview(cycle_id, comp_id)
        if cycle["status"] != "tier2" or not iv or iv["status"] != "open":
            raise CapabilityError("CAP_STATUS", "This interview is already closed.", 409)
        text = " ".join(str(answer or "").split())[:3000]
        if text:
            iv["transcript"].append({"role": "candidate", "text": text, "at": store.now()})
            store.save_interview(cycle_id, comp_id, transcript=iv["transcript"])
        if any(t["role"] == "candidate" for t in iv["transcript"]):
            _close_interview(cycle, comp_id)
        else:
            store.save_interview(cycle_id, comp_id, status="failed")
            _advance_if_interviews_done(cycle_id)
        return "Time is up for this competency; it is closed and goes to your assessor."
    cycle = _cycle(cycle_id)
    if user["id"] != cycle["user_id"]:
        raise PermissionError("Access restricted")
    if cycle["status"] != "tier2":
        raise CapabilityError("CAP_STATUS", "The interview stage is not open for this cycle.", 409)
    iv = store.get_interview(cycle_id, comp_id)
    if not iv or iv["status"] != "open":
        raise CapabilityError("CAP_STATUS", "This interview is already closed.", 409)
    text = " ".join(str(answer or "").split())[:3000]
    if text:
        if len(text) < 2:
            raise CapabilityError("CAP_ANSWER", "Write an answer before sending it.")
        iv["transcript"].append({"role": "candidate", "text": text, "at": store.now()})
        store.save_interview(cycle_id, comp_id, transcript=iv["transcript"])
    elif not finish:
        raise CapabilityError("CAP_ANSWER", "Write an answer before sending it.")
    if finish or iv["probes_used"] >= MAX_PROBES:
        if not any(t["role"] == "candidate" for t in iv["transcript"]):
            raise CapabilityError("CAP_ANSWER", "Answer the opening question at least once before finishing.")
        return _close_interview(cycle, comp_id)
    return _agent_turn(cycle, comp_id, store.get_interview(cycle_id, comp_id))


def verify_draft(draft: dict, transcript: list[dict], expected_level: int) -> list[str]:
    """Deterministic check of an Agent 4 draft (also run inside the agent)."""
    failures = []
    skills = draft.get("skills") if isinstance(draft, dict) else None
    if not isinstance(skills, list) or sorted(s.get("skill_code") for s in skills if isinstance(s, dict)) != list(SKILL_CODES):
        return ["the draft must score exactly H1, H2 and S1"]
    said = " ".join(" ".join(t["text"].split()).lower() for t in transcript if t.get("role") == "candidate")
    for s in skills:
        score, quote, level = s.get("score"), " ".join(str(s.get("quote") or "").split()).lower(), s.get("anchor_level")
        code = s.get("skill_code")
        if not isinstance(score, int) or isinstance(score, bool) or not 1 <= score <= 5:
            failures.append(f"{code}: score must be an integer 1-5")
            continue
        if not 8 <= len(quote) <= 300 or quote not in said:
            failures.append(f"{code}: the quote must be 8-300 characters copied word for word from the candidate")
        band_level = expected_level - 1 if score <= 2 else (expected_level + 1 if score == 5 else expected_level)
        if level != band_level:
            failures.append(f"{code}: anchor_level must be {band_level} for a score of {score}")
    return failures


# ---------------------------------------------------------------------------
# Tier 2: the workplace simulation. Scenarios are built from the person's own job skills (Part A's weakest
# and critical first); each also carries some of the pillar competencies the grade must show, and the last
# asks for a written message (communication). The AI assessor probes up to three times per scenario. When it
# is submitted, Agent 4 writes the job-skill evidence report and drafts each competency's 1-5 scores from
# the scenario that carried it; the assessor confirms everything in Tier 3.
# ---------------------------------------------------------------------------

SIM_SCENARIOS = {"B": 3, "P": 4, "M": 4}
SCENARIO_SECONDS = 600
SIM_TIMEOUT = 180
SIM_END = {**api_client.SCENARIO_END_REASONS, "time_up": "Time ran out for this scenario.",
           "exited": "Ended when you chose Exit."}


def _tier1(cycle: dict) -> dict:
    return json.loads(cycle.get("tier1_json") or "{}") or {}


def _save_tier2(cycle_id: str, tier2: dict) -> None:
    tier1 = _tier1(store.get_cycle(cycle_id))
    tier1["tier2"] = tier2
    store.update_cycle(cycle_id, tier1_json=json.dumps(tier1))


def scenario_count(band_id: str) -> int:
    return SIM_SCENARIOS.get((band_id or "B")[:1], 3)


def sim_capabilities(cycle: dict, *, with_c1: bool = False) -> list[dict]:
    """The competencies the simulation must draw out: every DEEP / AI INTERVIEW one at the target grade,
    plus C10 Communication (the written message), C1 when there was no data pack (the planted
    inconsistency), and any competency Tier 1 left unscored (e.g. C2 when the role has no coding task)."""
    fw = store.require_framework(cycle["framework_id"])
    expect = store.expectations(fw["framework_id"], cycle["target_band"])
    names = {c["comp_id"]: c["name"] for c in store.competencies(fw["framework_id"])}
    wanted = [cid for cid, e in sorted(expect.items(), key=lambda kv: int(kv[0][1:])) if e["depth"] in ("DEEP", "AI_INTERVIEW")]
    scored = {(r["comp_id"], r["skill_code"]) for r in store.scores(cycle["cap_cycle_id"])} if cycle.get("cap_cycle_id") else set()
    unscored = [cid for cid, e in sorted(expect.items(), key=lambda kv: int(kv[0][1:]))
                if e["depth"] != "GATE" and cycle.get("cap_cycle_id") and any((cid, code) not in scored for code in SKILL_CODES)]
    for extra in (["C1"] if with_c1 else []) + ["C10"] + unscored:
        if extra in expect and extra not in wanted:
            wanted.insert(0, extra) if extra == "C1" else wanted.append(extra)
    out = []
    for cid in wanted:
        level = expect[cid]["expected_level"]
        anchor = store.anchors(fw["framework_id"], cid).get(level) or {}
        out.append({"comp_id": cid, "name": names.get(cid, cid), "expected_level": level,
                    "anchor": f"{anchor.get('hard', '')} {anchor.get('soft', '')}".strip()[:600]})
    return out


def _sim_cycle(tier2: dict) -> dict:
    """The shape api_client.get_simulation() reads."""
    return {"case_study": tier2.get("case_study"), "case_study_answers": tier2.get("state")}


_SIM_LOCKS: dict[str, threading.Lock] = {}
_SIM_LOCKS_GUARD = threading.Lock()
BACKGROUND_PREPARE = True  # tests switch it off


def prepare_simulation_soon(cycle_id: str) -> None:
    """Right after Tier 1: write the scenarios in the background, so the simulation opens without a wait."""
    if not BACKGROUND_PREPARE:
        return

    def run():
        try:
            prepare_simulation(store.get_cycle(cycle_id))
        except Exception:  # noqa: BLE001 -- the page builds them on open instead
            pass
    threading.Thread(target=run, daemon=True, name=f"sim-{cycle_id}").start()


def prepare_simulation(cycle: dict) -> dict:
    """Builds the scenarios once (Agent 4). If they can't be built the simulation is marked unavailable and
    the assessor scores the competencies directly. One build per cycle at a time."""
    tier2 = _tier1(cycle).get("tier2") or {}
    if tier2.get("case_study") or tier2.get("unavailable"):
        return tier2
    with _SIM_LOCKS_GUARD:
        lock = _SIM_LOCKS.setdefault(cycle["cap_cycle_id"], threading.Lock())
    with lock:
        cycle = store.get_cycle(cycle["cap_cycle_id"])  # another request may have built them meanwhile
        return _build_simulation(cycle)


def _build_simulation(cycle: dict) -> dict:
    tier1 = _tier1(cycle)
    tier2 = tier1.get("tier2") or {}
    if tier2.get("case_study") or tier2.get("unavailable"):
        return tier2
    role = (tier1.get("paper") or {}).get("role")
    skills = tier1.get("skills") or []
    score = {"by_skill": [{"skill": s["skill"], "pct": s["pct"], "is_critical": s["is_critical"],
                           "target_proficiency_level": s["tested_level"]} for s in skills],
             "overall_score_pct": round(sum(s["pct"] for s in skills) / len(skills), 1) if skills else None}
    if not role:
        tier2 = {"unavailable": "No job profile is on file, so there are no workplace scenarios; your assessor scores this part."}
    else:
        planted = not (tier1.get("paper") or {}).get("pack_id")  # no data pack: C1 through a planted inconsistency
        try:
            result = api_client.backend_case_studies(role["role_id"], score, max_questions=scenario_count(cycle["target_band"]),
                                                     capabilities=sim_capabilities(cycle, with_c1=planted), communication=True,
                                                     inconsistency=planted, timeout=SIM_TIMEOUT) or {}
        except BackendAPIError:
            result = {}
        if result.get("case_studies"):
            tier2 = {"case_study": result, "score": score,
                     "state": {"mode": "simulation", "transcripts": {}, "completed": {}, "started": {}}}
        else:
            tier2 = {"unavailable": "The AI assessor couldn't prepare the scenarios; your assessor scores this part directly."}
    _save_tier2(cycle["cap_cycle_id"], tier2)
    return tier2


def _require_simulation(cycle_id: str, user: dict) -> tuple[dict, dict]:
    cycle = _cycle(cycle_id)
    if user["id"] != cycle["user_id"]:
        raise PermissionError("Access restricted")
    if cycle["status"] != "tier2":
        raise CapabilityError("CAP_STATUS", "The workplace simulation is not open for this assessment.", 409)
    return cycle, prepare_simulation(cycle)


def simulation_view(cycle_id: str, user: dict) -> dict:
    cycle, tier2 = _require_simulation(cycle_id, user)
    if tier2.get("unavailable"):
        return {"cycle": cycle, "sim": None, "unavailable": tier2["unavailable"], "seconds_left": 0}
    sim = api_client.get_simulation(_sim_cycle(tier2))
    for s in sim["scenarios"]:
        s["end_reason"] = SIM_END.get(tier2["state"]["completed"].get(s["question_id"]), s["end_reason"])
    seconds_left = 0
    current = sim["current"]
    if current:
        started = tier2["state"].setdefault("started", {})
        if current["question_id"] not in started:
            started[current["question_id"]] = store.now()
            _save_tier2(cycle_id, tier2)
        used = (datetime.now(timezone.utc) - datetime.fromisoformat(started[current["question_id"]])).total_seconds()
        seconds_left = max(0, int(SCENARIO_SECONDS - used))
    return {"cycle": cycle, "sim": sim, "unavailable": None, "seconds_left": seconds_left, "budget": SCENARIO_SECONDS}


def simulation_respond(cycle_id: str, question_id: str, text: str, meta: dict | None, user: dict, *,
                       timed_out: bool = False) -> None:
    """Records a response, then asks the AI assessor for the next probe (or closes the scenario)."""
    cycle, tier2 = _require_simulation(cycle_id, user)
    if tier2.get("unavailable"):
        raise CapabilityError("CAP_SIM", "There is no simulation to answer.", 409)
    sim = api_client.get_simulation(_sim_cycle(tier2))
    current = sim["current"]
    if not current or current["question_id"] != question_id:
        raise CapabilityError("CAP_SIM", "That scenario is not the one in progress.", 409)
    state = tier2["state"]
    turns = list(current["turns"])
    text = str(text or "").strip()[:3000]
    if text:
        turns.append({"role": "candidate", "text": text, **({"meta": meta} if meta else {})})
    elif not timed_out:
        raise CapabilityError("CAP_ANSWER", "Write a response before sending it.")
    if timed_out:
        state["completed"][question_id] = "time_up"
    elif current["probes_used"] >= current["max_probes"]:
        state["completed"][question_id] = "probe_limit"
    else:
        case = next(cs for cs in tier2["case_study"]["case_studies"] if cs["question_id"] == question_id)
        try:
            result = api_client.backend_probe(case, turns) or {}
        except BackendAPIError:
            state["completed"][question_id] = "assessor_unavailable"
        else:
            question = " ".join(str(result.get("question") or "").split())[:400]
            if result.get("action") == "probe" and question:
                turns.append({"role": "agent", "text": question})
            else:
                state["completed"][question_id] = result.get("reason") or "sufficient_evidence"
    state["transcripts"][question_id] = turns
    _save_tier2(cycle_id, tier2)


def simulation_finish(cycle_id: str, question_id: str, user: dict) -> None:
    cycle, tier2 = _require_simulation(cycle_id, user)
    sim = api_client.get_simulation(_sim_cycle(tier2))
    current = sim["current"]
    if not current or current["question_id"] != question_id or not current["responses"]:
        raise CapabilityError("CAP_ANSWER", "Answer the scenario at least once before finishing it.")
    tier2["state"]["completed"][question_id] = "ended_by_candidate"
    _save_tier2(cycle_id, tier2)


def _draft_from_scenario(cycle: dict, case: dict, turns: list[dict], comp: dict) -> str:
    """Agent 4 drafts a competency's H1 / H2 / S1 from the scenario that carried it (verbatim quotes)."""
    payload = _interview_payload(cycle, comp["comp_id"])
    opening = f"{case.get('scenario', '')} {case['question_text']}".strip()[:3000]
    transcript = ([{"role": "agent", "text": opening}]
                  + [{"role": t["role"], "text": t["text"][:3000]} for t in turns])[:8]
    try:
        result = api_client.backend_cap_interview_draft({**payload, "transcript": transcript}) or {}
    except BackendAPIError:
        return "unavailable"
    if result.get("generated_by") != "agent" or verify_draft(result, transcript, payload["band"]["expected_level"]):
        return "rules"
    for s in result["skills"]:
        store.add_score(cycle["cap_cycle_id"], comp["comp_id"], s["skill_code"], s["score"], "ai_draft", scored_by="agent4",
                        rationale=sanitise_text(s.get("why"), 400),
                        evidence_refs=[{"kind": "quote", "scenario": case["question_id"], "text": sanitise_text(s["quote"], 300),
                                        "anchor_level": s["anchor_level"]}])
    return "agent"


def simulation_submit(cycle_id: str, user: dict, *, end_reason: str | None = None) -> str:
    """Closes the simulation (end_reason closes any open scenario: exit / strike limit), writes Agent 4's
    evidence report and the competency drafts, updates the job-skill proposals, and moves to Tier 3."""
    from concurrent.futures import ThreadPoolExecutor

    from services import integrity, progression

    cycle, tier2 = _require_simulation(cycle_id, user)
    if tier2.get("unavailable"):
        store.update_cycle(cycle_id, expect_status="tier2", status="confirming")
        return "The workplace simulation was skipped; your assessor scores it directly."
    sim = api_client.get_simulation(_sim_cycle(tier2))
    if not sim["all_done"]:
        if not end_reason:
            raise CapabilityError("CAP_SIM", "Finish every scenario before submitting.")
        for s in sim["scenarios"]:
            tier2["state"]["completed"].setdefault(s["question_id"], end_reason)
        sim = api_client.get_simulation(_sim_cycle(tier2))
    cases = tier2["case_study"]["case_studies"]
    transcripts = {s["question_id"]: s["turns"] for s in sim["scenarios"] if s["turns"]}
    tier1 = _tier1(cycle)
    role = (tier1.get("paper") or {}).get("role") or {}
    evidence = None
    if transcripts:
        try:
            evidence = api_client.backend_evidence(
                cases, {q: next((t["text"] for t in ts if t["role"] == "candidate"), "") for q, ts in transcripts.items()},
                tier2.get("score") or {}, role.get("role_id", ""), role.get("role_name", ""), cycle["target_band"],
                transcripts=transcripts, timeout=SIM_TIMEOUT)
        except BackendAPIError:
            evidence = None
    tier2["evidence"] = evidence
    # Competency drafts, one per competency, from the scenario that carried it.
    jobs = [(case, transcripts[case["question_id"]], comp) for case in cases if case["question_id"] in transcripts
            for comp in case.get("capabilities") or []]
    with ThreadPoolExecutor(max_workers=4) as pool:
        drafted = list(pool.map(lambda job: (job[2]["comp_id"], _draft_from_scenario(cycle, *job)), jobs))
    # The AI fills everything: any competency still without a score (not carried by a scenario, or its draft
    # failed) is drafted from the whole simulation. The manager changes whatever they see differently.
    fw = store.require_framework(cycle["framework_id"])
    expect = store.expectations(fw["framework_id"], cycle["target_band"])
    have = {(r["comp_id"], r["skill_code"]) for r in store.scores(cycle_id)}
    missing = [cid for cid, e in sorted(expect.items(), key=lambda kv: int(kv[0][1:]))
               if e["depth"] != "GATE" and any((cid, code) not in have for code in SKILL_CODES)]
    if missing and transcripts:
        whole = {"scenario": "", "question_text": "A workplace simulation with several situations from the person's own work."}
        turns = []
        for case in cases[:3]:
            said = " ".join(t["text"] for t in transcripts.get(case["question_id"]) or [] if t["role"] == "candidate")
            if said:
                turns += [{"role": "agent", "text": f"{case.get('scenario_title', '')}: {case['question_text']}"[:3000]},
                          {"role": "candidate", "text": said[:3000]}]
        if turns:
            with ThreadPoolExecutor(max_workers=4) as pool:
                drafted += list(pool.map(lambda cid: (cid, _draft_from_scenario(cycle, whole, turns, {"comp_id": cid})), missing))
    tier2["drafts"] = dict(drafted)
    # Job skills: the simulation's evidence joins Part A, as in the skill assessment.
    verdicts = {r["skill"]: r.get("verdict") for r in (evidence or {}).get("evidence_results") or []}
    record = integrity.summary(cycle_id)
    risk = record["risk"] if record and record.get("proctored") else None
    for row in tier1.get("skills") or []:
        verdict = verdicts.get(row["skill"])
        if verdict is None:
            continue
        judged = row["judged"] if row.get("judged") is not None else row["pct"]
        row["verdict"] = verdict
        row["demonstrated"] = (judged >= progression.PASS_PCT and verdict in progression._GOOD_EVIDENCE
                               and risk != "high")
        row["proposed_level"] = (row["tested_level"] if row["demonstrated"]
                                 else progression._shown_level(row["tested_level"], judged, verdict))
    tier1["tier2"] = tier2
    store.update_cycle(cycle_id, tier1_json=json.dumps(tier1))
    integrity.refresh(integrity_subject(store.get_cycle(cycle_id)))  # typing signals are final now
    store.update_cycle(cycle_id, expect_status="tier2", status="confirming")
    governance.record_audit(user["id"], user["role"], "cap_simulation_submitted", f"/cap/cycles/{cycle_id}/simulation",
                            details={"scenarios": len(cases), "evidence": evidence is not None, "end": end_reason})
    return "Your workplace simulation is submitted. Your assessor reviews it next (Tier 3)."


def integrity_subject(cycle: dict) -> dict:
    """The cycle as the proctoring rules read it (its id, person, assessor and simulation answers)."""
    tier2 = _tier1(cycle).get("tier2") or {}
    return {**cycle, "cycle_id": cycle["cap_cycle_id"], "case_study_answers": tier2.get("state") or {}}


def exit_stage(cycle_id: str, user: dict) -> str:
    """The person chose Exit inside a proctored stage: the open interviews close on what was said so far
    (Tier 1 exits by submitting its form). Recorded on the proctoring timeline."""
    from services import integrity

    cycle = _cycle(cycle_id)
    if user["id"] != cycle["user_id"]:
        raise PermissionError("Access restricted")
    if cycle["status"] == "tier2":
        integrity.record(integrity_subject(cycle), "interview", [{"kind": "exited"}])
        simulation_submit(cycle_id, user, end_reason="exited")
    return f"/cap/cycles/{cycle_id}"


def end_for_integrity(cycle_id: str, stage: str, user: dict) -> str:
    """The proctoring strike limit was reached. Tier 1: submitted as it stands (no answers if the page
    was closed). Interview: every open interview closes on what was said so far. Returns where to go."""
    cycle = _cycle(cycle_id)
    if user["id"] != cycle["user_id"]:
        raise PermissionError("Access restricted")
    if stage == "tier1" and cycle["status"] == "tier1":
        submit_tier1(cycle_id, {}, [], user)
    elif stage == "interview" and cycle["status"] == "tier2" and not store.interviews(cycle_id):
        simulation_submit(cycle_id, user, end_reason="integrity_limit")  # the workplace simulation
    elif stage == "interview" and cycle["status"] == "tier2":
        for comp_id, iv in store.interviews(cycle_id).items():
            if iv["status"] != "open":
                continue
            if any(t["role"] == "candidate" for t in iv["transcript"]):
                _close_interview(_cycle(cycle_id), comp_id)
            else:
                store.save_interview(cycle_id, comp_id, status="failed")
        _advance_if_interviews_done(cycle_id)
    return f"/cap/cycles/{cycle_id}"


def _close_interview(cycle: dict, comp_id: str) -> str | None:
    cycle_id = cycle["cap_cycle_id"]
    iv = store.get_interview(cycle_id, comp_id)
    payload = _interview_payload(cycle, comp_id)
    notice = None
    try:
        result = api_client.backend_cap_interview_draft({**payload, "transcript": iv["transcript"]}) or {}
    except BackendAPIError:
        store.save_interview(cycle_id, comp_id, status="failed")
        _advance_if_interviews_done(cycle_id)
        return "The AI interviewer is unavailable. The assessor will score this competency directly."
    expected = payload["band"]["expected_level"]
    if result.get("generated_by") == "agent" and not verify_draft(result, iv["transcript"], expected):
        for s in result["skills"]:
            store.add_score(cycle_id, comp_id, s["skill_code"], s["score"], "ai_draft", scored_by="agent4",
                            rationale=sanitise_text(s.get("why"), 400),
                            evidence_refs=[{"kind": "quote", "interview_id": iv["interview_id"], "text": sanitise_text(s["quote"], 300),
                                            "anchor_level": s["anchor_level"]}])
        store.save_interview(cycle_id, comp_id, status="drafted", draft=result, generated_by="agent")
    else:
        store.save_interview(cycle_id, comp_id, status="drafted", draft={"skills": [], "note": "assessor to score"},
                             generated_by="rules")
        notice = "The interview is recorded. The assessor will score it from the transcript."
    _advance_if_interviews_done(cycle_id)
    return notice


# ---------------------------------------------------------------------------
# Assessor confirmation, second score, decision
# ---------------------------------------------------------------------------

def is_reviewer(cycle: dict, user: dict) -> bool:
    """Who reviews and decides: the person's line manager, or the reviewer named at the start."""
    return user["id"] != cycle["user_id"] and user["id"] in (cycle.get("assessor_id"), cycle.get("manager_id"))


def _require_assessor(cycle: dict, user: dict) -> None:
    if not is_reviewer(cycle, user):
        raise PermissionError("Only the person's line manager (or the named reviewer) reviews this assessment.")
    role_grants.sod_check("cap_confirm", user["id"], subject_id=cycle["user_id"], item_id=cycle["cap_cycle_id"],
                          active_role=user["role"])


def confirm_view(cycle_id: str, user: dict) -> dict:
    cycle = _cycle(cycle_id)
    _require_assessor(cycle, user)
    fw = store.require_framework(cycle["framework_id"])
    expect = store.expectations(fw["framework_id"], cycle["target_band"])
    rows = store.scores(cycle_id)
    ivs = store.interviews(cycle_id)
    pct = int((fw["cut_scores"] or {}).get("double_score_pct", 15))
    comps = []
    for comp in store.competencies(fw["framework_id"]):
        exp = expect.get(comp["comp_id"])
        if not exp or exp["depth"] == "GATE":
            continue
        level = exp["expected_level"]
        all_anchors = store.anchors(fw["framework_id"], comp["comp_id"])
        skills = []
        for skill in comp["skills"]:
            mine = [r for r in rows if r["comp_id"] == comp["comp_id"] and r["skill_code"] == skill["skill_code"]]
            pick = lambda src: next((r for r in sorted(mine, key=lambda r: r["created_at"], reverse=True) if r["source"] == src), None)  # noqa: E731
            skills.append({**skill, "auto": pick("auto"), "draft": pick("ai_draft"), "assessor": pick("assessor"),
                           "second": pick("second_scorer")})
        comps.append({**comp, "depth": exp["depth"], "expected_level": level,
                      "anchors": [(lv, all_anchors.get(lv)) for lv in (level - 1, level, level + 1)],
                      "interview": ivs.get(comp["comp_id"]), "skills": skills,
                      "double": exp["depth"] in ("DEEP", "AI_INTERVIEW") and double_score_selected(cycle_id, comp["comp_id"], pct)})
    from services import integrity

    tier1 = json.loads(cycle.get("tier1_json") or "{}") or {}
    work = tier1.get("work") or {}
    # Tier 2: which simulation scenario carried each competency, with its conversation (the evidence).
    tier2 = tier1.get("tier2") or {}
    state = tier2.get("state") or {}
    sim_by_comp = {}
    for case in (tier2.get("case_study") or {}).get("case_studies") or []:
        for cap in case.get("capabilities") or []:
            sim_by_comp[cap["comp_id"]] = {"title": case.get("scenario_title"), "scenario": case.get("scenario"),
                                           "question": case.get("question_text"), "skill": case.get("skill"),
                                           "turns": (state.get("transcripts") or {}).get(case["question_id"]) or []}
    for comp in comps:
        comp["simulation"] = sim_by_comp.get(comp["comp_id"])
    return {"cycle": cycle, "comps": comps, "readiness": band_readiness(cycle_id), "gate": store.get_gate(cycle_id),
            "sim_unavailable": tier2.get("unavailable"), "evidence": tier2.get("evidence"),
            "attempt": store.get_attempt(cycle_id), "framework": fw, "work": list(work.values()),
            "job_skills": job_skill_rows(tier1), "role": (tier1.get("paper") or {}).get("role"),
            "proctoring": integrity.summary(cycle_id), "integrity_events": integrity.timeline(cycle_id),
            "override_min": integrity.OVERRIDE_MIN_CHARS}


def job_skill_rows(tier1: dict) -> list[dict]:
    """Part A results with the assessor's confirmed level (Tier 3) merged in."""
    confirmed = tier1.get("skills_confirmed") or {}
    return [{**row, "confirmed": confirmed.get(row["skill"]),
             "level": (confirmed.get(row["skill"]) or {}).get("level", row["proposed_level"])}
            for row in tier1.get("skills") or []]


def confirm_skill_levels(cycle_id: str, form: dict, user: dict) -> int:
    """Tier 3, job skills: form {"skill_level_<n>": "3", "skill_reason_<n>": "..."} by row order. A level
    different from the proposed one needs a reason. Stored on the cycle; written to the skill record at
    the decision. Returns how many changed."""
    cycle = _cycle(cycle_id)
    _require_assessor(cycle, user)
    if cycle["status"] not in ("tier2", "confirming"):
        raise CapabilityError("CAP_STATUS", "Skill levels can be confirmed once Tier 1 is submitted and before the decision.", 409)
    tier1 = json.loads(cycle.get("tier1_json") or "{}") or {}
    confirmed = dict(tier1.get("skills_confirmed") or {})
    changed = 0
    for index, row in enumerate(tier1.get("skills") or []):
        raw = str(form.get(f"skill_level_{index}") or "").strip()
        if not raw:
            continue
        if not raw.isdigit() or not 0 <= int(raw) <= 5:
            raise CapabilityError("CAP_SKILL_LEVEL", f"{row['skill']}: choose a level from 0 to 5.")
        level = int(raw)
        reason = sanitise_text(form.get(f"skill_reason_{index}"), 400)
        if level != row["proposed_level"] and len(reason) < 10:
            raise CapabilityError("CAP_SKILL_REASON", f"Say why {row['skill']} is L{level} rather than the proposed "
                                                      f"L{row['proposed_level']}.")
        before = confirmed.get(row["skill"])
        if before and before["level"] == level and (before.get("reason") or "") == reason:
            continue
        confirmed[row["skill"]] = {"level": level, "reason": reason or None, "by": user["id"], "at": store.now()}
        changed += 1
    if changed:
        tier1["skills_confirmed"] = confirmed
        store.update_cycle(cycle_id, tier1_json=json.dumps(tier1))
        governance.record_audit(user["id"], user["role"], "cap_skill_levels_confirmed", f"/cap/cycles/{cycle_id}/confirm",
                                details={"skills": changed})
    return changed


def confirm_scores(cycle_id: str, form: dict, user: dict) -> int:
    """form: {"score_C1_H1": "3", "reason_C1_H1": "..."}. Writes assessor rows. Returns how many."""
    cycle = _cycle(cycle_id)
    _require_assessor(cycle, user)
    if cycle["status"] not in ("tier2", "confirming"):
        raise CapabilityError("CAP_STATUS", "Scores can be confirmed once Tier 1 is submitted and before the decision.", 409)
    view = confirm_view(cycle_id, user)
    pending = []
    for comp in view["comps"]:
        for skill in comp["skills"]:
            key = f"{comp['comp_id']}_{skill['skill_code']}"
            raw = str(form.get(f"score_{key}") or "").strip()
            if not raw:
                continue
            if not raw.isdigit() or not 1 <= int(raw) <= 5:
                raise CapabilityError("CAP_SCORE", f"{comp['comp_id']} {skill['skill_code']}: choose a score from 1 to 5.")
            score = int(raw)
            reason = sanitise_text(form.get(f"reason_{key}"), 400)
            baseline = skill["draft"] or (skill["auto"] if comp["depth"] == "AUTOMATED" else None)
            if baseline and score != baseline["score"] and len(reason) < 10:
                raise CapabilityError("CAP_SCORE_REASON", f"Say why you changed {comp['comp_id']} {skill['skill_code']} "
                                                          f"from {baseline['score']} to {score}.")
            current = skill["assessor"]
            if current and current["score"] == score and not reason:
                continue  # unchanged
            pending.append((comp["comp_id"], skill["skill_code"], score, reason or None, baseline))
    for comp_id, code, score, reason, baseline in pending:
        refs = list(baseline["evidence_refs"]) if baseline else []
        store.add_score(cycle_id, comp_id, code, score, "assessor", scored_by=user["id"], rationale=reason, evidence_refs=refs)
    if pending:
        governance.record_audit(user["id"], user["role"], "cap_scores_confirmed", f"/cap/cycles/{cycle_id}/confirm",
                                details={"skills": len(pending)})
    return len(pending)


def second_score(cycle_id: str, comp_id: str, form: dict, user: dict) -> int:
    cycle = _cycle(cycle_id)
    if not _holds(user, *ASSESSOR_ROLES) or user["role"] not in ASSESSOR_ROLES:
        raise PermissionError("Access restricted")
    fw = store.require_framework(cycle["framework_id"])
    pct = int((fw["cut_scores"] or {}).get("double_score_pct", 15))
    if not double_score_selected(cycle_id, comp_id, pct):
        raise CapabilityError("CAP_NOT_SELECTED", "That competency wasn't selected for a second score.")
    firsts = {r["scored_by"] for r in store.scores(cycle_id) if r["comp_id"] == comp_id and r["source"] == "assessor"}
    if not firsts:
        raise CapabilityError("CAP_NOT_CONFIRMED", "The assessor hasn't confirmed this competency yet.")
    role_grants.sod_check("cap_second_score", user["id"], subject_id=cycle["user_id"],
                          origin_id=user["id"] if user["id"] in firsts else None, item_id=f"{cycle_id}:{comp_id}",
                          active_role=user["role"])
    written = 0
    for code in SKILL_CODES:
        raw = str(form.get(f"score_{comp_id}_{code}") or "").strip()
        if raw.isdigit() and 1 <= int(raw) <= 5:
            store.add_score(cycle_id, comp_id, code, int(raw), "second_scorer", scored_by=user["id"])
            written += 1
    governance.record_audit(user["id"], user["role"], "cap_second_score", f"/cap/cycles/{cycle_id}/second-score",
                            details={"comp_id": comp_id, "skills": written})
    return written


def _course_for(comp_id: str, expected_level: int) -> dict | None:
    """The capability catalogue course that builds this competency to the expected level."""
    from services import capability_training

    try:
        course = capability_training.course_for(comp_id, expected_level)
    except Exception:  # noqa: BLE001 -- a bare database without the catalogue: the action is practice
        return None
    return {"course_id": course["course_id"], "title": course["title"]} if course else None


def decide_cycle(cycle_id: str, user: dict, today: date | None = None, override: str = "") -> Readiness:
    """Tier 4: evidence and decision. The readiness rules decide; a high-risk proctoring record holds
    the result at "not yet" unless the assessor overrides it in writing; the job-skill levels confirmed
    in Tier 3 are written to the person's skill record (TNI)."""
    from services import integrity

    cycle = _cycle(cycle_id)
    _require_assessor(cycle, user)
    if cycle["status"] not in ("tier2", "confirming"):
        raise CapabilityError("CAP_STATUS", "This cycle can't be decided now.", 409)
    readiness = band_readiness(cycle_id)
    if not readiness.complete:
        missing = ", ".join(f"{c} {s}" for c, s in readiness.missing)
        parts = [f"Score these skills first: {missing}." if missing else "",
                 "The C3 gate is not decided yet." if readiness.gate_passed is None else ""]
        raise CapabilityError("CAP_INCOMPLETE", " ".join(p for p in parts if p))
    record = integrity.summary(cycle_id)
    high_risk = bool(record and record.get("proctored") and record["risk"] == "high")
    override = sanitise_text(override, 600)
    verdict_data = readiness.to_dict()
    if record and record.get("proctored"):
        verdict_data["integrity"] = {"risk": record["risk"], "reasons": record["reasons"]}
    if high_risk:
        if override and len(override) < integrity.OVERRIDE_MIN_CHARS:
            raise CapabilityError("CAP_INTEGRITY", "Overriding a high-risk integrity record needs a written reason of at "
                                                   f"least {integrity.OVERRIDE_MIN_CHARS} characters.")
        if override:
            verdict_data["integrity_override"] = override
        else:  # held: not ready, whatever the scores say; a retake opens after the cool-off
            verdict_data["integrity_hold"] = True
            verdict_data["ready"] = False
    tier1 = json.loads(cycle.get("tier1_json") or "{}") or {}
    if not store.update_cycle(cycle_id, expect_status=("tier2", "confirming"), status="decided", decided_at=store.now(),
                              verdict_json=json.dumps(verdict_data)):
        raise CapabilityError("CAP_STATUS", "Someone decided this cycle a moment ago. Reload to see it.", 409)
    _record_job_skills(cycle, tier1, user["id"], hold=high_risk and not verdict_data.get("integrity_override"))
    if high_risk:
        integrity.report_repeat({"cycle_id": cycle_id, "user_id": cycle["user_id"]}, user["id"])
    today = today or date.today()
    fw = store.require_framework(cycle["framework_id"])
    names = {c["comp_id"]: c["name"] for c in store.competencies(fw["framework_id"])}
    actions = []
    for s in readiness.blocking:
        course = _course_for(s.comp_id, s.expected_level)
        anchor = store.anchors(fw["framework_id"], s.comp_id).get(s.expected_level, {})
        actions.append({
            "title": f"{s.comp_id} {names.get(s.comp_id, '')}: close the {s.kind} gap ({s.skill_code} scored {s.score})"[:140],
            "action_type": "training" if course else "practice", "skill": names.get(s.comp_id),
            "due_date": (today + timedelta(days=45)).isoformat(),
            "detail": (f"Course {course['course_id']}: {course['title']}. " if course else "")
                      + f"Target behaviour (L{s.expected_level}): {anchor.get(s.kind, '')}"[:500],
            "success_measure": f"Shows the L{s.expected_level} {s.kind} behaviour in real work, with evidence, at the next cycle.",
            "source": "plan"})
    if readiness.gate_passed is False:
        level = (store.expectations(fw["framework_id"], cycle["target_band"]).get("C3") or {}).get("expected_level", 2)
        course = _course_for("C3", level)
        actions.append({
            "title": f"C3 {names.get('C3', 'Responsible AI')}: pass the gate at the next cycle"[:140],
            "action_type": "training" if course else "practice", "skill": names.get("C3"),
            "due_date": (today + timedelta(days=30)).isoformat(),
            "detail": (f"Course {course['course_id']}: {course['title']}. " if course else "")
                      + "Policy and situational-judgement items decide the gate.",
            "success_measure": "Passes the C3 policy and SJT cut scores at the next cycle.", "source": "plan"})
    for row in job_skill_rows(tier1):
        if row["level"] < (row.get("target_level") or row["tested_level"]) and not verdict_data.get("integrity_hold"):
            actions.append({
                "title": f"{row['skill']}: from L{row['level']} to L{row.get('target_level') or row['tested_level']}"[:140],
                "action_type": "training", "skill": row["skill"], "due_date": (today + timedelta(days=60)).isoformat(),
                "detail": f"Job skill in {row['comp_id'] or 'the framework'}; My Training Plan shows the mapped course."[:500],
                "success_measure": f"Shows L{row.get('target_level') or row['tested_level']} in this skill at the next assessment.",
                "source": "plan"})
    if actions:
        lifecycle_store.add_actions(cycle["user_id"], actions, user["id"])
    verdict = verdict_text(verdict_data)
    engagement.notify([cycle["user_id"], cycle.get("manager_id")], "capability", f"Capability result: {verdict}",
                      f"Target band {cycle['target_band']}. {len(actions)} development action(s) added.",
                      f"/cap/cycles/{cycle_id}")
    governance.record_audit(user["id"], user["role"], "cap_cycle_decided", f"/cap/cycles/{cycle_id}",
                            details={"ready": verdict_data["ready"], "blocking": len(readiness.blocking),
                                     "integrity_hold": bool(verdict_data.get("integrity_hold")),
                                     "integrity_override": bool(verdict_data.get("integrity_override"))})
    return readiness


def _record_job_skills(cycle: dict, tier1: dict, by: str, *, hold: bool) -> int:
    """Tier 4 writes each job skill to the skill record (TNI): demonstrated at the confirmed level ->
    certified; below it -> an assessed (confirmed) gap. Held results (high-risk integrity) write nothing."""
    rows = job_skill_rows(tier1)
    role = (tier1.get("paper") or {}).get("role") or {}
    if hold or not rows or not role.get("role_id"):
        return 0
    record = {"user_id": cycle["user_id"], "role_id": role["role_id"], "cycle_id": None, "certified_by": by}
    shown = [(r["skill"], r["level"], r["previous_level"]) for r in rows if r["level"] >= r["tested_level"] and r["level"] >= 1]
    gaps = [(r["skill"], r["level"], r["previous_level"]) for r in rows if r["level"] < r["tested_level"]]
    written = db.add_certifications(**record, levels=shown) if shown else 0
    written += db.add_certifications(**record, basis="assessed", levels=gaps) if gaps else 0
    return written


# ---------------------------------------------------------------------------
# Manager review (the MVP's validation gate, for the whole assessment): the line manager sees the
# assessment report and the simulation, every level already filled in from the assessment, adjusts
# with comments, and decides. Approve: the ticked job-skill levels are certified and level-up training
# is booked; reject: confirmed gaps are recorded and gap training is booked; send back: a retake, nothing
# recorded. Training comes from the training catalogue.
# ---------------------------------------------------------------------------

DECISIONS = ("approved", "rejected", "sent_back")
MAX_TRAINING = 6


def _prefill(skill: dict) -> int | None:
    """The score the review form starts from: the manager's own, else the AI draft, else Tier 1."""
    for key in ("assessor", "draft", "auto"):
        if skill.get(key):
            return skill[key]["score"]
    return None


def _fails(depth: str, score: int | None) -> bool:
    return score is None or (score < 3 if depth == "DEEP" else score == 1)


def review_view(cycle_id: str, user: dict) -> dict:
    from services import integrity, progression

    view = confirm_view(cycle_id, user)
    cycle = view["cycle"]
    tier1 = _tier1(cycle)
    tier2 = tier1.get("tier2") or {}
    for comp in view["comps"]:
        for s in comp["skills"]:
            s["prefill"] = _prefill(s)
        comp["blocking"] = any(_fails(comp["depth"], s["prefill"]) for s in comp["skills"])
    jobs = view["job_skills"]
    shown = sum(1 for r in jobs if r["demonstrated"])
    gate = view["gate"]
    record = view["proctoring"]
    risk = record["risk"] if record and record.get("proctored") else None
    blocking = [c["comp_id"] for c in view["comps"] if c["blocking"]]
    reasons = [f"{shown} of {len(jobs)} job skills shown at the tested level" if jobs else "no job-skill questions"]
    reasons.append("capabilities at the grade's expected level" if not blocking else f"capability gaps: {', '.join(blocking)}")
    if gate is not None:
        reasons.append("C3 Responsible-AI gate " + ("passed" if gate["passed"] else "not passed"))
    strong = (not jobs or 100 * shown / len(jobs) >= progression.PASS_PCT) and not blocking and bool(gate and gate["passed"])
    decision = "approved" if strong else "rejected"
    if risk == "high":
        decision = "sent_back"
        reasons.insert(0, "assessment-integrity breach: " + "; ".join(record["reasons"]))
    elif risk == "medium":
        reasons.append(f"integrity risk medium: {integrity.MEDIUM_MCQ_PENALTY} points off each question score")
    evidence = tier2.get("evidence") or {}
    by_case = {r.get("question_id"): r for r in evidence.get("evidence_results") or []}
    scenarios = []
    for case in (tier2.get("case_study") or {}).get("case_studies") or []:
        turns = ((tier2.get("state") or {}).get("transcripts") or {}).get(case["question_id"]) or []
        scenarios.append({**case, "turns": turns, "evidence": by_case.get(case["question_id"]),
                          "end": SIM_END.get(((tier2.get("state") or {}).get("completed") or {}).get(case["question_id"]))})
    result = tier1.get("result") or {}
    verdict = json.loads(cycle["verdict_json"]) if cycle.get("verdict_json") else None
    return {**view, "tier1": result, "scenarios": scenarios, "evidence_report": evidence, "risk": risk,
            "recommendation": {"decision": decision, "band": "strong" if strong and risk != "high" else "low", "reasons": reasons},
            "awaiting": cycle["status"] == "confirming", "decided": cycle["status"] == "decided", "verdict": verdict,
            "stage": {"tier1": "Tier 1 online test not submitted yet", "tier2": "Tier 2 workplace simulation in progress"}.get(cycle["status"])}


def review_decide(cycle_id: str, form: dict, certify: list[str], user: dict, today: date | None = None) -> dict:
    from services import integrity

    cycle = _cycle(cycle_id)
    _require_assessor(cycle, user)
    if cycle["status"] != "confirming":
        raise CapabilityError("CAP_STATUS", "This assessment isn't waiting for your review.", 409)
    decision = str(form.get("decision") or "")
    if decision not in DECISIONS:
        raise CapabilityError("CAP_DECISION", "Choose approve, reject or send back.")
    notes = sanitise_text(form.get("note"), 2000)
    view = review_view(cycle_id, user)
    rec = view["recommendation"]["decision"]
    high = view["risk"] == "high"
    if decision != rec and decision != "sent_back" and len(notes) < 10:
        raise CapabilityError("CAP_RATIONALE", "Your decision differs from the recommendation, so add a short rationale for the record.")
    if decision == "approved" and high and len(notes) < integrity.OVERRIDE_MIN_CHARS:
        raise CapabilityError("CAP_INTEGRITY", "This assessment has a high-risk integrity record. Approving it overrides the "
                                               f"recommendation: explain why in at least {integrity.OVERRIDE_MIN_CHARS} characters.")
    # 1. Capability scores: every competency skill, starting from the filled-in score; a change needs a comment.
    pending = []
    for comp in view["comps"]:
        comment = sanitise_text(form.get(f"comment_{comp['comp_id']}"), 400)
        for s in comp["skills"]:
            raw = str(form.get(f"score_{comp['comp_id']}_{s['skill_code']}") or s["prefill"] or "").strip()
            if not raw.isdigit() or not 1 <= int(raw) <= 5:
                if decision == "sent_back":
                    continue
                raise CapabilityError("CAP_SCORE", f"{comp['comp_id']} {s['skill_code']}: choose a score from 1 to 5.")
            score = int(raw)
            base = s["draft"] or s["auto"]
            if base and score != base["score"] and len(comment) < 10:
                raise CapabilityError("CAP_SCORE_REASON", f"Add a comment on {comp['comp_id']} {comp['name']}: you changed "
                                                          f"{s['skill_code']} from {base['score']} to {score}.")
            if not s["assessor"] or s["assessor"]["score"] != score:
                pending.append((comp["comp_id"], s["skill_code"], score, comment or None, base))
    # 2. Job-skill levels (filled in from the assessment).
    tier1 = _tier1(cycle)
    rows = tier1.get("skills") or []
    confirmed = dict(tier1.get("skills_confirmed") or {})
    for index, row in enumerate(rows):
        raw = str(form.get(f"skill_level_{index}") or "").strip()
        level = int(raw) if raw.isdigit() and 0 <= int(raw) <= 5 else (confirmed.get(row["skill"]) or {}).get("level", row["proposed_level"])
        confirmed[row["skill"]] = {"level": level, "reason": sanitise_text(form.get(f"skill_comment_{index}"), 400) or None,
                                   "by": user["id"], "at": store.now()}
    for comp_id, code, score, reason, base in pending:
        store.add_score(cycle_id, comp_id, code, score, "assessor", scored_by=user["id"], rationale=reason,
                        evidence_refs=list(base["evidence_refs"]) if base else [])
    tier1["skills_confirmed"] = confirmed
    readiness = band_readiness(cycle_id)
    if decision != "sent_back" and not readiness.complete:
        raise CapabilityError("CAP_INCOMPLETE", "Score every competency skill (and the C3 gate must be decided) before deciding.")
    verdict = readiness.to_dict()
    record = view["proctoring"]
    if record and record.get("proctored"):
        verdict["integrity"] = {"risk": record["risk"], "reasons": record["reasons"]}
    if decision != "approved":
        verdict["ready"] = False
    if decision == "sent_back" and high:
        verdict["integrity_hold"] = True
    if decision == "approved" and high:
        verdict["integrity_override"] = notes
    verdict.update(decision=decision, notes=notes or None, decided_by=user["id"], recommended=rec)
    # 3. The skill record and the training, from the catalogue.
    certify = set(certify or [])
    job = [r for r in job_skill_rows(tier1)]
    recorded, training = _record_review(cycle, tier1, job, decision, certify, user["id"])
    training_items = _training_for(cycle, decision, job, certify, readiness, view["comps"])
    booked = _book_training(cycle, tier1, training_items, decision, user["id"], today or date.today())
    verdict.update(recorded=recorded, training=booked)
    if not store.update_cycle(cycle_id, expect_status="confirming", status="decided", decided_at=store.now(),
                              verdict_json=json.dumps(verdict), tier1_json=json.dumps(tier1)):
        raise CapabilityError("CAP_STATUS", "Someone decided this assessment a moment ago. Reload to see it.", 409)
    if high and decision != "approved":
        integrity.report_repeat({"cycle_id": cycle_id, "user_id": cycle["user_id"]}, user["id"])
    label = {"approved": "approved", "rejected": "reviewed: gap training assigned", "sent_back": "sent back for a retake"}[decision]
    engagement.notify([cycle["user_id"]], "capability", f"Your skills & capability assessment was {label}",
                      f"{len(booked)} training session(s) booked on your calendar." if booked else "Open it for the details.",
                      f"/cap/cycles/{cycle_id}")
    governance.record_audit(user["id"], user["role"], f"cap_review_{decision}", f"/cap/cycles/{cycle_id}/review",
                            details={"recommended": rec, "certified": sum(1 for r in recorded if r["basis"] == "certified"),
                                     "training": len(booked), "scores_changed": len(pending)})
    return {"decision": decision, "recorded": recorded, "training": booked, "verdict": verdict_text(verdict)}


def _record_review(cycle: dict, tier1: dict, rows: list[dict], decision: str, certify: set, by: str):
    """Approve: the ticked skills are certified at their level, other unshown ones recorded as gaps.
    Reject: nothing certified; the unshown skills are recorded as confirmed gaps. Send back: nothing."""
    role = (tier1.get("paper") or {}).get("role") or {}
    if decision == "sent_back" or not rows or not role.get("role_id"):
        return [], []
    base = {"user_id": cycle["user_id"], "role_id": role["role_id"], "cycle_id": None, "certified_by": by}
    certified = [r for r in rows if decision == "approved" and r["skill"] in certify and r["level"] >= 1]
    gaps = [r for r in rows if r not in certified and (not r["demonstrated"] or r["level"] < r["tested_level"])]
    if certified:
        db.add_certifications(**base, levels=[(r["skill"], r["level"], r["previous_level"]) for r in certified])
    if gaps:
        db.add_certifications(**base, basis="assessed", levels=[(r["skill"], r["level"], r["previous_level"]) for r in gaps])
    return ([{"skill": r["skill"], "level": r["level"], "basis": "certified"} for r in certified]
            + [{"skill": r["skill"], "level": r["level"], "basis": "gap"} for r in gaps]), []


def _training_for(cycle, decision, rows, certify, readiness, comps) -> list[dict]:
    """Level-up after an approval, gap training after a rejection; courses from the training catalogue."""
    items = []
    if decision == "approved":
        for r in rows:
            if r["skill"] in certify and r["level"] < 5:
                items.append({"skill": r["skill"], "comp_id": r["comp_id"] or "C4", "level": r["level"] + 1,
                              "why": f"Level-up: {r['skill']} L{r['level']} → L{r['level'] + 1}"})
        for c in comps:
            if not c.get("blocking") and len(items) < MAX_TRAINING:
                items.append({"skill": c["name"], "comp_id": c["comp_id"], "level": c["expected_level"] + 1,
                              "why": f"Level-up: {c['comp_id']} {c['name']} towards L{c['expected_level'] + 1}"})
    elif decision == "rejected":
        for r in rows:
            if not r["demonstrated"] or r["level"] < r["tested_level"]:
                items.append({"skill": r["skill"], "comp_id": r["comp_id"] or "C4", "level": r["tested_level"],
                              "why": f"Gap: {r['skill']} L{r['level']} → L{r['tested_level']}"})
        for s in readiness.blocking:
            items.append({"skill": s.name or s.comp_id, "comp_id": s.comp_id, "level": s.expected_level,
                          "why": f"Gap: {s.comp_id} {s.skill_code} scored {s.score} (needs {'3' if s.depth == 'DEEP' else '2'}+)"})
        if readiness.gate_passed is False:
            items.append({"skill": "Responsible AI", "comp_id": "C3", "level": 2, "why": "Gap: the C3 Responsible-AI gate"})
    seen, out = set(), []
    for item in items:
        course = _course_for(item["comp_id"], item["level"])
        key = (course or {}).get("course_id") or item["why"]
        if key in seen:
            continue
        seen.add(key)
        out.append({**item, "course": course})
    return out[:MAX_TRAINING]


def _book_training(cycle, tier1, items, decision, by, today) -> list[dict]:
    """Books each course on the person's calendar, a week apart from the next working day, and adds it as a
    development action."""
    from services import schedule

    role_id = ((tier1.get("paper") or {}).get("role") or {}).get("role_id")
    booked, actions = [], []
    day = schedule.add_business_days(today + timedelta(days=1), 0)
    for item in items:
        course = item["course"]
        title = course["title"] if course else item["why"]
        db.create_event(event_type="training", title=title, event_date=day.isoformat(), start_time="10:00",
                        duration_minutes=60, user_id=cycle["user_id"], role_id=role_id, skill=item["skill"][:120],
                        course_id=course["course_id"] if course else None,
                        notes=f"{'Level-up' if decision == 'approved' else 'Gap'} training after the skills & capability "
                              f"assessment · {item['why']}"[:400], created_by=by)
        booked.append({"title": title, "course_id": course["course_id"] if course else None, "date": day.isoformat(),
                       "why": item["why"]})
        actions.append({"title": item["why"][:140], "action_type": "training", "skill": item["skill"][:120],
                        "due_date": (day + timedelta(days=30)).isoformat(),
                        "detail": (f"Course {course['course_id']}: {course['title']}" if course else item["why"])[:500],
                        "success_measure": "Completes the course and shows the level in real work at the next assessment.",
                        "source": "plan"})
        day = schedule.add_business_days(day + timedelta(days=7), 0)
    if actions:
        lifecycle_store.add_actions(cycle["user_id"], actions, by)
    return booked


def scorecard(cycle_id: str, user: dict) -> dict:
    cycle = _cycle(cycle_id)
    if not can_view(cycle, user):
        raise PermissionError("Access restricted")
    fw = store.require_framework(cycle["framework_id"])
    if cycle["status"] == "decided" and cycle.get("verdict_json"):
        data = json.loads(cycle["verdict_json"])
        frozen = True
    else:
        # Before the decision: the AI's filled-in scores stand wherever no person has scored yet.
        data = band_readiness(cycle_id, proposed=True).to_dict()
        frozen = False
    by_comp: dict[str, list] = {}
    for s in data["skills"]:
        by_comp.setdefault(s["comp_id"], []).append(s)
    rows = []
    for comp in store.competencies(fw["framework_id"]):
        skills = by_comp.get(comp["comp_id"])
        if not skills:
            continue
        hard = [s["score"] for s in skills if s["kind"] == "hard"]
        soft = [s["score"] for s in skills if s["kind"] == "soft"]
        blocking_codes = {(b["comp_id"], b["skill_code"]) for b in data["blocking"]}
        rows.append({"comp_id": comp["comp_id"], "name": comp["name"], "depth": skills[0]["depth"],
                     "expected_level": skills[0]["expected_level"],
                     "hard": None if None in hard else min(hard), "soft": soft[0] if soft else None, "skills": skills,
                     "blocking": any((comp["comp_id"], s["skill_code"]) in blocking_codes for s in skills)})
    exp = store.expectations(fw["framework_id"], cycle["target_band"])
    pct = int((fw["cut_scores"] or {}).get("double_score_pct", 15))
    double = [cid for cid, e in exp.items() if e["depth"] in ("DEEP", "AI_INTERVIEW") and double_score_selected(cycle_id, cid, pct)]
    return {"cycle": cycle, "data": data, "rows": rows, "frozen": frozen, "verdict": verdict_text(data), "double_selected": double,
            "gate": store.get_gate(cycle_id), "c3_expected": (exp.get("C3") or {}).get("expected_level"),
            "framework": fw, "band": store.band(fw["framework_id"], cycle["target_band"]),
            "targets": interview_targets(cycle) if cycle["status"] in ("tier2", "confirming", "decided") else [],
            "tier1": json.loads(cycle.get("tier1_json") or "{}").get("result"),
            "job_skills": job_skill_rows(json.loads(cycle.get("tier1_json") or "{}") or {}),
            "role": (_paper(cycle).get("role") or {}), "proctoring": _proctoring(cycle_id),
            "tier": {"tier1": 1, "tier2": 2, "confirming": 3, "decided": 4}.get(cycle["status"])}


def _proctoring(cycle_id: str) -> dict | None:
    from services import integrity
    return integrity.summary(cycle_id)


# ---------------------------------------------------------------------------
# Team heatmap and leader metrics
# ---------------------------------------------------------------------------

def _latest_cycles(user_ids) -> dict[str, dict]:
    """Per person: the newest decided cycle, else the newest open one (cycles come newest first)."""
    out: dict[str, dict] = {}
    for cyc in store.list_cycles(user_ids=list(user_ids), limit=5000):
        if cyc["status"] == "cancelled":
            continue
        current = out.get(cyc["user_id"])
        if current is None or (current["status"] != "decided" and cyc["status"] == "decided"):
            out[cyc["user_id"]] = cyc
    return out


def competency_scores(user_id: str) -> dict | None:
    """One person's competency scores from their newest decided (else open) cycle, keyed by comp_id:
    {"cycle", "verdict", "rows": {comp_id: {"score", "expected_level", "depth", "passed"}}}. A
    competency's score is its lowest skill score; None while any of its skills is unscored."""
    cycle = _latest_cycles([user_id]).get(user_id)
    if not cycle or cycle["status"] != "decided":
        return None  # nothing is shown before the manager's decision
    if cycle["status"] == "decided" and cycle.get("verdict_json"):
        data = json.loads(cycle["verdict_json"])
    else:
        try:
            data = band_readiness(cycle["cap_cycle_id"]).to_dict()
        except CapabilityError:
            return None
    by_comp: dict[str, list] = {}
    for s in data.get("skills", []):
        by_comp.setdefault(s["comp_id"], []).append(s)
    rows = {}
    for comp_id, skills in by_comp.items():
        scores = [s["score"] for s in skills]
        rows[comp_id] = {"score": None if None in scores else min(scores), "expected_level": skills[0]["expected_level"],
                         "depth": skills[0]["depth"], "passed": all(s["passed"] for s in skills)}
    return {"cycle": cycle, "verdict": verdict_text(data) if cycle["status"] == "decided" else None, "rows": rows}


def team_heatmap(manager_id: str | None, dept_id: str | None, band_filter: str | None = None) -> dict:
    fw = store.require_framework()
    comps = store.competencies(fw["framework_id"])
    users = db.list_users()
    if manager_id:
        people = [u for u in users if u.get("manager_id") == manager_id]
    elif dept_id:
        members = {p["user_id"] for p in lifecycle_store.profiles_for([u["user_id"] for u in users]).values()
                   if p.get("dept_id") == dept_id}
        people = [u for u in users if u["user_id"] in members]
    else:
        people = [u for u in users if u["role"] != "admin"]
    bands = store.bands_for([u["user_id"] for u in people])
    people = [u for u in people if u["user_id"] in bands and (not band_filter or bands[u["user_id"]] == band_filter)]
    cycles = _latest_cycles([u["user_id"] for u in people])
    all_exp = store.all_expectations(fw["framework_id"])
    rows = []
    for person in sorted(people, key=lambda u: (bands[u["user_id"]], u["full_name"])):
        band_id = bands[person["user_id"]]
        cyc = cycles.get(person["user_id"])
        exp = all_exp.get(cyc["target_band"] if cyc else band_id, {})
        cells = {}
        if cyc:
            data = json.loads(cyc["verdict_json"]) if cyc["status"] == "decided" and cyc.get("verdict_json") else \
                band_readiness(cyc["cap_cycle_id"]).to_dict()
            by_comp: dict[str, list] = {}
            for s in data["skills"]:
                by_comp.setdefault(s["comp_id"], []).append(s)
            for comp in comps:
                e = exp.get(comp["comp_id"])
                if not e:
                    continue
                if e["depth"] == "GATE":
                    cells[comp["comp_id"]] = {"gate": data["gate_passed"], "expected": e["expected_level"]}
                    continue
                scores = [s["score"] for s in by_comp.get(comp["comp_id"], []) if s["score"] is not None]
                observed = observed_level(min(scores), e["expected_level"]) if scores else None
                cells[comp["comp_id"]] = {"observed": observed, "expected": e["expected_level"], "depth": e["depth"],
                                          "status": None if observed is None else ("below" if observed < e["expected_level"] else
                                                                                   "above" if observed > e["expected_level"] else "at")}
            verdict = verdict_text(data)
        else:
            verdict = "No cycle yet"
        rows.append({"user": person, "band": band_id, "cycle": cyc, "cells": cells, "verdict": verdict})
    band_id = band_filter or (rows[0]["band"] if rows else None)
    return {"comps": comps, "rows": rows, "expected": all_exp.get(band_id, {}) if band_id else {}, "band": band_id,
            "bands": store.bands(fw["framework_id"])}


def leader_metrics(dept_id: str | None = None) -> dict:
    fw = store.require_framework()
    cycles = store.list_cycles(limit=5000)
    if dept_id:
        members = {uid for uid, p in lifecycle_store.profiles_for([c["user_id"] for c in cycles]).items() if p.get("dept_id") == dept_id}
        cycles = [c for c in cycles if c["user_id"] in members]
    gates = store.gate_results([c["cap_cycle_id"] for c in cycles])
    decided = [c for c in cycles if c["status"] == "decided" and c.get("verdict_json")]
    by_band: dict[str, dict] = {}
    for c in decided:
        verdict = json.loads(c["verdict_json"])
        row = by_band.setdefault(c["target_band"], {"band": c["target_band"], "decided": 0, "ready": 0})
        row["decided"] += 1
        row["ready"] += 1 if verdict.get("ready") else 0
    for row in by_band.values():
        row["pct"] = round(100 * row["ready"] / row["decided"]) if row["decided"] else None
    pct = int((fw["cut_scores"] or {}).get("double_score_pct", 15))
    pairs = []
    for c in cycles:
        rows = store.scores(c["cap_cycle_id"])
        expect = store.expectations(c["framework_id"], c["target_band"])
        for comp_id, exp in expect.items():
            if exp["depth"] not in ("DEEP", "AI_INTERVIEW") or not double_score_selected(c["cap_cycle_id"], comp_id, pct):
                continue
            for code in SKILL_CODES:
                first = next((r["score"] for r in rows if r["comp_id"] == comp_id and r["skill_code"] == code and r["source"] == "assessor"), None)
                if first is None:
                    continue
                second = next((r["score"] for r in rows if r["comp_id"] == comp_id and r["skill_code"] == code
                               and r["source"] == "second_scorer"), None)
                pairs.append((first, second))
    gate_rows = list(gates.values())
    return {"cycles": len(cycles), "decided": len(decided), "open": sum(1 for c in cycles if c["status"] in ("tier1", "tier2", "confirming")),
            "gate": {"n": len(gate_rows), "passed": sum(1 for g in gate_rows if g["passed"]),
                     "pct": round(100 * sum(1 for g in gate_rows if g["passed"]) / len(gate_rows)) if gate_rows else None},
            "ready": round(100 * sum(1 for c in decided if json.loads(c["verdict_json"]).get("ready")) / len(decided)) if decided else None,
            "by_band": sorted(by_band.values(), key=lambda r: r["band"]), "agreement": agreement(pairs),
            "self_approvals": len(role_grants.self_approvals()), "sod_mode": role_grants.sod_mode(),
            "cut_source": (fw["cut_scores"] or {}).get("source", "")}
