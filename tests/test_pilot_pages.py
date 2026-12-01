"""
End to end through the web pages, as the pilot will use them: a manager sets a band and starts a
capability cycle, the employee sits Tier 1 and the Tier 2 interview (Agent 4 stubbed), the assessor
confirms and decides; the heatmap, metrics, framework and SME item pages render; a JD goes from
upload to review; the admin users page shows combined roles.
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
    return portal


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
    form = {"csrf_token": _token(emp, "/cap/my"), "pledge": "1", "integrity_away": "0", "integrity_paste": "0"}
    for qid in set(re.findall(r'name="q_([A-Z0-9-]+)"', paper.text)):
        form[f"q_{qid}"] = "B"  # every starter policy / SJT key is B
    assert emp.post(f"/cap/cycles/{cycle_id}/tier1", data=form).status_code == 303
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
    assert confirm.status_code == 200 and "Confirm scores" in confirm.text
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


@pytest.mark.parametrize("username, paths", [
    ("mgr.one", ["/cap/heatmap", "/cap/framework", "/cap/my", "/cap/cycles"]),
    ("leader.one", ["/cap/heatmap", "/cap/metrics", "/cap/framework", "/org/jd", "/org/jd/new"]),
    ("hr.one", ["/cap/heatmap?band=B3", "/cap/metrics", "/org/jd", "/org/skills"]),
    ("sme.one", ["/cap/items", "/cap/framework", "/cap/my"]),
    ("admin.one", ["/admin/users", "/cap/items", "/cap/metrics", "/org/job-profiles/AP_sa"]),
])
def test_pages_render(site, username, paths):
    client = site.login(username)
    for path in paths:
        page = client.get(path)
        assert page.status_code == 200, (username, path, page.text[:400])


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
    assert sids and 'name="capability_' in review.text and "Role-specific &amp; technical skills" in review.text
    form = {"csrf_token": _token(hr, "/org/jd"), "skill_ids": sids, "submit_after": "1"}
    for n, sid in enumerate(sids):
        form[f"keep_{sid}"] = "1"
        form[f"level_{sid}"] = "3"
        form[f"capability_{sid}"] = "C1 Data & AI Output Validation" if n == 0 else "Role-specific & Technical"
        form[f"critical_{sid}"] = "1" if n == 0 else ""
        form[f"behavior_{sid}"] = "Validates weekly retailer files against source before every release."
    saved = hr.post(f"/org/jd/{intake_id}/review", data=form)
    assert saved.status_code in (303, 400), saved.text[:500]
    from services import jd_intake
    rows = jd_intake.skills(intake_id)
    assert all(r["status"] == "accepted" for r in rows)
    assert rows and any(r["capability"] == "C1 Data & AI Output Validation" and r["comp_id"] == "C1" for r in rows)


def test_admin_grant_and_switcher(site):
    admin = site.login("admin.one")
    resp = admin.post("/admin/users/M-TWO/grants", data={"role": "leader", "reason": "Pilot: acts as leader for two weeks",
                                                          "expires_at": "", "csrf_token": _token(admin, "/admin/users")})
    assert resp.status_code == 303
    assert "Leader" in admin.get("/admin/users").text
    mgr2 = site.login("mgr.two")
    page = mgr2.get("/manager/dashboard").text
    assert "Acting as" in page and 'value="leader"' in page
