"""
JD upload to an approved, live job profile (design section 5):

  - upload: size / type / magic bytes, no text layer, contact details redacted, the file never kept
  - Agent 8 jd mode: must-have basic skills kept, catalogue spelling, JD quotes verified, never C3
  - review and go-live checks; a draft is invisible downstream until it is published
  - separation of duties: strict blocks a self-approval, pilot flags it
  - publish: role + skills through the existing job-profile calls, new catalogue skills need HR,
    resumable after a failure, and two people approving at once publish exactly once

Uses the lifecycle suite's throwaway database and stubbed pipeline API.
"""
import hashlib
import io
import sys
import threading
import uuid
from pathlib import Path

import pytest

from test_lifecycle import ADVICE, portal  # noqa: F401 -- portal: the shared fixture

ROOT = Path(__file__).resolve().parent.parent
HR = {"id": "H-ONE", "user_id": "H-ONE", "role": "hr", "roles": ["hr"]}
LEADER = {"id": "L-ONE", "user_id": "L-ONE", "role": "leader", "roles": ["leader"]}
LEADER2 = {"id": "L-TWO", "user_id": "L-TWO", "role": "leader", "roles": ["leader"]}
JD_TEXT = """Senior Data Validation Analyst
About the role
You will validate retailer POS files before release and reconcile outputs to source.
Responsibilities
- Validate retailer POS files against source and specs every week.
- Run root cause analysis on repeat data errors and share findings.
- Build Excel reconciliations and simple Python checks.
Requirements
- Strong SQL for querying large extracts.
- Clear written escalation to client service.
Contact: hiring.manager@example.com or +44 20 7946 0958.
"""
AGENT_SKILLS = [
    {"skill": "SQL", "existing": True, "source": "basic", "capability": "Technical Expertise", "target_level": 4, "is_critical": True,
     "behavior_indicator": "Writes SQL to query large retailer extracts and reconcile them to source.", "jd_quote": ""},
    {"skill": "Retailer POS file validation", "existing": False, "source": "agent", "capability": "Technical Expertise", "comp_id": "C1",
     "target_level": 4, "is_critical": True, "behavior_indicator": "Validates weekly retailer POS files against source and specs before release.",
     "jd_quote": "validate retailer POS files against source and specs"},
    {"skill": "Root cause analysis", "existing": False, "source": "agent", "capability": "Process Excellence", "comp_id": "C8",
     "target_level": 3, "is_critical": False, "behavior_indicator": "Runs root cause analysis on repeat data errors and shares findings.",
     "jd_quote": "Run root cause analysis on repeat data errors"},
    {"skill": "Skill A", "existing": True, "source": "agent", "capability": "Tech", "target_level": 3, "is_critical": False,
     "behavior_indicator": "Applies Skill A to reconcile outputs to source every week.", "jd_quote": "reconcile outputs to source"},
    {"skill": "Excel reconciliations", "existing": False, "source": "agent", "capability": "Technical Expertise", "target_level": 3,
     "is_critical": False, "behavior_indicator": "Builds Excel reconciliations and simple Python checks for weekly releases.",
     "jd_quote": "Build Excel reconciliations and simple Python checks"},
]
CATALOGUE_ONLY = [
    {"skill": "Skill A", "existing": True, "source": "agent", "target_level": 3, "is_critical": True,
     "behavior_indicator": "Applies Skill A to reconcile outputs to source every week.", "jd_quote": "reconcile outputs to source"},
    {"skill": "Skill B", "existing": True, "source": "agent", "target_level": 3, "is_critical": False,
     "behavior_indicator": "Applies Skill B controls before every weekly release.", "jd_quote": "validate retailer POS files"},
    {"skill": "Skill C", "existing": True, "source": "agent", "target_level": 3, "is_critical": False,
     "behavior_indicator": "Manages client-service stakeholders on escalations.", "jd_quote": "Clear written escalation to client service"},
]


@pytest.fixture(scope="module")
def jd(portal):  # noqa: F811
    from services import jd_intake, lifecycle_store, role_grants
    conn = portal.db.get_conn()
    conn.execute("INSERT OR IGNORE INTO skill_master (skill_id, tower, skill, capability, l1_indicator, l2_indicator, l3_indicator, "
                 "l4_indicator, l5_indicator) VALUES ('SK_SQL', 'AP', 'SQL', 'Technical Expertise', 's1', 's2', 's3', "
                 "'Writes SQL queries over large extracts at level four', 's5')")
    conn.commit()
    conn.close()
    _agent(AGENT_SKILLS)
    return type("JD", (), {"svc": jd_intake, "portal": portal, "store": lifecycle_store, "grants": role_grants})


