"""Capability Resource Planning (Talent 360i with OAC) pages.

  /rp                       leader / HR / admin: projects, the OAC funnel totals, bench, over-allocation, shortages
  /rp/projects/new          onboard a project (boundary, dates, approval mode, team)
  /rp/projects/{id}         the project: OAC funnel, AI consult, demand lines, team, assignments, ledger, export
  /rp/demand/{id}/match     the Resource Planner's ranked people for one demand line, every factor shown
  /rp/approvals             line managers (and HR / admin) release nominated people's time
  /rp/workload              team / department / organisation workload by week, and each person's releasable %
  /rp/mine                  an employee's projects, allocation and dates; accept or raise a concern

Access is enforced again in services/resource_planner.py.
"""
from __future__ import annotations

from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse

from domain import governance
from services import auth, capability_taxonomy, db, lifecycle_store as store, resource_planner as rp, security
from routes.web import flash, pop_flash, render

router = APIRouter()
OWNERS = rp.OWNER_ROLES
WORKLOAD = ("manager", "leader", "hr", "admin")
EVENT_LABELS = {"project_created": "Project created", "project_updated": "Project updated", "ai_consulted": "AI drafted the skills",
                "demand_added": "Role added", "demand_cancelled": "Role removed", "nominated": "Nominated", "assigned": "Assigned directly",
                "released": "Released by the line manager", "release_declined": "Release declined", "accepted": "Accepted by the employee",
                "concern_raised": "Concern raised", "withdrawn": "Withdrawn from the project", "upskilling_booked": "Upskilling booked"}


def _guard(fn, request: Request | None = None, back: str | None = None):
    try:
        return fn()
    except PermissionError:
        raise HTTPException(403, "Access restricted") from None
    except rp.PlannerError as exc:
        if request is not None and back:
            request.session["flash_error"] = str(exc)
            return RedirectResponse(back, status_code=303)
        raise HTTPException(400, str(exc)) from None


def _people_options():
    users = db.list_users()
    return [u for u in users if u["role"] in ("manager", "leader", "hr")], [u for u in users if u["role"] == "sme"]


@router.get("/rp")
def rp_home(request: Request, user: dict = Depends(auth.require_role(*OWNERS))):
    return render(request, "rp/index.html", data=rp.dashboard(user), kinds=rp.KINDS, notice=pop_flash(request),
                  error=request.session.pop("flash_error", None))


@router.get("/rp/projects/new")
def rp_new(request: Request, user: dict = Depends(auth.require_role(*OWNERS))):
    managers, smes = _people_options()
    return render(request, "rp/project_new.html", kinds=rp.KINDS, modes=rp.APPROVAL_MODES, priorities=rp.PRIORITIES,
                  departments=store.list_departments(), verticals=store.list_verticals(), managers=managers, smes=smes,
                  today=date.today().isoformat(), error=request.session.pop("flash_error", None), form={})


@router.post("/rp/projects/new")
async def rp_create(request: Request, user: dict = Depends(auth.require_role(*OWNERS))):
    form = dict(await request.form())
    security.validate_csrf(request, form.get("csrf_token", ""))
    try:
        project_id = rp.create_project(form, user)
    except rp.PlannerError as exc:
        managers, smes = _people_options()
        return render(request, "rp/project_new.html", status_code=400, kinds=rp.KINDS, modes=rp.APPROVAL_MODES,
                      priorities=rp.PRIORITIES, departments=store.list_departments(), verticals=store.list_verticals(),
                      managers=managers, smes=smes, today=date.today().isoformat(), error=str(exc), form=form)
    flash(request, "Project created. Next: record the OAC steps, ask the AI to draft the skills, then add the roles you need.")
    return RedirectResponse(f"/rp/projects/{project_id}", status_code=303)


@router.get("/rp/projects/{project_id}")
def rp_project(request: Request, project_id: str, user: dict = Depends(auth.require_user)):
    view = _guard(lambda: rp.project_view(security.clean_form_text(project_id, 40), user))
    managers, smes = _people_options()
    return render(request, "rp/project.html", view=view, kinds=rp.KINDS, modes=rp.APPROVAL_MODES, statuses=rp.STATUSES,
                  managers=managers, smes=smes, competencies=[c for c in capability_taxonomy.COMPETENCIES if c[0] != "C3"],
                  comp_names=capability_taxonomy.NAMES, event_labels=EVENT_LABELS,
                  notice=pop_flash(request), error=request.session.pop("flash_error", None), cost_per_hire=rp.COST_PER_HIRE)


