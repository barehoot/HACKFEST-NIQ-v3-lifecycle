"""Adds named pilot users (real testers) to a Talent 360i database.

    python scripts/add_pilot_users.py <database.sqlite> <users.json>

users.json: [{"username", "full_name", "role", "email", "department", "job_title", "password",
"manager": optional username}]. The password is stored only as a bcrypt hash. Existing usernames are left
as they are, so running it twice changes nothing. The installer build runs it on the packaged database
from build/pilot_users.json (kept out of git, next to PILOT_CREDENTIALS.txt).
"""
import json
import sqlite3
import sys
import uuid

import bcrypt

ROLES = {"employee", "manager", "leader", "hr", "sme", "scheduler", "admin"}


def add_users(db_path: str, users: list[dict]) -> list[str]:
    conn = sqlite3.connect(db_path)
    added = []
    try:
        for u in users:
            username = str(u["username"]).strip().lower()
            role = str(u["role"]).strip().lower()
            if role not in ROLES:
                raise ValueError(f"{username}: unknown role {role!r}")
            if len(str(u.get("password") or "")) < 12:
                raise ValueError(f"{username}: use a password of at least 12 characters")
            if conn.execute("SELECT 1 FROM users WHERE username = ?", (username,)).fetchone():
                continue
            manager = None
            if u.get("manager"):
                row = conn.execute("SELECT user_id FROM users WHERE username = ?", (str(u["manager"]).lower(),)).fetchone()
                manager = row[0] if row else None
            conn.execute(
                "INSERT INTO users (user_id, username, email, password_hash, full_name, role, department, job_title, manager_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (f"{role[:2].upper()}-{uuid.uuid4().hex[:8].upper()}", username, str(u.get("email") or "").strip().lower(),
                 bcrypt.hashpw(str(u["password"]).encode("utf-8"), bcrypt.gensalt()).decode("utf-8"),
                 u.get("full_name") or username, role, u.get("department") or "", u.get("job_title") or "", manager))
            added.append(username)
        conn.commit()
    finally:
        conn.close()
    return added


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    with open(sys.argv[2], encoding="utf-8") as fh:
        print("added:", ", ".join(add_users(sys.argv[1], json.load(fh))) or "nobody (all present)")
