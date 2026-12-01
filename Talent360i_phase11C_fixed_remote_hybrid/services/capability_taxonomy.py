"""Skill capabilities = the GDO AI-era competencies.

Every skill in the catalogue and on a job profile carries ONE capability label, and the label is
either a competency of the framework ("C5 Delivery & Operational Risk Ownership") or
"Role-specific & Technical" -- the process and tool knowledge of one job (invoice processing,
consolidation, SQL, Power BI ...). This replaces the dataset's old skill families (Technical
Expertise, Process Governance, Analytics, Stakeholder Influence, ...).

  label(comp_id)      "C5" -> "C5 Delivery & Operational Risk Ownership"
  comp_of(label)      "C5 Delivery & ..." -> "C5"; role-specific -> None
  classify(skill)     a skill name -> its label (a curated map for the dataset's skills, then keyword rules)
  normalise(v, skill) any capability value (a label, "C5", a competency name, an old family) -> a valid label
  migrate(conn)       rewrites every capability column in the reference tables (idempotent)

C3 Responsible AI & Data Stewardship is a pass / fail gate assessed for everyone, so it is never a
skill's capability (design 5.3).
"""
from __future__ import annotations

import re
import sqlite3

COMPETENCIES = (
    ("C1", "Data & AI Output Validation", "VALIDATE"),
    ("C2", "AI Fluency & Automation", "VALIDATE"),
    ("C3", "Responsible AI & Data Stewardship", "VALIDATE"),
    ("C4", "Product & End-to-End Systems Knowledge", "OPERATE"),
    ("C5", "Delivery & Operational Risk Ownership", "OPERATE"),
    ("C6", "Judgment & Decision-Making", "DECIDE"),
    ("C7", "Client & Commercial Impact", "DECIDE"),
    ("C8", "Root-Cause Diagnosis", "IMPROVE"),
    ("C9", "Process & Control Design", "IMPROVE"),
    ("C10", "Communication & Influence", "LEAD"),
    ("C11", "Change Leadership & Adoption", "LEAD"),
    ("C12", "People Development", "LEAD"),
)
ROLE_SPECIFIC = "Role-specific & Technical"
GATE = "C3"
NAMES = {cid: name for cid, name, _ in COMPETENCIES}
CLUSTERS = {cid: cluster for cid, _, cluster in COMPETENCIES}
_LABEL_RE = re.compile(r"^\s*(C(?:1[0-2]|[1-9]))\b", re.IGNORECASE)


def label(comp_id: str | None) -> str:
    comp_id = (comp_id or "").upper()
    return f"{comp_id} {NAMES[comp_id]}" if comp_id in NAMES and comp_id != GATE else ROLE_SPECIFIC


LABELS = tuple(label(cid) for cid, _, _ in COMPETENCIES if cid != GATE)
OPTIONS = (ROLE_SPECIFIC, *LABELS)  # what a person can choose for a skill


def comp_of(value: str | None) -> str | None:
    match = _LABEL_RE.match(value or "")
    comp = match.group(1).upper() if match else None
    return comp if comp in NAMES and comp != GATE else None


def is_role_specific(value: str | None) -> bool:
    return comp_of(value) is None


# The dataset's skills, decided by hand: generic behaviours map to a competency, the process and
# tool knowledge of a job stays role-specific.
CURATED = {
    "attention to detail (sox evidence trail / documentation)": "C1",
    "data quality management": "C1",
    "ai output validation": "C1",
    "python programming": "C2",
    "machine learning": "C2",
    "power query finance automation": "C2",
    "robotic process automation (rpa) for finance": "C2",
    "automated journal management": "C2",
    "finance automation (python / power query)": "C2",
    "master data & product classification": "C4",
    "first time right (quality)": "C5",
    "first time right (quality, sox/icfr-ready)": "C5",
    "ownership & delivery": "C5",
    "project management": "C5",
    "sla / governance / metrics": "C5",
    "sla / governance / metrics (dso, backlog, accuracy)": "C5",
    "time management": "C5",
    "work intake & prioritization (backlog mgmt)": "C5",
    "professional conduct": "C6",
    "customer / commercial service (billing & ar queries)": "C7",
    "problem solving (rca/capa)": "C8",
    "data exception investigation": "C8",
    "compliance / audit (o2c)": "C9",
    "controls / compliance / audit (ap)": "C9",
    "continuous improvement (lean/six sigma)": "C9",
    "sops / process documentation": "C9",
    "communication skills": "C10",
    "data storytelling": "C10",
    "teamwork / collaboration": "C10",
}
ROLE_SPECIFIC_SKILLS = {
    "3-way match & exception handling", "ap reconciliations (subledger/gl, vendor statements)",
    "accounts receivable reconciliations & aging", "close & reporting (o2c)", "close activities (accruals, cutoff, gr/ir)",
    "consolidation (ifrs 10 / ifrs 3 / ias 21 / asc 810)", "credit notes / adjustments",
    "erp / finance tools (sap/oracle/blackline/onestream) (sox controls-in-systems)", "financial reporting (ifrs / us gaap)",
    "fixed assets & banking (ias 16 / ias 36 / asc 360)", "invoice processing (po & non-po)", "invoicing (standard/complex)",
    "order validation & billing setup", "payments execution (runs/methods)", "r2r close & journals (us gaap / ifrs)",
    "reconciliations & clearing (sox/ipe balance sheet recs)", "revenue assurance / controls (billing-to-rev)",
    "sql & data wrangling", "statistics & experimentation", "t&e / p-card audit & compliance",
    "tax / withholding & regulatory basics", "data visualisation (power bi)", "productivity tools (excel/ppt)",
}
# Keyword rules for any other skill (new catalogue skills, Agent 8 pitches). First match wins;
# domain words are checked first so "invoice audit & compliance" stays role-specific.
_DOMAIN = ("invoice", "invoicing", "payment", "reconcil", "ledger", "journal entr", "close activit", "accrual", "consolidation",
           "ifrs", "gaap", "tax", "billing", "credit note", "receivable", "payable", "p2p", "o2c", "r2r", "erp", "sap",
           "oracle", "blackline", "power bi", "tableau", "excel", "sql", "statistic", "treasury", "fixed asset", "retailer",
           "pos file", "panel", "coding frame", "nielsen", "answers desktop")
