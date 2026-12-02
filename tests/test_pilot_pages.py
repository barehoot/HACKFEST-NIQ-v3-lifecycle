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

    def draft(payload):
        said = next(t["text"] for t in payload["transcript"] if t["role"] == "candidate")
        level = payload["band"]["expected_level"]
        return {"generated_by": "agent", "skills": [{"skill_code": c, "score": 3, "quote": said[:60], "anchor_level": level, "why": "w"}
                                                    for c in ("H1", "H2", "S1")]}
    portal.api_client.backend_cap_interview_draft = draft
    CALLS.clear()

    def code(challenge, text, language):
        CALLS.append(("code", challenge["title"], language))
        return {"generated_by": "agent", "scores": {"correctness": 4, "approach": 4, "code_quality": 4, "edge_cases": 3},
                "average": 3.75, "verdict": "meets", "summary": "Correct outer join.", "strengths": [], "issues": [], "flags": []}
    portal.api_client.backend_code_review = code

    # Agent 4's workplace simulation: job-skill scenarios that also carry the grade's competencies.
    def case_studies(role_id, score, max_questions=3, capabilities=None, communication=False, inconsistency=False, timeout=None):
        CALLS.append(("cases", role_id, max_questions, [c["comp_id"] for c in capabilities or []], communication, inconsistency))
        skills = [s["skill"] for s in score["by_skill"]] or ["Skill A"]
        groups = [[] for _ in range(max_questions)]
        for i, cap in enumerate(capabilities or []):
            groups[i % max_questions].append({k: cap[k] for k in ("comp_id", "name", "expected_level")})
        return {"case_studies": [{"question_id": f"CS-{role_id}-{i}", "skill": skills[i % len(skills)], "target_proficiency_level": 3,
                                  "is_critical": False, "scenario_title": f"Month-end issue {i + 1}",
                                  "scenario": "A supplier statement doesn't match the ledger two days before close.",
                                  "question_text": "Walk me through what you would do.", "evidence_targets": ["checks the ledger"],
                                  "max_probes": 3, "capabilities": groups[i], "communication": communication and i == max_questions - 1}
                                 for i in range(max_questions)]}

    def probe(case, turns):
        CALLS.append(("probe", case["question_id"], len(turns)))
        if len(turns) == 1:
            return {"action": "probe", "question": "The supplier pushes back. What do you say?"}
        return {"action": "complete", "reason": "sufficient_evidence"}

    def evidence(cases, answers, score, role_id, role_name, role_grade, transcripts=None, timeout=None):
        CALLS.append(("evidence", len(transcripts or {})))
        return {"evidence_results": [{"skill": "Skill A", "verdict": "strong_evidence"},
                                     {"skill": "Skill B", "verdict": "no_evidence"}]}
    portal.api_client.backend_case_studies = case_studies
    portal.api_client.backend_probe = probe
    portal.api_client.backend_evidence = evidence
    from services import capability
    capability.BACKGROUND_PREPARE = False  # the tests open the simulation themselves
    return portal


CALLS = []
ANSWER = "I would reconcile the supplier statement to the ledger first and write to the supplier with the variance."


def _bank(site, qid, skill):
    site.db.insert_bank_questions([{"question_id": qid, "role_id": "AP_sa", "role_name": "P2P Senior Associate", "skill": skill,
                                    "target_proficiency_level": 3, "is_critical": skill == "Skill A",
                                    "question_text": f"{skill} question {qid}?", "option_a": "right", "option_b": "b",
                                    "option_c": "c", "option_d": "d", "correct_option": "A", "difficulty": "Role Ready",
                                    "ai_confidence": 0.9, "self_check": {}, "generation_attempts": 1}], "S-ONE")
    assert site.db.decide_bank_question(qid, "approved", "S-ONE")


def _start(site, manager, person_id):
    mgr = site.login(manager)
    token = _token(mgr, "/cap/cycles")
    assert mgr.post("/cap/bands", data={"person": person_id, "band_id": "B3", "csrf_token": token}).status_code == 303
    started = mgr.post("/cap/cycles", data={"person_id": person_id, "target_band": "", "assessor_id": "L-ONE", "csrf_token": token})
    assert started.status_code == 303, started.text[:500]
    return mgr, token, started.headers["location"].rsplit("/", 1)[-1]


