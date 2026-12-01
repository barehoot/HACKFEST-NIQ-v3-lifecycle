"""Every skill belongs to the GDO capability framework: one of its 5 pillars and one competency.

  Pillar 01 AI Foundation (VALIDATE)               C1, C2, C3
  Pillar 02 Business & Operations (OPERATE)        C4, C5
  Pillar 03 Judgment & Impact (DECIDE)             C6, C7
  Pillar 04 Quality & Problem Solving (IMPROVE)    C8, C9
  Pillar 05 People & Stakeholder Leadership (LEAD) C10, C11, C12

A skill's capability label is its competency ("C5 Delivery & Operational Risk Ownership"). Process,
product and tool knowledge of a job (invoice processing, consolidation, ERP tools ...) is
C4 Product & End-to-End Systems Knowledge; reconciliations and exception checks are C1; and so on.
This replaces the dataset's old skill families (Technical Expertise, Process Governance, ...).

  label(comp_id)      "C5" -> "C5 Delivery & Operational Risk Ownership"
  comp_of(label)      "C5 Delivery & ..." -> "C5"
  classify(skill)     a skill name -> its label (a curated map for the dataset's skills, then keyword rules)
  normalise(v, skill) any capability value (a label, "C5", a competency name, an old family) -> a label
  group(skills)       skills by pillar, then competency
  migrate(conn)       rewrites every capability column in the reference tables (idempotent)

C3 Responsible AI & Data Stewardship is the pass / fail gate everyone sits, so no role skill is
tagged with it (design 5.3).
"""
from __future__ import annotations

import re
import sqlite3

PILLARS = (
    ("01", "AI Foundation", "VALIDATE", "Work safely and accurately with AI", ("C1", "C2", "C3")),
    ("02", "Business & Operations", "OPERATE", "Know the system, deliver it reliably", ("C4", "C5")),
    ("03", "Judgment & Impact", "DECIDE", "Make the right call, for the right value", ("C6", "C7")),
    ("04", "Quality & Problem Solving", "IMPROVE", "Find the cause, design it out", ("C8", "C9")),
    ("05", "People & Stakeholder Leadership", "LEAD", "Move people, build people", ("C10", "C11", "C12")),
)
COMPETENCIES = (
    ("C1", "Data & AI Output Validation"), ("C2", "AI Fluency & Automation"), ("C3", "Responsible AI & Data Stewardship"),
    ("C4", "Product & End-to-End Systems Knowledge"), ("C5", "Delivery & Operational Risk Ownership"),
    ("C6", "Judgment & Decision-Making"), ("C7", "Client & Commercial Impact"), ("C8", "Root-Cause Diagnosis"),
    ("C9", "Process & Control Design"), ("C10", "Communication & Influence"), ("C11", "Change Leadership & Adoption"),
    ("C12", "People Development"),
)
GATE = "C3"
DEFAULT = "C4"  # a job's own process, product or tool knowledge
NAMES = dict(COMPETENCIES)
PILLAR_OF = {cid: p for p in PILLARS for cid in p[4]}
_LABEL_RE = re.compile(r"^\s*(C(?:1[0-2]|[1-9]))\b", re.IGNORECASE)


def label(comp_id: str | None) -> str:
    comp_id = (comp_id or "").upper()
    return f"{comp_id} {NAMES[comp_id]}" if comp_id in NAMES and comp_id != GATE else f"{DEFAULT} {NAMES[DEFAULT]}"


LABELS = tuple(label(cid) for cid, _ in COMPETENCIES if cid != GATE)
OPTIONS = LABELS  # what a person can choose for a skill
# For <select> optgroups: [(pillar title, [labels])]
OPTION_GROUPS = tuple((f"{p[0]} {p[1]} · {p[2]}", tuple(label(c) for c in p[4] if c != GATE)) for p in PILLARS)


def comp_of(value: str | None) -> str | None:
    match = _LABEL_RE.match(value or "")
    comp = match.group(1).upper() if match else None
    return comp if comp in NAMES and comp != GATE else None


def pillar_of(value: str | None) -> dict | None:
    comp = comp_of(value)
    if not comp:
        return None
    number, name, verb, tagline, comps = PILLAR_OF[comp]
    return {"number": number, "name": name, "verb": verb, "tagline": tagline}


