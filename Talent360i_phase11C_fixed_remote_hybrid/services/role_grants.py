"""Combined roles: one account, a primary role plus granted roles, one active role at a time.

  users.role           the primary role (unchanged column and CHECK)
  user_role_grant      extra roles an admin granted, each with a reason and an optional expiry
  effective roles      primary first, then every live grant in ROLE_PRECEDENCE order
  active role          session["active_role"]; services/auth.get_current_user() puts it in
                       user["role"], so every require_role() route and role check keeps working

Only an admin grants or revokes, never on their own account; admin is never granted and an
admin account receives no grants. Every grant, revoke and switch is audited.

Separation of duties (sod_check): TALENT360_SOD=strict (the default) blocks acting on your own
item; TALENT360_SOD=pilot allows it but flags it (self_approved) in the record and the audit log.
Scoring yourself is blocked in both modes.
"""
from __future__ import annotations

import os
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone

from domain import governance
from domain.governance import sanitise_text
from services import db

ROLE_PRECEDENCE = ("admin", "hr", "leader", "manager", "sme", "scheduler", "employee")
GRANTABLE = ("employee", "sme", "scheduler", "manager", "leader", "hr")
MAX_GRANTS = 5
MAX_EXPIRY_DAYS = 365

SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS user_role_grant (
        grant_id TEXT PRIMARY KEY,
        user_id TEXT NOT NULL REFERENCES users(user_id),
        role TEXT NOT NULL CHECK(role IN ('employee','sme','scheduler','manager','leader','hr')),
        reason TEXT NOT NULL,
        granted_by TEXT NOT NULL REFERENCES users(user_id),
        granted_at TEXT NOT NULL,
        expires_at TEXT,
        revoked_by TEXT REFERENCES users(user_id),
        revoked_at TEXT
    )
    """,
    "CREATE UNIQUE INDEX IF NOT EXISTS ux_grant_live ON user_role_grant(user_id, role) WHERE revoked_at IS NULL",
    "CREATE INDEX IF NOT EXISTS ix_grant_role ON user_role_grant(role) WHERE revoked_at IS NULL",
    """
    CREATE TABLE IF NOT EXISTS sod_flags (
        flag_id TEXT PRIMARY KEY,
        action TEXT NOT NULL,
        item_id TEXT,
        actor_id TEXT NOT NULL,
        active_role TEXT,
        created_at TEXT NOT NULL
    )
    """,
)
_READY: set[str] = set()


class RoleGrantError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class SoDError(PermissionError):
    code = "SOD_BLOCKED"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def ensure_schema(conn: sqlite3.Connection | None = None) -> None:
    key = str(db.DB_PATH)
    if key in _READY and conn is None:
        return
    own = conn is None
    c = conn or db.get_conn()
    try:
        for statement in SCHEMA:
            c.execute(statement)
        if own:
            c.commit()
    finally:
        if own:
            c.close()
    _READY.add(key)


def _conn() -> sqlite3.Connection:
    ensure_schema()
    return db.get_conn()


def _live_clause() -> str:
    return "revoked_at IS NULL AND (expires_at IS NULL OR expires_at > ?)"


def effective_roles(user_id: str, primary: str, *, now: str | None = None) -> tuple[str, ...]:
    """Primary role first, then live grants in ROLE_PRECEDENCE order."""
    now = now or _now()
    c = _conn()
    try:
        granted = {r[0] for r in c.execute(
            f"SELECT role FROM user_role_grant WHERE user_id = ? AND {_live_clause()}", (user_id, now))}  # nosec B608
    finally:
        c.close()
    if primary == "admin":
        granted = set()  # an admin account never acts in another hat
    return (primary, *[r for r in ROLE_PRECEDENCE if r in granted and r != primary])


def list_grants(user_id: str | None = None, *, include_revoked: bool = False) -> list[dict]:
    c = _conn()
    try:
        rows = c.execute(
            "SELECT g.*, u.full_name AS granted_by_name FROM user_role_grant g LEFT JOIN users u ON u.user_id = g.granted_by "
            "WHERE (? IS NULL OR g.user_id = ?) AND (? = 1 OR g.revoked_at IS NULL) ORDER BY g.granted_at",
            (user_id, user_id, 1 if include_revoked else 0)).fetchall()
        now = _now()
        out = []
        for r in rows:
            row = dict(r)
            row["live"] = row["revoked_at"] is None and (row["expires_at"] is None or row["expires_at"] > now)
            out.append(row)
        return out
    finally:
        c.close()


def grants_by_user() -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for g in list_grants():
        if g["live"]:
            out.setdefault(g["user_id"], []).append(g)
    return out


def user_ids_holding(role: str, *, now: str | None = None) -> list[str]:
    """Primary holders plus live grantees (the who-holds-a-role lookup)."""
    c = _conn()
    try:
        return [r[0] for r in c.execute(
            "SELECT user_id FROM users WHERE role = ? UNION "
            f"SELECT user_id FROM user_role_grant WHERE role = ? AND {_live_clause()} ORDER BY 1",  # nosec B608
            (role, role, now or _now())).fetchall()]
    finally:
        c.close()


def _parse_expiry(expires_at: str | None) -> str | None:
    if not expires_at:
        return None
    text = str(expires_at).strip()
    try:
        moment = datetime.fromisoformat(text)
    except ValueError as exc:
        raise RoleGrantError("RG_EXPIRY", "Choose an expiry within a year.") from exc
    if moment.tzinfo is None:
        # A bare date means the end of that day (UTC).
        moment = (moment + timedelta(days=1) if len(text) <= 10 else moment).replace(tzinfo=timezone.utc)
    now = datetime.now(timezone.utc)
    if moment <= now or moment > now + timedelta(days=MAX_EXPIRY_DAYS):
        raise RoleGrantError("RG_EXPIRY", "Choose an expiry within a year.")
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds")


def validate_grant(target: dict, role: str, *, reason: str, expires_at: str | None, by: dict,
                   existing: tuple[str, ...] = ()) -> tuple[str, str | None]:
    """Checks every grant rule; returns (clean reason, normalised expiry)."""
    if not by or by.get("role") != "admin":
        raise RoleGrantError("RG_FORBIDDEN", "Only another administrator can change your access.")
    if target.get("user_id") and target["user_id"] == by.get("id", by.get("user_id")):
        raise RoleGrantError("RG_SELF", "Only another administrator can change your access.")
    if role == "admin" or target.get("role") == "admin":
        raise RoleGrantError("RG_ADMIN", "Administrator access is never combined with other roles.")
    if role not in GRANTABLE:
        raise RoleGrantError("RG_ROLE", "Unknown role.")
    if role == target.get("role") or role in existing:
        raise RoleGrantError("RG_DUPLICATE", f"{target.get('full_name') or 'This user'} already holds {role}.")
    if len([r for r in existing if r != target.get("role")]) >= MAX_GRANTS:
        raise RoleGrantError("RG_DUPLICATE", f"An account holds at most {MAX_GRANTS} granted roles.")
    reason = sanitise_text(reason, 300)
    if len(reason) < 10:
        raise RoleGrantError("RG_REASON", "Give a reason (10+ characters).")
    return reason, _parse_expiry(expires_at)


def insert_grant(conn: sqlite3.Connection, user_id: str, role: str, reason: str, expires_at: str | None, by_id: str) -> str:
    """Writes one grant on the caller's connection (the caller commits)."""
    grant_id = f"RG-{uuid.uuid4().hex[:10].upper()}"
    conn.execute("INSERT INTO user_role_grant (grant_id, user_id, role, reason, granted_by, granted_at, expires_at) "
                 "VALUES (?, ?, ?, ?, ?, ?, ?)", (grant_id, user_id, role, reason, by_id, _now(), expires_at))
    return grant_id