def test_full_capability_cycle_through_the_pages(site):
    # One assessment gauges the job skills too: the questions mix the SME-approved bank for the job profile in.
    _bank(site, "QB-PA1", "Skill A")
    _bank(site, "QB-PB1", "Skill B")
    mgr, token, cycle_id = _start(site, "mgr.one", "E-C")
    assert "Tier 1 test to sit" in mgr.get("/cap/cycles").text

    emp = site.login("emp.c")
    assert cycle_id in emp.get("/cap/my").text
    paper = emp.get(f"/cap/cycles/{cycle_id}/tier1")
    assert paper.status_code == 200
    assert 'class="ask360i"' not in paper.text and "ask360i.js" not in paper.text  # no assistant during the test
    # Exam mode: only the test on screen, proctored like the skill assessment.
    assert 'id="sidebar"' not in paper.text and "exam-mode" in paper.text and "Assessment in progress" in paper.text
    assert f'data-endpoint="/cap/integrity/{cycle_id}"' in paper.text and "proctor.js" in paper.text
    # One question per screen with a navigator, then the data pack; each part time bound.
    assert "tier1.js" in paper.text and "Part 1 · Questions" in paper.text
    # The data pack: C1 is DEEP at B3 in the framework, so it is kept here (see the conditional test below).
    assert "Part 2 · Data pack" in paper.text
    assert paper.text.count('class="question-panel"') == paper.text.count('data-question="') > 2  # one screen each
    assert re.search(r'data-phase="questions" data-seconds="\d+"', paper.text)
    # Nothing tells the person which questions are job-skill and which are capability ones.
    for label in ("JOB SKILL", "Job skills", "KNOWLEDGE", "SITUATIONAL JUDGEMENT", "Responsible-AI gate", "C3 gate"):
        assert label not in paper.text, label
    assert sorted(re.findall(r'name="s_(QB-P[AB]1)"', paper.text)) == ["QB-PA1"] * 4 + ["QB-PB1"] * 4
    assert "right" in paper.text and 'value="A"' in paper.text and "correct_option" not in paper.text
    # No coding / SQL task: this job profile doesn't call for one; no separate written task (it's in the simulation).
    assert 'class="task-panel"' not in paper.text and "work_" not in paper.text
    csrf = _token(emp, "/cap/my")
    beat = emp.post(f"/cap/integrity/{cycle_id}", json={"csrf_token": csrf, "stage": "tier1", "events": [{"kind": "rules_accepted"}]})
    assert beat.status_code == 200 and beat.json()["strikes"] == 0
    form = {"csrf_token": csrf, "s_QB-PA1": "A", "s_QB-PB1": "C"}  # Skill A right, Skill B wrong
    for qid in set(re.findall(r'name="q_([A-Z0-9-]+)"', paper.text)):
        form[f"q_{qid}"] = "B"  # every starter policy / SJT key is B
    assert emp.post(f"/cap/cycles/{cycle_id}/tier1", data=form).status_code == 303
    from services import capability_store as store
    import json as _json
    skills = {s["skill"]: s for s in _json.loads(store.get_cycle(cycle_id)["tier1_json"])["skills"]}
    assert skills["Skill A"]["demonstrated"] and skills["Skill A"]["proposed_level"] == 3 and skills["Skill A"]["comp_id"] == "C4"
    assert not skills["Skill B"]["demonstrated"] and skills["Skill B"]["proposed_level"] < 3

    # Tier 2: the workplace simulation (B3: three scenarios), probed by the AI assessor.
    card = emp.get(f"/cap/cycles/{cycle_id}")
    assert "Tier 2 · workplace simulation" in card.text and f"/cap/cycles/{cycle_id}/simulation" in card.text
    page = emp.get(f"/cap/cycles/{cycle_id}/simulation")
    assert page.status_code == 200 and 'id="sidebar"' not in page.text and 'id="iv-timer"' in page.text
    assert f'data-endpoint="/cap/integrity/{cycle_id}"' in page.text and "Scenario 1 of 3" in page.text
    cases = next(c for c in CALLS if c[0] == "cases")
    assert cases[2] == 3 and cases[4] is True and "C10" in cases[3]  # by grade; written message; communication probed
    assert cases[5] is False  # the data pack covered C1, so no planted inconsistency
    assert "Communication &amp; Influence" not in page.text  # the competencies probed are never named to the person
    for _ in range(3):
        sim = emp.get(f"/cap/cycles/{cycle_id}/simulation").text
        qid = re.search(r'name="question_id" value="([^"]+)"', sim).group(1)
        first = emp.post(f"/cap/cycles/{cycle_id}/simulation/respond",
                         data={"csrf_token": _token(emp, "/cap/my"), "question_id": qid, "response": ANSWER, "typed_chars": "120"})
        assert first.status_code == 303
        assert "The supplier pushes back" in emp.get(f"/cap/cycles/{cycle_id}/simulation").text  # the probe
        emp.post(f"/cap/cycles/{cycle_id}/simulation/respond",
                 data={"csrf_token": _token(emp, "/cap/my"), "question_id": qid, "response": ANSWER + " Then I escalate."})
    assert "All scenarios complete" in emp.get(f"/cap/cycles/{cycle_id}/simulation").text
    done = emp.post(f"/cap/cycles/{cycle_id}/simulation/submit", data={"csrf_token": _token(emp, "/cap/my")})
    assert done.status_code == 303 and store.get_cycle(cycle_id)["status"] == "confirming"
    drafts = {(r["comp_id"], r["skill_code"]) for r in store.scores(cycle_id) if r["source"] == "ai_draft"}
    assert ("C10", "S1") in drafts  # Agent 4 drafted the competencies from the scenario that carried them
    # The AI has filled every capability score (the manager can change any of them in the review).
    staff = mgr.get(f"/cap/cycles/{cycle_id}").text
    assert "AI-proposed" in staff and "(AI)" in staff and "awaiting the simulation" not in staff
    assert "still to come" not in staff
    skills = {s["skill"]: s for s in _json.loads(store.get_cycle(cycle_id)["tier1_json"])["skills"]}
    assert skills["Skill A"]["verdict"] == "strong_evidence" and skills["Skill A"]["demonstrated"]

    # Nothing shows the person a result mid-assessment: only that it's with the manager.
    waiting = emp.get(f"/cap/cycles/{cycle_id}").text
    assert "with " in waiting and "for review" in waiting and "Scorecard · target" not in waiting and "/5" not in waiting
    assert "Capabilities by pillar" in emp.get("/employee/skills").text and "results appear here after your manager" in \
        emp.get("/employee/skills").text

    # The line manager (not a separately chosen assessor) reviews it in the Validation Queue.
    assert store.get_cycle(cycle_id)["assessor_id"] == "M-ONE"
    queue = mgr.get("/manager/validations").text
    assert "Skills &amp; capability assessments to review" in queue and f"/cap/cycles/{cycle_id}/review" in queue
    review = mgr.get(f"/cap/cycles/{cycle_id}/review")
    assert review.status_code == 200 and "MANAGER GATE" in review.text and "Workplace simulation" in review.text
    assert "Month-end issue 1" in review.text and "The supplier pushes back" in review.text  # the scenario conversation
    assert "Outcome &amp; decision" in review.text and "Recommended:" in review.text and "ASSESSMENT INTEGRITY" in review.text
    # Every level is filled in from the assessment: the job skills and the capability scores.
    assert re.search(r'name="skill_level_0"[^>]*>.*?<option value="3" selected', review.text, re.S)
    assert re.search(r'name="score_C10_S1"[^>]*>.*?<option value="3" selected', review.text, re.S)
    assert 'value="Skill A" checked' in review.text and 'value="Skill B" checked' not in review.text
    assert mgr.get(f"/cap/cycles/{cycle_id}/confirm").status_code == 303  # the old confirm step leads here
    token = _token(mgr, f"/cap/cycles/{cycle_id}/review")
    # A changed capability score needs a comment; a decision against the recommendation needs a rationale.
    changed = mgr.post(f"/cap/cycles/{cycle_id}/review", data={"csrf_token": token, "decision": "rejected", "score_C10_S1": "1",
                                                               "note": "Not ready on communication yet."})
    assert changed.status_code == 400 and "Add a comment on C10" in changed.text, re.findall(r"Not recorded:</b>([^<]*)", changed.text)
    rec = "approved" if "Recommended: Approve" in review.text else "rejected"
    other = "rejected" if rec == "approved" else "approved"
    against = mgr.post(f"/cap/cycles/{cycle_id}/review", data={"csrf_token": token, "decision": other, "certify": ["Skill A"]})
    assert against.status_code == 400 and "differs from the recommendation" in against.text
    decided = mgr.post(f"/cap/cycles/{cycle_id}/review", data={"csrf_token": token, "decision": "approved", "certify": ["Skill A"],
                                                               "note": "Solid in the simulation and the role questions."})
    assert decided.status_code == 303, decided.text[:800]
    assert store.get_cycle(cycle_id)["status"] == "decided" and "certified" in mgr.get("/manager/validations").text
    verdict = _json.loads(store.get_cycle(cycle_id)["verdict_json"])
    assert verdict["decision"] == "approved" and verdict["training"]
    # Approve: Skill A certified at L3 and Skill B a confirmed gap; level-up training booked from the catalogue.
    assert [(c["skill"], c["level"]) for c in site.db.list_certifications(["E-C"])] == [("Skill A", 3)]
    assert [c["skill"] for c in site.db.list_certifications(["E-C"], basis="assessed")] == ["Skill B"]
    events = [e for e in site.db.list_events("2000-01-01", "2100-01-01", user_id="E-C") if e["event_type"] == "training"]
    assert events and all(e["course_id"] and e["course_id"].startswith("CAP-") for e in events)
    assert all("Level-up" in e["notes"] for e in events)
    final = emp.get(f"/cap/cycles/{cycle_id}").text
    assert "Outcome" in final and "Skill A L3" in final and "Training booked for you" in final
    # The person can't open the review.
    assert emp.get(f"/cap/cycles/{cycle_id}/review").status_code == 403
    # Skills and capabilities are one page: the competency scores sit with the skills, grouped by pillar.
    skills = emp.get("/employee/skills").text
    assert "My Skills &amp; Capabilities" in skills and "Capabilities by pillar" in skills
    assert re.search(r"C10 Communication &amp; Influence</span>\s*<span class=\"badge [a-z]+\">\d/5", skills)
    assert "Skills &amp; capabilities" in skills and ">Capability<svg" not in skills.replace("\n", "").replace(" ", "")


