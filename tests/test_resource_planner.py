"""
Capability Resource Planning (Talent 360i with OAC): a leader onboards a project, the AI drafts its skills,
roles are added, the Resource Planner ranks people on verified skills and free capacity, and people join
through the project's approval mode (release / direct / accept). Line managers set releasable capacity;
employees see their projects and can raise a concern. Every step is in the ledger; the project exports.
"""
import json
import re

import pytest

from test_lifecycle import ADVICE, _token, portal  # noqa: F401 -- portal: the shared fixture

PRJ = re.compile(r"/rp/projects/(PRJ-[0-9A-F]+)")


def _project(leader, mode="release", **extra):
    token = _token(leader, "/rp/projects/new")
    form = {"csrf_token": token, "name": "Retail panel migration", "client": "Retail", "kind": "urgent",
            "start_date": "2027-01-04", "end_date": "2027-03-26", "approval_mode": mode, "requested_fte": "3",
            "description": "Move weekly coding to the new platform. Reconcile vendor exceptions in Skill A and check controls.",
            **extra}
    r = leader.post("/rp/projects/new", data=form)
    assert r.status_code == 303, r.text
    return PRJ.search(r.headers["location"]).group(1)


def _role(client, project_id, title, skill="Skill A", level="2", alloc="20", must=True):
    token = _token(client, f"/rp/projects/{project_id}")
    data = {"csrf_token": token, "title": title, "people": "1", "allocation_pct": alloc, "skill_0": skill, "level_0": level}
    if must:
        data["must_0"] = "1"
    assert client.post(f"/rp/projects/{project_id}/demand", data=data).status_code == 303
    from services import resource_planner as rp
    return next(d for d in rp.demands(project_id) if d["title"] == title)["demand_id"]


def _nominate(client, demand_id, user_id, note=""):
    token = _token(client, f"/rp/demand/{demand_id}/match")
    return client.post(f"/rp/demand/{demand_id}/nominate", data={"csrf_token": token, "user_id": user_id, "note": note})


def _assignment(demand_id, user_id):
    from services import resource_planner as rp
    return next(a for a in rp._assignments("a.demand_id = ? AND a.user_id = ?", (demand_id, user_id)))


@pytest.fixture(scope="module")
def rp(portal):  # noqa: F811
    from services import resource_planner
    return resource_planner


def test_only_leader_hr_admin_onboard_projects(portal, rp):  # noqa: F811
    assert portal.login("emp.a").get("/rp").status_code == 403
    assert portal.login("mgr.one").get("/rp/projects/new").status_code == 403
    for user in ("leader.one", "hr.one", "admin.one"):
        assert portal.login(user).get("/rp").status_code == 200
    leader = portal.login("leader.one")
    token = _token(leader, "/rp/projects/new")
    bad = leader.post("/rp/projects/new", data={"csrf_token": token, "name": "X project", "kind": "urgent",
                                                "start_date": "2027-02-01", "end_date": "2027-01-01"})
    assert bad.status_code == 400 and "before the start date" in bad.text


def test_release_flow_ranks_verified_skills_and_books_nothing_twice(portal, rp):  # noqa: F811
    leader = portal.login("leader.one")
    project_id = _project(leader)
    demand_id = _role(leader, project_id, "Exceptions analyst")
    page = leader.get(f"/rp/demand/{demand_id}/match")
    assert page.status_code == 200 and "Ready now" in page.text
    data = rp.candidates(demand_id, {"id": "L-ONE", "role": "leader"})
    by_id = {c["user_id"]: c for c in data["candidates"]}
    assert by_id["E-A"]["category"] == "Ready now"  # Skill A assessed at L2, 20% free by default
    assert by_id["E-A"]["skills"][0]["level"] == 2
    assert by_id["E-B"]["factors"]["skills"] == 0  # no verified level: nothing counted

    r = _nominate(leader, demand_id, "E-A", "Needed for the January cut-over.")
    assert r.status_code == 303
    a = _assignment(demand_id, "E-A")
    assert a["status"] == "nominated"
    assert any("Release Emp A" in n["title"] for n in portal.store.list_notifications("M-ONE"))

    # Only the line manager releases (or HR / admin); a decline needs a reason.
    other = portal.login("mgr.two")
    assert other.get("/rp/approvals").status_code == 200 and "Emp A" not in other.get("/rp/approvals").text
    mgr = portal.login("mgr.one")
    page = mgr.get("/rp/approvals")
    assert "Emp A" in page.text and "Retail panel migration" in page.text
    token = _token(mgr, "/rp/approvals")
    assert other.post(f"/rp/assignments/{a['assignment_id']}/release",
                      data={"csrf_token": _token(other, "/rp/approvals"), "decision": "release"}).status_code == 403
    mgr.post(f"/rp/assignments/{a['assignment_id']}/release", data={"csrf_token": token, "decision": "decline", "note": ""})
    assert _assignment(demand_id, "E-A")["status"] == "nominated"
    assert mgr.post(f"/rp/assignments/{a['assignment_id']}/release",
                    data={"csrf_token": token, "decision": "release"}).status_code == 303
    assert _assignment(demand_id, "E-A")["status"] == "confirmed"

    # The funnel counts the confirmed share; the employee sees the project.
    view = rp.project_view(project_id, {"id": "L-ONE", "role": "leader"})
    assert view["funnel"]["consolidated"] == 0.2 and view["funnel"]["hire"] == 2.8
    assert [e["action"] for e in view["events"]][:2] == ["released", "nominated"]
    mine = portal.login("emp.a").get("/rp/mine").text
    assert "Retail panel migration" in mine and "confirmed" in mine

    # E-A's 20% is now taken: a second role can't take more of their time.
    second = _role(leader, project_id, "Controls checker")
    r = _nominate(leader, second, "E-A")
    assert r.status_code == 303 and not rp._assignments("a.demand_id = ?", (second,))


