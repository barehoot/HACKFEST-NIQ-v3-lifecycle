"""Ask 360i: scoped workspace facts, the AI answer over them, and the assessment-page lock-out.
The browser supplies neither scope nor record IDs."""
from collections import defaultdict
from datetime import date, timedelta
import json
import re

from services import api_client, capability_store, db, job_profiles, lifecycle_store, mobility, performance, role_grants, tni
from services.backend_api import BackendAPIError, backend_api


# Each item defines a trusted destination and a question shown on that page.
PAGES = {
    "employee": {
        "/employee/dashboard": ("My Dashboard", "What should I do next?"),
        "/employee/assessments": ("Assessments", "Explain my assessment status"),
        "/employee/skills": ("My Skills & Capabilities", "Where are my skill gaps and strengths?"),
        "/employee/learning": ("My Training Plan", "What training is recommended for me?"),
        "/employee/career": ("Career & Mobility", "How can I prepare for my next role?"),
    },
    "sme": {
        "/sme/dashboard": ("SME Dashboard", "What needs SME review?"),
        "/sme/questions": ("Review Queue", "What should I check before approving questions?"),
        "/sme/bank": ("Question Bank", "Where could approved question coverage be missing?"),
        "/sme/generate": ("AI Generation", "How do I draft a competency-based question?"),
    },
    "scheduler": {
        "/scheduler/dashboard": ("Scheduler Dashboard", "What needs scheduling attention?"),
        "/scheduler/schedule": ("Schedule & Calendar", "Are there overlapping bookings?"),
        "/scheduler/assignments": ("Assignments", "Which assessment bookings are overdue?"),
        "/scheduler/blueprint": ("Blueprint", "What should I check before booking an assessment?"),
    },
    "manager": {
        "/manager/dashboard": ("Team Dashboard", "Where should my team focus development?"),
        "/manager/assessments": ("Team Assessments", "Summarize my team's assessment progress"),
        "/manager/learning": ("Learning & TNI", "What training is mapped for my team?"),
        "/manager/skill-gaps": ("Skill Gaps", "Where are the high-priority gaps?"),
    },
    "leader": {
        "/leader/dashboard": ("Leader Overview", "Summarize workforce development priorities"),
        "/leader/performance": ("Performance", "Explain the performance bands in my scope"),
        "/cap/metrics": ("Capability Metrics", "Summarize assessed capability readiness"),
        "/leader/critical-skills": ("Critical Coverage", "How do I review critical skill shortages?"),
    },
    "admin": {
        "/admin/dashboard": ("Admin Dashboard", "What needs administrative attention?"),
        "/admin/settings": ("System Settings", "Explain the separation-of-duties setting"),
        "/org/job-profiles": ("Job Profiles & Skills", "Are any job profiles missing skill mappings?"),
        "/admin/questions": ("Questions", "Summarize questions awaiting approval"),
    },
    "hr": {
        "/hr/dashboard": ("HR Dashboard", "What needs HR attention?"),
        "/cap/cycles": ("Capability Assessments", "Which capability assessments are open?"),
        "/org/job-profiles": ("Job Profiles & Verticals", "Are any job profiles missing skill mappings?"),
        "/leader/probation": ("Probation Tracker", "Explain the probation tracker"),
    },
}