def test_coding_task_only_when_the_job_profile_needs_it(site):
    from services import capability
    assert capability.needs_coding([{"skill": "SQL & Data Wrangling"}]) and capability.needs_coding([{"skill": "Python programming"}])
    assert not capability.needs_coding([{"skill": "Invoice Processing (PO & non-PO)"}, {"skill": "Vendor communication"}])
    fw = capability.store.require_framework()
    assert [t["kind"] for t in capability.pick_work_tasks("CC-X", fw["framework_id"], "B3", coding=True)] == ["coding"]
    assert capability.pick_work_tasks("CC-X", fw["framework_id"], "B3", coding=False) == []
    assert capability.scenario_count("B3") == 3 and capability.scenario_count("P6") == 4 and capability.scenario_count("M5") == 4


def test_data_pack_only_where_the_work_or_the_grade_calls_for_it(site):
    """C1 DEEP at the grade, or a data-heavy job profile -> the data pack; otherwise C1 is gauged by its
    questions and a planted inconsistency in one simulation scenario."""
    from services import capability
    fw = capability.store.require_framework()
    expect = lambda band: capability.store.expectations(fw["framework_id"], band)  # noqa: E731
    process_job = [{"skill": "Invoice Processing (PO & non-PO)"}, {"skill": "Vendor communication"}]
    assert capability.needs_data_pack(process_job, expect("B3"))  # C1 is DEEP at B3
    assert not capability.needs_data_pack(process_job, expect("B4"))  # C1 AUTOMATED at B4
    assert not capability.needs_data_pack(process_job, expect("M5"))
    assert capability.needs_data_pack([{"skill": "AP reconciliations (subledger/GL)"}], expect("M5"))  # data-heavy job
    cycle = {"framework_id": fw["framework_id"], "target_band": "B4"}
    assert [c["comp_id"] for c in capability.sim_capabilities(cycle, with_c1=True)][0] == "C1"
    assert "C1" not in [c["comp_id"] for c in capability.sim_capabilities(cycle)]