@router.post("/rp/projects/{project_id}/update")
async def rp_update(request: Request, project_id: str, user: dict = Depends(auth.require_user)):
    form = dict(await request.form())
    security.validate_csrf(request, form.get("csrf_token", ""))
    back = f"/rp/projects/{security.clean_form_text(project_id, 40)}"
    result = _guard(lambda: rp.update_project(project_id, form, user), request, back)
    if isinstance(result, RedirectResponse):
        return result
    flash(request, "Saved.")
    return RedirectResponse(back, status_code=303)


@router.post("/rp/projects/{project_id}/ai")
def rp_ai(request: Request, project_id: str, csrf_token: Annotated[str, Form()] = "", user: dict = Depends(auth.require_user)):
    security.validate_csrf(request, csrf_token)
    back = f"/rp/projects/{security.clean_form_text(project_id, 40)}"
    result = _guard(lambda: rp.ai_consult(project_id, user), request, back + "#ai")
    if isinstance(result, RedirectResponse):
        return result
    flash(request, f"The AI drafted {len(result['skills'])} skill(s) from the project description; pick them into a role below."
          if result["skills"] else "The AI couldn't draft skills from this description (or is offline); add them by hand.")
    return RedirectResponse(back + "#ai", status_code=303)


@router.post("/rp/projects/{project_id}/demand")
async def rp_demand(request: Request, project_id: str, user: dict = Depends(auth.require_user)):
    form = dict(await request.form())
    security.validate_csrf(request, form.get("csrf_token", ""))
    back = f"/rp/projects/{security.clean_form_text(project_id, 40)}"
    result = _guard(lambda: rp.add_demand(project_id, form, user), request, back + "#demand")
    if isinstance(result, RedirectResponse):
        return result
    flash(request, "Role added. Open 'Find people' to see the Resource Planner's ranked matches.")
    return RedirectResponse(back + "#demand", status_code=303)


@router.post("/rp/demand/{demand_id}/cancel")
def rp_demand_cancel(request: Request, demand_id: str, csrf_token: Annotated[str, Form()] = "", user: dict = Depends(auth.require_user)):
    security.validate_csrf(request, csrf_token)
    demand = _guard(lambda: rp.get_demand(security.clean_form_text(demand_id, 40)))
    _guard(lambda: rp.cancel_demand(demand["demand_id"], user))
    flash(request, "Role removed from the project.")
    return RedirectResponse(f"/rp/projects/{demand['project_id']}#demand", status_code=303)


@router.get("/rp/demand/{demand_id}/match")
def rp_match(request: Request, demand_id: str, user: dict = Depends(auth.require_user)):
    data = _guard(lambda: rp.candidates(security.clean_form_text(demand_id, 40), user))
    governance.record_audit(user["id"], user["role"], "rp_match_viewed", f"/rp/demand/{demand_id}/match",
                            details={"candidates": len(data["candidates"])})
    return render(request, "rp/match.html", data=data, comp_names=capability_taxonomy.NAMES, notice=pop_flash(request),
                  error=request.session.pop("flash_error", None))


@router.post("/rp/demand/{demand_id}/nominate")
def rp_nominate(request: Request, demand_id: str, user_id: Annotated[str, Form()] = "", note: Annotated[str, Form()] = "",
                csrf_token: Annotated[str, Form()] = "", user: dict = Depends(auth.require_user)):
    security.validate_csrf(request, csrf_token)
    demand_id = security.clean_form_text(demand_id, 40)
    result = _guard(lambda: rp.nominate(demand_id, security.clean_form_text(user_id, 80), user, note), request,
                    f"/rp/demand/{demand_id}/match")
    if isinstance(result, RedirectResponse):
        return result
    flash(request, "Assigned: the person and their manager are told." if result["status"] == "confirmed"
          else "Nominated: their line manager is asked to release the time.")
    return RedirectResponse(f"/rp/demand/{demand_id}/match", status_code=303)