def _agent(skills, generated_by="agent"):
    ADVICE["jd"] = {"generated_by": generated_by, "role_name": "Senior Data Validation Analyst", "process_group": "Input Validation",
                    "summary": "Validates retailer POS files before release and reconciles outputs to source every week.",
                    "responsibilities": "Validation, reconciliation, RCA.", "summary_note": "Drafted from the JD.",
                    "skills": [dict(s) for s in skills]}


def _upload(jd, *, user=HR, name=None, text=JD_TEXT, basics=({"skill": "sql", "level": 4, "must": True},), file_name="jd.txt", data=None):
    role_name = name or f"Validation Analyst {uuid.uuid4().hex[:6]}"
    body = data if data is not None else (text + f"\nRef {uuid.uuid4().hex}\n").encode()
    return jd.svc.create_intake(file_name=file_name, data=body, tower="AP", dept_id=None, band_id="P5", basic_skills=list(basics),
                                role_name=role_name, user=user)


def _accept_all(jd, intake_id, user=HR):
    for s in jd.svc.skills(intake_id):
        jd.svc.decide_skill(s["draft_skill_id"], "accept", {}, user)


def _submitted(jd, uploader=HR, skills=None):
    _agent(skills or AGENT_SKILLS)
    intake_id = _upload(jd, user=uploader)
    _accept_all(jd, intake_id, uploader)
    jd.svc.submit(intake_id, uploader)
    _agent(AGENT_SKILLS)
    return intake_id


def _a8():
    sys.path.insert(0, str(ROOT / "agents"))
    import agent8_skill_advisor
    return agent8_skill_advisor


def _payload(a8, basics=({"skill": "SQL", "level": 4, "must": True},)):
    return a8._normalise_payload({"mode": "jd", "jd_text": JD_TEXT, "basic_skills": list(basics), "band": "P5", "tower": "AP",
                                  "catalogue": [{"skill": "SQL", "capability": "Technical Expertise"}, {"skill": "Skill A"}],
                                  "competencies": [{"comp_id": "C1", "name": "Validation"}]})


# ---------------------------------------------------------------------------
# Upload (JD-01 .. JD-04)
# ---------------------------------------------------------------------------

def test_upload_pdf_creates_draft(jd):  # JD-01
    data = (ROOT / "data" / "sample_resumes" / "finops_ap_p2p_lead.pdf").read_bytes()
    intake_id = _upload(jd, file_name="role.pdf", data=data)
    intake = jd.svc._intake(intake_id)
    assert intake["status"] == "draft" and len(intake["jd_text"]) > 200
    assert intake["file_sha256"] == hashlib.sha256(data).hexdigest()
    columns = {r[1] for r in jd.portal.db.get_conn().execute("PRAGMA table_info(jd_intake)")}
    assert not columns & {"file_bytes", "file_data", "blob"}
    assert data[:200] not in intake["jd_text"].encode()


def test_magic_bytes_mismatch_rejected(jd):  # JD-02
    png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 300
    with pytest.raises(jd.svc.JDError) as err:
        _upload(jd, file_name="totally-a-jd.pdf", data=png)
    assert err.value.code == "JD_TYPE"


def test_scanned_pdf_no_text(jd):  # JD-03
    from pypdf import PdfWriter
    writer = PdfWriter()
    writer.add_blank_page(width=300, height=300)
    buf = io.BytesIO()
    writer.write(buf)
    with pytest.raises(jd.svc.JDError) as err:
        _upload(jd, file_name="scan.pdf", data=buf.getvalue())
    assert err.value.code == "JD_NO_TEXT"
    assert jd.svc._intake(err.value.intake_id)["status"] == "extract_failed"


def test_contact_details_redacted(jd):  # JD-04
    intake = jd.svc._intake(_upload(jd))
    assert "hiring.manager@example.com" not in intake["jd_text"] and "7946 0958" not in intake["jd_text"]
    assert "[email]" in intake["jd_text"]


# ---------------------------------------------------------------------------
# Agent 8 jd mode (JD-05 .. JD-09)
# ---------------------------------------------------------------------------

def _jd_result(skills):
    return {"role_name": "Senior Data Validation Analyst", "summary": "Validates retailer POS files before release every single week.",
            "skills": skills}


