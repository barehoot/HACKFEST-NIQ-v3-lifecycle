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


def _bank(site, qid, skill):
    site.db.insert_bank_questions([{"question_id": qid, "role_id": "AP_sa", "role_name": "P2P Senior Associate", "skill": skill,
                                    "target_proficiency_level": 3, "is_critical": skill == "Skill A",
                                    "question_text": f"{skill} question {qid}?", "option_a": "right", "option_b": "b",
                                    "option_c": "c", "option_d": "d", "correct_option": "A", "difficulty": "Role Ready",
                                    "ai_confidence": 0.9, "self_check": {}, "generation_attempts": 1}], "S-ONE")
    assert site.db.decide_bank_question(qid, "approved", "S-ONE")


def test_full_capability_cycle_through_the_pages(site):
    # One assessment gauges the job skills too: Part A uses the SME-approved bank for the job profile.
    _bank(site, "QB-PA1", "Skill A")
    _bank(site, "QB-PB1", "Skill B")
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
    # Exam mode: only the test on screen, proctored like the skill assessment.
    assert 'id="sidebar"' not in paper.text and "exam-mode" in paper.text and "Assessment in progress" in paper.text
    assert f'data-endpoint="/cap/integrity/{cycle_id}"' in paper.text and "proctor.js" in paper.text
    # One question per screen with a navigator, then the data pack, then the work tasks, each part time bound.
    assert "tier1.js" in paper.text and "Part 1 · Questions" in paper.text and "Part 2 · Data pack" in paper.text
    assert paper.text.count('class="question-panel"') == paper.text.count('data-question="') > 2  # one screen each
    assert paper.text.count('class="task-panel"') == paper.text.count('data-task="') == 2
    assert "JOB SKILL · C4" in paper.text and re.search(r'data-phase="questions" data-seconds="\d+"', paper.text)
    assert sorted(re.findall(r'name="s_(QB-P[AB]1)"', paper.text)) == ["QB-PA1"] * 4 + ["QB-PB1"] * 4
    assert "right" in paper.text and 'value="A"' in paper.text and "correct_option" not in paper.text
    csrf = _token(emp, "/cap/my")
    beat = emp.post(f"/cap/integrity/{cycle_id}", json={"csrf_token": csrf, "stage": "tier1", "events": [{"kind": "rules_accepted"}]})
    assert beat.status_code == 200 and beat.json()["strikes"] == 0
    form = {"csrf_token": csrf, "pledge": "1", "integrity_away": "0", "integrity_paste": "0",
            "s_QB-PA1": "A", "s_QB-PB1": "C"}  # Skill A right, Skill B wrong
    for qid in set(re.findall(r'name="q_([A-Z0-9-]+)"', paper.text)):
        form[f"q_{qid}"] = "B"  # every starter policy / SJT key is B
    # Part 3: one communication and one coding task, picked for B3's expected C10 / C2 levels (L2).
    assert "Part 3 · Work tasks" in paper.text
    tasks = re.findall(r'name="work_(WT-[A-Z]+-\d+)"', paper.text)
    assert sorted(t.split("-")[1] for t in tasks) == ["COD", "COM"]
    for task in tasks:
        form[f"work_{task}"] = ("SELECT i.invoice_id\nFROM invoices i\nLEFT JOIN purchase_orders p ON p.po_number = i.po_number"
                                if "COD" in task else "Subject: store count drop. " * 12)
        form[f"work_lang_{task}"] = "sql"
    assert emp.post(f"/cap/cycles/{cycle_id}/tier1", data=form).status_code == 303
    assert sorted(kind for kind, _, _ in REVIEWS) == ["code", "written"]
    from services import capability_store as store
    import json as _json
    skills = {s["skill"]: s for s in _json.loads(store.get_cycle(cycle_id)["tier1_json"])["skills"]}
    assert skills["Skill A"]["demonstrated"] and skills["Skill A"]["proposed_level"] == 3 and skills["Skill A"]["comp_id"] == "C4"
    assert not skills["Skill B"]["demonstrated"] and skills["Skill B"]["proposed_level"] < 3
    work = {(r["comp_id"], r["skill_code"]): r for r in store.scores(cycle_id) if r["scored_by"] == "work_task"}
    assert work[("C10", "H1")]["score"] == 3 and work[("C2", "H2")]["score"] == 4  # B3: AUTOMATED, so 'auto'
    assert {r["source"] for r in work.values()} == {"auto"}
    card = emp.get(f"/cap/cycles/{cycle_id}")
    assert card.status_code == 200 and "Tier 2" in card.text
    assert "Tier 2 · AI interview" in card.text and "Skill A" in card.text  # the four tiers and the job skills
    for comp in re.findall(rf'/cap/cycles/{cycle_id}/interview/(C\d+)', card.text):
        page = emp.get(f"/cap/cycles/{cycle_id}/interview/{comp}")
        if page.status_code != 200:
            continue
        assert 'id="sidebar"' not in page.text and f'data-endpoint="/cap/integrity/{cycle_id}"' in page.text
        reply = emp.post(f"/cap/cycles/{cycle_id}/interview/{comp}",
                         data={"answer": "I held a release when the share trend jumped and I traced the cause to a mapping error.",
                               "csrf_token": _token(emp, "/cap/my")})
        assert reply.status_code == 303
    from services import capability_store as store
    assert store.get_cycle(cycle_id)["status"] == "confirming"

    lead = site.login("leader.one")
    confirm = lead.get(f"/cap/cycles/{cycle_id}/confirm")
    assert confirm.status_code == 200 and "Confirm scores" in confirm.text and "Work task" in confirm.text
    assert "TIER 3 OF 4" in confirm.text and "Job skills" in confirm.text and "Assessment integrity" in confirm.text
    fields = {"csrf_token": _token(lead, "/cap/my")}
    for name in set(re.findall(r'name="(score_C\d+_(?:H1|H2|S1))"', confirm.text)):
        fields[name] = "3"
        fields[name.replace("score_", "reason_")] = "Seen in the interview and in real work records."
    # Tier 3, job skills: a level different from the proposal needs a reason.
    refused = lead.post(f"/cap/cycles/{cycle_id}/confirm", data={**fields, "skill_level_0": "4"})
    assert refused.status_code == 400 and "Say why Skill A is L4" in refused.text
    saved = lead.post(f"/cap/cycles/{cycle_id}/confirm", data={**fields, "skill_level_0": "3"})
    assert saved.status_code == 303, saved.text[:800]
    decided = lead.post(f"/cap/cycles/{cycle_id}/decide", data={"csrf_token": _token(lead, "/cap/my")})
    assert decided.status_code == 303, decided.text[:800]
    assert store.get_cycle(cycle_id)["status"] == "decided"
    # Tier 4 wrote the job skills to the skill record: Skill A certified at L3, Skill B a confirmed gap.
    assert [(c["skill"], c["level"]) for c in site.db.list_certifications(["E-C"])] == [("Skill A", 3)]
    assert [c["skill"] for c in site.db.list_certifications(["E-C"], basis="assessed")] == ["Skill B"]
    final = emp.get(f"/cap/cycles/{cycle_id}").text
    assert "Ready for B3" in final or "Not yet" in final
    # The assessor can never confirm their own cycle; the subject can't open the confirm page.
    assert emp.get(f"/cap/cycles/{cycle_id}/confirm").status_code == 403
    # Skills and capabilities are one page: the competency scores sit with the skills, grouped by pillar.
    skills = emp.get("/employee/skills").text
    assert "My Skills &amp; Capabilities" in skills and "Capabilities by pillar" in skills
    assert re.search(r"C10 Communication &amp; Influence</span>\s*<span class=\"badge [a-z]+\">\d/5", skills)
    assert "Skills &amp; capabilities" in skills and ">Capability<svg" not in skills.replace("\n", "").replace(" ", "")


