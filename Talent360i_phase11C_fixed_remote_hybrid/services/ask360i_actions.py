"""Ask 360i actions: the tasks the assistant can carry out, each only after the user confirms.

Every action works on the signed-in user's own records or their authorised scope, resolved here on
the server; neither the browser nor the model supplies a record id. prepare() checks the action can
run and returns the confirmation text plus a small payload kept in the session; execute() runs it
from that payload once the user confirms. Nothing here touches an assessment attempt or its answers.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Callable

from services import capability, capability_store, capability_training, db, lifecycle_store, role_grants, schedule, tni
from services.capability_store import CapabilityError

ALL_ROLES = frozenset({"employee", "sme", "scheduler", "manager", "leader", "hr", "admin"})
NOTIFICATION_LIMIT = 20


class ActionError(ValueError):
    """The action can't run for this user right now; the message says why."""


@dataclass(frozen=True)
class Action:
    id: str
    title: str
    roles: frozenset
    example: str
    prepare: Callable[[dict, str | None], tuple[str, dict]]
    execute: Callable[[dict, dict], dict]
    needs_person: bool = False
    intent: re.Pattern | None = None


def _next_day() -> date:
    return schedule.add_business_days(date.today() + timedelta(days=1), 0)


# -- notifications -------------------------------------------------------------------------------
def _prep_mark_read(user, _person):
    unread = lifecycle_store.list_unread_notification_ids(user["id"], limit=NOTIFICATION_LIMIT)
    if not unread:
        raise ActionError("You have no unread notifications to mark as read.")
    return (f"Mark {len(unread)} of your most recent unread notifications as read. "
            "Notifications received after this preview are excluded."), {"ids": unread}


def _run_mark_read(user, payload):
    changed = lifecycle_store.mark_notifications_read(user["id"], notification_ids=payload["ids"])
    return {"message": f"Marked {changed} notifications as read.", "unread": lifecycle_store.unread_count(user["id"])}


# -- employee: book my next recommended course ---------------------------------------------------
def _next_course(user_id):
    plan = tni.employee_tni(user_id)
    booked = db.scheduled_course_ids(user_id)
    return next((s for s in (plan or {}).get("path", []) if s["course"] and s["course"]["course_id"] not in booked), None)


def _prep_book_course(user, _person):
    step = _next_course(user["id"])
    if not step:
        raise ActionError("There is no recommended course left to book: every open skill gap's course is already "
                          "booked, or no course is mapped yet.")
    day = _next_day()
    return (f"Book “{step['course']['course_title']}” ({step['course']['course_id']}) for {step['skill']} "
            f"(L{step['current']} → L{step['target']}) on {day:%a %d %b %Y} at 10:00, in your calendar."), \
        {"course_id": step["course"]["course_id"], "date": day.isoformat()}


def _run_book_course(user, payload):
    day = date.fromisoformat(payload["date"])
    schedule.book_training(user_id=user["id"], course_id=payload["course_id"], event_date=day, start_time="10:00",
                           duration=60, created_by=user["id"], note_prefix="Booked with Ask 360i · ")
    return {"message": f"Booked {payload['course_id']} on {day:%a %d %b %Y} at 10:00. It is in My Calendar.",
            "open": {"href": "/employee/calendar", "label": "Open My Calendar"}}


# -- manager: book each direct report's next recommended course -----------------------------------
def _reports(user):
    return [u for u in db.list_users() if u.get("manager_id") == user["id"] and u["role"] == "employee"]


def _prep_team_training(user, _person):
    ready = [u for u in _reports(user) if _next_course(u["user_id"])]
    if not ready:
        raise ActionError("None of your direct reports has an unbooked recommended course.")
    day = _next_day()
    names = ", ".join(u["full_name"] for u in ready[:6]) + (" …" if len(ready) > 6 else "")
    return (f"Book the next recommended course for {len(ready)} direct report(s) ({names}), "
            f"staggered across the week from {day:%a %d %b %Y} at 10:00."), \
        {"ids": [u["user_id"] for u in ready], "date": day.isoformat()}


def _run_team_training(user, payload):
    allowed = {u["user_id"] for u in _reports(user)}
    result = schedule.auto_schedule_training(
        user_ids=[i for i in payload["ids"] if i in allowed], start=date.fromisoformat(payload["date"]), per_employee=1,
        cadence_days=7, start_time="10:00", duration=60, created_by=user["id"], note_prefix="Assigned by manager via Ask 360i · ")
    return {"message": f"Booked {result['created']} course(s) for {result['people']} direct report(s).",
            "open": {"href": "/manager/training", "label": "Open Assign Training"}}