@router.post("/rp/assignments/{assignment_id}/withdraw")
def rp_withdraw(request: Request, assignment_id: str, note: Annotated[str, Form()] = "", csrf_token: Annotated[str, Form()] = "",
                user: dict = Depends(auth.require_user)):
    security.validate_csrf(request, csrf_token)
    a = _guard(lambda: rp.get_assignment(security.clean_form_text(assignment_id, 40)))
    result = _guard(lambda: rp.withdraw(a["assignment_id"], note, user), request, f"/rp/projects/{a['project_id']}#team")
    if isinstance(result, RedirectResponse):
        return result
    flash(request, f"{a['person_name']} was released from the project.")
    return RedirectResponse(f"/rp/projects/{a['project_id']}#team", status_code=303)


@router.get("/rp/approvals")
def rp_approvals(request: Request, user: dict = Depends(auth.require_role("manager", "hr", "admin"))):
    return render(request, "rp/approvals.html", pending=rp.pending_releases(user, enrich=True), notice=pop_flash(request),
                  error=request.session.pop("flash_error", None))


@router.post("/rp/assignments/{assignment_id}/release")
def rp_release(request: Request, assignment_id: str, decision: Annotated[str, Form()] = "", note: Annotated[str, Form()] = "",
               csrf_token: Annotated[str, Form()] = "", user: dict = Depends(auth.require_role("manager", "hr", "admin"))):
    security.validate_csrf(request, csrf_token)
    result = _guard(lambda: rp.release(security.clean_form_text(assignment_id, 40), decision == "release", note, user),
                    request, "/rp/approvals")
    if isinstance(result, RedirectResponse):
        return result
    flash(request, {"confirmed": "Released: the assignment is confirmed and the employee is told.",
                    "released": "Released: the employee is asked to accept.",
                    "declined": "Declined: the project owner sees your reason."}[result])
    return RedirectResponse("/rp/approvals", status_code=303)


@router.get("/rp/workload")
def rp_workload(request: Request, weeks: int = 12, user: dict = Depends(auth.require_role(*WORKLOAD))):
    people = rp.scope_people(user)
    data = rp.workload(people, max(4, min(26, weeks)))
    return render(request, "rp/workload.html", data=data, weeks=weeks, notice=pop_flash(request),
                  error=request.session.pop("flash_error", None), default_pct=rp.DEFAULT_RELEASABLE)


@router.post("/rp/capacity")
def rp_capacity(request: Request, user_id: Annotated[str, Form()] = "", releasable_pct: Annotated[int, Form()] = 20,
                oac_pool: Annotated[str, Form()] = "", note: Annotated[str, Form()] = "", csrf_token: Annotated[str, Form()] = "",
                user: dict = Depends(auth.require_role(*WORKLOAD))):
    security.validate_csrf(request, csrf_token)
    result = _guard(lambda: rp.set_capacity(user_id, releasable_pct, bool(oac_pool), note, user), request, "/rp/workload")
    if isinstance(result, RedirectResponse):
        return result
    flash(request, "Capacity saved.")
    return RedirectResponse("/rp/workload", status_code=303)


@router.get("/rp/mine")
def rp_mine(request: Request, user: dict = Depends(auth.require_user)):
    mine = rp.my_assignments(user["id"])
    cap = rp.capacity([user["id"]], date.today().isoformat(), date.today().isoformat())[user["id"]]
    return render(request, "rp/mine.html", mine=mine, cap=cap, team=rp.team_projects(user["id"]), notice=pop_flash(request),
                  error=request.session.pop("flash_error", None), today=date.today().isoformat())


@router.post("/rp/assignments/{assignment_id}/respond")
def rp_respond(request: Request, assignment_id: str, decision: Annotated[str, Form()] = "", note: Annotated[str, Form()] = "",
               csrf_token: Annotated[str, Form()] = "", user: dict = Depends(auth.require_user)):
    security.validate_csrf(request, csrf_token)
    result = _guard(lambda: rp.respond(security.clean_form_text(assignment_id, 40), decision == "accept", note, user),
                    request, "/rp/mine")
    if isinstance(result, RedirectResponse):
        return result
    flash(request, "You're on the project." if result == "confirmed" else "Your concern was sent to the project owner and your manager.")
    return RedirectResponse("/rp/mine", status_code=303)


@router.get("/rp/projects/{project_id}/export.json")
def rp_export(request: Request, project_id: str, user: dict = Depends(auth.require_user)):
    data = _guard(lambda: rp.export(security.clean_form_text(project_id, 40), user))
    governance.record_audit(user["id"], user["role"], "rp_exported", f"/rp/projects/{project_id}")
    return JSONResponse(data, headers={"Content-Disposition": f'attachment; filename="{data["project"]["project_id"]}.json"'})