def test_must_have_basic_skill_always_present(jd, monkeypatch):  # JD-05
    a8 = _a8()
    without = [s for s in AGENT_SKILLS[1:] if s["skill"] != "Skill A"]
    with_basic = [dict(AGENT_SKILLS[0])] + without
    calls = iter([_jd_result(without), _jd_result(with_basic)])
    monkeypatch.setattr(a8, "call_llm_json", lambda *a, **k: next(calls))
    payload = _payload(a8)
    assert any("must-have basic skill 'SQL'" in f for f in a8.verify_jd(_jd_result(without), payload)["failures"])
    result = a8.advise_jd(payload)
    sql = next(s for s in result["skills"] if s["skill"] == "SQL")
    assert result["generated_by"] == "agent" and sql["source"] == "basic" and sql["target_level"] == 4


def test_catalogue_spelling_and_existing_flag(jd):  # JD-06
    intake_id = _upload(jd, basics=[{"skill": "sql", "level": None, "must": True}])
    assert jd.svc._intake(intake_id)["basic_skills"][0]["skill"] == "SQL"
    sql = next(s for s in jd.svc.skills(intake_id) if s["skill"].lower() == "sql")
    assert sql["skill"] == "SQL" and sql["existing"] == 1 and sql["source"] == "basic" and sql["must_have"] == 1


def test_jd_quote_must_occur_in_text(jd):  # JD-07
    a8 = _a8()
    bad = [dict(AGENT_SKILLS[0]), {**AGENT_SKILLS[1], "jd_quote": "leads a team of forty analysts"}, AGENT_SKILLS[2]]
    failures = a8.verify_jd(_jd_result(bad), _payload(a8))["failures"]
    assert any("'Retailer POS file validation': jd_quote" in f for f in failures)
    # The portal re-checks too: an agent skill with an invented quote never reaches the draft.
    _agent(bad)
    try:
        names = {s["skill"] for s in jd.svc.skills(_upload(jd))}
    finally:
        _agent(AGENT_SKILLS)
    assert "Retailer POS file validation" not in names and "Root cause analysis" in names


def test_c3_never_tagged_on_role_skill(jd):  # JD-08
    a8 = _a8()
    skills = [dict(AGENT_SKILLS[0]), {**AGENT_SKILLS[1], "comp_id": "C3"}, AGENT_SKILLS[2]]
    assert any("never C3" in f for f in a8.verify_jd(_jd_result(skills), _payload(a8))["failures"])


def test_ai_unavailable_keeps_basic_skills(jd):  # JD-09
    ADVICE["unavailable"] = True
    try:
        intake_id = _upload(jd, basics=[{"skill": "sql", "level": 4, "must": True}, {"skill": "Data storytelling", "level": None, "must": False}])
    finally:
        ADVICE["unavailable"] = False
    intake = jd.svc._intake(intake_id)
    assert intake["generated_by"] == "unavailable" and intake["status"] == "draft"
    assert sorted(s["skill"] for s in jd.svc.skills(intake_id)) == ["Data storytelling", "SQL"]
    assert all(s["source"] == "basic" for s in jd.svc.skills(intake_id))


# ---------------------------------------------------------------------------
# Review, checks and SoD (JD-10 .. JD-13)
# ---------------------------------------------------------------------------

def test_draft_invisible_downstream(jd):  # JD-10
    name = f"Invisible Draft Role {uuid.uuid4().hex[:6]}"
    _upload(jd, name=name)
    assert all(r["role_name"] != name for r in jd.portal.db.role_master_rows())
    assert all(r["role_name"] != name for r in jd.portal.job_profiles.catalogue()["roles"])
    assert name not in jd.portal.login("leader.one").get("/org/job-profiles").text
    assert not jd.portal.store.list_skill_changes(role_id=f"AP_{name.lower().replace(' ', '_')}")


def test_submit_blocked_by_checks(jd):  # JD-11
    intake_id = _upload(jd)
    skills = jd.svc.skills(intake_id)
    for n, s in enumerate(skills):
        jd.svc.decide_skill(s["draft_skill_id"], "accept" if n < 2 else "dismiss", {}, HR)
    with pytest.raises(jd.svc.JDError) as err:
        jd.svc.submit(intake_id, HR)
    assert err.value.code == "JD_CHECKS" and "accepted skills" in str(err.value)


def test_strict_sod_blocks_self_approval(jd, monkeypatch):  # JD-12
    monkeypatch.setenv("TALENT360_SOD", "strict")
    intake_id = _submitted(jd, uploader=LEADER)
    with pytest.raises(jd.grants.SoDError) as err:
        jd.svc.approve_and_publish(intake_id, "", LEADER)
    assert err.value.code == "SOD_BLOCKED" and jd.svc._intake(intake_id)["status"] == "submitted"