def test_capability_tiers_are_proctored_with_the_same_strike_rules(site, monkeypatch):
    """Tier 1 and the Tier 2 interview use the skill assessment's proctoring: strikes, the limit ends
    the stage, and a high-risk record holds the decision unless the assessor overrides it in writing."""
    from services import capability_store as store
    from services import integrity
    monkeypatch.setattr(integrity, "EPISODE_SECONDS", 0)
    mgr = site.login("mgr.one")
    token = _token(mgr, "/cap/cycles")
    assert mgr.post("/cap/bands", data={"person": "E-B", "band_id": "B3", "csrf_token": token}).status_code == 303
    started = mgr.post("/cap/cycles", data={"person_id": "E-B", "target_band": "", "assessor_id": "L-ONE", "csrf_token": token})
    cycle_id = started.headers["location"].rsplit("/", 1)[-1]
    emp = site.login("emp.b")
    assert emp.get(f"/cap/cycles/{cycle_id}/tier1").status_code == 200
    csrf = _token(emp, "/cap/my")
    url = f"/cap/integrity/{cycle_id}"
    assert emp.post(url, json={"csrf_token": csrf, "stage": "interview", "events": [{"kind": "focus_lost", "seconds": 9}]}
                    ).json() == {"ignored": True}  # not the open stage
    assert emp.post(url, json={"csrf_token": csrf, "stage": "nope", "events": []}).status_code == 400
    assert site.login("emp.c").post(url, json={"csrf_token": csrf, "stage": "tier1", "events": []}).status_code in (400, 403)
    first = emp.post(url, json={"csrf_token": csrf, "stage": "tier1", "events": [{"kind": "focus_lost", "seconds": 9}]}).json()
    assert first["strikes"] == 1 and first["warning"] and not first["limit"]
    emp.post(url, json={"csrf_token": csrf, "stage": "tier1", "events": [{"kind": "fullscreen_exit"}]})
    last = emp.post(url, json={"csrf_token": csrf, "stage": "tier1", "events": [{"kind": "multi_screen"}]}).json()
    assert last["limit"] and last["action"] == "submit_mcq"
    # The page closed before it could submit: opening Tier 1 again submits it as it stands.
    reopened = emp.get(f"/cap/cycles/{cycle_id}/tier1")
    assert reopened.status_code == 303 and store.get_cycle(cycle_id)["status"] == "tier2"
    assert integrity.summary(cycle_id)["risk"] == "high"
    # The interview is locked too: it closes and moves on to the assessor.
    comp = next(iter(store.interviews(cycle_id)))
    assert emp.get(f"/cap/cycles/{cycle_id}/interview/{comp}").status_code == 303
    assert store.get_cycle(cycle_id)["status"] == "confirming"
    lead = site.login("leader.one")
    page = lead.get(f"/cap/cycles/{cycle_id}/confirm").text
    assert "High risk" in page and "Override reason" in page
    fields = {"csrf_token": _token(lead, "/cap/my")}
    for name in set(re.findall(r'name="(score_C\d+_(?:H1|H2|S1))"', page)):
        fields[name], fields[name.replace("score_", "reason_")] = "3", "Scored from the assessor's own live check."
    assert lead.post(f"/cap/cycles/{cycle_id}/confirm", data=fields).status_code == 303
    short = lead.post(f"/cap/cycles/{cycle_id}/decide", data={"csrf_token": fields["csrf_token"], "override": "fine"})
    assert short.status_code == 400 and "at least 30 characters" in short.text
    assert lead.post(f"/cap/cycles/{cycle_id}/decide", data={"csrf_token": fields["csrf_token"]}).status_code == 303
    import json as _json
    verdict = _json.loads(store.get_cycle(cycle_id)["verdict_json"])
    assert verdict["integrity_hold"] and verdict["ready"] is False and verdict["integrity"]["risk"] == "high"
    # A new cycle waits for the cool-off.
    again = mgr.post("/cap/cycles", data={"person_id": "E-B", "target_band": "", "assessor_id": "L-ONE", "csrf_token": token})
    assert again.status_code == 400 and "opens on" in again.text


