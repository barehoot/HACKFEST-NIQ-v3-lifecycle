"""
End to end through the web pages, as the pilot will use them: a manager sets a grade and starts a
capability cycle, the employee sits Tier 1 with its auto-assigned communication and coding work tasks
and the Tier 2 interview (Agent 4 stubbed), the assessor confirms and decides; the heatmap, metrics,
framework, training catalogue and SME item pages render; a JD goes from upload to review; the admin
creates an employee with a login, grade, department and job profile; combined roles.
"""
import re
from pathlib import Path

import pytest

from test_lifecycle import ADVICE, _load, _token, portal  # noqa: F401 -- portal: the shared fixture

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="module")
def site(portal):  # noqa: F811
    _load("seed_capability_for_pages_test", ROOT / "scripts" / "seed_capability.py").load()
    turns = {"n": 0}

    def turn(payload):
        turns["n"] += 1
        if not payload["transcript"]:
            return {"question": f"Tell me about {payload['comp']['name']} in your work.", "done": False, "generated_by": "agent"}
        return {"question": "", "done": True, "generated_by": "agent"}

    def draft(payload):
        said = next(t["text"] for t in payload["transcript"] if t["role"] == "candidate")
        level = payload["band"]["expected_level"]
        return {"generated_by": "agent", "skills": [{"skill_code": c, "score": 3, "quote": said[:60], "anchor_level": level, "why": "w"}
                                                    for c in ("H1", "H2", "S1")]}
    portal.api_client.backend_cap_interview_turn = turn
    portal.api_client.backend_cap_interview_draft = draft
    REVIEWS.clear()

    def written(task, text):
        REVIEWS.append(("written", task["title"], text))
        return {"generated_by": "agent", "scores": {"structure": 4, "evidence": 3, "audience_clarity": 3, "action": 3},
                "average": 3.25, "verdict": "partially_meets", "summary": "Clear escalation with numbers.",
                "strengths": ["States the drop"], "issues": [], "flags": []}

    def code(challenge, text, language):
        REVIEWS.append(("code", challenge["title"], language))
        return {"generated_by": "agent", "scores": {"correctness": 4, "approach": 4, "code_quality": 4, "edge_cases": 3},
                "average": 3.75, "verdict": "meets", "summary": "Correct outer join.", "strengths": [], "issues": [], "flags": []}
    portal.api_client.backend_written_review = written
    portal.api_client.backend_code_review = code
    return portal


REVIEWS = []


