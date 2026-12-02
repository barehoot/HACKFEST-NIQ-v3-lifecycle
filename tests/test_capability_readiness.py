"""
GDO capability framework (design section 4): the seed, the readiness rule, score
precedence, double-scoring, the Agent 4 interview draft and the cycle lifecycle.

  ready for a band = every DEEP skill 3+  AND  no AI INTERVIEW / AUTOMATED skill at 1  AND  the C3 gate passed
  computed with no model call; a decided verdict is frozen against later recalibration

Uses the lifecycle suite's throwaway database and stubbed pipeline API.
"""
import copy
import json
import sys
import uuid
from pathlib import Path

import pytest

from test_lifecycle import _load, portal  # noqa: F401 -- portal: the shared fixture

ROOT = Path(__file__).resolve().parent.parent
SEED = ROOT / "data" / "capability" / "gdo_capability_2026_10.json"
MANAGER = {"id": "M-ONE", "user_id": "M-ONE", "role": "manager", "roles": ["manager"], "full_name": "Mgr One"}
LEADER = {"id": "L-ONE", "user_id": "L-ONE", "role": "leader", "roles": ["leader"], "full_name": "Leader One"}


@pytest.fixture(scope="module")
def cap(portal):  # noqa: F811
    seed = _load("seed_capability_for_test", ROOT / "scripts" / "seed_capability.py")
    seed.load(SEED)
    from services import capability, capability_store
    return type("Cap", (), {"seed": seed, "store": capability_store, "svc": capability, "portal": portal,
                            "fid": capability_store.active_framework()["framework_id"]})


def _person(cap, band, manager="M-ONE"):
    uid = f"E-{uuid.uuid4().hex[:6].upper()}"
    conn = cap.portal.db.get_conn()
    conn.execute("INSERT INTO users (user_id, username, email, password_hash, full_name, role, manager_id) VALUES (?, ?, ?, 'x', ?, "
                 "'employee', ?)", (uid, uid.lower(), f"{uid.lower()}@test.local", f"Person {uid}", manager))
    conn.commit()
    conn.close()
    cap.store.set_band(uid, band, "M-ONE")
    return uid


def _cycle(cap, band, target=None, status="confirming", assessor="L-ONE"):
    uid = _person(cap, band)
    cid = cap.store.insert_cycle(user_id=uid, framework_id=cap.fid, current_band=band, target_band=target or band,
                                 purpose="baseline", assessor_id=assessor, created_by="M-ONE")
    cap.store.update_cycle(cid, status=status)
    return cid


def _score_all(cap, cid, band, *, deep=3, other=2, overrides=None, gate=True):
    """Assessor scores for DEEP / AI_INTERVIEW, auto scores for AUTOMATED; overrides {(comp, code): score}."""
    overrides = overrides or {}
    for comp_id, exp in cap.store.expectations(cap.fid, band).items():
        if exp["depth"] == "GATE":
            continue
        for code in ("H1", "H2", "S1"):
            value = overrides.get((comp_id, code), deep if exp["depth"] == "DEEP" else other)
            if value is None:
                continue
            source = "auto" if exp["depth"] == "AUTOMATED" else "assessor"
            cap.store.add_score(cid, comp_id, code, value, source, scored_by="L-ONE" if source == "assessor" else "tier1")
    if gate is not None:
        cap.store.set_gate(cid, 90 if gate else 40, 90 if gate else 40, gate)


# ---------------------------------------------------------------------------
# Seed (CAP-01 .. CAP-03)
# ---------------------------------------------------------------------------

def test_seed_loads_and_is_idempotent(cap):  # CAP-01
    counts = cap.store.counts(cap.fid)
    assert counts == {"cap_competency": 12, "cap_skill": 36, "cap_anchor": 96, "cap_band": 9, "cap_band_expectation": 108,
                      "cap_readiness_gate": counts["cap_readiness_gate"]}
    assert counts["cap_readiness_gate"] >= 24
    doc = json.loads(SEED.read_text(encoding="utf-8"))
    assert cap.store.load_framework(doc) == 0  # second load writes nothing
    assert cap.store.counts(cap.fid)["cap_anchor"] == 96