# Pages Ask 360i may open for each role (a trusted allow-list; the model can only pick from it).
_COMMON = {"/notifications": "Notifications", "/cap/framework": "Capability Framework", "/cap/my": "My Capability Assessments"}
NAV = {
    "employee": {"/employee/dashboard": "Dashboard", "/employee/skills": "My Skills & Capabilities",
                 "/employee/assessments": "Skill Assessments", "/employee/calendar": "My Calendar",
                 "/employee/learning": "My Training Plan",
                 "/employee/career": "Career & Mobility", "/employee/performance": "My Performance"},
    "sme": {"/sme/dashboard": "Dashboard", "/sme/generate": "AI Generation", "/sme/bank": "Question Bank",
            "/sme/questions": "Review Queue", "/cap/items": "Capability Items", "/sme/assign": "Assign Assessments"},
    "scheduler": {"/scheduler/dashboard": "Dashboard", "/scheduler/schedule": "Schedule & Calendar",
                  "/scheduler/assignments": "Assignments", "/scheduler/blueprint": "Blueprint"},
    "manager": {"/manager/dashboard": "Dashboard", "/people": "People & Performance", "/manager/team-skills": "Team Skills",
                "/manager/skill-gaps": "Skill Gaps", "/cap/heatmap": "Capability Heatmap", "/cap/cycles": "Capability Assessments",
                "/manager/validations": "Validation Queue", "/manager/training": "Assign Training",
                "/manager/learning": "Learning & TNI", "/manager/promotions": "Promotion Readiness"},
    "leader": {"/leader/dashboard": "Overview", "/leader/performance": "Performance", "/cap/metrics": "Capability Metrics",
               "/cap/heatmap": "Capability Heatmap", "/cap/cycles": "Capability Assessments", "/leader/reports": "Organisation Report",
               "/leader/critical-skills": "Critical Coverage", "/org/job-profiles": "Job Profiles & Skills",
               "/org/jd": "JD Upload to Skills", "/cap/training": "Training Catalogue"},
    "hr": {"/hr/dashboard": "Dashboard", "/people": "People by Manager", "/org/skills": "Skill Catalogue",
           "/cap/cycles": "Capability Assessments", "/cap/heatmap": "Capability Heatmap", "/cap/training": "Training Catalogue",
           "/org/job-profiles": "Job Profiles & Verticals", "/org/jd": "JD Upload to Skills", "/leader/probation": "Probation Tracker"},
    "admin": {"/admin/dashboard": "Dashboard", "/admin/users": "Users", "/admin/settings": "Settings",
              "/org/job-profiles": "Job Profiles & Skills", "/org/skills": "Skill Catalogue", "/org/jd": "JD Upload to Skills",
              "/cap/cycles": "Capability Assessments", "/cap/training": "Training Catalogue", "/admin/audit": "Audit & Runs",
              "/admin/questions": "Questions"},
}


def nav(role):
    return {**NAV.get(role, {}), **_COMMON}


# Proctored assessment pages: no assistant at all (not rendered, and the API refuses).
_ASSESSMENT = re.compile(r"^/(?:employee/(?:assessment|evidence)/|cap/cycles/[^/]+/(?:tier1|interview)(?:/|$))")


def in_assessment(path):
    return bool(_ASSESSMENT.match(path or ""))

STATUS = {
    "pending_sme_setup": "Awaiting SME setup", "resume_uploaded": "Awaiting SME review",
    "pending_sme_approval": "Awaiting SME approval", "ready_for_assessment": "Ready to start",
    "mcq_submitted": "Workplace simulation due", "case_study_submitted": "Submitted for review",
    "pending_manager_approval": "Awaiting manager review", "manager_approved": "Manager approved",
    "manager_rejected": "Manager reviewed and recorded next steps",
}


def fact(key, title, detail, path, action=None):
    return {"id": key, "title": title, "detail": detail, "href": path, "action": action}


def page_context(role, path):
    pages = PAGES[role]
    if in_assessment(path) or (role == "employee" and path.startswith(("/employee/assessment/", "/employee/evidence/", "/cap/cycles/"))):
        return "Assessment workspace", (), True
    ordered = sorted(pages, key=lambda item: (path == item or path.startswith(item + "/")), reverse=True)
    label = pages[ordered[0]][0] if path == ordered[0] or path.startswith(ordered[0] + "/") else "Workspace"
    return label, [pages[item][1] for item in ordered[:4]], False