def test_capability_tiers_are_proctored_with_the_same_strike_rules(site, monkeypatch):
    """Tier 1 and the Tier 2 simulation use the skill assessment's proctoring: strikes, the limit ends
    the stage, and a high-risk record holds the decision unless the assessor overrides it in writing."""
    from services import capability_store as store
    from services import integrity
    monkeypatch.setattr(integrity, "EPISODE_SECONDS", 0)
    mgr, token, cycle_id = _start(site, "mgr.one", "E-B")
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
    # The simulation is locked too: it closes as it stands and moves on to the assessor.
    assert emp.get(f"/cap/cycles/{cycle_id}/simulation").status_code == 303
    assert store.get_cycle(cycle_id)["status"] == "confirming"
    page = mgr.get(f"/cap/cycles/{cycle_id}/review").text
    assert "High risk" in page and "Recommended: Send back to retake" in page
    token = _token(mgr, f"/cap/cycles/{cycle_id}/review")
    fields = {"csrf_token": token}
    for name in set(re.findall(r'name="(score_C\d+_(?:H1|H2|S1))"', page)):
        fields[name] = "3"
    fields.update({f"comment_{c}": "Scored from the manager's own observation." for c in re.findall(r'name="comment_(C\d+)"', page)})
    short = mgr.post(f"/cap/cycles/{cycle_id}/review", data={**fields, "decision": "approved", "note": "Looks fine overall."})
    assert short.status_code == 400 and "at least 30 characters" in short.text
    assert mgr.post(f"/cap/cycles/{cycle_id}/review", data={**fields, "decision": "sent_back"}).status_code == 303
    import json as _json
    verdict = _json.loads(store.get_cycle(cycle_id)["verdict_json"])
    assert verdict["integrity_hold"] and verdict["ready"] is False and verdict["integrity"]["risk"] == "high"
    assert verdict["decision"] == "sent_back" and verdict["training"] == [] and verdict["recorded"] == []
    # A new cycle waits for the cool-off.
    again = mgr.post("/cap/cycles", data={"person_id": "E-B", "target_band": "", "assessor_id": "L-ONE", "csrf_token": token})
    assert again.status_code == 400 and "opens on" in again.text