def test_full_capability_cycle_through_the_pages(site):
    mgr = site.login("mgr.one")
    token = _token(mgr, "/cap/cycles")
    assert mgr.post("/cap/bands", data={"person": "E-C", "band_id": "B3", "csrf_token": token}).status_code == 303
    started = mgr.post("/cap/cycles", data={"person_id": "E-C", "target_band": "", "assessor_id": "L-ONE", "csrf_token": token})
    assert started.status_code == 303, started.text[:500]
    cycle_id = started.headers["location"].rsplit("/", 1)[-1]
    assert "Tier 1 test to sit" in mgr.get("/cap/cycles").text

    emp = site.login("emp.c")
    assert cycle_id in emp.get("/cap/my").text
    paper = emp.get(f"/cap/cycles/{cycle_id}/tier1")
    assert paper.status_code == 200
    assert 'class="ask360i"' not in paper.text and "ask360i.js" not in paper.text  # no assistant during the test
    form = {"csrf_token": _token(emp, "/cap/my"), "pledge": "1", "integrity_away": "0", "integrity_paste": "0"}
    for qid in set(re.findall(r'name="q_([A-Z0-9-]+)"', paper.text)):
        form[f"q_{qid}"] = "B"  # every starter policy / SJT key is B
    # Part C: one communication and one coding task, picked for B3's expected C10 / C2 levels (L2).
    assert "Part C" in paper.text
    tasks = re.findall(r'name="work_(WT-[A-Z]+-\d+)"', paper.text)
    assert sorted(t.split("-")[1] for t in tasks) == ["COD", "COM"]
    for task in tasks:
        form[f"work_{task}"] = ("SELECT i.invoice_id\nFROM invoices i\nLEFT JOIN purchase_orders p ON p.po_number = i.po_number"
                                if "COD" in task else "Subject: store count drop. " * 12)
        form[f"work_lang_{task}"] = "sql"
    assert emp.post(f"/cap/cycles/{cycle_id}/tier1", data=form).status_code == 303
    assert sorted(kind for kind, _, _ in REVIEWS) == ["code", "written"]
    from services import capability_store as store
    work = {(r["comp_id"], r["skill_code"]): r for r in store.scores(cycle_id) if r["scored_by"] == "work_task"}
    assert work[("C10", "H1")]["score"] == 3 and work[("C2", "H2")]["score"] == 4  # B3: AUTOMATED, so 'auto'
    assert {r["source"] for r in work.values()} == {"auto"}
    card = emp.get(f"/cap/cycles/{cycle_id}")
    assert card.status_code == 200 and "Tier 2" in card.text
    for comp in re.findall(rf'/cap/cycles/{cycle_id}/interview/(C\d+)', card.text):
        page = emp.get(f"/cap/cycles/{cycle_id}/interview/{comp}")
        if page.status_code != 200:
            continue
        reply = emp.post(f"/cap/cycles/{cycle_id}/interview/{comp}",
                         data={"answer": "I held a release when the share trend jumped and I traced the cause to a mapping error.",
                               "csrf_token": _token(emp, "/cap/my")})
        assert reply.status_code == 303
    from services import capability_store as store
    assert store.get_cycle(cycle_id)["status"] == "confirming"

    lead = site.login("leader.one")
    confirm = lead.get(f"/cap/cycles/{cycle_id}/confirm")
    assert confirm.status_code == 200 and "Confirm scores" in confirm.text and "Work task" in confirm.text
    fields = {"csrf_token": _token(lead, "/cap/my")}
    for name in set(re.findall(r'name="(score_C\d+_(?:H1|H2|S1))"', confirm.text)):
        fields[name] = "3"
        fields[name.replace("score_", "reason_")] = "Seen in the interview and in real work records."
    saved = lead.post(f"/cap/cycles/{cycle_id}/confirm", data=fields)
    assert saved.status_code == 303, saved.text[:800]
    decided = lead.post(f"/cap/cycles/{cycle_id}/decide", data={"csrf_token": _token(lead, "/cap/my")})
    assert decided.status_code == 303, decided.text[:800]
    assert store.get_cycle(cycle_id)["status"] == "decided"
    final = emp.get(f"/cap/cycles/{cycle_id}").text
    assert "Ready for B3" in final or "Not yet" in final
    # The assessor can never confirm their own cycle; the subject can't open the confirm page.
    assert emp.get(f"/cap/cycles/{cycle_id}/confirm").status_code == 403
    # Skills and capabilities are one page: the competency scores sit with the skills, grouped by pillar.
    skills = emp.get("/employee/skills").text
    assert "My Skills &amp; Capabilities" in skills and "Capabilities by pillar" in skills
    assert re.search(r"C10 Communication &amp; Influence</span>\s*<span class=\"badge [a-z]+\">\d/5", skills)
    assert "Skills &amp; capabilities" in skills and ">Capability<svg" not in skills.replace("\n", "").replace(" ", "")


