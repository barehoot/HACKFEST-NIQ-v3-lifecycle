"""Authenticated, session-bound Ask 360i guidance and confirmed actions."""
from hashlib import sha256
import re
import secrets
import time
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from domain import governance
from routes.web import leader_scope
from services import ask360i, auth, lifecycle_store, security

router = APIRouter(prefix="/ask360i", include_in_schema=False)
ACT_ROLES = frozenset({"manager", "leader", "admin"})
MARK_READ = "Mark my unread notifications as read"
ACTION_REQUESTS = {MARK_READ.lower(), "mark unread notifications as read", "mark notifications as read",
                   "mark my notifications as read", "mark all my notifications as read"}
ACTION_SESSION_KEY = "ask360i_pending_action"
ACTION_LIMIT = 20
ACTION_LIFETIME = 300


class Question(BaseModel):
    model_config = ConfigDict(extra="forbid")

    page: str = Field(default="/", max_length=240)
    question: str = Field(min_length=1, max_length=1200)
    scope: str = Field(pattern=r"^[a-f0-9]{64}$")
    history: list[Annotated[str, Field(max_length=500)]] = Field(default_factory=list, max_length=4)


class Confirmation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scope: str = Field(pattern=r"^[a-f0-9]{64}$")
    token: str = Field(pattern=r"^[A-Za-z0-9_-]{24}$")
    decision: Literal["confirm", "cancel"]


def active_user(request):
    user = auth.require_user(request)
    if user["role"] not in ask360i.PAGES:
        raise HTTPException(403, "Ask 360i is unavailable for this workspace role.")
    return user


def scoped_facts(user):
    return ask360i.get_facts(user, leader_scope(user) if user["role"] == "leader" else None)


def session_scope(request, user):
    return sha256(f"{security.ensure_csrf_token(request)}:{user['id']}:{user['role']}".encode()).hexdigest()


def verify_scope(request, user, scope):
    security.validate_csrf(request, request.headers.get("x-csrf-token"))
    if scope != session_scope(request, user):
        raise HTTPException(409, "The workspace session changed. Reopen Ask 360i.")


def action_user(request, scope):
    user = active_user(request)
    verify_scope(request, user, scope)
    if user["role"] not in ACT_ROLES:
        governance.record_audit(user["id"], user["role"], "ask360i_act", request.url.path, outcome="denied")
        raise HTTPException(403, "Act is unavailable for this workspace role.")
    return user


@router.get("/context")
def context(request: Request, page: str = "/"):
    user = active_user(request)
    label, prompts, restricted = ask360i.page_context(user["role"], page[:240])
    facts = [] if restricted else scoped_facts(user)
    next_action = next(({"text": item["action"], "href": item["href"]} for item in facts if item["action"]), None)
    return {"scope": session_scope(request, user), "role": user["role_label"], "page": label, "prompts": prompts,
            "next_action": next_action, "restricted": restricted,
            "actions": [MARK_READ, "What can Act do?"] if user["role"] in ACT_ROLES and not restricted else []}


@router.post("/chat")
def chat(request: Request, body: Question):
    user = active_user(request)
    verify_scope(request, user, body.scope)
    question = body.question.strip()
    if not question:
        raise HTTPException(422, "Enter a question.")
    _, prompts, restricted = ask360i.page_context(user["role"], body.page)
    if restricted or ask360i.STOP.search(question):
        governance.record_audit(user["id"], user["role"], "ask360i_chat", "/ask360i/chat", outcome="restricted")
        return {"message": "Ask 360i cannot help with assessment answers, confidential configuration, employee ranking, "
                           "or questions inside the assessment workspace.", "facts": []}
    facts = scoped_facts(user)
    history = [value[:500] for value in body.history if not ask360i.STOP.search(value)]
    if prompts and question.lower().rstrip("?.!") in {"explain this page", "summarize this page"}:
        question = prompts[0]
    results, message = ask360i.choose_facts(question, history, facts, use_model=True)
    governance.record_audit(user["id"], user["role"], "ask360i_chat", "/ask360i/chat",
                            details={"returned_facts": len(results)})
    return {"message": message, "facts": results}


@router.post("/act/prepare")
def prepare(request: Request, body: Question):
    user = action_user(request, body.scope)
    request.session.pop(ACTION_SESSION_KEY, None)
    normalized = re.sub(r"\s+", " ", body.question.strip().lower()).rstrip(".!?")
    if normalized not in ACTION_REQUESTS:
        return {"message": "Act can mark your own recent unread notifications as read. Other tasks, including "
                           "changes to assessments, schedules, training or employee records, are unsupported."}

    unread = lifecycle_store.list_unread_notification_ids(user["id"], limit=ACTION_LIMIT)
    if not unread:
        return {"message": "You have no unread notifications to mark as read."}

    token = secrets.token_urlsafe(18)
    request.session[ACTION_SESSION_KEY] = {
        "token": token, "scope": body.scope, "expires": int(time.time()) + ACTION_LIFETIME, "ids": unread,
    }
    governance.record_audit(user["id"], user["role"], "ask360i_act_prepared", "/notifications",
                            details={"action": "mark_read", "count": len(unread)})
    return {"message": "Review the action before confirming.",
            "confirmation": {"token": token, "title": MARK_READ, "detail":
                             f"Mark {len(unread)} of your most recent unread notifications as read. "
                             "Notifications received after this preview are excluded."}}


@router.post("/act/confirm")
def confirm(request: Request, body: Confirmation):
    user = action_user(request, body.scope)
    pending = request.session.get(ACTION_SESSION_KEY)
    if not pending or pending["scope"] != body.scope or not secrets.compare_digest(pending["token"], body.token):
        raise HTTPException(410, "This action is no longer available. Prepare it again.")
    request.session.pop(ACTION_SESSION_KEY)
    if pending["expires"] <= time.time():
        raise HTTPException(410, "This confirmation expired. Prepare it again.")
    # The session lives in a signed cookie, so popping it alone cannot stop a replayed older cookie.
    if not lifecycle_store.consume_action_token(sha256(body.token.encode()).hexdigest(), user["id"]):
        governance.record_audit(user["id"], user["role"], "ask360i_act_replay", "/notifications", outcome="denied")
        raise HTTPException(410, "This action is no longer available. Prepare it again.")

    changed = 0
    if body.decision == "confirm":
        changed = lifecycle_store.mark_notifications_read(user["id"], notification_ids=pending["ids"])
    governance.record_audit(user["id"], user["role"], "ask360i_act_" + ("executed" if body.decision == "confirm" else "cancelled"),
                            "/notifications", details={"action": "mark_read", "changed": changed})
    if body.decision == "cancel":
        return {"message": "Action cancelled. No notifications were changed."}
    return {"message": f"Marked {changed} notifications as read.",
            "unread": lifecycle_store.unread_count(user["id"])}