def test_tier1_clock_interview_timeout_and_exit(site):
    """Tier 1 keeps its start time (a reload doesn't restart the clock) and records time used; a Tier 2
    competency whose time ran out closes as it stands; Exit closes the interview stage."""
    from services import capability_store as store
    from services import capability as svc
    mgr = site.login("mgr.two")
    token = _token(mgr, "/cap/cycles")
    assert mgr.post("/cap/bands", data={"person": "E-OTHER", "band_id": "B3", "csrf_token": token}).status_code == 303
    started = mgr.post("/cap/cycles", data={"person_id": "E-OTHER", "target_band": "", "assessor_id": "L-ONE", "csrf_token": token})
    cycle_id = started.headers["location"].rsplit("/", 1)[-1]
    emp = site.login("emp.other")
    first = emp.get(f"/cap/cycles/{cycle_id}/tier1").text
    import json as _json
    began = _json.loads(store.get_cycle(cycle_id)["tier1_json"])["started_at"]
    emp.get(f"/cap/cycles/{cycle_id}/tier1")
    assert _json.loads(store.get_cycle(cycle_id)["tier1_json"])["started_at"] == began
    assert 'data-elapsed="' in first and "Exit the assessment" in first and "Not now" in first
    assert emp.post(f"/cap/cycles/{cycle_id}/tier1", data={"csrf_token": _token(emp, "/cap/my"), "exit": "1"}).status_code == 303
    result = _json.loads(store.get_cycle(cycle_id)["tier1_json"])["result"]
    assert result["time"]["budget_seconds"] > 0 and result["time"]["late_seconds"] == 0
    comps = list(store.interviews(cycle_id))
    assert len(comps) >= 2 and svc.interview_seconds(3) == 540
    page = emp.get(f"/cap/cycles/{cycle_id}/interview/{comps[0]}")
    assert 'id="iv-timer"' in page.text and "interview.js" in page.text and "/exit" in page.text
    timed = emp.post(f"/cap/cycles/{cycle_id}/interview/{comps[0]}",
                     data={"csrf_token": _token(emp, "/cap/my"), "answer": "", "timed_out": "1"})
    assert timed.status_code == 303 and store.get_interview(cycle_id, comps[0])["status"] == "failed"
    emp.get(f"/cap/cycles/{cycle_id}/interview/{comps[1]}")
    out = emp.post(f"/cap/cycles/{cycle_id}/exit", data={"csrf_token": _token(emp, "/cap/my")})
    assert out.status_code == 303 and store.get_cycle(cycle_id)["status"] == "confirming"
    from services import integrity
    assert any(e["kind"] == "exited" for e in integrity.timeline(cycle_id))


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