@pytest.mark.parametrize("username, paths", [
    ("mgr.one", ["/cap/heatmap", "/cap/framework", "/cap/my", "/cap/cycles"]),
    ("emp.c", ["/employee/skills", "/cap/my", "/cap/framework"]),
    ("leader.one", ["/cap/heatmap", "/cap/metrics", "/cap/framework", "/org/jd", "/org/jd/new", "/cap/training"]),
    ("hr.one", ["/cap/heatmap?band=B3", "/cap/metrics", "/org/jd", "/org/skills", "/cap/training/CAP-C10-P",
                "/cap/training?comp=C2&tier=A"]),
    ("sme.one", ["/cap/items", "/cap/framework", "/cap/my"]),
    ("admin.one", ["/admin/users", "/cap/items", "/cap/metrics", "/org/job-profiles/AP_sa"]),
])
def test_pages_render(site, username, paths):
    client = site.login(username)
    for path in paths:
        page = client.get(path)
        assert page.status_code == 200, (username, path, page.text[:400])


def test_training_catalogue_is_internal(site):
    """Only leaders, HR and admins see the catalogue, from their profile link, never as a menu item."""
    for username in ("emp.c", "mgr.one"):
        client = site.login(username)
        home = client.get("/cap/framework").text
        assert 'href="/cap/training"' not in home, username
        for path in ("/cap/training", "/cap/training/CAP-C10-P"):
            assert client.get(path).status_code == 403, (username, path)
    for username in ("leader.one", "hr.one", "admin.one"):
        page = site.login(username).get("/cap/framework").text
        assert page.count('href="/cap/training"') == 1 and "Training catalogue · internal" in page, username


def test_jd_upload_and_review_pages(site):
    ADVICE["jd"] = {"generated_by": "rules", "role_name": "Pages Test Analyst", "summary": "Validates files before release every week.",
                    "skills": [{"skill": "Skill A", "existing": True, "source": "rules", "target_level": 3,
                                "behavior_indicator": "Applies Skill A every week to releases.", "jd_quote": ""}]}
    hr = site.login("hr.one")
    text = ("Pages Test Analyst\nYou will validate retailer files before release and reconcile them to source. "
            "Responsibilities include root cause analysis and clear escalation to client service teams.\n" * 3).encode()
    resp = hr.post("/org/jd", data={"csrf_token": _token(hr, "/org/jd"), "tower": "AP", "band_id": "B4", "basic_skill_0": "Skill B",
                                    "basic_must_0": "1"}, files={"jd_file": ("pages.txt", text, "text/plain")})
    assert resp.status_code == 303, resp.text[:500]
    review = hr.get(resp.headers["location"])
    assert review.status_code == 200 and "Go-live checks" in review.text and "keyword rules" in review.text
    assert "Grade B4" in review.text
    # The page never scrolls itself: the JD quote highlight only scrolls the JD panel.
    assert "scrollIntoView" not in review.text and "mouseenter" not in review.text
    # One review form: tick to keep, a capability selector per skill, save (and submit) in one click.
    intake_id = resp.headers["location"].rsplit("/", 1)[-1]
    sids = re.findall(r'name="skill_ids" value="([^"]+)"', review.text)
    assert sids and 'name="capability_' in review.text and "pillar-h" in review.text and "Role-specific" not in review.text
    form = {"csrf_token": _token(hr, "/org/jd"), "skill_ids": sids, "submit_after": "1"}
    for n, sid in enumerate(sids):
        form[f"keep_{sid}"] = "1"
        form[f"level_{sid}"] = "3"
        form[f"capability_{sid}"] = "C1 Data & AI Output Validation" if n == 0 else ""  # blank: placed from the name
        form[f"critical_{sid}"] = "1" if n == 0 else ""
        form[f"behavior_{sid}"] = "Validates weekly retailer files against source before every release."
    saved = hr.post(f"/org/jd/{intake_id}/review", data=form)
    assert saved.status_code in (303, 400), saved.text[:500]
    from services import jd_intake
    rows = jd_intake.skills(intake_id)
    assert all(r["status"] == "accepted" for r in rows)
    assert rows and any(r["capability"] == "C1 Data & AI Output Validation" and r["comp_id"] == "C1" for r in rows)
    from services import capability_taxonomy
    assert all(capability_taxonomy.comp_of(r["capability"]) for r in rows)  # every skill in a pillar competency


