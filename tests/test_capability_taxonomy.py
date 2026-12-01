"""
Skill capabilities are the GDO competencies (C1-C12, never the C3 gate) or "Role-specific &
Technical", replacing the dataset's old skill families; grades are B2, B3, B4, P5, P6, P7 and
M5, M6, M7 (the first pilot build's P3 / P4 move to B3 / B4).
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
    ("Invoice Processing (PO & Non-PO)", None),
    ("Consolidation (IFRS 10 / IFRS 3 / IAS 21 / ASC 810)", None),
    ("SQL & Data Wrangling", None),
    ("Retailer POS file validation", None),
    ("Ownership & Delivery", "C5"),
    ("Problem Solving (RCA/CAPA)", "C8"),
    ("SOPs / Process Documentation", "C9"),
    ("Communication Skills", "C10"),
    ("Python Programming", "C2"),
    ("AI Output Validation", "C1"),
    ("Customer / Commercial Service (Billing & AR Queries)", "C7"),
    ("Coaching new joiners", "C12"),
    ("Change management for new AI workflows", "C11"),
])
def test_classify_maps_to_competency_or_role_specific(tax, skill, expected):
    label = tax.t.classify(skill)
    assert tax.t.comp_of(label) == expected
    assert label in tax.t.OPTIONS


def test_normalise_never_returns_the_gate_or_an_old_family(tax):
    t = tax.t
    assert t.normalise("C5", "anything") == "C5 Delivery & Operational Risk Ownership"
    assert t.normalise("Root-Cause Diagnosis") == "C8 Root-Cause Diagnosis"
    assert t.normalise("Process Governance", "Continuous Improvement (Lean/Six Sigma)") == "C9 Process & Control Design"
    assert t.normalise("Technical Expertise", "Payments Execution (Runs/Methods)") == t.ROLE_SPECIFIC
    assert t.normalise("C3 Responsible AI & Data Stewardship", "Invoice Processing (PO & Non-PO)") == t.ROLE_SPECIFIC
    assert all(not o.startswith("C3 ") for o in t.OPTIONS) and len(t.OPTIONS) == 12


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


def test_job_profile_page_separates_role_specific_skills(tax):
    page = tax.portal.login("leader.one").get("/org/job-profiles/AP_sa").text
    assert "Role-specific &amp; technical skills" in page and "Capability skills · GDO competencies" in page
    assert 'name="capability"' in page and "Technical Expertise" not in page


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
    assert a8._capability("Technical Expertise") == a8.ROLE_SPECIFIC
    assert a8._capability("C3 Responsible AI & Data Stewardship") == a8.ROLE_SPECIFIC
    assert a8.JD_BAND_TARGET["B4"] == 4 and "P3" not in a8.JD_BAND_TARGET