def test_seed_rejects_bad_heatmap(cap):  # CAP-02
    doc = json.loads(SEED.read_text(encoding="utf-8"))
    bad = copy.deepcopy(doc)
    bad["expectations"]["P5"]["C3"] = [3, "DEEP"]
    assert any("C3 must be GATE" in f for f in cap.seed.validate_seed(bad))
    bad = copy.deepcopy(doc)
    for comp in ("C2", "C6", "C7"):
        bad["expectations"]["P5"][comp][1] = "DEEP"
    assert any("P5: 9 DEEP" in f or "guardrail" in f for f in cap.seed.validate_seed(bad))
    bad = copy.deepcopy(doc)
    bad["expectations"]["P5"]["C4"] = [2, "DEEP"]
    assert any("drops from B4" in f and "C4" in f for f in cap.seed.validate_seed(bad))
    bad = copy.deepcopy(doc)
    bad["competencies"] = bad["competencies"][:11]
    assert any("12 competencies" in f for f in cap.seed.validate_seed(bad))
    assert cap.seed.validate_seed(doc) == []


def test_seed_matches_deck_spot_checks(cap):  # CAP-03
    def e(band, comp):
        row = cap.store.expectations(cap.fid, band)[comp]
        return row["expected_level"], row["depth"]
    assert e("P5", "C9") == (4, "DEEP")
    assert e("M5", "C6") == (3, "DEEP")
    assert e("B4", "C6") == (3, "AI_INTERVIEW")
    assert [b["band_id"] for b in cap.store.bands(cap.fid)] == ["B2", "B3", "B4", "P5", "P6", "P7", "M5", "M6", "M7"]
    assert e("B2", "C12") == (1, "AUTOMATED")


# ---------------------------------------------------------------------------
# The readiness rule (CAP-04 .. CAP-13)
# ---------------------------------------------------------------------------

SLIDE24 = {("C1", "H1"): 3, ("C1", "H2"): 3, ("C1", "S1"): 3, ("C4", "H1"): 3, ("C4", "H2"): 3, ("C4", "S1"): 3,
           ("C5", "H1"): 4, ("C5", "H2"): 4, ("C5", "S1"): 3, ("C8", "H1"): 3, ("C8", "H2"): 3, ("C8", "S1"): 3,
           ("C9", "H1"): 3, ("C9", "H2"): 3, ("C9", "S1"): 2, ("C10", "H1"): 4, ("C10", "H2"): 4, ("C10", "S1"): 4}


def test_slide24_p5_example_not_ready(cap):  # CAP-04
    cid = _cycle(cap, "P5")
    _score_all(cap, cid, "P5", other=3, overrides=SLIDE24)
    r = cap.svc.band_readiness(cid)
    assert r.complete is True and r.ready is False
    assert [(b.comp_id, b.skill_code) for b in r.blocking] == [("C9", "S1")]
    assert r.blocking[0].reason == "DEEP needs 3+, scored 2"
    assert "C9 soft = 2" in cap.svc.verdict_text(r)


def test_all_deep_three_gate_pass_is_ready(cap):  # CAP-05
    cid = _cycle(cap, "P5")
    _score_all(cap, cid, "P5", deep=3, other=2)
    r = cap.svc.band_readiness(cid)
    assert r.ready and r.complete and not r.blocking and len(r.skills) == 33


def test_non_deep_one_blocks(cap):  # CAP-06
    cid = _cycle(cap, "P5")
    _score_all(cap, cid, "P5", overrides={("C6", "H1"): 1})  # C6 is AUTOMATED at P5
    r = cap.svc.band_readiness(cid)
    assert not r.ready and [(b.comp_id, b.skill_code) for b in r.blocking] == [("C6", "H1")]
    assert r.blocking[0].reason == "no AI INTERVIEW or AUTOMATED skill may score 1"


def test_gate_fail_cannot_be_offset(cap):  # CAP-07
    cid = _cycle(cap, "P5")
    _score_all(cap, cid, "P5", deep=5, other=5, gate=False)
    r = cap.svc.band_readiness(cid)
    assert r.ready is False and r.gate_passed is False and r.complete is True and not r.blocking