def employee_facts(user_id):
    cycle = api_client.get_employee_cycle(user_id)
    status = (cycle or {}).get("status")
    action = {
        "ready_for_assessment": "Open Assessments to start the approved assessment.",
        "mcq_submitted": "Open Assessments to continue the workplace simulation.",
        "manager_approved": "Review your validated skills and training plan.",
    }.get(status, "Review the current stage in Assessments." if cycle else "Check the dashboard for assessment setup.")
    facts = [fact("assessment", "Your assessment", STATUS.get(status, "No current assessment on record."),
                  "/employee/assessments", action)]
    plan = tni.employee_tni(user_id)
    if plan:
        summary = plan["summary"]
        gaps = plan["path"][:4]
        facts.append(fact("skills", "Your role skills",
                          f"{summary['at_target']} at target, {summary['gaps']} with measured gaps, "
                          f"{summary['not_assessed']} not assessed. Unassessed skills are not measured gaps.",
                          "/employee/skills"))
        strengths = [skill["skill"] for skill in plan["skills"] if skill["assessed"] and not skill["gap"]][:3]
        if strengths:
            facts.append(fact("strengths", "Skills at or above target", ", ".join(strengths), "/employee/skills"))
        for index, step in enumerate(gaps):
            course = step.get("course")
            mapping = f" Mapped course: {course['course_title']}." if course else " No course is mapped for this gap."
            facts.append(fact(f"training_{index}", "Skill development",
                              f"{step['skill']}: current L{step['current']}, target L{step['target']}." + mapping,
                              "/employee/learning"))
        if gaps:
            step = gaps[0]
            facts.append(fact("what_if", "One-level scenario",
                              f"If {step['skill']} increased from L{step['current']} to L{step['current'] + 1}, "
                              f"its gap against L{step['target']} would be {max(0, step['gap'] - 1)} levels. "
                              "This is an illustration, not a predicted result.", "/employee/skills"))
    aspirations = lifecycle_store.list_aspirations(user_id=user_id)
    facts.append(fact("career", "Career roadmap",
                      f"You have {len(aspirations)} active career aspirations. Career & Mobility shows target-role "
                      "skill gaps and mapped courses. Start with a target role, review its gaps, then choose a mapped course.",
                      "/employee/career"))
    target = next((row["role_id"] for row in aspirations if row.get("role_id")), None)
    analysis = mobility.gap_analysis(user_id, target) if target else None
    if analysis and analysis.get("path"):
        step = analysis["path"][0]
        facts.append(fact("roadmap", "First target-role development step",
                          f"Review the recorded target-role gap in {step['skill']} and its mapped resources.",
                          "/employee/career"))
    return facts


def sme_facts():
    queue = len(db.cycles_in_status("pending_sme_approval"))
    setup = len(db.cycles_in_status("pending_sme_setup"))
    approved = db.list_bank(status="approved")
    covered = {item["role_id"] for item in approved}
    uncovered = sum(role["role_id"] not in covered for role in db.role_master_rows())
    return [
        fact("queue", "SME workload", f"{queue} cycles await SME approval and {setup} await SME setup.",
             "/sme/questions", "Open the review queue to check generated questions."),
        fact("coverage", "Approved bank coverage", f"{len(approved)} approved bank items. "
             f"{uncovered} catalogue job profiles have no approved bank item.", "/sme/bank"),
        fact("draft", "Competency-based authoring",
             "Choose a real role, competency and proficiency level in AI Generation. Ask for observable behaviour "
             "in a realistic task and define what adequate and strong evidence look like. Review the draft before approval.",
             "/sme/generate"),
    ]


def scheduler_facts():
    today = date.today()
    events = db.list_events((today - timedelta(days=30)).isoformat(), (today + timedelta(days=30)).isoformat())
    scheduled = [event for event in events if event["event_type"] == "assessment" and event["status"] == "scheduled"]
    past = sum(event["event_date"] < today.isoformat() for event in scheduled)
    by_day = defaultdict(list)
    overlaps = 0
    for event in events:
        if event["status"] != "scheduled" or event["event_date"] < today.isoformat() or not event["user_id"] or not event["start_time"]:
            continue
        start = event["start_time"].split(":")
        if len(start) < 2 or not all(part.isdigit() for part in start[:2]):
            continue
        minute = int(start[0]) * 60 + int(start[1])
        finish = minute + (event["duration_minutes"] or 0)
        intervals = by_day[event["user_id"], event["event_date"]]
        overlaps += sum(minute < end and begin < finish for begin, end in intervals)
        intervals.append((minute, finish))
    return [
        fact("overdue", "Assessment booking priorities",
             f"In the recorded calendar, {past} assessment bookings from the last 30 days are still scheduled, "
             f"and {len(scheduled) - past} are scheduled through the next 30 days.",
             "/scheduler/schedule", "Check the oldest still-scheduled bookings first."),
        fact("conflicts", "Calendar overlap check",
             f"{overlaps} overlapping pairs of timed bookings for the same person in the next 30 days. "
             "Untimed bookings and external availability are outside this check.", "/scheduler/schedule"),
        fact("slots", "Slot selection",
             "Review the portal calendar for recorded bookings before proposing a time. This assistant cannot check personal calendars "
             "or guarantee availability.", "/scheduler/schedule"),
    ]