def test_pilot_sod_flags_self_approval(jd, monkeypatch):  # JD-13
    monkeypatch.setenv("TALENT360_SOD", "pilot")
    intake_id = _submitted(jd, uploader=HR)
    jd.svc.approve_and_publish(intake_id, "pilot self-approval", HR)
    intake = jd.svc._intake(intake_id)
    assert intake["status"] == "live" and intake["self_approved"] == 1
    assert intake_id in jd.grants.flagged_items("jd_approve")


# ---------------------------------------------------------------------------
# Publish (JD-14 .. JD-18)
# ---------------------------------------------------------------------------

def test_publish_creates_role_and_skills(jd):  # JD-14
    intake_id = _submitted(jd, uploader=LEADER)
    role_id = jd.svc.approve_and_publish(intake_id, "", HR)
    role = next(r for r in jd.portal.db.role_master_rows() if r["role_id"] == role_id)
    assert role["role_grade"] == "P5"
    accepted = {s["skill"] for s in jd.svc.skills(intake_id) if s["status"] == "accepted"}
    assert {s["skill"] for s in jd.store.role_skill_rows(role_id)} == accepted
    changes = [c for c in jd.store.list_skill_changes(role_id=role_id) if c["status"] == "applied"]
    assert len(changes) == len(accepted) and all(f"JD intake {intake_id}" in c["reason"] for c in changes)
    assert jd.svc._intake(intake_id)["status"] == "live"


def test_new_catalogue_skill_needs_hr(jd):  # JD-15
    new_name = f"POS validation {uuid.uuid4().hex[:5]}"
    skills = [AGENT_SKILLS[0], {**AGENT_SKILLS[1], "skill": new_name}, *AGENT_SKILLS[3:4]]
    intake_id = _submitted(jd, uploader=HR, skills=skills)
    assert jd.store.skill_by_name(new_name) is None
    with pytest.raises(jd.svc.JDError) as err:
        jd.svc.approve_and_publish(intake_id, "", LEADER)
    assert err.value.code == "JD_CHECKS" and "HR or admin" in str(err.value)
    granted = {**LEADER, "roles": ["leader", "hr"]}
    jd.svc.approve_and_publish(intake_id, "", granted)
    assert jd.store.skill_by_name(new_name) is not None


def test_publish_resumes_after_failure(jd, monkeypatch):  # JD-16
    intake_id = _submitted(jd, uploader=LEADER)
    real = jd.portal.job_profiles.request_change
    calls = {"n": 0}

    def flaky(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 3:
            raise RuntimeError("database is locked")
        return real(*args, **kwargs)
    monkeypatch.setattr(jd.portal.job_profiles, "request_change", flaky)
    with pytest.raises(jd.svc.JDError) as err:
        jd.svc.approve_and_publish(intake_id, "", HR)
    intake = jd.svc._intake(intake_id)
    assert err.value.code == "JD_PUBLISH_FAILED" and intake["status"] == "publish_failed" and intake["role_id"]
    monkeypatch.setattr(jd.portal.job_profiles, "request_change", real)
    role_id = jd.svc.approve_and_publish(intake_id, "", HR)
    assert role_id == intake["role_id"]
    assert len(jd.store.role_skill_rows(role_id)) == 5
    assert sum(1 for r in jd.portal.db.role_master_rows() if r["role_id"] == role_id) == 1


def test_concurrent_approve_one_wins(jd):  # JD-17
    intake_id = _submitted(jd, uploader=HR, skills=CATALOGUE_ONLY)
    barrier, outcomes = threading.Barrier(2), []

    def approve(user):
        barrier.wait()
        try:
            jd.svc.approve_and_publish(intake_id, "", user)
            outcomes.append("live")
        except jd.svc.JDError as exc:
            outcomes.append(exc.code)
    threads = [threading.Thread(target=approve, args=(u,)) for u in (LEADER, LEADER2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert sorted(outcomes) == ["JD_STALE", "live"]
    assert jd.svc._intake(intake_id)["status"] == "live"


def test_grade_regex_accepts_bands(jd):  # JD-18
    regex = jd.portal.job_profiles.GRADE_RE
    for ok in ("B2", "P5", "M5", "P4/P5", "B3", "B3/B4", "M7"):
        assert regex.fullmatch(ok), ok
    for bad in ("M8", "P2", "P8", "X1", "P4/"):
        assert not regex.fullmatch(bad), bad
