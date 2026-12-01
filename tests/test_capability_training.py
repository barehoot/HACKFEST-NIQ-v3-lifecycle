"""
The capability training catalogue (generated from the framework) and the auto-assigned work tasks:
36 courses (C1-C12 x Foundation / Practitioner / Expert) mapped to the catalogue skills of each
competency; a communication and a coding task picked by the expected level of C10 and C2 for the
target grade, scored band-relative from the reviewer's rubric average.
"""
import json
from pathlib import Path

import pytest

from test_lifecycle import _load, portal  # noqa: F401 -- portal: the shared fixture

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="module")
def cap(portal):  # noqa: F811
    _load("seed_capability_for_training_test", ROOT / "scripts" / "seed_capability.py").load()
    from services import capability, capability_store, capability_training
    return type("Cap", (), {"svc": capability, "store": capability_store, "training": capability_training, "portal": portal})


def test_catalogue_has_three_tiers_per_competency(cap):
    courses = cap.training.courses()
    assert len(courses) == 36
    assert {c["tier"] for c in courses} == {"F", "P", "A"}
    c10 = cap.training.get_course("CAP-C10-P")
    assert c10["min_level"] == 3 and c10["max_level"] == 4 and c10["pillar"]["verb"] == "LEAD"
    assert [m["skill_code"] for m in c10["modules"]] == ["H1", "H2", "S1"]
    assert {o["level"] for o in c10["objectives"]} == {3, 4}
    assert cap.training.get_course("CAP-C03-F")["pillar"]["name"] == "AI Foundation"  # the gate has courses too
    assert cap.training.generate() == 0  # idempotent per framework


def test_courses_reach_the_shared_catalogue_and_skill_map(cap):
    conn = cap.portal.db.get_conn()
    try:
        titles = dict(conn.execute("SELECT course_id, course_title FROM training_catalogue WHERE course_id LIKE 'CAP-%'"))
        mapped = conn.execute("SELECT DISTINCT course_id FROM training_skill_map WHERE training_skill_map_id LIKE 'TSM-CAP-%'").fetchall()
    finally:
        conn.close()
    assert len(titles) == 36 and "Practitioner" in titles["CAP-C08-P"]
    assert mapped  # catalogue skills are mapped to the course of their competency


@pytest.mark.parametrize("level, tier", [(1, "F"), (2, "F"), (3, "P"), (4, "P"), (5, "A"), (6, "A")])
def test_course_for_expected_level(cap, level, tier):
    assert cap.training.course_for("C5", level)["tier"] == tier


def test_recommended_follows_the_grade(cap):
    cap.store.set_band("E-A", "P5", "M-ONE")
    recs = cap.training.recommended("E-A")
    assert recs and all(r["tier"] == "P" or r["comp_id"] in ("C6",) for r in recs)  # P5 expects L3-L4
    assert all("why" in r for r in recs)


@pytest.mark.parametrize("average, score", [(None, None), (1.0, 1), (2.0, 2), (3.0, 3), (3.4, 3), (3.75, 4), (4.5, 5)])
def test_work_score_is_band_relative(cap, average, score):
    assert cap.svc.work_score(average) == score


@pytest.mark.parametrize("band, com_range, cod_range", [("B2", (1, 2), (1, 2)), ("P5", (3, 4), (3, 4)),
                                                        ("P7", (5, 7), (5, 7)), ("M5", (3, 4), (3, 4))])
def test_work_tasks_match_the_matrix_level(cap, band, com_range, cod_range):
    fw = cap.store.require_framework()
    tasks = {t["kind"]: t for t in cap.svc.pick_work_tasks(f"CYC-{band}", fw["framework_id"], band)}
    assert set(tasks) == {"communication", "coding"}
    assert (tasks["communication"]["comp_id"], tasks["communication"]["skill_code"]) == ("C10", "H1")
    assert (tasks["coding"]["comp_id"], tasks["coding"]["skill_code"]) == ("C2", "H2")
    assert (tasks["communication"]["min_level"], tasks["communication"]["max_level"]) == com_range
    assert (tasks["coding"]["min_level"], tasks["coding"]["max_level"]) == cod_range
    assert tasks["coding"]["anchor"] and tasks["coding"]["expected_level"] >= cod_range[0]
    # Deterministic per cycle.
    again = {t["kind"]: t["task_id"] for t in cap.svc.pick_work_tasks(f"CYC-{band}", fw["framework_id"], band)}
    assert again == {k: v["task_id"] for k, v in tasks.items()}


def test_task_bank_covers_every_level():
    bank = json.loads((ROOT / "data" / "capability" / "work_tasks.json").read_text(encoding="utf-8"))["tasks"]
    for kind in ("communication", "coding"):
        for level in range(1, 8):
            assert any(t["kind"] == kind and t["min_level"] <= level <= t["max_level"] for t in bank), (kind, level)
    assert all(t["languages"] for t in bank if t["kind"] == "coding")


def test_written_reviewer_short_answer_and_unavailable(monkeypatch):
    import sys
    sys.path.insert(0, str(ROOT / "agents"))
    import agent4_written_review as a4w
    task = {"title": "Escalate", "prompt": "Write the message.", "rubric": "Evidence", "anchors": "L2: escalates with evidence"}
    short = a4w.review_written(task, "Too short.")
    assert short["generated_by"] == "static" and short["average"] == 1.0

    def boom(*a, **k):
        raise RuntimeError("down")
    monkeypatch.setattr(a4w, "call_llm_json", boom)
    out = a4w.review_written(task, "word " * 60)
    assert out["generated_by"] == "unavailable" and out["scores"] is None

    monkeypatch.setattr(a4w, "call_llm_json", lambda *a, **k: {
        "scores": {"structure": 4, "evidence": 4, "audience_clarity": 4, "action": 4}, "verdict": "meets",
        "summary": "Good.", "strengths": [], "issues": []})
    ok = a4w.review_written(task, "word " * 60)
    assert ok["generated_by"] == "agent" and ok["average"] == 4.0
