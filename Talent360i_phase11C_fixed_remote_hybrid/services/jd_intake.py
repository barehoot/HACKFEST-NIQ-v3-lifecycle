"""JD upload to an approved, live job profile.

  upload     a leader / HR partner uploads a JD (PDF, DOCX or TXT, max 2 MB) and types the basic skills
             the role needs. The file is read in memory, its text extracted, hashed and dropped: only
             the redacted text (max 40,000 chars) and the SHA-256 are kept.
  draft      Agent 8 (mode "jd") drafts the role's fields and skills, catalogue first, each agent skill
             justified by a quote that must occur in the JD. Re-checked here whatever the agent returned.
  review     a person accepts, edits or dismisses every skill, or adds one by hand.
  submit     go-live checks pass -> submitted; the other editors are told.
  approve    a SECOND person approves (strict SoD; pilot mode allows a flagged self-approval) and the
             profile is published through job_profiles.create_role() and request_change(), so TNI,
             question generation, readiness and resume matching treat it like any hand-made profile.

A draft is NOT a job profile (D4): it lives only in jd_intake / jd_skill_draft until it is published.
Publishing is resumable: a failure part-way leaves status publish_failed with the role_id kept, and
approving again finishes it without duplicating anything.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from domain import governance
from domain.governance import sanitise_text
from services import agent_modules, api_client, db, engagement, evidence, job_profiles, lifecycle_store as store, role_grants
from services import capability_store, capability_taxonomy
from services.backend_api import BackendAPIError

MAX_BYTES = 2 * 1024 * 1024
MAX_TEXT = 40_000
MIN_TEXT = 200
EXCERPT = 6000
MAX_BASIC = 15
ALLOWED = {".pdf": b"%PDF", ".docx": b"PK\x03\x04", ".txt": None}
EDITORS = ("leader", "hr", "admin")
APPROVERS = ("leader", "hr")
BANDS = capability_store.BAND_IDS  # B2, B3, B4, P5, P6, P7 and M5, M6, M7
OPEN = ("drafting", "draft", "submitted", "returned")
COMP_IDS = tuple(f"C{n}" for n in range(1, 13))
_HEADING_RE = re.compile(r"responsib|requirement|qualif|skill|you will|what you|must", re.IGNORECASE)

SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS jd_intake (
        intake_id TEXT PRIMARY KEY,
        status TEXT NOT NULL CHECK(status IN ('extract_failed','drafting','draft','submitted','returned','publishing','live',
                                              'discarded','publish_failed')),
        file_name TEXT NOT NULL,
        file_sha256 TEXT NOT NULL,
        jd_text TEXT NOT NULL,
        basic_skills_json TEXT NOT NULL DEFAULT '[]',
        tower TEXT,
        dept_id TEXT,
        band_id TEXT,
        role_name TEXT,
        process_group TEXT,
        summary TEXT,
        responsibilities TEXT,
        generated_by TEXT CHECK(generated_by IN ('agent','rules','unavailable')),
        ai_summary TEXT,
        uploaded_by TEXT NOT NULL REFERENCES users(user_id),
        uploaded_as TEXT NOT NULL,
        submitted_by TEXT REFERENCES users(user_id),
        submitted_at TEXT,
        decided_by TEXT REFERENCES users(user_id),
        decided_as TEXT,
        decided_at TEXT,
        decision_note TEXT,
        self_approved INTEGER NOT NULL DEFAULT 0,
        role_id TEXT,
        publish_error TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    "CREATE UNIQUE INDEX IF NOT EXISTS ux_jd_open_file ON jd_intake(file_sha256) WHERE status IN ('drafting','draft','submitted','returned')",
    """
    CREATE TABLE IF NOT EXISTS jd_skill_draft (
        draft_skill_id TEXT PRIMARY KEY,
        intake_id TEXT NOT NULL REFERENCES jd_intake(intake_id),
        skill TEXT NOT NULL,
        existing INTEGER NOT NULL CHECK(existing IN (0,1)),
        source TEXT NOT NULL CHECK(source IN ('agent','rules','basic','manual')),
        capability TEXT NOT NULL,
        comp_id TEXT,
        target_level INTEGER NOT NULL CHECK(target_level BETWEEN 1 AND 5),
        is_critical INTEGER NOT NULL DEFAULT 0 CHECK(is_critical IN (0,1)),
        must_have INTEGER NOT NULL DEFAULT 0,
        behavior_indicator TEXT NOT NULL,
        rationale TEXT,
        jd_quote TEXT,
        status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','accepted','dismissed')),
        decision_note TEXT,
        edited INTEGER NOT NULL DEFAULT 0,
        decided_by TEXT REFERENCES users(user_id),
        decided_at TEXT,
        UNIQUE (intake_id, skill COLLATE NOCASE)
    )
    """,
)
_READY: set[str] = set()


class JDError(ValueError):
    def __init__(self, code: str, message: str, *, intake_id: str | None = None):
        super().__init__(message)
        self.code = code
        self.intake_id = intake_id


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def ensure_schema() -> None:
    key = str(db.DB_PATH)
    if key in _READY:
        return
    c = db.get_conn()
    try:
        for statement in SCHEMA:
            c.execute(statement)
        c.commit()
    finally:
        c.close()
    _READY.add(key)


def _conn() -> sqlite3.Connection:
    ensure_schema()
    return db.get_conn()


def _norm(text: str | None) -> str:
    return " ".join(str(text or "").lower().split())


def _require(user: dict, roles=EDITORS) -> None:
    if not user or user["role"] not in roles:
        raise PermissionError("Access restricted")


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------

def _intake(intake_id: str) -> dict:
    c = _conn()
    try:
        row = c.execute("SELECT i.*, u.full_name AS uploader_name, d.full_name AS decider_name FROM jd_intake i "
                        "LEFT JOIN users u ON u.user_id = i.uploaded_by LEFT JOIN users d ON d.user_id = i.decided_by "
                        "WHERE i.intake_id = ?", (sanitise_text(intake_id, 40),)).fetchone()
    finally:
        c.close()
    if not row:
        raise JDError("JD_UNKNOWN", "Job description not found.")
    out = dict(row)
    out["basic_skills"] = json.loads(out.get("basic_skills_json") or "[]")
    return out


def skills(intake_id: str) -> list[dict]:
    c = _conn()
    try:
        return [dict(r) for r in c.execute(
            "SELECT * FROM jd_skill_draft WHERE intake_id = ? ORDER BY CASE source WHEN 'basic' THEN 0 WHEN 'manual' THEN 1 ELSE 2 END, "
            "is_critical DESC, skill", (intake_id,))]
    finally:
        c.close()


def list_intakes(limit: int = 30) -> list[dict]:
    c = _conn()
    try:
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat(timespec="seconds")
        c.execute("DELETE FROM jd_intake WHERE status = 'extract_failed' AND created_at < ?", (cutoff,))  # kept 24 h for audit
        c.commit()
        return [dict(r) for r in c.execute(
            "SELECT i.*, u.full_name AS uploader_name, (SELECT COUNT(*) FROM jd_skill_draft s WHERE s.intake_id = i.intake_id "
            "AND s.status = 'accepted') AS accepted FROM jd_intake i LEFT JOIN users u ON u.user_id = i.uploaded_by "
            "WHERE i.status != 'discarded' ORDER BY i.updated_at DESC LIMIT ?", (limit,))]
    finally:
        c.close()


def get_intake(intake_id: str, user: dict) -> dict:
    _require(user)
    intake = _intake(intake_id)
    band_panel = []
    try:
        fw = capability_store.active_framework()
        if fw and intake.get("band_id"):
            exp = capability_store.expectations(fw["framework_id"], intake["band_id"])
            band_panel = [{**c, **exp.get(c["comp_id"], {})} for c in capability_store.competencies(fw["framework_id"])]
    except sqlite3.Error:
        band_panel = []
    return {"intake": intake, "skills": skills(intake["intake_id"]), "band_panel": band_panel,
            "checks": go_live_checks(intake["intake_id"], approver=user), "towers": job_profiles.towers(),
            "departments": store.list_departments()}


# ---------------------------------------------------------------------------
# Upload, extraction and the Agent 8 draft
# ---------------------------------------------------------------------------

def _safe_name(name: str) -> str:
    base = Path((name or "").replace("\\", "/")).name
    return re.sub(r"[^A-Za-z0-9._ -]", "_", base).strip(" .")[:120] or "job-description"


def _clean_basics(basic_skills: list[dict]) -> list[dict]:
    if len(basic_skills) > MAX_BASIC:
        raise JDError("JD_FIELDS", f"Type at most {MAX_BASIC} basic skills.")
    catalogue = {r["skill"].lower(): r["skill"] for r in store.skill_master_rows()}
    out, seen = [], set()
    for item in basic_skills:
        raw = str(item.get("skill") or "")
        name = sanitise_text(raw, 200)
        if not name:
            continue
        if not 2 <= len(name) <= 80:
            raise JDError("JD_FIELDS", f"Basic skill '{name[:40]}' must be 2-80 characters.")
        name = catalogue.get(name.lower(), name)  # a catalogue match takes the catalogue spelling
        if name.lower() in seen:
            continue
        seen.add(name.lower())
        try:
            level = int(item.get("level")) if str(item.get("level") or "").strip() else None
        except (TypeError, ValueError):
            level = None
        out.append({"skill": name, "level": level if level and 1 <= level <= 5 else None, "must": bool(item.get("must", True))})
    return out


def excerpt(jd_text: str) -> str:
    """The whole JD when it fits in 6,000 characters, else the paragraphs under requirement-like
    headings first, then the rest, cut at 6,000."""
    if len(jd_text) <= EXCERPT:
        return jd_text
    paragraphs = [p for p in re.split(r"\n\s*\n|\n(?=[A-Z][^\n]{0,60}:?\n)", jd_text) if p.strip()]
    if len(paragraphs) <= 1:
        paragraphs = jd_text.split("\n")
    first = [p for p in paragraphs if _HEADING_RE.search(p[:80])]
    rest = [p for p in paragraphs if p not in first]
    return "\n".join(first + rest)[:EXCERPT]


def _words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9&+#]{3,}", (text or "").lower())}


def _catalogue_for(jd_text: str, basics: list[dict], tower: str | None, limit: int = 250) -> list[dict]:
    words = _words(jd_text + " " + " ".join(b["skill"] for b in basics))
    rows = store.skill_master_rows()
    rows.sort(key=lambda r: (-len(_words(r["skill"]) & words), r["tower"] != tower, r["skill"]))
    return [{"skill": r["skill"], "capability": r["capability"]} for r in rows[:limit]]


def _indicator_for(skill: str, level: int) -> str:
    master = store.skill_by_name(skill) or {}
    return (master.get(f"l{level}_indicator") or "").strip()[:400]


def _band_default(band_id: str | None) -> int:
    return {"B2": 2, "B3": 3, "B4": 4, "P5": 5, "P6": 5, "P7": 5, "M5": 4, "M6": 5, "M7": 5}.get(band_id or "", 3)


def _capability_for(skill: str, match: dict | None, raw: dict) -> str:
    """The skill's capability: the agent's competency when it named a valid one, else the catalogue's,
    else derived from the skill name. Never the C3 gate."""
    proposed = sanitise_text(raw.get("capability"), 80)
    if not capability_taxonomy.comp_of(proposed) and raw.get("comp_id"):
        proposed = capability_taxonomy.label(str(raw.get("comp_id")))
    if capability_taxonomy.comp_of(proposed):
        return capability_taxonomy.label(capability_taxonomy.comp_of(proposed))
    if match and match.get("capability"):
        return capability_taxonomy.normalise(match["capability"], skill)
    return capability_taxonomy.classify(skill)


def _draft(intake: dict) -> tuple[dict, list[dict]]:
    """Calls Agent 8 and re-checks everything it returned. Returns (fields, skill rows)."""
    basics = intake["basic_skills"]
    payload = {"mode": "jd", "jd_text": excerpt(intake["jd_text"]), "basic_skills": basics, "band": intake.get("band_id"),
               "tower": intake.get("tower"), "role_name": intake.get("role_name") or None,
               "catalogue": _catalogue_for(intake["jd_text"], basics, intake.get("tower")), "trends": [
                   {"skill": t["skill"], "direction": t["direction"], "note": t["note"] or ""} for t in store.list_trends(intake.get("tower"))[:15]]}
    try:
        fw = capability_store.active_framework()
        if fw:
            payload["competencies"] = [{"comp_id": c["comp_id"], "name": c["name"], "question": c["question"]}
                                       for c in capability_store.competencies(fw["framework_id"])]
    except sqlite3.Error:
        pass
    try:
        result = api_client.backend_skill_advice(payload) or {}
        generated_by = result.get("generated_by") if result.get("generated_by") in ("agent", "rules") else "rules"
    except BackendAPIError:
        result, generated_by = {}, "unavailable"
    catalogue = {r["skill"].lower(): r for r in store.skill_master_rows()}
    jd = _norm(intake["jd_text"])
    default = _band_default(intake.get("band_id"))
    rows, taken, critical = [], set(), 0
    basic_by = {b["skill"].lower(): b for b in basics}
    for raw in result.get("skills") or []:
        if not isinstance(raw, dict):
            continue
        name = sanitise_text(raw.get("skill"), 80)
        if len(name) < 2 or "@" in name or name.lower() in taken:
            continue
        match = catalogue.get(name.lower())
        basic = basic_by.get(name.lower())
        source = "basic" if basic else (raw.get("source") if raw.get("source") in ("agent", "rules") else "agent")
        quote = sanitise_text(raw.get("jd_quote"), 300)
        if source == "agent" and (not quote or _norm(quote) not in jd):
            continue  # an agent skill must be justified by words from the JD
        try:
            level = max(1, min(5, int(raw.get("target_level") or default)))
        except (TypeError, ValueError):
            level = default
        if basic and basic["level"]:
            level = basic["level"]
        skill = match["skill"] if match else name
        indicator = sanitise_text(raw.get("behavior_indicator"), 400)
        if len(indicator) < 15 and match:
            indicator = _indicator_for(skill, level) or indicator
        is_critical = bool(raw.get("is_critical")) and critical < 3
        critical += is_critical
        capability = _capability_for(skill, match, raw)
        rows.append({"skill": skill, "existing": bool(match), "source": source, "capability": capability,
                     "comp_id": capability_taxonomy.comp_of(capability), "target_level": level, "is_critical": is_critical,
                     "must_have": bool(basic and basic["must"]),
                     "behavior_indicator": indicator, "rationale": sanitise_text(raw.get("rationale"), 300),
                     "jd_quote": quote if source != "basic" else None})
        taken.add(skill.lower())
    for basic in basics:  # every typed skill is in the draft, whatever the agent did
        if basic["skill"].lower() in taken:
            continue
        match = catalogue.get(basic["skill"].lower())
        level = basic["level"] or default
        capability = _capability_for(match["skill"] if match else basic["skill"], match, {})
        rows.insert(0, {"skill": match["skill"] if match else basic["skill"], "existing": bool(match), "source": "basic",
                        "capability": capability, "comp_id": capability_taxonomy.comp_of(capability),
                        "target_level": level, "is_critical": False, "must_have": basic["must"],
                        "behavior_indicator": _indicator_for(match["skill"], level) if match else "",
                        "rationale": "Named by the uploader as a skill the role needs.", "jd_quote": None})
        taken.add(basic["skill"].lower())
    fields = {"role_name": sanitise_text(result.get("role_name"), 120), "process_group": sanitise_text(result.get("process_group"), 80),
              "summary": sanitise_text(result.get("summary"), 1000), "responsibilities": sanitise_text(result.get("responsibilities"), 1500),
              "ai_summary": sanitise_text(result.get("summary_note"), 300), "generated_by": generated_by}
    return fields, rows[:15]


def _insert_skills(c: sqlite3.Connection, intake_id: str, rows: list[dict]) -> None:
    for r in rows:
        c.execute("INSERT OR IGNORE INTO jd_skill_draft (draft_skill_id, intake_id, skill, existing, source, capability, comp_id, "
                  "target_level, is_critical, must_have, behavior_indicator, rationale, jd_quote) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                  (f"JS-{uuid.uuid4().hex[:10].upper()}", intake_id, r["skill"], 1 if r["existing"] else 0, r["source"], r["capability"],
                   r.get("comp_id"), r["target_level"], 1 if r["is_critical"] else 0, 1 if r.get("must_have") else 0,
                   r.get("behavior_indicator") or "", r.get("rationale"), r.get("jd_quote")))


def create_intake(*, file_name: str, data: bytes, tower: str, dept_id: str | None, band_id: str,
                  basic_skills: list[dict], role_name: str | None, user: dict) -> str:
    _require(user)
    if len(data or b"") > MAX_BYTES:
        raise JDError("JD_TOO_LARGE", "The file is larger than 2 MB. Save the JD as PDF or DOCX text only.")
    name = _safe_name(file_name)
    ext = Path(name).suffix.lower()
    magic = ALLOWED.get(ext, b"?")
    if ext not in ALLOWED or not data or (magic and not data.lstrip()[:len(magic)] == magic) \
            or (ext == ".txt" and (b"\x00" in data[:4096] or data[:4] in (b"%PDF", b"PK\x03\x04"))):
        raise JDError("JD_TYPE", "Upload a PDF, Word (.docx) or text file.")
    if ext == ".txt":
        try:
            data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise JDError("JD_TYPE", "Upload a PDF, Word (.docx) or text file.") from exc
    if tower not in job_profiles.towers():
        raise JDError("JD_FIELDS", "Choose the vertical.")
    band_id = capability_store.LEGACY_BANDS.get(band_id, band_id)
    if band_id not in BANDS:
        raise JDError("JD_FIELDS", "Choose a grade: B2, B3, B4, P5, P6, P7 or M5, M6, M7.")
    if dept_id and not store.get_department(dept_id):
        raise JDError("JD_FIELDS", "Unknown department.")
    basics = _clean_basics(basic_skills)
    sha = hashlib.sha256(data).hexdigest()
    try:
        text = agent_modules.resume_parser().extract_jd_text(data, ext)
    except Exception:  # noqa: BLE001 -- a malformed file is a "no text" outcome, never a 500
        text = ""
    text = evidence.redact(text)[:MAX_TEXT]
    now = _now()
    intake_id = f"JD-{uuid.uuid4().hex[:10].upper()}"
    c = _conn()
    try:
        existing = c.execute("SELECT intake_id FROM jd_intake WHERE file_sha256 = ? AND status IN ('drafting','draft','submitted','returned')",
                             (sha,)).fetchone()
        if existing:
            raise JDError("JD_DUPLICATE", "This JD is already being drafted, opened below.", intake_id=existing[0])
        status = "drafting" if len(text) >= MIN_TEXT else "extract_failed"
        c.execute("INSERT INTO jd_intake (intake_id, status, file_name, file_sha256, jd_text, basic_skills_json, tower, dept_id, band_id, "
                  "role_name, uploaded_by, uploaded_as, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                  (intake_id, status, name, sha, text, json.dumps(basics), tower, dept_id or None, band_id,
                   sanitise_text(role_name, 120) or None, user["id"], user["role"], now, now))
        c.commit()
    finally:
        c.close()
    if status == "extract_failed":
        governance.record_audit(user["id"], user["role"], "jd_extract_failed", "/org/jd", details={"intake_id": intake_id})
        raise JDError("JD_NO_TEXT", "No readable text in this file. It may be a scan; upload the original document.", intake_id=intake_id)
    fields, rows = _draft(_intake(intake_id))
    c = _conn()
    try:
        _insert_skills(c, intake_id, rows)
        c.execute("UPDATE jd_intake SET status = 'draft', role_name = COALESCE(role_name, ?), process_group = ?, summary = ?, "
                  "responsibilities = ?, ai_summary = ?, generated_by = ?, updated_at = ? WHERE intake_id = ?",
                  (fields["role_name"] or None, fields["process_group"], fields["summary"], fields["responsibilities"],
                   fields["ai_summary"], fields["generated_by"], _now(), intake_id))
        c.commit()
    finally:
        c.close()
    governance.record_audit(user["id"], user["role"], "jd_uploaded", "/org/jd",
                            details={"intake_id": intake_id, "generated_by": fields["generated_by"], "skills": len(rows)})
    return intake_id


# ---------------------------------------------------------------------------
# Review
# ---------------------------------------------------------------------------

def _locked(intake_id: str, allowed: tuple[str, ...], fn):
    """Runs fn(conn, intake) inside BEGIN IMMEDIATE after re-reading the status (no double actions)."""
    c = _conn()
    try:
        c.execute("BEGIN IMMEDIATE")
        row = c.execute("SELECT * FROM jd_intake WHERE intake_id = ?", (intake_id,)).fetchone()
        if not row:
            raise JDError("JD_UNKNOWN", "Job description not found.")
        if row["status"] not in allowed:
            raise JDError("JD_STATUS", f"This JD is {row['status']}; that action isn't available.")
        result = fn(c, dict(row))
        c.execute("UPDATE jd_intake SET updated_at = ? WHERE intake_id = ?", (_now(), intake_id))
        c.commit()
        return result
    except Exception:
        c.rollback()
        raise
    finally:
        c.close()


def update_fields(intake_id: str, fields: dict, user: dict) -> None:
    _require(user)
    clean = {}
    if "role_name" in fields:
        clean["role_name"] = sanitise_text(fields["role_name"], 120)
    for key, limit in (("summary", 1000), ("responsibilities", 1500), ("process_group", 80)):
        if key in fields:
            clean[key] = sanitise_text(fields[key], limit)
    if "dept_id" in fields:
        dept = sanitise_text(fields["dept_id"], 40) or None
        if dept and not store.get_department(dept):
            raise JDError("JD_FIELDS", "Unknown department.")
        clean["dept_id"] = dept
    if "band_id" in fields:
        if fields["band_id"] not in BANDS:
            raise JDError("JD_FIELDS", "Choose a grade: B2, B3, B4, P5, P6, P7 or M5, M6, M7.")
        clean["band_id"] = fields["band_id"]
    if "tower" in fields:
        if fields["tower"] not in job_profiles.towers():
            raise JDError("JD_FIELDS", "Choose the vertical.")
        clean["tower"] = fields["tower"]
    if not clean:
        return

    def apply(c, row):
        c.execute("UPDATE jd_intake SET " + ", ".join(f"{k} = ?" for k in clean) + " WHERE intake_id = ?",  # nosec B608 -- fixed keys
                  (*clean.values(), intake_id))
    _locked(sanitise_text(intake_id, 40), ("draft", "returned"), apply)


def _decision_updates(skill: dict, decision: str, overrides: dict, user: dict) -> dict:
    """The column updates for accepting (with edits), dismissing or reopening one draft skill."""
    if decision not in ("accept", "dismiss", "reopen"):
        raise JDError("JD_FIELDS", "Accept, dismiss or reopen the skill.")
    if decision == "accept":
        try:
            level = int(overrides.get("target_level") or skill["target_level"])
        except (TypeError, ValueError):
            level = skill["target_level"]
        indicator = sanitise_text(overrides.get("behavior_indicator") or skill["behavior_indicator"], 400)
        if overrides.get("capability"):
            capability = capability_taxonomy.normalise(overrides["capability"], skill["skill"])
        elif "comp_id" in overrides:
            capability = capability_taxonomy.label(overrides.get("comp_id"))
        else:
            capability = skill["capability"]
        critical = bool(overrides.get("is_critical")) if "is_critical" in overrides else bool(skill["is_critical"])
        edited = (level != skill["target_level"] or indicator != skill["behavior_indicator"] or capability != skill["capability"]
                  or critical != bool(skill["is_critical"]))
        updates = {"status": "accepted", "target_level": max(1, min(5, level)), "behavior_indicator": indicator,
                   "capability": capability, "comp_id": capability_taxonomy.comp_of(capability),
                   "is_critical": 1 if critical else 0, "edited": 1 if edited or skill["edited"] else 0, "decision_note": None}
    elif decision == "dismiss":
        note = sanitise_text(overrides.get("note"), 300)
        if skill["must_have"] and len(note) < 10:
            raise JDError("JD_FIELDS", f"'{skill['skill']}' is a must-have the uploader typed: say why you dismiss it (10+ characters).")
        updates = {"status": "dismissed", "decision_note": note or None}
    else:
        updates = {"status": "pending", "decision_note": None}
    updates.update(decided_by=user["id"], decided_at=_now())
    return updates


def _write_updates(c: sqlite3.Connection, draft_skill_id: str, updates: dict) -> None:
    c.execute("UPDATE jd_skill_draft SET " + ", ".join(f"{k} = ?" for k in updates) +  # nosec B608 -- fixed keys
              " WHERE draft_skill_id = ?", (*updates.values(), draft_skill_id))


def decide_skill(draft_skill_id: str, decision: str, overrides: dict, user: dict) -> None:
    _require(user)
    c = _conn()
    try:
        row = c.execute("SELECT * FROM jd_skill_draft WHERE draft_skill_id = ?", (sanitise_text(draft_skill_id, 40),)).fetchone()
    finally:
        c.close()
    if not row:
        raise JDError("JD_UNKNOWN", "Skill not found.")
    skill = dict(row)
    updates = _decision_updates(skill, decision, overrides, user)
    _locked(skill["intake_id"], ("draft", "returned"), lambda c, intake: _write_updates(c, skill["draft_skill_id"], updates))


def review(intake_id: str, decisions: dict[str, tuple[str, dict]], user: dict) -> dict:
    """Saves the whole review in one transaction: {draft_skill_id: (accept|dismiss, overrides)}.
    Any invalid decision (e.g. a must-have dismissed without a reason) saves nothing."""
    _require(user)
    intake_id = sanitise_text(intake_id, 40)
    by_id = {s["draft_skill_id"]: s for s in skills(intake_id)}
    planned = []
    for sid, (decision, overrides) in decisions.items():
        if sid in by_id:
            planned.append((sid, _decision_updates(by_id[sid], decision, overrides, user)))

    def apply(c, intake):
        for sid, updates in planned:
            _write_updates(c, sid, updates)
    _locked(intake_id, ("draft", "returned"), apply)
    return {"accepted": sum(1 for _, u in planned if u["status"] == "accepted"),
            "dismissed": sum(1 for _, u in planned if u["status"] == "dismissed")}


def add_manual_skill(intake_id: str, item: dict, user: dict) -> str:
    _require(user)
    name = sanitise_text(item.get("skill"), 80)
    if len(name) < 2:
        raise JDError("JD_FIELDS", "Name the skill (2-80 characters).")
    match = store.skill_by_name(name)
    try:
        level = max(1, min(5, int(item.get("target_level") or 3)))
    except (TypeError, ValueError):
        level = 3
    indicator = sanitise_text(item.get("behavior_indicator"), 400) or (_indicator_for(match["skill"], level) if match else "")
    capability = _capability_for(match["skill"] if match else name, match, item)
    row = {"skill": match["skill"] if match else name, "existing": bool(match), "source": "manual",
           "capability": capability, "comp_id": capability_taxonomy.comp_of(capability),
           "target_level": level, "is_critical": bool(item.get("is_critical")), "must_have": False,
           "behavior_indicator": indicator, "rationale": "Added by hand by a reviewer.", "jd_quote": None}

    def apply(c, intake):
        if c.execute("SELECT 1 FROM jd_skill_draft WHERE intake_id = ? AND lower(skill) = lower(?)", (intake_id, row["skill"])).fetchone():
            raise JDError("JD_FIELDS", "That skill is already in the draft.")
        _insert_skills(c, intake_id, [row])
        c.execute("UPDATE jd_skill_draft SET status = 'accepted', decided_by = ?, decided_at = ? WHERE intake_id = ? AND lower(skill) = lower(?)",
                  (user["id"], _now(), intake_id, row["skill"]))
        return c.execute("SELECT draft_skill_id FROM jd_skill_draft WHERE intake_id = ? AND lower(skill) = lower(?)",
                         (intake_id, row["skill"])).fetchone()[0]
    return _locked(sanitise_text(intake_id, 40), ("draft", "returned"), apply)


def redraft(intake_id: str, user: dict) -> dict:
    """Re-runs Agent 8; accepted and manual skills are kept, everything else is replaced."""
    _require(user)
    intake = _intake(intake_id)
    if intake["status"] not in ("draft", "returned"):
        raise JDError("JD_STATUS", f"This JD is {intake['status']}; that action isn't available.")
    fields, rows = _draft(intake)

    def apply(c, row):
        c.execute("DELETE FROM jd_skill_draft WHERE intake_id = ? AND status != 'accepted' AND source != 'manual'", (intake["intake_id"],))
        kept = {r[0].lower() for r in c.execute("SELECT skill FROM jd_skill_draft WHERE intake_id = ?", (intake["intake_id"],))}
        _insert_skills(c, intake["intake_id"], [r for r in rows if r["skill"].lower() not in kept])
        c.execute("UPDATE jd_intake SET generated_by = ?, ai_summary = ?, summary = COALESCE(NULLIF(summary, ''), ?), "
                  "responsibilities = COALESCE(NULLIF(responsibilities, ''), ?) WHERE intake_id = ?",
                  (fields["generated_by"], fields["ai_summary"], fields["summary"], fields["responsibilities"], intake["intake_id"]))
    _locked(intake["intake_id"], ("draft", "returned"), apply)
    return fields


# ---------------------------------------------------------------------------
# Go-live checks, submit, return, approve and publish
# ---------------------------------------------------------------------------

def go_live_checks(intake_id: str, approver: dict | None = None) -> list[dict]:
    intake = _intake(intake_id)
    rows = skills(intake["intake_id"])
    accepted = [s for s in rows if s["status"] == "accepted"]
    critical = sum(1 for s in accepted if s["is_critical"])
    must = [s for s in rows if s["must_have"]]
    must_ok = all(s["status"] == "accepted" or (s["status"] == "dismissed" and len(s.get("decision_note") or "") >= 10) for s in must)
    new = [s for s in accepted if not s["existing"]]
    holds_catalogue = bool(approver) and bool(set(approver.get("roles") or [approver["role"]]) & set(job_profiles.CATALOGUE_ROLES))
    name = sanitise_text(intake.get("role_name"), 120)
    return [
        {"key": "fields", "label": "Role name, summary, vertical and band", "ok": 3 <= len(name) <= 120 and len(intake.get("summary") or "") >= 30
         and bool(intake.get("tower")) and bool(intake.get("band_id")),
         "detail": "Role name 3-120 characters; summary 30+ characters (resume matching uses it)."},
        {"key": "unique", "label": "No live role with this name in the vertical",
         "ok": not (name and intake.get("tower") and job_profiles.role_exists(intake["tower"], name)) or intake["status"] in ("publishing", "live", "publish_failed"),
         "detail": "Rename the draft if a profile with this name already exists."},
        {"key": "skills", "label": f"At least {job_profiles.MIN_SKILLS} accepted skills", "ok": len(accepted) >= job_profiles.MIN_SKILLS,
         "detail": f"{len(accepted)} accepted"},
        {"key": "critical", "label": "1-3 accepted skills are critical", "ok": 1 <= critical <= 3, "detail": f"{critical} critical"},
        {"key": "indicators", "label": "Every accepted skill has a behaviour indicator (15+ characters)",
         "ok": bool(accepted) and all(len((s["behavior_indicator"] or "").strip()) >= 15 for s in accepted),
         "detail": "Question generation is grounded on them."},
        {"key": "basics", "label": "Every must-have basic skill is accepted (or dismissed with a reason)", "ok": must_ok,
         "detail": f"{len(must)} must-have skill(s)"},
        {"key": "pending", "label": "No skill is still pending", "ok": not any(s["status"] == "pending" for s in rows),
         "detail": f"{sum(1 for s in rows if s['status'] == 'pending')} pending"},
        {"key": "new_skills", "label": "New catalogue skills need an approver who holds HR or admin",
         "ok": not new or approver is None or holds_catalogue,
         "detail": f"{len(new)} skill(s) new to the catalogue" + ("" if not new or holds_catalogue or approver is None
                                                                 else ": the approver doesn't hold HR or admin")},
    ]


def _fail_checks(checks: list[dict]) -> None:
    failed = [c for c in checks if not c["ok"]]
    if failed:
        raise JDError("JD_CHECKS", "Not ready yet: " + "; ".join(c["label"] for c in failed) + ".")


def submit(intake_id: str, user: dict) -> None:
    _require(user)
    intake = _intake(intake_id)
    _fail_checks([c for c in go_live_checks(intake["intake_id"]) if c["key"] != "new_skills"])

    def apply(c, row):
        c.execute("UPDATE jd_intake SET status = 'submitted', submitted_by = ?, submitted_at = ? WHERE intake_id = ?",
                  (user["id"], _now(), intake["intake_id"]))
    _locked(intake["intake_id"], ("draft", "returned"), apply)
    approvers = {uid for r in APPROVERS for uid in store.user_ids_with_role(r)} - {user["id"]}
    engagement.notify(sorted(approvers), "job_change", f"JD ready for approval: {intake.get('role_name') or intake['file_name']}",
                      "A second person reviews and approves it before the job profile goes live.", f"/org/jd/{intake['intake_id']}")
    governance.record_audit(user["id"], user["role"], "jd_submitted", f"/org/jd/{intake['intake_id']}")


def return_to_draft(intake_id: str, note: str, user: dict) -> None:
    _require(user, APPROVERS)
    note = sanitise_text(note, 600)
    if len(note) < 10:
        raise JDError("JD_FIELDS", "Say what needs to change (10+ characters).")
    intake = _intake(intake_id)

    def apply(c, row):
        c.execute("UPDATE jd_intake SET status = 'returned', decision_note = ?, decided_by = ?, decided_as = ?, decided_at = ? "
                  "WHERE intake_id = ?", (note, user["id"], user["role"], _now(), intake["intake_id"]))
    _locked(intake["intake_id"], ("submitted",), apply)
    engagement.notify([intake["uploaded_by"]], "job_change", f"JD returned: {intake.get('role_name') or intake['file_name']}", note,
                      f"/org/jd/{intake['intake_id']}")
    governance.record_audit(user["id"], user["role"], "jd_returned", f"/org/jd/{intake['intake_id']}")


def discard(intake_id: str, user: dict) -> None:
    _require(user)
    intake = _intake(intake_id)

    def apply(c, row):
        c.execute("UPDATE jd_intake SET status = 'discarded' WHERE intake_id = ?", (intake["intake_id"],))
    _locked(intake["intake_id"], ("extract_failed", "draft", "submitted", "returned", "publish_failed"), apply)
    governance.record_audit(user["id"], user["role"], "jd_discarded", f"/org/jd/{intake['intake_id']}")


def _set(intake_id: str, **fields) -> None:
    c = _conn()
    try:
        c.execute("UPDATE jd_intake SET " + ", ".join(f"{k} = ?" for k in fields) + ", updated_at = ? WHERE intake_id = ?",  # nosec B608
                  (*fields.values(), _now(), intake_id))
        c.commit()
    finally:
        c.close()


def approve_and_publish(intake_id: str, note: str, user: dict) -> str:
    """submitted -> live through the existing job-profile calls. Returns the role_id. Resumable."""
    _require(user, APPROVERS)
    intake = _intake(intake_id)
    if intake["status"] in ("publishing", "live"):
        raise JDError("JD_STALE", "Someone changed this JD a moment ago. Reload to see it.")
    if intake["status"] not in ("submitted", "publish_failed"):
        raise JDError("JD_STATUS", f"This JD is {intake['status']}; that action isn't available.")
    if role_grants.sod_mode() == "strict" or user["id"] != intake["uploaded_by"]:
        role_grants.sod_check("jd_approve", user["id"], origin_id=intake["uploaded_by"], item_id=intake["intake_id"], active_role=user["role"])
    _fail_checks(go_live_checks(intake["intake_id"], approver=user))
    # Pilot mode: a self-approval is allowed, flagged on the record and in the audit log (only once the checks pass).
    self_approved = role_grants.sod_check("jd_approve", user["id"], origin_id=intake["uploaded_by"], item_id=intake["intake_id"],
                                          active_role=user["role"]) if user["id"] == intake["uploaded_by"] else False
    # Claim the intake atomically: of two people approving at once, exactly one publishes.
    c = _conn()
    try:
        c.execute("BEGIN IMMEDIATE")
        claimed = c.execute("UPDATE jd_intake SET status = 'publishing', updated_at = ? WHERE intake_id = ? "
                            "AND status IN ('submitted','publish_failed')", (_now(), intake["intake_id"])).rowcount
        c.commit()
    finally:
        c.close()
    if not claimed:
        raise JDError("JD_STALE", "Someone changed this JD a moment ago. Reload to see it.")
    intake = _intake(intake["intake_id"])
    accepted = [s for s in skills(intake["intake_id"]) if s["status"] == "accepted"]
    new_catalogue = []
    try:
        role_id = intake.get("role_id")
        if not role_id:
            basics = ", ".join(b["skill"] for b in intake["basic_skills"])
            try:
                role_id = job_profiles.create_role(
                    name=intake["role_name"], tower=intake["tower"], process_group=intake.get("process_group") or "",
                    grade=intake["band_id"], dept_id=intake.get("dept_id"), summary=intake.get("summary") or "",
                    responsibilities=intake.get("responsibilities") or "", skills_text=basics, user=user)
            except job_profiles.JobProfileError as exc:
                if job_profiles.role_exists(intake["tower"], intake["role_name"] or ""):
                    _set(intake["intake_id"], status="returned", decision_note="A job profile with that name now exists in this vertical.")
                    raise JDError("JD_ROLE_EXISTS", "A job profile with that name now exists in this vertical. "
                                                    "Rename the draft or discard it.") from exc
                raise
            _set(intake["intake_id"], role_id=role_id)
        catalogue_user = None
        for s in accepted:
            if s["existing"] or store.skill_by_name(s["skill"]):
                continue
            if catalogue_user is None:
                held = user.get("roles") or [user["role"]]
                catalogue_user = role_grants.as_role(user, "hr" if "hr" in held else "admin")
            job_profiles.add_catalogue_skill(skill=s["skill"], tower=intake["tower"], capability=s["capability"], indicators=[],
                                             user=catalogue_user)
            new_catalogue.append(s["skill"])
        required = {r["skill"].lower() for r in store.role_skill_rows(role_id)}
        for s in accepted:
            if s["skill"].lower() in required:
                continue
            job_profiles.request_change(
                role_id, action="add", skill=s["skill"],
                form={"target_level": s["target_level"], "is_critical": bool(s["is_critical"]), "capability": s["capability"],
                      "behavior_indicator": s["behavior_indicator"]},
                reason=f"JD intake {intake['intake_id']}, approved by a person: {s.get('rationale') or 'from the job description.'}"[:600],
                trend_id=None, user=user)
    except JDError:
        raise
    except Exception as exc:  # noqa: BLE001 -- any step failing leaves a resumable record, never a half-forgotten role
        _set(intake["intake_id"], status="publish_failed", publish_error=sanitise_text(str(exc), 300))
        governance.record_audit(user["id"], user["role"], "jd_publish_failed", f"/org/jd/{intake['intake_id']}", outcome="error")
        raise JDError("JD_PUBLISH_FAILED", "Publishing stopped part-way. Press Approve again to finish; nothing is duplicated.") from exc
    _set(intake["intake_id"], status="live", decided_by=user["id"], decided_as=user["role"], decided_at=_now(),
         decision_note=sanitise_text(note, 600) or None, self_approved=1 if self_approved else 0, publish_error=None)
    governance.record_audit(user["id"], user["role"], "jd_published", f"/org/jd/{intake['intake_id']}",
                            details={"intake_id": intake["intake_id"], "role_id": role_id, "skills": len(accepted),
                                     "new_catalogue_skills": len(new_catalogue), "self_approved": bool(self_approved)})
    from services import skill_advisor  # lazy: skill_advisor imports job_profiles too

    skill_advisor.notify_smes_new_role(role_id, intake["role_name"])
    return role_id