def grant(user_id: str, role: str, *, reason: str, expires_at: str | None, by: dict) -> str:
    target = db.get_user(user_id)
    if not target:
        raise RoleGrantError("RG_UNKNOWN", "Unknown user.")
    existing = effective_roles(user_id, target["role"])
    reason, expiry = validate_grant(target, role, reason=reason, expires_at=expires_at, by=by, existing=existing)
    c = _conn()
    try:
        grant_id = insert_grant(c, user_id, role, reason, expiry, by["id"])
        c.commit()
    except sqlite3.IntegrityError as exc:
        raise RoleGrantError("RG_DUPLICATE", f"{target['full_name']} already holds {role}.") from exc
    finally:
        c.close()
    governance.record_audit(by["id"], by["role"], "role_granted", f"/admin/users/{user_id}/grants",
                            details={"grant_id": grant_id, "role": role, "expires_at": expiry})
    return grant_id


def revoke(grant_id: str, *, by: dict, reason: str) -> dict:
    if not by or by.get("role") != "admin":
        raise RoleGrantError("RG_FORBIDDEN", "Only another administrator can change your access.")
    c = _conn()
    try:
        row = c.execute("SELECT * FROM user_role_grant WHERE grant_id = ?", (grant_id,)).fetchone()
        if not row or row["revoked_at"]:
            raise RoleGrantError("RG_UNKNOWN", "That grant is not active.")
        if row["user_id"] == by["id"]:
            raise RoleGrantError("RG_SELF", "Only another administrator can change your access.")
        c.execute("UPDATE user_role_grant SET revoked_by = ?, revoked_at = ? WHERE grant_id = ?", (by["id"], _now(), grant_id))
        c.commit()
        grant_row = dict(row)
    finally:
        c.close()
    governance.record_audit(by["id"], by["role"], "role_revoked", f"/admin/grants/{grant_id}/revoke",
                            details={"user_id": grant_row["user_id"], "role": grant_row["role"],
                                     "reason": sanitise_text(reason, 300)})
    return grant_row


