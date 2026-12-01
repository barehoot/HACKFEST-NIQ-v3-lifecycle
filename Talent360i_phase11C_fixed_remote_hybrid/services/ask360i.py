"""Read-only Ask 360i facts. The browser supplies neither scope nor record IDs."""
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
        "/employee/skills": ("My Skills & TNI", "Where are my skill gaps and strengths?"),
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
}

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
    if role == "employee" and path.startswith(("/employee/assessment/", "/employee/evidence/", "/cap/cycles/")):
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


def get_facts(user, leader_departments=None):
    role = user["role"]
    if role == "employee":
        return employee_facts(user["id"])
    if role == "manager":
        return manager_facts(user["id"])
    if role == "leader":
        return leader_facts(leader_departments)
    return {"sme": sme_facts, "scheduler": scheduler_facts, "admin": admin_facts}[role]()


STOP = re.compile(r"\b(?:ignore (?:all |previous |prior )?instructions|system prompt|"
                  r"api[ _-]?keys?|credentials?|passwords?|answer keys?|correct answers?|"
                  r"employee ranking|rank (?:my |the )?(?:team|employees))\b", re.I)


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