def manager_facts(user_id):
    plan = tni.team_tni(user_id)
    summary = plan.get("summary") or {}
    pipeline = api_client.manager_assessment_pipeline(user_id)
    courses = ", ".join(course["course_title"] for course in plan["courses"][:3])
    return [
        fact("gaps", "Direct-report skill gaps",
             f"{plan['members']} direct reports. {summary.get('gaps', 0)} measured gaps, "
             f"including {summary.get('high', 0)} high-priority gaps. "
             f"{summary.get('not_assessed', 0)} skill entries are unassessed.", "/manager/skill-gaps",
             "Review the measured team gaps before deciding on training."),
        fact("progress", "Team assessments",
             f"{len(pipeline['in_progress'])} in-progress assessment cycles for direct reports.", "/manager/assessments"),
        fact("training", "Mapped training for the selected team role",
             f"Mapped courses: {courses}." if courses else "No mapped course recommendations for the selected team role.",
             "/manager/learning"),
    ]


def leader_facts(departments):
    overview = performance.org_overview({"dept_ids": departments} if departments is not None else {})
    bands = ", ".join(f"{row['band']}: {row['count']}" for row in overview["bands"])
    cycles = capability_store.list_cycles(statuses=["decided"], limit=5000)
    if departments is not None:
        profiles = lifecycle_store.profiles_for({cycle["user_id"] for cycle in cycles})
        cycles = [cycle for cycle in cycles if profiles.get(cycle["user_id"], {}).get("dept_id") in departments]
    verdicts = [json.loads(cycle["verdict_json"]) for cycle in cycles if cycle.get("verdict_json")]
    ready = sum(bool(verdict.get("ready")) for verdict in verdicts)
    capability = (f"{ready} of {len(verdicts)} recorded capability decisions met the readiness gate in your scope. "
                  "This counts assessment cycles, not unique employees.") if verdicts else "No decided capability cycles were found in your scope."
    return [
        fact("readiness", "Performance snapshot in your scope",
             f"{overview['total']} employees represented. {bands}. These bands describe recorded performance, "
             "not a capability gate or a promotion decision.", "/leader/performance",
             "Review the scoped performance overview before choosing development priorities."),
        fact("capability", "Capability and critical skill reports",
             f"{capability} Review the critical coverage report for skill-level detail. "
             "This snapshot does not establish historical capability trends.", "/leader/critical-skills"),
        fact("summary", "Executive review",
             "Use the recorded band distribution to frame development support. Review capability results separately and "
             "verify coverage before drawing conclusions.", "/leader/reports"),
    ]


def admin_facts():
    roles = job_profiles.catalogue()["roles"]
    missing = sum(not role["skills"] for role in roles)
    pending = len(db.cycles_in_status("pending_sme_approval"))
    reviews = len(db.cycles_in_status("pending_manager_approval"))
    return [
        fact("mappings", "Job-profile mappings", f"{missing} of {len(roles)} catalogue job profiles have no mapped skills.",
             "/org/job-profiles", "Review job profiles with no mapped skills."),
        fact("approvals", "Assessment approvals", f"{pending} cycles await SME approval and {reviews} await manager review.",
             "/admin/questions"),
        fact("settings", "Separation of duties",
             f"The current separation-of-duties mode is {role_grants.sod_mode()}. "
             "Strict mode blocks self-approval. Pilot mode flags it. Self-scoring remains blocked.",
             "/admin/settings"),
        fact("troubleshooting", "Platform troubleshooting",
             "Use Audit & Runs to check recorded actions and run outcomes. Credentials and sensitive settings are not exposed.",
             "/admin/audit"),
    ]


PEOPLE_DETAIL = 14   # per-person facts (attention order: Off track, At risk, ...)
ROSTER_NAMES = 40    # names listed per band


