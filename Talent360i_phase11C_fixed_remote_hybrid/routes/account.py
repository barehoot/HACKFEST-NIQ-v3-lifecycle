"""The signed-in user's own account: switching the active role (combined roles)."""
from __future__ import annotations

from typing import Annotated
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse

from services import auth, role_grants, security

router = APIRouter()


def _safe_next(value: str) -> str | None:
    """Only a same-site path (no scheme, no host, no protocol-relative //)."""
    value = security.clean_form_text(value, 300)
    parts = urlsplit(value)
    if not value.startswith("/") or value.startswith("//") or parts.scheme or parts.netloc:
        return None
    return value


@router.post("/account/role")
def switch_role(request: Request, role: Annotated[str, Form()] = "", next_path: Annotated[str, Form(alias="next")] = "",
                csrf_token: Annotated[str, Form()] = "", user: dict = Depends(auth.require_user)):
    security.validate_csrf(request, csrf_token)
    try:
        user = role_grants.switch(request, security.clean_form_text(role, 20))
    except role_grants.RoleGrantError:
        raise HTTPException(403, "You don't hold that role.") from None
    request.session["flash_role"] = f"Now acting as {user['role_label']}."
    return RedirectResponse(_safe_next(next_path) or auth.landing_path(user), status_code=303)