def revoke_role_for(conn: sqlite3.Connection, user_id: str, role: str, by_id: str) -> None:
    """Primary role became a role the user held as a grant: that grant ends (same transaction)."""
    conn.execute("UPDATE user_role_grant SET revoked_by = ?, revoked_at = ? WHERE user_id = ? AND role = ? AND revoked_at IS NULL",
                 (by_id, _now(), user_id, role))


def set_primary_role(user_id: str, role: str, manager_id: str | None, by_id: str) -> bool:
    c = _conn()
    try:
        cur = c.execute("UPDATE users SET role = ?, manager_id = ? WHERE user_id = ?", (role, manager_id or None, user_id))
        revoke_role_for(c, user_id, role, by_id)
        if role == "admin":
            # An administrator account carries no other roles.
            c.execute("UPDATE user_role_grant SET revoked_by = ?, revoked_at = ? WHERE user_id = ? AND revoked_at IS NULL",
                      (by_id, _now(), user_id))
        c.commit()
        return cur.rowcount > 0
    finally:
        c.close()


def as_role(user: dict, role: str) -> dict:
    """A copy of the user acting in another role they hold (e.g. an approver publishing as hr)."""
    if role not in user.get("roles", (user.get("role"),)):
        raise RoleGrantError("RG_NOT_HELD", "You don't hold that role.")
    return {**user, "role": role}


def switch(request, role: str) -> dict:
    """Changes the session's active role (validated against the effective roles) and audits it."""
    from services import auth  # auth imports this module

    user = auth.get_current_user(request)
    if not user:
        raise RoleGrantError("RG_NOT_HELD", "You don't hold that role.")
    if role not in user["roles"]:
        raise RoleGrantError("RG_NOT_HELD", "You don't hold that role.")
    previous = user["role"]
    request.session["active_role"] = role
    governance.record_audit(user["id"], role, "role_switched", "/account/role", details={"from": previous, "to": role})
    return auth.get_current_user(request)


# ---------------------------------------------------------------------------
# Separation of duties
# ---------------------------------------------------------------------------

def sod_mode() -> str:
    return "pilot" if os.getenv("TALENT360_SOD", "strict").strip().lower() == "pilot" else "strict"


ALWAYS_BLOCKED = ("cap_confirm", "cap_second_score")
LABELS = {"jd_approve": "job description", "cap_confirm": "capability scores", "cap_second_score": "second score",
          "promotion_decide": "promotion", "requirement_change_decide": "requirement change"}


def sod_check(action: str, actor_id: str, *, subject_id: str | None = None, origin_id: str | None = None,
              item_id: str | None = None, active_role: str | None = None) -> bool:
    """True when the actor approves their own item in pilot mode (flagged); raises SoDError when blocked."""
    conflict = bool(actor_id) and actor_id in {subject_id, origin_id}
    if not conflict:
        return False
    if action in ALWAYS_BLOCKED or sod_mode() == "strict":
        governance.record_audit(actor_id, active_role or "", f"sod_blocked_{action}", item_id or action, outcome="denied")
        raise SoDError(f"You can't approve your own {LABELS.get(action, 'item')}. Ask another person.")
    c = _conn()
    try:
        c.execute("INSERT INTO sod_flags (flag_id, action, item_id, actor_id, active_role, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                  (f"SF-{uuid.uuid4().hex[:10].upper()}", action, item_id, actor_id, active_role, _now()))
        c.commit()
    finally:
        c.close()
    governance.record_audit(actor_id, active_role or "", f"self_approved_{action}", item_id or action,
                            details={"self_approved": True, "sod_mode": "pilot"})
    return True


def self_approvals(actor_id: str | None = None) -> list[dict]:
    c = _conn()
    try:
        return [dict(r) for r in c.execute(
            "SELECT * FROM sod_flags WHERE (? IS NULL OR actor_id = ?) ORDER BY created_at DESC", (actor_id, actor_id))]
    finally:
        c.close()


def flagged_items(action: str) -> set[str]:
    return {f["item_id"] for f in self_approvals() if f["action"] == action and f["item_id"]}