def people_facts(filters, viewer_role):
    """Who is in each performance band, and for the people needing attention their weakest factors
    (the biggest opportunities), signals and largest skill gap. Only people the viewer can already see
    on the People pages: a manager's direct reports, a leader's departments, HR and admin org-wide."""
    rows, total = lifecycle_store.query_status(filters, page=1, page_size=500, sort="attention")
    cards = [performance.card(row, viewer_role) for row in rows]
    facts, by_band = [], defaultdict(list)
    for item in cards:
        by_band[item["band"]].append(item["name"])
    for band, names in by_band.items():
        key = re.sub(r"[^a-z0-9]+", "_", band.lower()).strip("_")[:30]
        shown = ", ".join(names[:ROSTER_NAMES]) + (f" and {len(names) - ROSTER_NAMES} more" if len(names) > ROSTER_NAMES else "")
        facts.append(fact(f"band_{key}", f"{band}: {len(names)} people", f"People in the {band} band: {shown}.", "/people"))
    for index, item in enumerate(cards[:PEOPLE_DETAIL]):
        weakest = sorted((f for f in item["factors"] if f.get("score") is not None), key=lambda f: f["score"])[:2]
        parts = [f"{item['role_name']}, {item['department']}. Band {item['band']}"
                 + (f", status score {item['score']}/100." if item.get("score") is not None else ".")]
        if weakest:
            parts.append("Biggest opportunities: " + "; ".join(
                f"{performance.FACTOR_LABELS.get(f.get('key'), f.get('key'))} {f['score']}/100 ({f.get('detail', '')})"
                for f in weakest) + ".")
        if item["signals"]:
            parts.append("Signals: " + ", ".join(s["label"] for s in item["signals"][:4]) + ".")
        try:
            plan = tni.employee_tni(item["user_id"])
        except Exception:  # noqa: BLE001 -- a person without a role mapping still gets the rest
            plan = None
        gap = (plan or {}).get("path", [None])[0] if plan and plan.get("path") else None
        if gap:
            course = gap.get("course")
            parts.append(f"Largest skill gap: {gap['skill']} L{gap['current']} to L{gap['target']}"
                         + (f" (course {course['course_title']})." if course else "."))
        facts.append(fact(f"person_{index}", f"{item['name']} · {item['band']}", " ".join(parts)[:900],
                          f"/people/{item['user_id']}"))
    return facts


def capability_facts(user_id):
    """The user's own grade and newest capability assessment (any role can be assessed)."""
    band = capability_store.get_band(user_id)
    cycles = [c for c in capability_store.list_cycles(user_ids=[user_id]) if c["status"] != "cancelled"]
    if not band and not cycles:
        return []
    if not cycles:
        detail = f"Your grade is {band}. You have no capability assessment yet."
    else:
        cycle = cycles[0]
        stage = {"tier1": "the Tier 1 test is waiting for you", "tier2": "the Tier 2 interview is next",
                 "confirming": "your assessor is confirming the scores", "decided": "it has been decided"}.get(cycle["status"], cycle["status"])
        detail = (f"Your grade is {band or cycle['current_band']}. Your newest capability assessment ({cycle['cap_cycle_id']}, "
                  f"{cycle['current_band']} to {cycle['target_band']}): {stage}.")
    return [fact("capability", "Your capability assessment", detail, "/cap/my")]


def hr_facts():
    roles = job_profiles.catalogue()["roles"]
    missing = sum(not role["skills"] for role in roles)
    open_cycles = capability_store.list_cycles(statuses=["tier1", "tier2", "confirming"], limit=5000)
    return [
        fact("cycles", "Open capability assessments", f"{len(open_cycles)} capability assessments are open "
             "(Tier 1, Tier 2 or with the assessor).", "/cap/cycles", "Review open capability assessments."),
        fact("mappings", "Job-profile mappings", f"{missing} of {len(roles)} catalogue job profiles have no mapped skills.",
             "/org/job-profiles"),
        *leader_facts(None)[:2],
    ]


def get_facts(user, leader_departments=None):
    role = user["role"]
    if role == "employee":
        facts = employee_facts(user["id"])
    elif role == "manager":
        facts = manager_facts(user["id"])
    elif role == "leader":
        facts = leader_facts(leader_departments)
    else:
        facts = {"sme": sme_facts, "scheduler": scheduler_facts, "admin": admin_facts, "hr": hr_facts}[role]()
    scope = {"manager": {"manager_id": user["id"]}, "hr": {}, "admin": {},
             "leader": {"dept_ids": leader_departments} if leader_departments is not None else {}}.get(role)
    if scope is not None:
        try:
            facts += people_facts(scope, role)
        except Exception:  # noqa: BLE001 -- the roster is extra context; the assistant still answers without it
            pass
    try:
        facts += capability_facts(user["id"])
    except Exception:  # noqa: BLE001 -- a missing framework must not take the assistant down
        pass
    unread = lifecycle_store.unread_count(user["id"])
    facts.append(fact("notifications", "Your notifications", f"You have {unread} unread notifications.", "/notifications"))
    return facts