def test_missing_scores_incomplete(cap):  # CAP-08
    cid = _cycle(cap, "P5")
    _score_all(cap, cid, "P5", overrides={("C1", "H1"): None, ("C12", "S1"): None})
    r = cap.svc.band_readiness(cid)
    assert r.complete is False and r.ready is False
    assert set(r.missing) == {("C1", "H1"), ("C12", "S1")}


def test_ai_draft_never_final(cap):  # CAP-09
    cid = _cycle(cap, "P5")
    _score_all(cap, cid, "P5", overrides={("C1", "H1"): None})
    cap.store.add_score(cid, "C1", "H1", 4, "ai_draft", scored_by="agent4")
    cap.store.add_score(cid, "C1", "H1", 4, "auto", scored_by="tier1")
    skill = next(s for s in cap.svc.band_readiness(cid).skills if (s.comp_id, s.skill_code) == ("C1", "H1"))
    assert skill.score is None and skill.reason == "not yet scored"


def test_auto_final_for_automated_only(cap):  # CAP-10
    cid = _cycle(cap, "P5")
    _score_all(cap, cid, "P5", overrides={("C6", "H1"): None, ("C2", "H1"): None})  # C6 AUTOMATED, C2 AI_INTERVIEW
    cap.store.add_score(cid, "C6", "H1", 4, "auto", scored_by="tier1")
    cap.store.add_score(cid, "C2", "H1", 4, "auto", scored_by="tier1")
    skills = {(s.comp_id, s.skill_code): s for s in cap.svc.band_readiness(cid).skills}
    assert skills[("C6", "H1")].score == 4 and skills[("C6", "H1")].source == "auto"
    assert skills[("C2", "H1")].score is None


def test_assessor_overrides_auto(cap):  # CAP-11
    cid = _cycle(cap, "P5")
    _score_all(cap, cid, "P5", overrides={("C6", "H1"): 1})
    cap.store.add_score(cid, "C6", "H1", 3, "assessor", scored_by="L-ONE")
    skill = next(s for s in cap.svc.band_readiness(cid).skills if (s.comp_id, s.skill_code) == ("C6", "H1"))
    assert skill.score == 3 and skill.source == "assessor" and skill.passed


def test_deep_five_logged_as_next_band_evidence(cap):  # CAP-12
    cid = _cycle(cap, "P5")
    _score_all(cap, cid, "P5", overrides={("C8", "H2"): 5})
    r = cap.svc.band_readiness(cid)
    assert ("C8", "H2") in r.next_band_evidence and r.ready is True


def test_observed_level_mapping(cap):  # CAP-13
    o = cap.svc.observed_level
    assert [o(1, 4), o(2, 4), o(3, 4), o(4, 4), o(5, 4), o(5, 6), o(1, 1)] == [3, 3, 4, 4, 5, 7, 0]


# ---------------------------------------------------------------------------
# Decision, recalibration, double-scoring (CAP-14 .. CAP-16)
# ---------------------------------------------------------------------------

def test_verdict_frozen_after_recalibration(cap):  # CAP-14
    cid = _cycle(cap, "P5")
    _score_all(cap, cid, "P5", overrides=SLIDE24)
    before = cap.svc.decide_cycle(cid, LEADER).to_dict()
    v2 = json.loads(SEED.read_text(encoding="utf-8"))
    v2["framework_id"] = "GDO-AI-2026-11-TEST"
    v2["expectations"]["P5"]["C9"] = [5, "DEEP"]
    assert cap.seed.validate_seed(v2) == []
    try:
        cap.store.load_framework(v2)
        assert cap.store.active_framework()["framework_id"] == "GDO-AI-2026-11-TEST"
        cycle = cap.store.get_cycle(cid)
        assert json.loads(cycle["verdict_json"]) == json.loads(json.dumps(before))
        assert cap.svc.scorecard(cid, LEADER)["frozen"] is True
    finally:
        cap.store.load_framework(json.loads(SEED.read_text(encoding="utf-8")))  # reactivate v1
    assert cap.store.active_framework()["framework_id"] == cap.fid