# The dataset's skills, placed by hand in the framework.
CURATED = {
    # 01 AI Foundation
    "attention to detail (sox evidence trail / documentation)": "C1", "data quality management": "C1",
    "ai output validation": "C1", "3-way match & exception handling": "C1",
    "ap reconciliations (subledger/gl, vendor statements)": "C1", "accounts receivable reconciliations & aging": "C1",
    "reconciliations & clearing (sox/ipe balance sheet recs)": "C1", "order validation & billing setup": "C1",
    "python programming": "C2", "machine learning": "C2", "power query finance automation": "C2",
    "robotic process automation (rpa) for finance": "C2", "automated journal management": "C2",
    "finance automation (python / power query)": "C2", "sql & data wrangling": "C2", "productivity tools (excel/ppt)": "C2",
    # 02 Business & Operations
    "master data & product classification": "C4", "invoice processing (po & non-po)": "C4", "invoicing (standard/complex)": "C4",
    "credit notes / adjustments": "C4", "consolidation (ifrs 10 / ifrs 3 / ias 21 / asc 810)": "C4",
    "financial reporting (ifrs / us gaap)": "C4", "fixed assets & banking (ias 16 / ias 36 / asc 360)": "C4",
    "tax / withholding & regulatory basics": "C4", "erp / finance tools (sap/oracle/blackline/onestream) (sox controls-in-systems)": "C4",
    "first time right (quality)": "C5", "first time right (quality, sox/icfr-ready)": "C5", "ownership & delivery": "C5",
    "project management": "C5", "sla / governance / metrics": "C5", "sla / governance / metrics (dso, backlog, accuracy)": "C5",
    "time management": "C5", "work intake & prioritization (backlog mgmt)": "C5", "payments execution (runs/methods)": "C5",
    "close activities (accruals, cutoff, gr/ir)": "C5", "close & reporting (o2c)": "C5", "r2r close & journals (us gaap / ifrs)": "C5",
    # 03 Judgment & Impact
    "professional conduct": "C6", "customer / commercial service (billing & ar queries)": "C7",
    # 04 Quality & Problem Solving
    "problem solving (rca/capa)": "C8", "data exception investigation": "C8", "statistics & experimentation": "C8",
    "compliance / audit (o2c)": "C9", "controls / compliance / audit (ap)": "C9", "continuous improvement (lean/six sigma)": "C9",
    "sops / process documentation": "C9", "revenue assurance / controls (billing-to-rev)": "C9",
    "t&e / p-card audit & compliance": "C9",
    # 05 People & Stakeholder Leadership
    "communication skills": "C10", "data storytelling": "C10", "teamwork / collaboration": "C10",
    "data visualisation (power bi)": "C10",
}
# Keyword rules for any other skill (new catalogue skills, Agent 8 pitches). First match wins.
_RULES = (
    ("C2", ("automation", "automate", "python", "rpa", "power query", "prompt", "copilot", "machine learning", "genai",
            "generative ai", " agent", "macro", "low-code", "low code", " sql", "coding", "programming", "script")),
    ("C1", ("validation", "validate", "data quality", "quality check", " qc", "output check", "accuracy", "attention to detail",
            "reconcil", "exception handling", "matching")),
    ("C8", ("root cause", "rca", "problem solving", "investigation", "diagnos", "5 whys", "fishbone", "statistic", "analysis")),
    ("C9", ("sop", "process documentation", "continuous improvement", "lean", "six sigma", "control", "compliance", "audit",
            "standard work", "process design")),
    ("C5", ("delivery", "sla", "ownership", "prioriti", "backlog", "project management", "first time right", "planning",
            "capacity", "time management", "operational risk", "deadline", "close", "payment")),
    ("C6", ("decision", "judgement", "judgment", "trade-off", "trade off", "professional conduct", "ethic")),
    ("C7", ("client", "customer", "commercial", "account management")),
    ("C11", ("change management", "change leadership", "adoption", "transformation", "rollout", "roll-out")),
    ("C12", ("coaching", "mentoring", "people development", "talent", "training design", "accreditation", "onboarding")),
    ("C10", ("communication", "storytelling", "stakeholder", "influenc", "presentation", "escalation", "teamwork",
             "collaboration", "negotiation", "visualisation", "visualization", "power bi", "dashboard")),
)


def classify(skill: str | None) -> str:
    name = " ".join(str(skill or "").lower().split())
    if name in CURATED:
        return label(CURATED[name])
    padded = f" {name} "
    for comp_id, words in _RULES:
        if any(word in padded for word in words):
            return label(comp_id)
    return label(DEFAULT)


def normalise(value: str | None, skill: str | None = None) -> str:
    """Any capability value -> a competency label. A code or competency name is kept; an old skill
    family (or nothing) is re-derived from the skill name."""
    text = " ".join(str(value or "").split())
    comp = comp_of(text)
    if comp:
        return label(comp)
    low = text.lower()
    for cid, name in COMPETENCIES:
        if low == name.lower() and cid != GATE:
            return label(cid)
    return classify(skill)


def group(skills: list[dict], key: str = "capability") -> list[dict]:
    """Skills by pillar, then competency: [{"number", "name", "verb", "tagline", "skills": [...]}],
    only pillars that have skills."""
    out = []
    for number, name, verb, tagline, comps in PILLARS:
        members = [s for s in skills if (comp_of(s.get(key)) or comp_of(classify(s.get("skill")))) in comps]
        members.sort(key=lambda s: (int((comp_of(s.get(key)) or comp_of(classify(s.get("skill"))))[1:]), s.get("skill") or ""))
        if members:
            out.append({"number": number, "name": name, "verb": verb, "tagline": tagline, "skills": members})
    return out


_TABLES = ("skill_master", "role_skill_map", "skill_gaps", "training_skill_map")


def migrate(conn: sqlite3.Connection) -> int:
    """Rewrites every capability column to a competency label. Idempotent; returns rows changed."""
    changed = 0
    for table in _TABLES:
        try:
            rows = conn.execute(f"SELECT DISTINCT skill, capability FROM {table}").fetchall()  # nosec B608 -- fixed table names
        except sqlite3.Error:
            continue
        for skill, current in rows:
            target = label(comp_of(current)) if comp_of(current) else classify(skill)
            if target != current:
                cur = conn.execute(f"UPDATE {table} SET capability = ? WHERE skill IS ? AND capability IS ?",  # nosec B608
                                   (target, skill, current))
                changed += cur.rowcount
    return changed