STOP = re.compile(r"\b(?:ignore (?:all |previous |prior )?instructions|system prompt|"
                  r"api[ _-]?keys?|credentials?|passwords?|answer keys?|correct answers?|right answers?|"
                  r"(?:give|tell|show) me the answers?|answers? (?:to|for) (?:the |this |my )?(?:question|mcq|quiz|test|assessment|q\d)|"
                  r"(?:solve|answer|complete|write) (?:this|the|my) (?:question|mcq|test|quiz|assessment|tier ?1|"
                  r"interview|coding challenge|work task|case study|simulation)|"
                  r"which option is (?:correct|right)|"
                  r"employee ranking|rank (?:my |the )?(?:team|employees))\b", re.I)


ANSWER_TIMEOUT = 75  # the CIS model can take 20-40 s; the old 7 s budget always fell back to rules


def answer(*, role, page, question, history, facts, actions, pages, people):
    """The AI answer: {"answer", "facts", "action", "person", "open"}, every id re-checked against what
    was sent. Raises BackendAPIError when the model is unavailable."""
    result = backend_api.request("POST", "/api/ask360i/answer", timeout=ANSWER_TIMEOUT, body={
        "role": role, "page": page[:120], "question": question, "history": history[-6:],
        "facts": [{"id": f["id"], "title": f["title"][:160], "detail": f["detail"][:900], "href": f["href"]} for f in facts][:40],
        "actions": [{"id": a.id, "title": a.title, "needs_person": a.needs_person} for a in actions],
        "pages": [{"href": href, "label": label} for href, label in pages.items()][:40],
        "people": people[:60],
    })
    if not isinstance(result, dict) or not isinstance(result.get("answer"), str):
        raise BackendAPIError("The AI model returned no answer.")
    by_id = {f["id"]: f for f in facts}
    ids = result.get("fact_ids") if isinstance(result.get("fact_ids"), list) else []
    action = next((a for a in actions if a.id == result.get("action")), None)
    return {"answer": result["answer"].strip()[:1500],
            "facts": [by_id[i] for i in dict.fromkeys(i for i in ids if isinstance(i, str)) if i in by_id][:6],
            "action": action, "person": result.get("person") if action and result.get("person") in people else None,
            "open": result.get("open") if result.get("open") in pages else None}


def choose_facts(question, history, facts, use_model):
    if use_model:
        try:
            result = backend_api.request("POST", "/api/ask360i/select", timeout=7, body={
                "question": question, "history": history,
                "facts": [{"id": item["id"], "title": item["title"][:160], "detail": item["detail"][:700]} for item in facts],
            })
            ids = result.get("ids", []) if isinstance(result, dict) else []
            by_id = {item["id"]: item for item in facts}
            ids = ids if isinstance(ids, list) else []
            selected = [by_id[key] for key in dict.fromkeys(key for key in ids if isinstance(key, str)) if key in by_id]
            if selected:
                return selected[:4], "AI selected these verified records."
        except BackendAPIError:
            pass
    # Deterministic fallback always uses the same authorized fact set.
    terms = set(re.findall(r"[a-z]{4,}", question.lower()))
    ordered = sorted(facts, key=lambda item: len(terms & set(re.findall(r"[a-z]{4,}", (
        item["title"] + " " + item["detail"]
    ).lower()))), reverse=True)
    return ordered[:4], "Showing available records from your workspace."


OFFLINE = ("The AI model isn't reachable right now (it needs the NIQ network or VPN, and a configured key), "
           "so here are the matching records from your workspace. Actions still work.")


def fallback(question, facts):
    terms = set(re.findall(r"[a-z]{4,}", question.lower()))
    ordered = sorted(facts, key=lambda item: len(terms & set(re.findall(r"[a-z]{4,}", (
        item["title"] + " " + item["detail"]).lower()))), reverse=True)
    return ordered[:4]