def test_double_score_selection_deterministic(cap):  # CAP-15
    pick = cap.svc.double_score_selected
    assert pick("CC-ABC", "C1", 15) == pick("CC-ABC", "C1", 15)
    rate = sum(pick(f"CC-{n:06d}", "C5", 15) for n in range(1000)) / 1000
    assert 0.10 <= rate <= 0.20


def test_agreement_excludes_not_double_scored(cap):  # CAP-16
    result = cap.svc.agreement([(3, 3), (3, 4), (4, 5), (2, 4), (3, None), (3, None)])
    assert result["pct"] == 75 and result["n"] == 4 and result["not_double_scored"] == 2 and result["exact_pct"] == 25


# ---------------------------------------------------------------------------
# Agent 4 interview drafts (CAP-17, CAP-18)
# ---------------------------------------------------------------------------

def _a4():
    sys.path.insert(0, str(ROOT / "agents"))
    import agent4_evidence
    return agent4_evidence


IV_ARGS = ({"comp_id": "C1", "name": "Data & AI Output Validation", "question": "Is this output right?",
            "skills": [{"skill_code": c, "kind": "soft" if c == "S1" else "hard", "name": c} for c in ("H1", "H2", "S1")]},
           {"band_id": "P5", "title": "Expert", "scope": "one process", "expected_level": 4},
           {str(lv): {"hard": f"hard L{lv}", "soft": f"soft L{lv}"} for lv in (3, 4, 5)},
           [{"role": "agent", "text": "Tell me about a release you held."},
            {"role": "candidate", "text": "I held the March release because the share trend jumped 40 percent overnight and I traced it to a mapping error."}])


def _draft(quote):
    return {"skills": [{"skill_code": c, "score": 3, "quote": quote, "anchor_level": 4, "why": "w"} for c in ("H1", "H2", "S1")]}


def test_interview_draft_quote_must_be_verbatim(cap, monkeypatch):  # CAP-17
    a4 = _a4()
    calls = iter([_draft("I personally rebuilt the whole QC framework"), _draft("traced it to a mapping error")])
    monkeypatch.setattr(a4, "call_llm_json", lambda *a, **k: next(calls))
    p = a4._normalise_interview(*IV_ARGS)
    assert any("word for word" in f for f in a4.verify_cap_draft(_draft("an invented sentence here"), p))
    result = a4.draft_scores(*IV_ARGS)
    assert result["generated_by"] == "agent" and result["skills"][0]["quote"] == "traced it to a mapping error"


def test_simulation_scenarios_carry_the_pillar_capabilities(cap, monkeypatch):
    """Tier 2: job-skill scenarios, each also carrying some of the grade's competencies as hidden probe
    targets; the last one asks for a written message."""
    a4 = _a4()
    prompts = []

    def fake(system, user, **k):
        prompts.append(user)
        return {"scenario_title": "Close pressure", "scenario": "A statement mismatch two days before close.",
                "opening_question": "Walk me through it.", "evidence_targets": ["reconciles first", "documents the variance"]}
    monkeypatch.setattr(a4, "call_llm_json", fake)
    skill = {"skill": "Reconciliations", "target_proficiency_level": 3, "target_level_name": "Proficient", "is_critical": True,
             "behavior_indicator": "reconciles", "assessment_design_interpretation": "scenario", "detail_status": "complete"}
    blueprint = {"role_id": "AP_sa", "role_name": "AP", "role_grade": "B3", "skills": [skill, {**skill, "skill": "Payments"},
                                                                                           {**skill, "skill": "Vendor master"}]}
    caps = [{"comp_id": f"C{n}", "name": f"Comp {n}", "expected_level": 3, "anchor": f"anchor {n}"} for n in (5, 6, 7, 10)]
    out = a4.generate_case_studies_for_assessment({"by_skill": []}, blueprint, max_questions=3, capabilities=caps, communication=True)
    cases = out["case_studies"]
    assert len(cases) == 3 and sorted(c["comp_id"] for cs in cases for c in cs["capabilities"]) == ["C10", "C5", "C6", "C7"]
    assert any(t.startswith("C5 Comp 5: anchor 5") for t in cases[0]["evidence_targets"])
    assert [cs["communication"] for cs in cases] == [False, False, True]
    assert any("WRITE the message" in p for p in prompts) and all("never name them" in p for p in prompts)
    # Without capabilities the skill assessment's simulation is unchanged.
    plain = a4.generate_case_studies_for_assessment({"by_skill": []}, blueprint, max_questions=1)["case_studies"][0]
    assert plain["capabilities"] == [] and plain["evidence_targets"] == ["reconciles first", "documents the variance"]


