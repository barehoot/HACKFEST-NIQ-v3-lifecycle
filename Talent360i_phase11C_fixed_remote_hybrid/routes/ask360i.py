"""Authenticated, session-bound Ask 360i: AI answers grounded in the user's own workspace facts,
and actions the user confirms before anything changes.

Off limits everywhere: assessment answers, credentials and employee ranking. On proctored assessment
pages the assistant isn't rendered at all, and these endpoints refuse.
"""
from hashlib import sha256
import secrets
import time
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from domain import governance
from routes.web import leader_scope
from services import ask360i, ask360i_actions, auth, lifecycle_store, security
from services.ask360i_actions import ActionError
from services.backend_api import BackendAPIError

router = APIRouter(prefix="/ask360i", include_in_schema=False)
ACTION_SESSION_KEY = "ask360i_pending_action"
ACTION_LIFETIME = 300
REFUSAL = ("Ask 360i can't help with assessment answers, confidential configuration or employee ranking, "
           "and it is switched off inside assessments.")


class Question(BaseModel):
    model_config = ConfigDict(extra="forbid")

    page: str = Field(default="/", max_length=240)
    question: str = Field(min_length=1, max_length=1200)
    scope: str = Field(pattern=r"^[a-f0-9]{64}$")
    history: list[Annotated[str, Field(max_length=500)]] = Field(default_factory=list, max_length=6)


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


def _open_link(href, label=None):
    return {"href": href, "label": label or ("Open " + href)}


@router.get("/context")
def context(request: Request, page: str = "/"):
    user = active_user(request)
    label, prompts, restricted = ask360i.page_context(user["role"], page[:240])
    facts = [] if restricted else scoped_facts(user)
    next_action = next(({"text": item["action"], "href": item["href"]} for item in facts if item["action"]), None)
    actions = [] if restricted else [a.example for a in ask360i_actions.for_role(user["role"])]
    return {"scope": session_scope(request, user), "role": user["role_label"], "page": label,
            "prompts": list(prompts)[:3] + actions[:2] if prompts else actions[:3], "actions": actions,
            "next_action": next_action, "restricted": restricted}


def _prepare(request, user, scope, action, person):
    """Checks the action and parks it in the session for the user to confirm."""
    request.session.pop(ACTION_SESSION_KEY, None)
    detail, payload = action.prepare(user, person)
    token = secrets.token_urlsafe(18)
    request.session[ACTION_SESSION_KEY] = {"token": token, "scope": scope, "expires": int(time.time()) + ACTION_LIFETIME,
                                           "action": action.id, "payload": payload}
    governance.record_audit(user["id"], user["role"], "ask360i_act_prepared", "/ask360i", details={"action": action.id})
    return {"token": token, "title": action.title, "detail": detail}


@router.post("/chat")
def chat(request: Request, body: Question):
    user = active_user(request)
    verify_scope(request, user, body.scope)
    question = body.question.strip()
    if not question:
        raise HTTPException(422, "Enter a question.")
    page_label, prompts, restricted = ask360i.page_context(user["role"], body.page)
    if restricted or ask360i.STOP.search(question):
        governance.record_audit(user["id"], user["role"], "ask360i_chat", "/ask360i/chat", outcome="restricted")
        return {"message": REFUSAL, "facts": [], "ai": False}
    if prompts and question.lower().rstrip("?.!") in {"explain this page", "summarize this page"}:
        question = prompts[0]
    facts = scoped_facts(user)
    history = [value[:500] for value in body.history if not ask360i.STOP.search(value)]
    actions = ask360i_actions.for_role(user["role"])
    pages = ask360i.nav(user["role"])

    # A request that plainly names an action is prepared straight away (works without the model too).
    matched = ask360i_actions.match(user["role"], question)
    response = {"facts": [], "ai": False}
    if matched:
        action, person = matched
        response["message"] = "I can do that. Check the details below and confirm."
    else:
        try:
            result = ask360i.answer(role=user["role_label"], page=page_label, question=question, history=history,
                                    facts=facts, actions=actions, pages=pages,
                                    people=ask360i_actions.people_names(user, [a.id for a in actions]))
            response.update(message=result["answer"] or "Here is what I found.", facts=result["facts"], ai=True)
            action, person = result["action"], result["person"]
            if result["open"]:
                response["open"] = _open_link(result["open"], "Open " + pages[result["open"]])
        except BackendAPIError:
            response.update(message=ask360i.OFFLINE, facts=ask360i.fallback(question, facts))
            action, person = None, None
    if action:
        try:
            response["confirmation"] = _prepare(request, user, body.scope, action, person)
        except ActionError as exc:
            response["message"] = str(exc)
    governance.record_audit(user["id"], user["role"], "ask360i_chat", "/ask360i/chat",
                            details={"returned_facts": len(response["facts"]), "ai": response["ai"],
                                     "action": action.id if action else None})
    return response


@router.post("/act/confirm")
def confirm(request: Request, body: Confirmation):
    user = active_user(request)
    verify_scope(request, user, body.scope)
    pending = request.session.get(ACTION_SESSION_KEY)
    if not pending or pending["scope"] != body.scope or not secrets.compare_digest(pending["token"], body.token):
        raise HTTPException(410, "This action is no longer available. Ask again.")
    request.session.pop(ACTION_SESSION_KEY)
    if pending["expires"] <= time.time():
        raise HTTPException(410, "This confirmation expired. Ask again.")
    # The session lives in a signed cookie, so popping it alone cannot stop a replayed older cookie.
    if not lifecycle_store.consume_action_token(sha256(body.token.encode()).hexdigest(), user["id"]):
        governance.record_audit(user["id"], user["role"], "ask360i_act_replay", "/ask360i", outcome="denied")
        raise HTTPException(410, "This action is no longer available. Ask again.")
    action = ask360i_actions.ACTIONS.get(pending.get("action"))
    if not action or user["role"] not in action.roles:
        raise HTTPException(403, "This action is unavailable for this workspace role.")
    if body.decision == "cancel":
        governance.record_audit(user["id"], user["role"], "ask360i_act_cancelled", "/ask360i", details={"action": action.id})
        return {"message": "Action cancelled. Nothing was changed."}
    try:
        result = action.execute(user, pending["payload"])
    except (ActionError, ValueError) as exc:
        governance.record_audit(user["id"], user["role"], "ask360i_act_failed", "/ask360i", details={"action": action.id})
        return {"message": str(exc) or "The action could not be completed."}
    governance.record_audit(user["id"], user["role"], "ask360i_act_executed", "/ask360i", details={"action": action.id})
    return result
