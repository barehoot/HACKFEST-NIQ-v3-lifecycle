"""Authentication and role-based access for Talent 360i.

Real username/password login backed by the `users` table in
db/talent360i.sqlite (see services/db.py and scripts/seed_users.py in
the project root). The session only stores the logged-in user_id; every
request re-reads the user (and their role) from the database, so a role
change made by an admin takes effect on the user's next request.

Route-level role checks (require_role) are enforced server-side and are not
replaced by navigation hiding.
"""
import os
import time
from collections.abc import Callable
from fastapi import HTTPException, Request, status
from fastapi.responses import RedirectResponse

from services import db, role_grants

USER_ROLES = {
    "employee": "Employee",
    "sme": "Subject Matter Expert",
    "scheduler": "Scheduler",
    "manager": "Manager",
    "leader": "Leader",
    "admin": "Administrator",
    "hr": "HR Business Partner",
}


def _presentation_user(user: dict) -> dict:
    result = dict(user)
    result["id"] = result["user_id"]
    result["name"] = result["full_name"]
    result["role_label"] = USER_ROLES.get(result["role"], result["role"])
    result["initials"] = "".join(part[0] for part in result["name"].split()[:2]).upper() if result["name"] else "?"
    return result


IDLE_TIMEOUT_SECONDS = int(os.getenv("TALENT360_IDLE_TIMEOUT", "1800"))
ABSOLUTE_TIMEOUT_SECONDS = int(os.getenv("TALENT360_SESSION_MAX_AGE", "28800"))


def get_current_user(request: Request) -> dict | None:
    """The signed-in user acting in their ACTIVE role: user["role"] is the active role,
    user["primary_role"] the account's own role and user["roles"] every role it holds."""
    session = request.session
    user_id = session.get("user_id")
    if not user_id:
        return None
    # Session timeouts (guideline A.4 / B.2): idle and absolute expiry.
    now = time.time()
    if now - session.get("last_seen", now) > IDLE_TIMEOUT_SECONDS or now - session.get("login_at", now) > ABSOLUTE_TIMEOUT_SECONDS:
        session.clear()
        return None
    session["last_seen"] = now
    row = db.get_user(user_id)
    if not row:
        return None
    roles = role_grants.effective_roles(row["user_id"], row["role"])
    active = session.get("active_role")
    if active not in roles:  # first request, or the grant expired / was revoked
        active = row["role"]
        session["active_role"] = active
    user = _presentation_user({**row, "role": active})
    user["primary_role"], user["roles"] = row["role"], list(roles)
    user["role_options"] = [(r, USER_ROLES.get(r, r)) for r in roles]
    return user


def login(request: Request, username: str, password: str) -> dict | None:
    """Verifies credentials against the users table and starts a session. Returns the user, or None."""
    user = db.verify_user(username, password)
    if not user:
        return None
    # Regenerate the session on privilege change: drop anything an attacker
    # may have planted pre-login (session fixation), then issue a fresh CSRF token.
    request.session.clear()
    now = time.time()
    request.session["user_id"] = user["user_id"]
    request.session["login_at"] = now
    request.session["last_seen"] = now
    request.session["active_role"] = user["role"]  # every session starts in the primary role
    return _presentation_user(user)


def has_role(user: dict | None, *roles: str) -> bool:
    """The ACTIVE role is one of roles."""
    return bool(user and user["role"] in roles)


def holds_role(user: dict | None, *roles: str) -> bool:
    """Any role the account holds (primary or granted) is one of roles."""
    return bool(user and set(user.get("roles") or [user["role"]]) & set(roles))


def require_user(request: Request) -> dict:
    user = get_current_user(request)
    if not user:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required")
    return user


def require_role(*roles: str) -> Callable:
    def dependency(request: Request) -> dict:
        user = get_current_user(request)
        if not user:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required")
        if has_role(user, *roles):
            return user
        if request.method == "GET" and holds_role(user, *roles):
            # A link (a notification, a bookmark) opens in the right hat instead of a dead end.
            # A form post never changes hats silently: it must come from a page already open in that role.
            target = next(r for r in role_grants.ROLE_PRECEDENCE if r in roles and r in user["roles"])
            user = role_grants.switch(request, target)
            request.session["flash_role"] = f"Opened as {USER_ROLES.get(target, target)}."
            return user
        request.state.allowed_roles = [r for r in roles if r in (user.get("roles") or [])]
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access restricted")
    return dependency


def landing_path(user: dict) -> str:
    return {
        "employee": "/employee/dashboard",
        "sme": "/sme/dashboard",
        "scheduler": "/scheduler/dashboard",
        "manager": "/manager/dashboard",
        "leader": "/leader/dashboard",
        "admin": "/admin/dashboard",
        "hr": "/hr/dashboard",
    }[user["role"]]


def login_redirect() -> RedirectResponse:
    return RedirectResponse("/login", status_code=status.HTTP_303_SEE_OTHER)
