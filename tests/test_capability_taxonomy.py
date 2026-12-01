"""
Every skill sits in one of the five GDO pillars and its competency (C1-C12, never the C3 gate):
there is no separate role-specific group and no separate "AI era" section. Grades are B2, B3, B4,
P5, P6, P7 and M5, M6, M7 (the first pilot build's P3 / P4 move to B3 / B4).
"""
import sys
from pathlib import Path

import pytest

from test_lifecycle import _load, portal  # noqa: F401 -- portal: the shared fixture

ROOT = Path(__file__).resolve().parent.parent
LEADER = {"id": "L-ONE", "user_id": "L-ONE", "role": "leader", "roles": ["leader"]}


@pytest.fixture(scope="module")
def tax(portal):  # noqa: F811
    _load("seed_capability_for_taxonomy_test", ROOT / "scripts" / "seed_capability.py").load()
    from services import capability_store, capability_taxonomy
    return type("Tax", (), {"t": capability_taxonomy, "store": capability_store, "portal": portal})


@pytest.mark.parametrize("skill, expected", [
    ("Invoice Processing (PO & Non-PO)", "C4"),
    ("Consolidation (IFRS 10 / IFRS 3 / IAS 21 / ASC 810)", "C4"),
    ("SQL & Data Wrangling", "C2"),
    ("Payments Execution (Runs/Methods)", "C5"),
    ("Ownership & Delivery", "C5"),
    ("Problem Solving (RCA/CAPA)", "C8"),
    ("SOPs / Process Documentation", "C9"),
    ("Communication Skills", "C10"),
    ("Python Programming", "C2"),
    ("AI Output Validation", "C1"),
    ("Customer / Commercial Service (Billing & AR Queries)", "C7"),
    ("Coaching new joiners", "C12"),
    ("Change management for new AI workflows", "C11"),
    ("Some brand-new tool nobody has heard of", "C4"),  # process / tool knowledge of the job
])
def test_every_skill_lands_in_a_pillar_competency(tax, skill, expected):
    label = tax.t.classify(skill)
    assert tax.t.comp_of(label) == expected
    assert label in tax.t.OPTIONS and tax.t.pillar_of(label)


def test_normalise_never_returns_the_gate_or_an_old_family(tax):
    t = tax.t
    assert t.normalise("C5", "anything") == "C5 Delivery & Operational Risk Ownership"
    assert t.normalise("Root-Cause Diagnosis") == "C8 Root-Cause Diagnosis"
    assert t.normalise("Process Governance", "Continuous Improvement (Lean/Six Sigma)") == "C9 Process & Control Design"
    assert t.normalise("Technical Expertise", "Payments Execution (Runs/Methods)") == "C5 Delivery & Operational Risk Ownership"
    assert t.comp_of(t.normalise("C3 Responsible AI & Data Stewardship", "Invoice Processing (PO & Non-PO)")) == "C4"
    assert all(not o.startswith("C3 ") for o in t.OPTIONS) and len(t.OPTIONS) == 11
    assert not hasattr(t, "ROLE_SPECIFIC")


def test_pillars_follow_the_deck(tax):
    t = tax.t
    assert [p[0] for p in t.PILLARS] == ["01", "02", "03", "04", "05"]
    assert t.pillar_of("C2 AI Fluency & Automation")["name"] == "AI Foundation"
    assert t.pillar_of("C4 Product & End-to-End Systems Knowledge")["verb"] == "OPERATE"
    assert t.pillar_of("C7 Client & Commercial Impact")["name"] == "Judgment & Impact"
    assert t.pillar_of("C9 Process & Control Design")["verb"] == "IMPROVE"
    assert t.pillar_of("C12 People Development")["verb"] == "LEAD"
    groups = t.group([{"skill": "SQL & Data Wrangling", "capability": "C2 AI Fluency & Automation"},
                      {"skill": "Invoice Processing (PO & Non-PO)", "capability": ""},
                      {"skill": "Communication Skills", "capability": "C10 Communication & Influence"}])
    assert [(g["number"], len(g["skills"])) for g in groups] == [("01", 1), ("02", 1), ("05", 1)]


def test_existing_skills_are_migrated(tax):
    conn = tax.portal.db.get_conn()
    conn.execute("INSERT OR IGNORE INTO skill_master (skill_id, tower, skill, capability, l1_indicator, l2_indicator, l3_indicator, "
                 "l4_indicator, l5_indicator) VALUES ('SK_SOP', 'AP', 'SOPs / Process Documentation', 'Process Governance', "
                 "'a', 'b', 'c', 'd', 'e')")
    conn.commit()
    assert tax.t.migrate(conn) >= 1
    conn.commit()
    rows = dict(conn.execute("SELECT skill, capability FROM skill_master").fetchall())
    conn.close()
    assert rows["SOPs / Process Documentation"] == "C9 Process & Control Design"
    assert all(v in tax.t.OPTIONS for v in rows.values())
    assert tax.t.migrate(tax.portal.db.get_conn()) == 0  # idempotent


def test_requirement_change_stores_a_framework_capability(tax):
    jp = tax.portal.job_profiles
    jp.request_change("AP_sa", action="add", skill="Root cause analysis of repeat exceptions",
                      form={"target_level": 3, "is_critical": False, "capability": "C8",
                            "behavior_indicator": "Runs RCA on repeat exceptions and proves the cause with data."},
                      reason="New expectation from the capability framework", trend_id=None, user=LEADER)
    row = next(s for s in tax.portal.store.role_skill_rows("AP_sa") if s["skill"] == "Root cause analysis of repeat exceptions")
    assert row["capability"] == "C8 Root-Cause Diagnosis"


def test_job_profile_page_groups_skills_by_pillar(tax):
    page = tax.portal.login("leader.one").get("/org/job-profiles/AP_sa").text
    assert "pillar-h" in page and "Business &amp; Operations" in page
    assert "Role-specific" not in page and "Technical Expertise" not in page
    assert 'name="capability"' in page and "<optgroup" in page


def test_nav_has_no_separate_ai_era_section(tax):
    page = tax.portal.login("leader.one").get("/leader/dashboard").text
    assert "AI ERA" not in page and "/cap/training" in page and "/cap/cycles" in page


def test_skill_catalogue_is_grouped_by_pillar(tax):
    page = tax.portal.login("hr.one").get("/org/skills").text
    assert page.count("pillar-h") >= 2 and "Role-specific" not in page


def test_legacy_grades_move_to_b3_b4(tax):
    tax.store.set_band("E-A", "P3", "M-ONE")
    tax.store.set_band("E-B", "P4", "M-ONE")
    assert tax.store.migrate_legacy_bands() >= 2
    assert tax.store.get_band("E-A") == "B3" and tax.store.get_band("E-B") == "B4"
    assert tax.store.BAND_IDS == ("B2", "B3", "B4", "P5", "P6", "P7", "M5", "M6", "M7")


def test_agent8_capability_labels():
    sys.path.insert(0, str(ROOT / "agents"))
    import agent8_skill_advisor as a8
    assert a8._capability("C5 Delivery & Operational Risk Ownership") == "C5 Delivery & Operational Risk Ownership"
    assert a8._capability("", "C8") == "C8 Root-Cause Diagnosis"
    assert a8._capability("Technical Expertise") == ""  # unknown: the portal places it from the skill name
    assert a8._capability("C3 Responsible AI & Data Stewardship") == ""
    assert not hasattr(a8, "ROLE_SPECIFIC") and len(a8.CAPABILITIES) == 11
    assert a8.JD_BAND_TARGET["B4"] == 4 and "P3" not in a8.JD_BAND_TARGET