# -- manager / leader / HR / admin: start a capability assessment ----------------------------------
def find_person(user, person):
    """One person in the user's scope by exact id or (part of) their name; ActionError otherwise."""
    text = " ".join(str(person or "").split()).lower()
    if not text:
        raise ActionError("Say who the assessment is for, e.g. “start a capability assessment for Asha Rao”.")
    people = capability.people_in_scope(user)
    exact = [p for p in people if text in (p["user_id"].lower(), (p.get("full_name") or "").lower())]
    matches = exact or [p for p in people if text in (p.get("full_name") or "").lower()]
    if not matches:
        raise ActionError(f"No one called “{person}” is in your scope.")
    if len(matches) > 1:
        raise ActionError("More than one person matches: " + ", ".join(p["full_name"] for p in matches[:5]) +
                          ". Use the full name.")
    return matches[0]


def _prep_start_cycle(user, person):
    target = find_person(user, person)
    if target["user_id"] == user["id"]:
        raise ActionError("You can't start a capability assessment for yourself.")
    band = capability_store.get_band(target["user_id"])
    if not band:
        raise ActionError(f"{target['full_name']} has no grade yet. Set it in Capability Assessments first.")
    if user["id"] not in {u["user_id"] for u in capability.assessor_options()}:
        raise ActionError("You aren't an assessor, so start this from Capability Assessments and choose one.")
    if capability_store.list_cycles(user_ids=[target["user_id"]], statuses=("tier1", "tier2", "confirming")):
        raise ActionError(f"{target['full_name']} already has an open capability assessment.")
    return (f"Start a capability assessment for {target['full_name']} at grade {band}, with you as the assessor. "
            "They are notified to sit Tier 1."), {"person": target["user_id"]}


def _run_start_cycle(user, payload):
    try:
        cycle_id = capability.start_cycle(user_id=payload["person"], target_band=None, assessor_id=user["id"], user=user)
    except (CapabilityError, PermissionError, role_grants.SoDError) as exc:
        raise ActionError(str(exc) if str(exc) != "Access restricted" else "You can't start an assessment for this person.") from None
    return {"message": f"Started capability assessment {cycle_id}.",
            "open": {"href": f"/cap/cycles/{cycle_id}", "label": "Open the assessment"}}


# -- leader / HR / admin: refresh the training catalogue ------------------------------------------
def _prep_catalogue(_user, _person):
    capability_store.require_framework()
    return "Generate the capability training catalogue again from the active framework (36 courses).", {}


def _run_catalogue(_user, _payload):
    capability_training.generate()
    return {"message": "The training catalogue is up to date with the active framework.",
            "open": {"href": "/cap/training", "label": "Open the Training Catalogue"}}


ACTIONS = {a.id: a for a in (
    Action("mark_read", "Mark my unread notifications as read", ALL_ROLES, "Mark my unread notifications as read",
           _prep_mark_read, _run_mark_read, intent=re.compile(r"\b(mark|clear)\b.*\bnotifications?\b|\bnotifications?\b.*\bread\b")),
    Action("book_course", "Book my next recommended course", frozenset({"employee"}), "Book my next recommended course",
           _prep_book_course, _run_book_course,
           intent=re.compile(r"\b(book|enrol|enroll|schedule|sign me up)\b.*\b(course|training|learning)\b")),
    Action("team_training", "Book the next recommended course for each direct report", frozenset({"manager"}),
           "Book the next course for my team", _prep_team_training, _run_team_training,
           intent=re.compile(r"\b(book|enrol|enroll|assign|schedule)\b.*\b(course|training)\b.*\b(team|reports?|everyone)\b"
                             r"|\b(team|reports?)\b.*\b(book|enrol|enroll|assign|schedule)\b.*\b(course|training)\b")),
    Action("start_cycle", "Start a capability assessment for a person", frozenset({"manager", "leader", "hr", "admin"}),
           "Start a capability assessment for …", _prep_start_cycle, _run_start_cycle, needs_person=True,
           intent=re.compile(r"\b(start|begin|open|launch|create)\b.*\b(capability )?(assessment|cycle)\b.*\bfor\b\s+(?P<person>.+)$")),
    Action("refresh_catalogue", "Regenerate the training catalogue", frozenset({"leader", "hr", "admin"}),
           "Regenerate the training catalogue", _prep_catalogue, _run_catalogue,
           intent=re.compile(r"\b(generate|regenerate|refresh|rebuild|update)\b.*\b(training )?catalog(ue)?\b")),
)}


def for_role(role: str) -> list[Action]:
    return [a for a in ACTIONS.values() if role in a.roles]


def match(role: str, text: str) -> tuple[Action, str | None] | None:
    """A rules-based reading of a request, so actions work even when the AI model is unavailable."""
    clean = " ".join(text.strip().lower().split()).rstrip(".!?")
    for action in for_role(role):
        found = action.intent.search(clean) if action.intent else None
        if found:
            person = found.groupdict().get("person") if action.needs_person else None
            return action, person.strip(" .") if person else None
    return None


def people_names(user: dict, action_ids) -> list[str]:
    """Names the model may pick for a person-based action (only people in the user's scope)."""
    if not any(ACTIONS[a].needs_person for a in action_ids if a in ACTIONS):
        return []
    return [p["full_name"] for p in capability.people_in_scope(user) if p.get("full_name") and p["user_id"] != user["id"]][:60]
