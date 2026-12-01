"""JD upload to skills: /org/jd/* (see services/jd_intake.py).

  leader, hr, admin   upload a JD, edit the draft, accept / dismiss / add skills, submit, discard
  leader, hr          approve (go live) or return with a note -- never their own upload under strict SoD
"""
from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import RedirectResponse

from domain import governance
from services import auth, jd_intake, job_profiles, lifecycle_store as store, role_grants, security
from services.jd_intake import JDError
from routes.web import flash, pop_flash, render

router = APIRouter()
EDITORS = jd_intake.EDITORS
APPROVERS = jd_intake.APPROVERS
CONFLICT = {"JD_STATUS", "JD_STALE"}


def _status(exc: JDError) -> int:
    return 409 if exc.code in CONFLICT else (500 if exc.code == "JD_PUBLISH_FAILED" else 400)


def upload_page(request: Request, status_code: int = 200, error: str | None = None, form: dict | None = None):
    return render(request, "org/jd_upload.html", status_code=status_code, error=error, form=form or {},
                  towers=job_profiles.towers(), departments=store.list_departments(), bands=jd_intake.BANDS,
                  recent=jd_intake.list_intakes(), notice=pop_flash(request))


def review_page(request: Request, intake_id: str, user: dict, status_code: int = 200, error: str | None = None):
    try:
        data = jd_intake.get_intake(security.clean_form_text(intake_id, 40), user)
    except JDError as exc:
        raise HTTPException(404, str(exc)) from None
    intake = data["intake"]
    return render(request, "org/jd_review.html", status_code=status_code, error=error, d=data, notice=pop_flash(request),
                  can_approve=user["role"] in APPROVERS, own_upload=intake["uploaded_by"] == user["id"],
                  sod_mode=role_grants.sod_mode(), bands=jd_intake.BANDS)


def _do(request: Request, intake_id: str, user: dict, fn, ok: str):
    try:
        fn()
    except role_grants.SoDError as exc:
        raise HTTPException(403, str(exc)) from None
    except PermissionError:
        raise HTTPException(403, "Access restricted") from None
    except JDError as exc:
        return review_page(request, intake_id, user, status_code=_status(exc), error=str(exc))
    flash(request, ok)
    return RedirectResponse(f"/org/jd/{security.clean_form_text(intake_id, 40)}", status_code=303)


@router.get("/org/jd")
def jd_list(request: Request, user: dict = Depends(auth.require_role(*EDITORS))):
    return upload_page(request)


@router.get("/org/jd/new")
def jd_new(request: Request, user: dict = Depends(auth.require_role(*EDITORS))):
    return upload_page(request)


@router.post("/org/jd")
async def jd_upload(request: Request, user: dict = Depends(auth.require_role(*EDITORS)),
                    jd_file: Annotated[UploadFile | None, File()] = None):
    form = await request.form()
    security.validate_csrf(request, form.get("csrf_token", ""))
    if jd_file is None or not jd_file.filename:
        return upload_page(request, status_code=400, error="Choose the job description file.", form=dict(form))
    data = await jd_file.read(jd_intake.MAX_BYTES + 1)
    basics = []
    for n in range(jd_intake.MAX_BASIC + 1):
        name = form.get(f"basic_skill_{n}")
        if name and str(name).strip():
            basics.append({"skill": str(name), "level": form.get(f"basic_level_{n}") or None, "must": bool(form.get(f"basic_must_{n}"))})
    tower = security.clean_form_text(form.get("tower"), 8)
    dept_id = security.clean_form_text(form.get("dept_id"), 40) or None
    new_dept = security.clean_form_text(form.get("new_department"), 80)
    if new_dept:  # a new department for this job profile
        dept_id = store.ensure_department(new_dept, tower=tower or None, created_by=user["user_id"])
    try:
        intake_id = jd_intake.create_intake(
            file_name=jd_file.filename, data=data, tower=tower,
            dept_id=dept_id, band_id=security.clean_form_text(form.get("band_id"), 4),
            basic_skills=basics, role_name=security.clean_form_text(form.get("role_name"), 120) or None, user=user)
    except PermissionError:
        raise HTTPException(403, "Access restricted") from None
    except JDError as exc:
        if exc.code == "JD_DUPLICATE" and exc.intake_id:
            flash(request, str(exc))
            return RedirectResponse(f"/org/jd/{exc.intake_id}", status_code=303)
        return upload_page(request, status_code=400, error=str(exc), form=dict(form))
    generated_by = jd_intake._intake(intake_id)["generated_by"]
    flash(request, {"agent": "Agent 8 drafted the role skills from the JD. Review each one; nothing goes live until a second person approves.",
                    "rules": "Agent 8 could not produce a checked draft, so these come from keyword rules. Review carefully.",
                    "unavailable": "The AI skill advisor is unavailable. Your basic skills are in the draft; add the rest by hand or redraft later."
                    }.get(generated_by, "Draft ready."))
    return RedirectResponse(f"/org/jd/{intake_id}", status_code=303)


@router.get("/org/jd/{intake_id}")
def jd_review(request: Request, intake_id: str, user: dict = Depends(auth.require_role(*EDITORS))):
    return review_page(request, intake_id, user)


@router.post("/org/jd/{intake_id}/fields")
async def jd_fields(request: Request, intake_id: str, user: dict = Depends(auth.require_role(*EDITORS))):
    form = await request.form()
    security.validate_csrf(request, form.get("csrf_token", ""))
    fields = {k: form.get(k) for k in ("role_name", "summary", "responsibilities", "process_group", "dept_id", "band_id", "tower") if k in form}
    return _do(request, intake_id, user, lambda: jd_intake.update_fields(intake_id, fields, user), "Fields saved.")


