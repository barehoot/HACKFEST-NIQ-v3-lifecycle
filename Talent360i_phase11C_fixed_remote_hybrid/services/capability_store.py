"""DDL and data access for the GDO AI-era capability framework (the only writer to these tables).

Reference data (loaded from data/capability/*.json by scripts/seed_capability.py, versioned by
framework_id -- a recalibration loads a new framework, it never edits the old rows):
  cap_framework, cap_competency, cap_skill, cap_anchor, cap_band, cap_band_expectation, cap_readiness_gate

Transactional:
  employee_band, cap_cycle, cap_skill_score, cap_gate_result, cap_interview, seeded_pack, seeded_attempt
  plus three columns on bank_questions (item_type, comp_id, skill_code) for Tier 1 items.

Every table is created on first use (CREATE TABLE IF NOT EXISTS), like lifecycle_store.py.
"""
from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timezone

from services import db

SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS cap_framework (
        framework_id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        source TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','superseded')),
        cut_scores_json TEXT NOT NULL,
        loaded_at TEXT NOT NULL
    )
    """,
    "CREATE UNIQUE INDEX IF NOT EXISTS ux_cap_framework_active ON cap_framework(status) WHERE status = 'active'",
    """
    CREATE TABLE IF NOT EXISTS cap_competency (
        framework_id TEXT NOT NULL REFERENCES cap_framework(framework_id),
        comp_id TEXT NOT NULL CHECK(comp_id GLOB 'C[0-9]*'),
        cluster TEXT NOT NULL CHECK(cluster IN ('VALIDATE','OPERATE','DECIDE','IMPROVE','LEAD')),
        name TEXT NOT NULL,
        question TEXT NOT NULL,
        description TEXT NOT NULL,
        is_gate INTEGER NOT NULL DEFAULT 0 CHECK(is_gate IN (0,1)),
        sort_order INTEGER NOT NULL,
        PRIMARY KEY (framework_id, comp_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS cap_skill (
        framework_id TEXT NOT NULL,
        comp_id TEXT NOT NULL,
        skill_code TEXT NOT NULL CHECK(skill_code IN ('H1','H2','S1')),
        kind TEXT NOT NULL CHECK(kind IN ('hard','soft')),
        name TEXT NOT NULL,
        best_test TEXT NOT NULL CHECK(best_test IN ('work_sample','knowledge','sjt','interview','live_case','simulation','role_play','record')),
        PRIMARY KEY (framework_id, comp_id, skill_code),
        FOREIGN KEY (framework_id, comp_id) REFERENCES cap_competency(framework_id, comp_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS cap_anchor (
        framework_id TEXT NOT NULL,
        comp_id TEXT NOT NULL,
        level INTEGER NOT NULL CHECK(level BETWEEN 0 AND 7),
        hard_text TEXT NOT NULL,
        soft_text TEXT NOT NULL,
        PRIMARY KEY (framework_id, comp_id, level),
        FOREIGN KEY (framework_id, comp_id) REFERENCES cap_competency(framework_id, comp_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS cap_band (
        framework_id TEXT NOT NULL,
        band_id TEXT NOT NULL,
        track TEXT NOT NULL CHECK(track IN ('P','M')),
        title TEXT NOT NULL,
        stage TEXT NOT NULL DEFAULT '',
        scope TEXT NOT NULL,
        decision_rights TEXT NOT NULL,
        not_expected TEXT NOT NULL DEFAULT '',
        rank INTEGER NOT NULL,
        PRIMARY KEY (framework_id, band_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS cap_band_expectation (
        framework_id TEXT NOT NULL,
        band_id TEXT NOT NULL,
        comp_id TEXT NOT NULL,
        expected_level INTEGER NOT NULL CHECK(expected_level BETWEEN 1 AND 6),
        depth TEXT NOT NULL CHECK(depth IN ('DEEP','AI_INTERVIEW','AUTOMATED','GATE')),
        PRIMARY KEY (framework_id, band_id, comp_id),
        CHECK ((comp_id = 'C3') = (depth = 'GATE'))
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS cap_readiness_gate (
        framework_id TEXT NOT NULL,
        from_band TEXT NOT NULL,
        to_band TEXT NOT NULL,
        seq INTEGER NOT NULL,
        statement TEXT NOT NULL,
        comp_ids TEXT NOT NULL,
        lateral INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (framework_id, from_band, to_band, seq)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS employee_band (
        user_id TEXT PRIMARY KEY REFERENCES users(user_id),
        band_id TEXT NOT NULL,
        source TEXT NOT NULL CHECK(source IN ('manual','workday')),
        set_by TEXT REFERENCES users(user_id),
        set_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS cap_cycle (
        cap_cycle_id TEXT PRIMARY KEY,
        user_id TEXT NOT NULL REFERENCES users(user_id),
        framework_id TEXT NOT NULL REFERENCES cap_framework(framework_id),
        current_band TEXT NOT NULL,
        target_band TEXT NOT NULL,
        purpose TEXT NOT NULL CHECK(purpose IN ('baseline','promotion','lateral')),
        status TEXT NOT NULL DEFAULT 'tier1' CHECK(status IN ('tier1','tier2','confirming','decided','cancelled')),
        assessor_id TEXT REFERENCES users(user_id),
        created_by TEXT NOT NULL REFERENCES users(user_id),
        created_at TEXT NOT NULL,
        decided_at TEXT,
        verdict_json TEXT,
        cancel_reason TEXT,
        tier1_json TEXT
    )
    """,
    "CREATE UNIQUE INDEX IF NOT EXISTS ux_cap_cycle_open ON cap_cycle(user_id) WHERE status NOT IN ('decided','cancelled')",
    """
    CREATE TABLE IF NOT EXISTS cap_skill_score (
        score_id TEXT PRIMARY KEY,
        cap_cycle_id TEXT NOT NULL REFERENCES cap_cycle(cap_cycle_id),
        comp_id TEXT NOT NULL,
        skill_code TEXT NOT NULL CHECK(skill_code IN ('H1','H2','S1')),
        score INTEGER NOT NULL CHECK(score BETWEEN 1 AND 5),
        source TEXT NOT NULL CHECK(source IN ('auto','ai_draft','assessor','second_scorer')),
        scored_by TEXT,
        rationale TEXT,
        evidence_refs TEXT NOT NULL DEFAULT '[]',
        self_approved INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL,
        superseded_by TEXT REFERENCES cap_skill_score(score_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_cap_score_cycle ON cap_skill_score(cap_cycle_id, comp_id, skill_code) WHERE superseded_by IS NULL",
    """
    CREATE TABLE IF NOT EXISTS cap_gate_result (
        cap_cycle_id TEXT NOT NULL REFERENCES cap_cycle(cap_cycle_id),
        comp_id TEXT NOT NULL DEFAULT 'C3' CHECK(comp_id = 'C3'),
        policy_pct REAL NOT NULL CHECK(policy_pct BETWEEN 0 AND 100),
        sjt_pct REAL NOT NULL CHECK(sjt_pct BETWEEN 0 AND 100),
        passed INTEGER NOT NULL CHECK(passed IN (0,1)),
        decided_at TEXT NOT NULL,
        PRIMARY KEY (cap_cycle_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS cap_interview (
        interview_id TEXT PRIMARY KEY,
        cap_cycle_id TEXT NOT NULL REFERENCES cap_cycle(cap_cycle_id),
        comp_id TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'open' CHECK(status IN ('open','closed','drafted','failed')),
        probes_used INTEGER NOT NULL DEFAULT 0 CHECK(probes_used BETWEEN 0 AND 3),
        transcript_json TEXT NOT NULL DEFAULT '[]',
        draft_json TEXT,
        generated_by TEXT CHECK(generated_by IN ('agent','rules')),
        created_at TEXT NOT NULL,
        UNIQUE (cap_cycle_id, comp_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS seeded_pack (
        pack_id TEXT PRIMARY KEY,
        comp_id TEXT NOT NULL DEFAULT 'C1',
        band_id TEXT NOT NULL,
        seed INTEGER NOT NULL,
        rows_json TEXT NOT NULL,
        key_json TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS seeded_attempt (
        attempt_id TEXT PRIMARY KEY,
        pack_id TEXT NOT NULL REFERENCES seeded_pack(pack_id),
        cap_cycle_id TEXT NOT NULL REFERENCES cap_cycle(cap_cycle_id),
        flags_json TEXT NOT NULL,
        caught INTEGER NOT NULL,
        missed INTEGER NOT NULL,
        false_flags INTEGER NOT NULL,
        score INTEGER NOT NULL CHECK(score BETWEEN 1 AND 5),
        submitted_at TEXT NOT NULL,
        UNIQUE (cap_cycle_id, pack_id)
    )
    """,
)

BANK_COLUMNS = (
    ("item_type", "ALTER TABLE bank_questions ADD COLUMN item_type TEXT NOT NULL DEFAULT 'mcq' "
                  "CHECK(item_type IN ('mcq','sjt','policy'))"),
    ("comp_id", "ALTER TABLE bank_questions ADD COLUMN comp_id TEXT"),
    ("skill_code", "ALTER TABLE bank_questions ADD COLUMN skill_code TEXT CHECK(skill_code IS NULL OR skill_code IN ('H1','H2','S1'))"),
)
_READY: set[str] = set()

# GDO grades: specialist track B2, B3, B4, P5, P6, P7; management track M5, M6, M7 (validated by the seed).
BAND_IDS = ("B2", "B3", "B4", "P5", "P6", "P7", "M5", "M6", "M7")
LEGACY_BANDS = {"P3": "B3", "P4": "B4"}  # codes used by the first pilot build


class CapabilityError(ValueError):
    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code = code
        self.status = status


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:10].upper()}"


def _add_columns(c: sqlite3.Connection, table: str, columns) -> None:
    try:
        existing = {r[1] for r in c.execute(f"PRAGMA table_info({table})")}  # nosec B608 -- fixed table names
    except sqlite3.Error:
        return
    if not existing:
        return
    for name, statement in columns:
        if name not in existing:
            c.execute(statement)


def ensure_schema() -> None:
    key = str(db.DB_PATH)
    if key in _READY:
        return
    c = db.get_conn()
    try:
        _drop_band_check(c)
        for statement in SCHEMA:
            c.execute(statement)
        c.execute(db.BANK_SCHEMA)
        _add_columns(c, "bank_questions", BANK_COLUMNS)
        c.commit()
    finally:
        c.close()
    _READY.add(key)


def _drop_band_check(c: sqlite3.Connection) -> None:
    """A cap_band table from the first pilot build hard-coded the band codes in a CHECK; the codes
    are data (validated by the seed), so the table is rebuilt without it, keeping every row."""
    row = c.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'cap_band'").fetchone()
    if not row or "'P3'" not in row[0]:
        return
    c.execute("ALTER TABLE cap_band RENAME TO cap_band__old")
    c.execute(next(s for s in SCHEMA if "CREATE TABLE IF NOT EXISTS cap_band (" in s))
    c.execute("INSERT INTO cap_band SELECT * FROM cap_band__old")
    c.execute("DROP TABLE cap_band__old")


def migrate_legacy_bands() -> int:
    """People's bands and JD drafts stored with the old codes (P3, P4) move to B3, B4. Cycles keep
    their own framework's codes, so a past verdict is never rewritten. Idempotent."""
    c = conn()
    changed = 0
    try:
        for old, new in LEGACY_BANDS.items():
            changed += c.execute("UPDATE employee_band SET band_id = ? WHERE band_id = ?", (new, old)).rowcount
            try:
                changed += c.execute("UPDATE jd_intake SET band_id = ? WHERE band_id = ?", (new, old)).rowcount
            except sqlite3.OperationalError:
                pass  # no JD intake table yet
        c.commit()
    finally:
        c.close()
    return changed


def conn() -> sqlite3.Connection:
    ensure_schema()
    return db.get_conn()


def _rows(rows) -> list[dict]:
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Framework (reference data)
# ---------------------------------------------------------------------------

def load_framework(doc: dict, *, activate: bool = True) -> int:
    """Writes a validated seed in one transaction. Returns the rows written (0 when already loaded)."""
    c = conn()
    try:
        c.execute("BEGIN IMMEDIATE")
        fid = doc["framework_id"]
        if c.execute("SELECT 1 FROM cap_framework WHERE framework_id = ?", (fid,)).fetchone():
            if activate:
                c.execute("UPDATE cap_framework SET status = 'superseded' WHERE status = 'active' AND framework_id != ?", (fid,))
                c.execute("UPDATE cap_framework SET status = 'active' WHERE framework_id = ?", (fid,))
            c.commit()
            return 0
        if activate:
            c.execute("UPDATE cap_framework SET status = 'superseded' WHERE status = 'active'")
        written = 0
        c.execute("INSERT INTO cap_framework (framework_id, name, source, status, cut_scores_json, loaded_at) VALUES (?, ?, ?, ?, ?, ?)",
                  (fid, doc["name"], doc["source"], "active" if activate else "superseded", json.dumps(doc["cut_scores"]), now()))
        written += 1
        for order, comp in enumerate(doc["competencies"], 1):
            c.execute("INSERT INTO cap_competency VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                      (fid, comp["comp_id"], comp["cluster"], comp["name"], comp["question"], comp["description"],
                       1 if comp.get("is_gate") else 0, order))
            written += 1
            for skill in comp["skills"]:
                c.execute("INSERT INTO cap_skill VALUES (?, ?, ?, ?, ?, ?)",
                          (fid, comp["comp_id"], skill["code"], skill["kind"], skill["name"], skill["best_test"]))
                written += 1
            for level, text in comp["anchors"].items():
                c.execute("INSERT INTO cap_anchor VALUES (?, ?, ?, ?, ?)", (fid, comp["comp_id"], int(level), text["hard"], text["soft"]))
                written += 1
        for band in doc["bands"]:
            c.execute("INSERT INTO cap_band (framework_id, band_id, track, title, stage, scope, decision_rights, not_expected, rank) "
                      "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                      (fid, band["band_id"], band["track"], band["title"], band.get("stage", ""), band["scope"],
                       band["decision_rights"], band.get("not_expected", ""), band["rank"]))
            written += 1
        for band_id, comps in doc["expectations"].items():
            for comp_id, (level, depth) in comps.items():
                c.execute("INSERT INTO cap_band_expectation VALUES (?, ?, ?, ?, ?)", (fid, band_id, comp_id, level, depth))
                written += 1
        for gate in doc["gates"]:
            for from_band in gate["from"]:
                for seq, (statement, comp_ids) in enumerate(gate["statements"], 1):
                    c.execute("INSERT INTO cap_readiness_gate VALUES (?, ?, ?, ?, ?, ?, ?)",
                              (fid, from_band, gate["to"], seq, statement, json.dumps(comp_ids), 1 if gate.get("lateral") else 0))
                    written += 1
        c.commit()
        return written
    except Exception:
        c.rollback()
        raise
    finally:
        c.close()


def active_framework() -> dict | None:
    c = conn()
    try:
        row = c.execute("SELECT * FROM cap_framework WHERE status = 'active'").fetchone()
        if not row:
            return None
        out = dict(row)
        out["cut_scores"] = json.loads(out.pop("cut_scores_json"))
        return out
    finally:
        c.close()


def require_framework(framework_id: str | None = None) -> dict:
    if framework_id:
        c = conn()
        try:
            row = c.execute("SELECT * FROM cap_framework WHERE framework_id = ?", (framework_id,)).fetchone()
        finally:
            c.close()
        if row:
            out = dict(row)
            out["cut_scores"] = json.loads(out.pop("cut_scores_json"))
            return out
    fw = active_framework()
    if not fw:
        raise CapabilityError("CAP_NO_FRAMEWORK", "The capability framework isn't loaded. Run scripts/seed_capability.py.", 503)
    return fw


def counts(framework_id: str) -> dict:
    c = conn()
    try:
        return {t: c.execute(f"SELECT COUNT(*) FROM {t} WHERE framework_id = ?", (framework_id,)).fetchone()[0]  # nosec B608
                for t in ("cap_competency", "cap_skill", "cap_anchor", "cap_band", "cap_band_expectation", "cap_readiness_gate")}
    finally:
        c.close()


def competencies(framework_id: str) -> list[dict]:
    c = conn()
    try:
        comps = _rows(c.execute("SELECT * FROM cap_competency WHERE framework_id = ? ORDER BY sort_order", (framework_id,)))
        skills = _rows(c.execute("SELECT * FROM cap_skill WHERE framework_id = ? ORDER BY comp_id, skill_code", (framework_id,)))
    finally:
        c.close()
    by_comp: dict[str, list] = {}
    for s in skills:
        by_comp.setdefault(s["comp_id"], []).append(s)
    for comp in comps:
        comp["skills"] = sorted(by_comp.get(comp["comp_id"], []), key=lambda s: ("H1", "H2", "S1").index(s["skill_code"]))
    return comps


def anchors(framework_id: str, comp_id: str) -> dict[int, dict]:
    c = conn()
    try:
        return {r["level"]: {"hard": r["hard_text"], "soft": r["soft_text"]} for r in c.execute(
            "SELECT * FROM cap_anchor WHERE framework_id = ? AND comp_id = ?", (framework_id, comp_id))}
    finally:
        c.close()


def bands(framework_id: str) -> list[dict]:
    c = conn()
    try:
        return _rows(c.execute("SELECT * FROM cap_band WHERE framework_id = ? ORDER BY track DESC, rank", (framework_id,)))
    finally:
        c.close()


def band(framework_id: str, band_id: str) -> dict | None:
    c = conn()
    try:
        row = c.execute("SELECT * FROM cap_band WHERE framework_id = ? AND band_id = ?", (framework_id, band_id)).fetchone()
        return dict(row) if row else None
    finally:
        c.close()


def expectations(framework_id: str, band_id: str) -> dict[str, dict]:
    c = conn()
    try:
        return {r["comp_id"]: dict(r) for r in c.execute(
            "SELECT * FROM cap_band_expectation WHERE framework_id = ? AND band_id = ?", (framework_id, band_id))}
    finally:
        c.close()


def all_expectations(framework_id: str) -> dict[str, dict[str, dict]]:
    c = conn()
    try:
        out: dict[str, dict[str, dict]] = {}
        for r in c.execute("SELECT * FROM cap_band_expectation WHERE framework_id = ?", (framework_id,)):
            out.setdefault(r["band_id"], {})[r["comp_id"]] = dict(r)
        return out
    finally:
        c.close()


def readiness_gates(framework_id: str, from_band: str | None = None, to_band: str | None = None) -> list[dict]:
    c = conn()
    try:
        rows = _rows(c.execute(
            "SELECT * FROM cap_readiness_gate WHERE framework_id = ? AND (? IS NULL OR from_band = ?) AND (? IS NULL OR to_band = ?) "
            "ORDER BY from_band, to_band, seq", (framework_id, from_band, from_band, to_band, to_band)))
    finally:
        c.close()
    for r in rows:
        r["comp_ids"] = json.loads(r["comp_ids"])
    return rows


# ---------------------------------------------------------------------------
# Employee bands
# ---------------------------------------------------------------------------

def set_band(user_id: str, band_id: str, by: str, source: str = "manual") -> None:
    c = conn()
    try:
        c.execute("INSERT INTO employee_band (user_id, band_id, source, set_by, set_at) VALUES (?, ?, ?, ?, ?) "
                  "ON CONFLICT(user_id) DO UPDATE SET band_id = excluded.band_id, source = excluded.source, "
                  "set_by = excluded.set_by, set_at = excluded.set_at", (user_id, band_id, source, by, now()))
        c.commit()
    finally:
        c.close()


def get_band(user_id: str) -> str | None:
    c = conn()
    try:
        row = c.execute("SELECT band_id FROM employee_band WHERE user_id = ?", (user_id,)).fetchone()
        return row[0] if row else None
    finally:
        c.close()


def bands_for(user_ids) -> dict[str, str]:
    c = conn()
    try:
        return {r[0]: r[1] for r in c.execute(
            "SELECT user_id, band_id FROM employee_band WHERE user_id IN (SELECT value FROM json_each(?))", (json.dumps(list(user_ids)),))}
    finally:
        c.close()


# ---------------------------------------------------------------------------
# Cycles, scores, gate, interviews
# ---------------------------------------------------------------------------

def insert_cycle(*, user_id: str, framework_id: str, current_band: str, target_band: str, purpose: str,
                 assessor_id: str | None, created_by: str) -> str:
    cycle_id = new_id("CC")
    c = conn()
    try:
        c.execute("INSERT INTO cap_cycle (cap_cycle_id, user_id, framework_id, current_band, target_band, purpose, status, "
                  "assessor_id, created_by, created_at) VALUES (?, ?, ?, ?, ?, ?, 'tier1', ?, ?, ?)",
                  (cycle_id, user_id, framework_id, current_band, target_band, purpose, assessor_id, created_by, now()))
        c.commit()
    except sqlite3.IntegrityError as exc:
        raise CapabilityError("CAP_OPEN_CYCLE", "This person already has an open capability cycle.") from exc
    finally:
        c.close()
    return cycle_id


def get_cycle(cycle_id: str) -> dict | None:
    c = conn()
    try:
        row = c.execute("SELECT cc.*, u.full_name AS person_name, u.manager_id, a.full_name AS assessor_name "
                        "FROM cap_cycle cc JOIN users u ON u.user_id = cc.user_id LEFT JOIN users a ON a.user_id = cc.assessor_id "
                        "WHERE cc.cap_cycle_id = ?", (cycle_id,)).fetchone()
        return dict(row) if row else None
    finally:
        c.close()


def list_cycles(*, user_ids=None, assessor_id: str | None = None, statuses=None, limit: int = 500) -> list[dict]:
    c = conn()
    try:
        return _rows(c.execute(
            "SELECT cc.*, u.full_name AS person_name, u.manager_id, a.full_name AS assessor_name FROM cap_cycle cc "
            "JOIN users u ON u.user_id = cc.user_id LEFT JOIN users a ON a.user_id = cc.assessor_id "
            "WHERE (? IS NULL OR cc.user_id IN (SELECT value FROM json_each(?))) AND (? IS NULL OR cc.assessor_id = ?) "
            "AND (? IS NULL OR cc.status IN (SELECT value FROM json_each(?))) ORDER BY cc.created_at DESC, cc.rowid DESC LIMIT ?",
            (None if user_ids is None else 1, json.dumps(list(user_ids or [])), assessor_id, assessor_id,
             None if statuses is None else 1, json.dumps(list(statuses or [])), limit)))
    finally:
        c.close()


def update_cycle(cycle_id: str, *, expect_status: str | tuple | None = None, **fields) -> bool:
    allowed = {"status", "assessor_id", "decided_at", "verdict_json", "cancel_reason", "tier1_json"}
    sets = {k: v for k, v in fields.items() if k in allowed}
    if not sets:
        return False
    c = conn()
    try:
        sql = "UPDATE cap_cycle SET " + ", ".join(f"{k} = ?" for k in sets) + " WHERE cap_cycle_id = ?"  # nosec B608 -- allowlisted columns
        params = [*sets.values(), cycle_id]
        if expect_status:
            statuses = (expect_status,) if isinstance(expect_status, str) else tuple(expect_status)
            sql += " AND status IN (SELECT value FROM json_each(?))"
            params.append(json.dumps(statuses))
        cur = c.execute(sql, params)
        c.commit()
        return cur.rowcount > 0
    finally:
        c.close()


def add_score(cycle_id: str, comp_id: str, skill_code: str, score: int, source: str, *, scored_by: str | None,
              rationale: str | None = None, evidence_refs: list | None = None, self_approved: bool = False,
              supersede: bool = True) -> str:
    """Adds a score row; the newest row from the same source supersedes the older ones (never other sources)."""
    score_id = new_id("SS")
    c = conn()
    try:
        c.execute("INSERT INTO cap_skill_score (score_id, cap_cycle_id, comp_id, skill_code, score, source, scored_by, rationale, "
                  "evidence_refs, self_approved, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                  (score_id, cycle_id, comp_id, skill_code, int(score), source, scored_by, rationale,
                   json.dumps(evidence_refs or []), 1 if self_approved else 0, now()))
        if supersede:
            c.execute("UPDATE cap_skill_score SET superseded_by = ? WHERE cap_cycle_id = ? AND comp_id = ? AND skill_code = ? "
                      "AND source = ? AND score_id != ? AND superseded_by IS NULL", (score_id, cycle_id, comp_id, skill_code, source, score_id))
        c.commit()
    finally:
        c.close()
    return score_id


def scores(cycle_id: str, *, live_only: bool = True) -> list[dict]:
    c = conn()
    try:
        rows = _rows(c.execute(
            "SELECT * FROM cap_skill_score WHERE cap_cycle_id = ? AND (? = 0 OR superseded_by IS NULL) ORDER BY created_at, rowid",
            (cycle_id, 1 if live_only else 0)))
    finally:
        c.close()
    for r in rows:
        r["evidence_refs"] = json.loads(r["evidence_refs"] or "[]")
    return rows


def set_gate(cycle_id: str, policy_pct: float, sjt_pct: float, passed: bool) -> None:
    c = conn()
    try:
        c.execute("INSERT INTO cap_gate_result (cap_cycle_id, comp_id, policy_pct, sjt_pct, passed, decided_at) VALUES (?, 'C3', ?, ?, ?, ?) "
                  "ON CONFLICT(cap_cycle_id) DO UPDATE SET policy_pct = excluded.policy_pct, sjt_pct = excluded.sjt_pct, "
                  "passed = excluded.passed, decided_at = excluded.decided_at",
                  (cycle_id, round(policy_pct, 1), round(sjt_pct, 1), 1 if passed else 0, now()))
        c.commit()
    finally:
        c.close()


def get_gate(cycle_id: str) -> dict | None:
    c = conn()
    try:
        row = c.execute("SELECT * FROM cap_gate_result WHERE cap_cycle_id = ?", (cycle_id,)).fetchone()
        return dict(row) if row else None
    finally:
        c.close()


def gate_results(cycle_ids) -> dict[str, dict]:
    c = conn()
    try:
        return {r["cap_cycle_id"]: dict(r) for r in c.execute(
            "SELECT * FROM cap_gate_result WHERE cap_cycle_id IN (SELECT value FROM json_each(?))", (json.dumps(list(cycle_ids)),))}
    finally:
        c.close()


def get_interview(cycle_id: str, comp_id: str) -> dict | None:
    c = conn()
    try:
        row = c.execute("SELECT * FROM cap_interview WHERE cap_cycle_id = ? AND comp_id = ?", (cycle_id, comp_id)).fetchone()
    finally:
        c.close()
    if not row:
        return None
    out = dict(row)
    out["transcript"] = json.loads(out.pop("transcript_json") or "[]")
    out["draft"] = json.loads(out["draft_json"]) if out.get("draft_json") else None
    return out


def interviews(cycle_id: str) -> dict[str, dict]:
    c = conn()
    try:
        ids = [r[0] for r in c.execute("SELECT comp_id FROM cap_interview WHERE cap_cycle_id = ?", (cycle_id,))]
    finally:
        c.close()
    return {cid: get_interview(cycle_id, cid) for cid in ids}


def ensure_interview(cycle_id: str, comp_id: str) -> dict:
    c = conn()
    try:
        c.execute("INSERT OR IGNORE INTO cap_interview (interview_id, cap_cycle_id, comp_id, created_at) VALUES (?, ?, ?, ?)",
                  (new_id("IV"), cycle_id, comp_id, now()))
        c.commit()
    finally:
        c.close()
    return get_interview(cycle_id, comp_id)


def save_interview(cycle_id: str, comp_id: str, *, transcript: list | None = None, status: str | None = None,
                   probes_used: int | None = None, draft: dict | None = None, generated_by: str | None = None) -> None:
    fields: dict = {}
    if transcript is not None:
        fields["transcript_json"] = json.dumps(transcript)
    if status is not None:
        fields["status"] = status
    if probes_used is not None:
        fields["probes_used"] = max(0, min(3, probes_used))
    if draft is not None:
        fields["draft_json"] = json.dumps(draft)
    if generated_by is not None:
        fields["generated_by"] = generated_by
    if not fields:
        return
    c = conn()
    try:
        c.execute("UPDATE cap_interview SET " + ", ".join(f"{k} = ?" for k in fields) +  # nosec B608 -- fixed column names
                  " WHERE cap_cycle_id = ? AND comp_id = ?", (*fields.values(), cycle_id, comp_id))
        c.commit()
    finally:
        c.close()


# ---------------------------------------------------------------------------
# Seeded-error packs
# ---------------------------------------------------------------------------

def save_pack(*, band_id: str, seed: int, rows: list, key: list, comp_id: str = "C1") -> str:
    c = conn()
    try:
        existing = c.execute("SELECT pack_id FROM seeded_pack WHERE band_id = ? AND seed = ? AND comp_id = ?",
                             (band_id, seed, comp_id)).fetchone()
        if existing:
            return existing[0]
        pack_id = new_id("SP")
        c.execute("INSERT INTO seeded_pack VALUES (?, ?, ?, ?, ?, ?, ?)",
                  (pack_id, comp_id, band_id, seed, json.dumps(rows), json.dumps(key), now()))
        c.commit()
        return pack_id
    finally:
        c.close()


def get_pack(pack_id: str) -> dict | None:
    c = conn()
    try:
        row = c.execute("SELECT * FROM seeded_pack WHERE pack_id = ?", (pack_id,)).fetchone()
    finally:
        c.close()
    if not row:
        return None
    out = dict(row)
    out["rows"] = json.loads(out.pop("rows_json"))
    out["key"] = json.loads(out.pop("key_json"))
    return out


def save_attempt(*, pack_id: str, cycle_id: str, flags: list, result: dict) -> str:
    attempt_id = new_id("SA")
    c = conn()
    try:
        c.execute("INSERT INTO seeded_attempt VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                  (attempt_id, pack_id, cycle_id, json.dumps(flags), result["caught"], result["missed"], result["false_flags"],
                   result["score"], now()))
        c.commit()
    except sqlite3.IntegrityError as exc:
        raise CapabilityError("CAP_TIER1_TWICE", "Your answers were already submitted.", 409) from exc
    finally:
        c.close()
    return attempt_id


def get_attempt(cycle_id: str) -> dict | None:
    c = conn()
    try:
        row = c.execute("SELECT * FROM seeded_attempt WHERE cap_cycle_id = ?", (cycle_id,)).fetchone()
        return dict(row) if row else None
    finally:
        c.close()


def evidence_comp_counts(user_id: str) -> dict[str, int]:
    """Confirmed evidence rows per competency tag (Agent 7 stores comp_ids in ai_json)."""
    c = conn()
    try:
        rows = c.execute("SELECT ai_json FROM performance_evidence WHERE user_id = ? AND status = 'confirmed' AND ai_json IS NOT NULL",
                         (user_id,)).fetchall()
    except sqlite3.OperationalError:
        return {}
    finally:
        c.close()
    out: dict[str, int] = {}
    for (raw,) in rows:
        try:
            tags = (json.loads(raw) or {}).get("comp_ids") or []
        except (ValueError, AttributeError):
            continue
        for tag in tags if isinstance(tags, list) else []:
            if isinstance(tag, str):
                out[tag] = out.get(tag, 0) + 1
    return out


# ---------------------------------------------------------------------------
# Tier 1 items (bank_questions with a comp_id)
# ---------------------------------------------------------------------------

def cap_items(*, status: str | None = "approved", comp_id: str | None = None) -> list[dict]:
    c = conn()
    try:
        rows = _rows(c.execute(
            "SELECT * FROM bank_questions WHERE comp_id IS NOT NULL AND (? IS NULL OR sme_status = ?) AND (? IS NULL OR comp_id = ?) "
            "ORDER BY comp_id, skill_code, item_type, created_at", (status, status, comp_id, comp_id)))
    finally:
        c.close()
    for r in rows:
        try:
            r["item"] = json.loads(r.get("item_json") or "{}")
        except ValueError:
            r["item"] = {}
    return rows


def insert_cap_items(items: list[dict], *, created_by: str | None, status: str = "pending", source: str = "generated") -> list[str]:
    ids = []
    c = conn()
    try:
        for item in items:
            qid = item.get("question_id") or new_id("CQ")
            c.execute(
                "INSERT OR IGNORE INTO bank_questions (question_id, role_id, role_name, skill, target_level, question_text, option_a, "
                "option_b, option_c, option_d, correct_option, difficulty, is_critical, ai_confidence, sme_status, item_json, source, "
                "created_by, created_at, item_type, comp_id, skill_code) VALUES (?, 'CAPABILITY', 'GDO capability framework', ?, ?, ?, "
                "?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (qid, item.get("skill_name") or f"{item['comp_id']} {item['skill_code']}", item.get("level"), item["stem"],
                 item["options"][0], item["options"][1], item["options"][2], item["options"][3], item.get("correct_option"),
                 item.get("band_id"), item.get("ai_confidence"), status, json.dumps(item), source, created_by, now(),
                 item["item_type"], item["comp_id"], item["skill_code"]))
            ids.append(qid)
        c.commit()
    finally:
        c.close()
    return ids