_RULES = (
    ("C2", ("automation", "automate", "python", "rpa", "power query", "prompt", "copilot", "machine learning", "genai",
            "generative ai", " agent", "macro", "low-code", "low code")),
    ("C1", ("validation", "validate", "data quality", "quality check", " qc", "output check", "accuracy", "attention to detail")),
    ("C8", ("root cause", "rca", "problem solving", "investigation", "diagnos", "5 whys", "fishbone")),
    ("C9", ("sop", "process documentation", "continuous improvement", "lean", "six sigma", "control design", "controls",
            "compliance", "audit", "standard work", "process design")),
    ("C5", ("delivery", "sla", "ownership", "prioriti", "backlog", "project management", "first time right", "planning",
            "capacity", "time management", "operational risk", "deadline")),
    ("C4", ("master data", "classification", "product knowledge", "lineage", "end-to-end", "end to end", "systems knowledge",
            "specification", "data model")),
    ("C6", ("decision", "judgement", "judgment", "trade-off", "trade off", "professional conduct")),
    ("C7", ("client", "customer", "commercial", "account management")),
    ("C11", ("change management", "change leadership", "adoption", "transformation", "rollout", "roll-out")),
    ("C12", ("coaching", "mentoring", "people development", "talent", "training design", "accreditation", "onboarding")),
    ("C10", ("communication", "storytelling", "stakeholder", "influenc", "presentation", "escalation", "teamwork",
             "collaboration", "negotiation")),
)


def classify(skill: str | None) -> str:
    name = " ".join(str(skill or "").lower().split())
    if not name:
        return ROLE_SPECIFIC
    if name in CURATED:
        return label(CURATED[name])
    if name in ROLE_SPECIFIC_SKILLS:
        return ROLE_SPECIFIC
    padded = f" {name} "
    if any(word in padded for word in _DOMAIN):
        return ROLE_SPECIFIC
    for comp_id, words in _RULES:
        if any(word in padded for word in words):
            return label(comp_id)
    return ROLE_SPECIFIC


def normalise(value: str | None, skill: str | None = None) -> str:
    """Any capability value -> a valid label. A competency code or name is kept; an old skill family
    (or nothing) is re-derived from the skill name."""
    text = " ".join(str(value or "").split())
    comp = comp_of(text)
    if comp:
        return label(comp)
    low = text.lower()
    if low in ("role-specific", "role specific", ROLE_SPECIFIC.lower(), "role-specific & technical", "technical"):
        return ROLE_SPECIFIC
    for cid, name, _ in COMPETENCIES:
        if low == name.lower() and cid != GATE:
            return label(cid)
    return classify(skill) if skill else ROLE_SPECIFIC


def group(skills: list[dict], key: str = "capability") -> dict:
    """{"competency": [...], "role_specific": [...]} -- competency skills ordered by competency."""
    comp = [s for s in skills if comp_of(s.get(key))]
    comp.sort(key=lambda s: (int(comp_of(s[key])[1:]), s.get("skill") or ""))
    return {"competency": comp, "role_specific": [s for s in skills if not comp_of(s.get(key))]}


_TABLES = ("skill_master", "role_skill_map", "skill_gaps", "training_skill_map")


def migrate(conn: sqlite3.Connection) -> int:
    """Rewrites every capability column to a framework label. Idempotent; returns rows changed."""
    changed = 0
    for table in _TABLES:
        try:
            rows = conn.execute(f"SELECT DISTINCT skill, capability FROM {table}").fetchall()  # nosec B608 -- fixed table names
        except sqlite3.Error:
            continue
        for skill, current in rows:
            target = normalise(current, skill) if comp_of(current) or current == ROLE_SPECIFIC else classify(skill)
            if target != current:
                cur = conn.execute(f"UPDATE {table} SET capability = ? WHERE skill IS ? AND capability IS ?",  # nosec B608
                                   (target, skill, current))
                changed += cur.rowcount
    return changed