def test_direct_and_accept_modes(portal, rp):  # noqa: F811
    leader = portal.login("leader.one")
    direct = _project(leader, mode="direct", name="Direct project")
    demand_id = _role(leader, direct, "Analyst", skill="Skill B", level="2", alloc="10")
    assert _nominate(leader, demand_id, "E-B").status_code == 303
    assert _assignment(demand_id, "E-B")["status"] == "confirmed"  # the leader assigns

    accept = _project(leader, mode="accept", name="Accept project")
    demand_id = _role(leader, accept, "Analyst", skill="Skill B", level="2", alloc="10")
    _nominate(leader, demand_id, "E-C")
    a = _assignment(demand_id, "E-C")
    mgr = portal.login("mgr.one")
    mgr.post(f"/rp/assignments/{a['assignment_id']}/release", data={"csrf_token": _token(mgr, "/rp/approvals"), "decision": "release"})
    assert _assignment(demand_id, "E-C")["status"] == "released"
    emp = portal.login("emp.c")
    assert "waiting on you" in emp.get("/rp/mine").text
    assert portal.login("emp.b").post(f"/rp/assignments/{a['assignment_id']}/respond",
                                      data={"csrf_token": _token(emp, "/rp/mine"), "decision": "accept"}).status_code in (400, 403)
    token = _token(emp, "/rp/mine")
    emp.post(f"/rp/assignments/{a['assignment_id']}/respond", data={"csrf_token": token, "decision": "concern",
                                                                   "note": "The dates clash with my exam week."})
    assert _assignment(demand_id, "E-C")["concern"].startswith("The dates clash")
    assert any("raised a concern" in n["title"] for n in portal.store.list_notifications("L-ONE"))
    emp.post(f"/rp/assignments/{a['assignment_id']}/respond", data={"csrf_token": token, "decision": "accept"})
    assert _assignment(demand_id, "E-C")["status"] == "confirmed"


def test_capacity_is_set_by_the_line_manager(portal, rp):  # noqa: F811
    mgr = portal.login("mgr.one")
    page = mgr.get("/rp/workload")
    assert page.status_code == 200 and "Emp A" in page.text and "Emp Other" not in page.text
    assert portal.login("emp.a").get("/rp/workload").status_code == 403
    other = portal.login("mgr.two")
    assert other.post("/rp/capacity", data={"csrf_token": _token(other, "/rp/workload"), "user_id": "E-A",
                                            "releasable_pct": "80"}).status_code == 403
    token = _token(mgr, "/rp/workload")
    mgr.post("/rp/capacity", data={"csrf_token": token, "user_id": "E-NEW", "releasable_pct": "20", "oac_pool": "1"})
    cap = rp.capacity(["E-NEW"], "2027-01-01", "2027-01-31")["E-NEW"]
    assert cap["oac_pool"] and cap["releasable"] == 100  # joining the pool = the pool default
    mgr.post("/rp/capacity", data={"csrf_token": token, "user_id": "E-NEW", "releasable_pct": "60", "oac_pool": "1"})
    assert rp.capacity(["E-NEW"], "2027-01-01", "2027-01-31")["E-NEW"]["releasable"] == 60


def test_pm_and_sme_open_the_project_others_cannot(portal, rp):  # noqa: F811
    leader = portal.login("leader.one")
    project_id = _project(leader, pm_id="M-TWO", sme_id="S-ONE", name="Team project")
    assert portal.login("mgr.two").get(f"/rp/projects/{project_id}").status_code == 200
    assert "Team project" in portal.login("mgr.two").get("/rp/mine").text
    sme = portal.login("sme.one").get(f"/rp/projects/{project_id}")
    assert sme.status_code == 200 and "Add a role" not in sme.text  # the SME reads; doesn't staff
    assert portal.login("emp.a").get(f"/rp/projects/{project_id}").status_code == 403
    assert portal.login("mgr.one").get(f"/rp/projects/{project_id}").status_code == 403


def test_ai_consult_keeps_only_quoted_skills(portal, rp):  # noqa: F811
    leader = portal.login("leader.one")
    project_id = _project(leader, name="AI project")
    ADVICE["jd"] = {"generated_by": "agent", "skills": [
        {"skill": "Skill A", "jd_quote": "Reconcile vendor exceptions in Skill A", "target_level": 3, "is_critical": True},
        {"skill": "Telepathy", "jd_quote": "read minds", "target_level": 5}]}
    try:
        r = leader.post(f"/rp/projects/{project_id}/ai", data={"csrf_token": _token(leader, f"/rp/projects/{project_id}")})
    finally:
        ADVICE.pop("jd", None)
    assert r.status_code == 303
    ai = rp.get_project(project_id)["ai"]
    assert [s["skill"] for s in ai["skills"]] == ["Skill A"]
    assert "Reconcile vendor exceptions" in leader.get(f"/rp/projects/{project_id}").text


def test_dashboard_and_export(portal, rp):  # noqa: F811
    leader = portal.login("leader.one")
    page = leader.get("/rp").text
    assert "Retail panel migration" in page and "Skill shortages" in page
    project_id = next(p["project_id"] for p in rp.list_projects() if p["name"] == "Retail panel migration")
    r = leader.get(f"/rp/projects/{project_id}/export.json")
    assert r.status_code == 200 and "attachment" in r.headers["content-disposition"]
    payload = json.loads(r.text)
    assert payload["schema"] == "talent360i.resource-plan/1"
    assert payload["oac_funnel"]["requested"] == 3 and any(a["user_id"] == "E-A" for a in payload["assignments"])
    assert portal.login("emp.a").get(f"/rp/projects/{project_id}/export.json").status_code == 403