def test_interview_scenarios_use_the_persons_job_skills(cap, monkeypatch):
    """Tier 2 grounds the question in the person's own job skills placed in that competency."""
    a4 = _a4()
    prompts = []
    monkeypatch.setattr(a4, "call_llm_json", lambda system, user, **k: prompts.append(user) or
                        {"question": "Walk me through a three-way match exception you resolved.", "done": False})
    comp = {**IV_ARGS[0], "job_skills": ["3-Way Match & Exception Handling", "<b>x</b>" * 200]}
    assert a4._normalise_interview(comp, *IV_ARGS[1:3], [])["job_skills"][0] == "3-Way Match & Exception Handling"
    a4.interview_turn(comp, IV_ARGS[1], IV_ARGS[2], [], 3)
    assert "own job skills" in prompts[-1] and "3-Way Match & Exception Handling" in prompts[-1]


def test_interview_falls_back_to_assessor(cap, monkeypatch):  # CAP-18
    a4 = _a4()
    monkeypatch.setattr(a4, "call_llm_json", lambda *a, **k: _draft("never said this at all"))
    assert a4.draft_scores(*IV_ARGS) == {"skills": [], "generated_by": "rules", "note": "assessor to score"}
    # In the portal: a rules draft writes no ai_draft rows and the assessor scores the transcript.
    cid = _cycle(cap, "P5", status="tier2")
    cap.store.ensure_interview(cid, "C1")
    cap.store.save_interview(cid, "C1", transcript=IV_ARGS[3])
    monkeypatch.setattr(cap.portal.api_client, "backend_cap_interview_draft", lambda payload: {"generated_by": "rules", "skills": []},
                        raising=False)
    cap.svc._close_interview(cap.store.get_cycle(cid), "C1")
    assert cap.store.get_interview(cid, "C1")["generated_by"] == "rules"
    assert not [r for r in cap.store.scores(cid) if r["source"] == "ai_draft"]


# ---------------------------------------------------------------------------
# Cycle lifecycle (CAP-19, CAP-20)
# ---------------------------------------------------------------------------

def test_decide_creates_development_actions(cap):  # CAP-19
    cid = _cycle(cap, "P5")
    _score_all(cap, cid, "P5", overrides=SLIDE24)
    person = cap.store.get_cycle(cid)["user_id"]
    r = cap.svc.decide_cycle(cid, LEADER)
    assert not r.ready
    actions = cap.portal.store.list_actions(person)
    assert len(actions) == 1 and actions[0]["title"].startswith("C9 ") and actions[0]["action_type"] in ("practice", "training")
    with pytest.raises(cap.store.CapabilityError):
        cap.svc.decide_cycle(cid, LEADER)  # decided once


def test_one_open_cycle_per_person(cap):  # CAP-20
    uid = _person(cap, "B3")
    cid = cap.svc.start_cycle(user_id=uid, target_band=None, assessor_id="L-ONE", user=MANAGER)
    assert cap.store.get_cycle(cid)["status"] == "tier1" and cap.store.get_cycle(cid)["purpose"] == "baseline"
    with pytest.raises(cap.store.CapabilityError) as err:
        cap.svc.start_cycle(user_id=uid, target_band=None, assessor_id="L-ONE", user=MANAGER)
    assert err.value.code == "CAP_OPEN_CYCLE"
    with pytest.raises(cap.store.CapabilityError) as err:
        cap.svc.start_cycle(user_id=_person(cap, "B3"), target_band="P5", assessor_id="L-ONE", user=MANAGER)
    assert err.value.code == "CAP_TARGET"