def test_admin_grant_and_switcher(site):
    admin = site.login("admin.one")
    resp = admin.post("/admin/users/M-TWO/grants", data={"role": "leader", "reason": "Pilot: acts as leader for two weeks",
                                                          "expires_at": "", "csrf_token": _token(admin, "/admin/users")})
    assert resp.status_code == 303
    assert "Leader" in admin.get("/admin/users").text
    mgr2 = site.login("mgr.two")
    page = mgr2.get("/manager/dashboard").text
    assert "Acting as" in page and 'value="leader"' in page


def test_jd_upload_can_create_a_new_department(site):
    ADVICE["jd"] = {"generated_by": "rules", "role_name": "Automation Analyst", "summary": "Builds and tests finance automations.",
                    "skills": [{"skill": "Python Programming", "existing": True, "source": "rules", "target_level": 3,
                                "behavior_indicator": "Builds tested Python automations for the close.", "jd_quote": ""}]}
    hr = site.login("hr.one")
    text = ("Automation Analyst\nYou will build and test Python automations for the month-end close and "
            "document them for the team, with clear escalation of failures.\n" * 3).encode()
    resp = hr.post("/org/jd", data={"csrf_token": _token(hr, "/org/jd"), "tower": "R2R", "band_id": "P5",
                                    "new_department": "Finance Automation CoE"},
                   files={"jd_file": ("automation.txt", text, "text/plain")})
    assert resp.status_code == 303, resp.text[:500]
    from services import jd_intake, lifecycle_store
    dept = next(d for d in lifecycle_store.list_departments() if d["name"] == "Finance Automation CoE")
    assert jd_intake._intake(resp.headers["location"].rsplit("/", 1)[-1])["dept_id"] == dept["dept_id"]
    # The same name again reuses the department.
    assert lifecycle_store.ensure_department("finance automation coe", tower=None, created_by="H-ONE") == dept["dept_id"]


def test_admin_creates_an_employee_with_grade_department_and_job_profile(site):
    admin = site.login("admin.one")
    page = admin.get("/admin/users").text
    assert 'name="grade"' in page and 'name="role_id"' in page and 'name="new_department"' in page
    resp = admin.post("/admin/users", data={
        "csrf_token": _token(admin, "/admin/users"), "full_name": "New Joiner", "username": "new.joiner",
        "email": "new.joiner@example.test", "password": "Joiner-Pass-2026!", "role": "employee", "manager_id": "M-ONE",
        "grade": "P5", "role_id": "AP_sa", "new_department": "GDO Data Operations"})
    assert resp.status_code == 303, resp.text[:600]
    from services import capability_store, db, lifecycle_store
    user = next(u for u in db.list_users() if u["username"] == "new.joiner")
    role = next(r for r in db.list_roles() if r["role_id"] == "AP_sa")
    assert user["job_title"] == role["role_name"] and user["department"] == "GDO Data Operations"
    assert capability_store.get_band(user["user_id"]) == "P5"
    assert lifecycle_store.get_profile(user["user_id"])["department_name"] == "GDO Data Operations"
    assert "grade P5" in admin.get("/admin/users").text
    bad = admin.post("/admin/users", data={"csrf_token": _token(admin, "/admin/users"), "full_name": "X Y", "username": "x.y",
                                           "email": "x.y@example.test", "password": "Joiner-Pass-2026!", "role": "employee",
                                           "grade": "P3"})
    assert bad.status_code == 400 and "Unknown grade" in bad.text


def test_no_separate_pilot_department_or_account():
    assert not (ROOT / "scripts" / "seed_pilot.py").exists()
    start = (ROOT / "start.py").read_text(encoding="utf-8")
    launcher = (ROOT / "deploy" / "windows" / "Launcher.cs").read_text(encoding="utf-8")
    build = (ROOT / "deploy" / "windows" / "build_windows.ps1").read_text(encoding="utf-8")
    assert "seed_pilot" not in start and "TALENT360_PILOT" not in launcher and "LeadPassword" not in build