@router.post("/org/jd/{intake_id}/skills/{skill_id}/{decision}")
async def jd_skill_decision(request: Request, intake_id: str, skill_id: str, decision: str,
                            user: dict = Depends(auth.require_role(*EDITORS))):
    form = await request.form()
    security.validate_csrf(request, form.get("csrf_token", ""))
    overrides = {k: security.clean_form_text(form.get(k), 400) for k in ("target_level", "behavior_indicator", "capability", "comp_id", "note")
                 if k in form}
    if decision == "accept":
        overrides["is_critical"] = bool(form.get("is_critical"))
    labels = {"accept": "Skill accepted.", "dismiss": "Skill dismissed.", "reopen": "Skill reopened."}
    return _do(request, intake_id, user, lambda: jd_intake.decide_skill(skill_id, decision, overrides, user), labels.get(decision, "Saved."))


@router.post("/org/jd/{intake_id}/review")
async def jd_review_save(request: Request, intake_id: str, user: dict = Depends(auth.require_role(*EDITORS))):
    """The whole skills review in one form: ticked skills are accepted with the person's edits,
    unticked ones dismissed. "Save and submit" also submits the draft for approval."""
    form = await request.form()
    security.validate_csrf(request, form.get("csrf_token", ""))
    decisions = {}
    for sid in form.getlist("skill_ids")[:40]:
        sid = security.clean_form_text(sid, 40)
        if form.get(f"keep_{sid}"):
            level = security.clean_form_text(form.get(f"level_{sid}"), 2)
            decisions[sid] = ("accept", {"target_level": int(level) if level.isdigit() else None,
                                         "is_critical": bool(form.get(f"critical_{sid}")),
                                         "capability": security.clean_form_text(form.get(f"capability_{sid}"), 80),
                                         "behavior_indicator": security.clean_form_text(form.get(f"behavior_{sid}"), 400)})
        else:
            decisions[sid] = ("dismiss", {"note": security.clean_form_text(form.get(f"note_{sid}"), 300)})
    submit_after = bool(form.get("submit_after"))

    def run():
        result = jd_intake.review(intake_id, decisions, user)
        if submit_after:
            jd_intake.submit(intake_id, user)
        return result
    message = ("Review saved and submitted: another leader or HR partner approves it before it goes live." if submit_after
               else "Review saved.")
    return _do(request, intake_id, user, run, message)


@router.post("/org/jd/{intake_id}/skills")
async def jd_add_skill(request: Request, intake_id: str, user: dict = Depends(auth.require_role(*EDITORS))):
    form = await request.form()
    security.validate_csrf(request, form.get("csrf_token", ""))
    item = {k: form.get(k) for k in ("skill", "target_level", "behavior_indicator", "capability")}
    item["is_critical"] = bool(form.get("is_critical"))
    return _do(request, intake_id, user, lambda: jd_intake.add_manual_skill(intake_id, item, user), "Skill added and accepted.")


@router.post("/org/jd/{intake_id}/redraft")
def jd_redraft(request: Request, intake_id: str, csrf_token: Annotated[str, Form()] = "", user: dict = Depends(auth.require_role(*EDITORS))):
    security.validate_csrf(request, csrf_token)
    return _do(request, intake_id, user, lambda: jd_intake.redraft(intake_id, user),
               "Agent 8 redrafted the skills. Accepted and hand-added skills were kept.")


@router.post("/org/jd/{intake_id}/submit")
def jd_submit(request: Request, intake_id: str, csrf_token: Annotated[str, Form()] = "", user: dict = Depends(auth.require_role(*EDITORS))):
    security.validate_csrf(request, csrf_token)
    return _do(request, intake_id, user, lambda: jd_intake.submit(intake_id, user),
               "Submitted for approval. Another leader or HR partner approves it before it goes live.")


@router.post("/org/jd/{intake_id}/return")
def jd_return(request: Request, intake_id: str, note: Annotated[str, Form()] = "", csrf_token: Annotated[str, Form()] = "",
              user: dict = Depends(auth.require_role(*APPROVERS))):
    security.validate_csrf(request, csrf_token)
    return _do(request, intake_id, user, lambda: jd_intake.return_to_draft(intake_id, note, user), "Returned to the uploader with your note.")


@router.post("/org/jd/{intake_id}/discard")
def jd_discard(request: Request, intake_id: str, csrf_token: Annotated[str, Form()] = "", user: dict = Depends(auth.require_role(*EDITORS))):
    security.validate_csrf(request, csrf_token)
    try:
        jd_intake.discard(intake_id, user)
    except PermissionError:
        raise HTTPException(403, "Access restricted") from None
    except JDError as exc:
        return review_page(request, intake_id, user, status_code=_status(exc), error=str(exc))
    flash(request, "Draft discarded.")
    return RedirectResponse("/org/jd", status_code=303)


@router.post("/org/jd/{intake_id}/approve")
def jd_approve(request: Request, intake_id: str, note: Annotated[str, Form()] = "", csrf_token: Annotated[str, Form()] = "",
               user: dict = Depends(auth.require_role(*APPROVERS))):
    security.validate_csrf(request, csrf_token)
    try:
        role_id = jd_intake.approve_and_publish(security.clean_form_text(intake_id, 40), note, user)
    except role_grants.SoDError as exc:
        raise HTTPException(403, str(exc)) from None
    except PermissionError:
        raise HTTPException(403, "Access restricted") from None
    except JDError as exc:
        return review_page(request, intake_id, user, status_code=_status(exc), error=str(exc))
    governance.record_audit(user["id"], user["role"], "jd_approved", f"/org/jd/{intake_id}", details={"role_id": role_id})
    flash(request, "Approved: the job profile is live. SMEs were asked to generate questions for it.")
    return RedirectResponse(f"/org/onboard/{role_id}", status_code=303)