def test_tier1_clock_simulation_timeout_and_exit(site):
    """Tier 1 keeps its start time (a reload doesn't restart the clock) and records time used; a simulation
    scenario whose time ran out closes as it stands; Exit closes the simulation."""
    from services import capability_store as store
    _, _, cycle_id = _start(site, "mgr.two", "E-OTHER")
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
    page = emp.get(f"/cap/cycles/{cycle_id}/simulation").text
    assert 'id="iv-timer"' in page and "interview.js" in page and f"/cap/cycles/{cycle_id}/exit" in page
    qid = re.search(r'name="question_id" value="([^"]+)"', page).group(1)
    timed = emp.post(f"/cap/cycles/{cycle_id}/simulation/respond",
                     data={"csrf_token": _token(emp, "/cap/my"), "question_id": qid, "response": "", "timed_out": "1"})
    assert timed.status_code == 303
    state = _json.loads(store.get_cycle(cycle_id)["tier1_json"])["tier2"]["state"]
    assert state["completed"][qid] == "time_up"
    empty = emp.post(f"/cap/cycles/{cycle_id}/simulation/respond",
                     data={"csrf_token": _token(emp, "/cap/my"), "question_id": qid, "response": ""})
    assert empty.status_code in (400, 409)  # that scenario is closed; an empty answer is never sent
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
