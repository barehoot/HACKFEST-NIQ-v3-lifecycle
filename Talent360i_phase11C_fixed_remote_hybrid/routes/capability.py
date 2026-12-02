"""GDO capability framework: grades, capability cycles (Tier 1 with work tasks, Tier 2 interview,
assessor confirmation, decision), the scorecard, team heatmap, leader metrics, the SME item queue
and the capability training catalogue.

Who can do what (enforced again in services/capability.py):
  manager (own reports), leader, hr, admin   set a person's band, start / cancel a cycle, see the heatmap
  the person (subject)                        sits Tier 1 and the Tier 2 interview
  the cycle's assessor                        confirms DEEP / AI INTERVIEW scores and decides (never their own cycle)
  another manager / leader / hr               second-scores a selected competency
  sme, admin                                  generate and approve Tier 1 items
"""
from __future__ import annotations

import json
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse

from domain import governance
from services import api_client, auth, capability, capability_training, db, integrity, lifecycle_store, role_grants, security
from services import capability_store as store
from services.backend_api import BackendAPIError
from services.capability_store import CapabilityError
from routes.web import flash, pop_flash, render

router = APIRouter()
MANAGERS = ("manager", "leader", "hr", "admin")
SME = ("sme", "admin")


def _error_status(exc: CapabilityError) -> int:
    return getattr(exc, "status", 400) or 400


def _guard(fn):
    try:
        return fn()
    except role_grants.SoDError as exc:
        raise HTTPException(403, str(exc)) from None
    except PermissionError as exc:
        raise HTTPException(403, str(exc) if str(exc) != "Access restricted" else "Access restricted") from None


# ---------------------------------------------------------------------------
# Lists, bands, start
# ---------------------------------------------------------------------------

@router.get("/cap/my")
def cap_my(request: Request, user: dict = Depends(auth.require_user)):
    mine = store.list_cycles(user_ids=[user["id"]])
    # The assessments this person reviews: as the named reviewer or as the line manager.
    assessing = [c for c in store.list_cycles(limit=500) if c["status"] != "cancelled" and capability.is_reviewer(c, user)]
    return render(request, "capability/my.html", mine=mine, assessing=assessing, band=store.get_band(user["id"]),
                  notice=pop_flash(request), verdicts={c["cap_cycle_id"]: _verdict(c) for c in mine + assessing})


def _verdict(cycle: dict) -> str:
    if cycle["status"] == "decided" and cycle.get("verdict_json"):
        return capability.verdict_text(json.loads(cycle["verdict_json"]))
    return {"tier1": "Tier 1 test to sit", "tier2": "Tier 2 workplace simulation", "confirming": "With the manager for review",
            "cancelled": "Cancelled"}.get(cycle["status"], cycle["status"])


def cycles_page(request: Request, user: dict, status_code: int = 200, error: str | None = None):
    try:
        fw = store.require_framework()
    except CapabilityError as exc:
        return render(request, "capability/cycles.html", status_code=_error_status(exc), error=str(exc), people=[], cycles=[],
                      bands=[], assessors=[], person_bands={}, verdicts={})
    people = capability.people_in_scope(user)
    ids = [p["user_id"] for p in people]
    cycles = store.list_cycles(user_ids=ids) if user["role"] == "manager" else store.list_cycles()
    return render(request, "capability/cycles.html", status_code=status_code, error=error, notice=pop_flash(request),
                  people=people, person_bands=store.bands_for(ids), bands=store.bands(fw["framework_id"]),
                  assessors=capability.assessor_options(), cycles=cycles, verdicts={c["cap_cycle_id"]: _verdict(c) for c in cycles},
                  framework=fw)


@router.get("/cap/cycles")
def cap_cycles(request: Request, user: dict = Depends(auth.require_role(*MANAGERS))):
    return cycles_page(request, user)


@router.post("/cap/bands")
def cap_set_band_form(request: Request, person: Annotated[str, Form()] = "", band_id: Annotated[str, Form()] = "",
                      csrf_token: Annotated[str, Form()] = "", user: dict = Depends(auth.require_role(*MANAGERS))):
    return cap_set_band(request, person, band_id, csrf_token, user)


@router.post("/people/{user_id}/band")
def cap_set_band(request: Request, user_id: str, band_id: Annotated[str, Form()] = "", csrf_token: Annotated[str, Form()] = "",
                 user: dict = Depends(auth.require_role(*MANAGERS))):
    security.validate_csrf(request, csrf_token)
    try:
        _guard(lambda: capability.set_band(security.clean_form_text(user_id, 80), security.clean_form_text(band_id, 4), user))
    except CapabilityError as exc:
        return cycles_page(request, user, status_code=_error_status(exc), error=str(exc))
    flash(request, "Band saved.")
    return RedirectResponse("/cap/cycles", status_code=303)


@router.post("/cap/cycles")
def cap_start(request: Request, person_id: Annotated[str, Form()] = "", target_band: Annotated[str, Form()] = "",
              assessor_id: Annotated[str, Form()] = "", csrf_token: Annotated[str, Form()] = "",
              user: dict = Depends(auth.require_role(*MANAGERS))):
    security.validate_csrf(request, csrf_token)
    try:
        cycle_id = _guard(lambda: capability.start_cycle(
            user_id=security.clean_form_text(person_id, 80), target_band=security.clean_form_text(target_band, 4) or None,
            assessor_id=security.clean_form_text(assessor_id, 80) or None, user=user))
    except CapabilityError as exc:
        return cycles_page(request, user, status_code=_error_status(exc), error=str(exc))
    flash(request, "Capability cycle started. The person was notified to sit Tier 1.")
    return RedirectResponse(f"/cap/cycles/{cycle_id}", status_code=303)


@router.post("/cap/cycles/{cycle_id}/cancel")
def cap_cancel(request: Request, cycle_id: str, reason: Annotated[str, Form()] = "", csrf_token: Annotated[str, Form()] = "",
               user: dict = Depends(auth.require_role(*MANAGERS))):
    security.validate_csrf(request, csrf_token)
    try:
        _guard(lambda: capability.cancel_cycle(cycle_id, reason, user))
    except CapabilityError as exc:
        flash(request, str(exc))
        return RedirectResponse(f"/cap/cycles/{security.clean_form_text(cycle_id, 40)}", status_code=303)
    flash(request, "Cycle cancelled.")
    return RedirectResponse("/cap/cycles", status_code=303)


# ---------------------------------------------------------------------------
# Scorecard
# ---------------------------------------------------------------------------

@router.get("/cap/cycles/{cycle_id}")
def cap_scorecard(request: Request, cycle_id: str, user: dict = Depends(auth.require_user)):
    try:
        card = _guard(lambda: capability.scorecard(security.clean_form_text(cycle_id, 40), user))
    except CapabilityError as exc:
        raise HTTPException(_error_status(exc), str(exc)) from None
    cycle = card["cycle"]
    return render(request, "capability/scorecard.html", card=card, notice=pop_flash(request),
                  is_subject=user["id"] == cycle["user_id"], is_assessor=capability.is_reviewer(cycle, user),
                  can_manage=capability.can_manage(cycle, user))


# ---------------------------------------------------------------------------
# Tier 1
# ---------------------------------------------------------------------------

LIMIT_FLASH = ("This part of your assessment was submitted automatically because the integrity strike limit was "
               "reached. Your assessor will review it with the record of what happened.")


def _end_for_integrity(request: Request, cycle_id: str, stage: str, user: dict):
    target = _guard(lambda: capability.end_for_integrity(cycle_id, stage, user))
    flash(request, LIMIT_FLASH)
    return RedirectResponse(target, status_code=303)


@router.get("/cap/cycles/{cycle_id}/tier1")
def cap_tier1(request: Request, cycle_id: str, user: dict = Depends(auth.require_user)):
    cycle_id = security.clean_form_text(cycle_id, 40)
    try:
        paper = _guard(lambda: capability.tier1_paper(cycle_id, user))
    except CapabilityError as exc:
        flash(request, str(exc))
        return RedirectResponse(f"/cap/cycles/{cycle_id}", status_code=303)
    if integrity.locked(cycle_id):  # the strike limit was reached and the page closed before it could submit
        return _end_for_integrity(request, cycle_id, "tier1", user)
    return render(request, "capability/tier1.html", paper=paper, proctoring=integrity.client_view(cycle_id, "tier1"))


@router.post("/cap/cycles/{cycle_id}/tier1")
async def cap_tier1_submit(request: Request, cycle_id: str, user: dict = Depends(auth.require_user)):
    form = await request.form()
    security.validate_csrf(request, form.get("csrf_token", ""))
    answers = {k[2:]: security.clean_form_text(v, 1) for k, v in form.items() if k.startswith("q_")}
    # Part A job-skill questions (bank ids): s_<question_id>
    skill_answers = {security.clean_form_text(k[2:], 40): security.clean_form_text(v, 1) for k, v in form.items()
                     if k.startswith("s_")}
    flags = []
    for key, value in form.items():
        if key.startswith("flag_") and value:
            row = key[5:]
            if row.isdigit():
                flags.append({"row": int(row), "col": security.clean_form_text(value, 20)})
    # Part C work tasks: the text / code is kept as typed (indentation matters); length-capped in the service.
    work = {}
    for key, value in form.items():
        if key.startswith("work_") and not key.startswith("work_lang_"):
            task_id = security.clean_form_text(key[5:], 20)
            work[task_id] = {"text": str(value or ""), "language": security.clean_form_text(form.get(f"work_lang_{task_id}"), 20)}
    try:
        browser_counts = {"away": security.clean_form_text(form.get("integrity_away"), 6),
                          "blocked_copy_paste": security.clean_form_text(form.get("integrity_paste"), 6)}
        _guard(lambda: capability.submit_tier1(security.clean_form_text(cycle_id, 40), answers, flags[:100], user,
                                               browser_counts, work=dict(list(work.items())[:4]),
                                               skill_answers=dict(list(skill_answers.items())[:40])))
    except CapabilityError as exc:
        flash(request, str(exc))
        return RedirectResponse(f"/cap/cycles/{security.clean_form_text(cycle_id, 40)}", status_code=303)
    capability.prepare_simulation_soon(security.clean_form_text(cycle_id, 40))
    flash(request, LIMIT_FLASH if integrity.locked(security.clean_form_text(cycle_id, 40)) else
          "You exited Tier 1; your answers were submitted as they stood. Next: Tier 2, the workplace simulation."
          if form.get("exit") else "Tier 1 is submitted. Next: Tier 2, the workplace simulation.")
    return RedirectResponse(f"/cap/cycles/{security.clean_form_text(cycle_id, 40)}", status_code=303)


# ---------------------------------------------------------------------------
# Tier 2 interview
# ---------------------------------------------------------------------------

@router.get("/cap/cycles/{cycle_id}/interview/{comp_id}")
def cap_interview(request: Request, cycle_id: str, comp_id: str, user: dict = Depends(auth.require_user)):
    cycle_id = security.clean_form_text(cycle_id, 40)
    cycle = store.get_cycle(cycle_id)
    if cycle and cycle["user_id"] == user["id"] and cycle["status"] == "tier2" and integrity.locked(cycle_id):
        return _end_for_integrity(request, cycle_id, "interview", user)
    try:
        view = _guard(lambda: capability.interview_view(cycle_id, security.clean_form_text(comp_id, 4), user))
    except CapabilityError as exc:
        flash(request, str(exc))
        return RedirectResponse(f"/cap/cycles/{cycle_id}", status_code=303)
    return render(request, "capability/interview.html", view=view, notice=view["notice"] or pop_flash(request),
                  proctoring=integrity.client_view(cycle_id, "interview"))


# ---------------------------------------------------------------------------
# Tier 2 workplace simulation (proctored; stage "interview" on the integrity record)
# ---------------------------------------------------------------------------

def simulation_page(request: Request, cycle_id: str, user: dict, status_code: int = 200, error: str | None = None):
    view = _guard(lambda: capability.simulation_view(cycle_id, user))
    return render(request, "capability/simulation.html", status_code=status_code, view=view, error=error,
                  notice=pop_flash(request), proctoring=integrity.client_view(cycle_id, "interview"))


@router.get("/cap/cycles/{cycle_id}/simulation")
def cap_simulation(request: Request, cycle_id: str, user: dict = Depends(auth.require_user)):
    cycle_id = security.clean_form_text(cycle_id, 40)
    cycle = store.get_cycle(cycle_id)
    if cycle and cycle["user_id"] == user["id"] and cycle["status"] == "tier2" and integrity.locked(cycle_id):
        return _end_for_integrity(request, cycle_id, "interview", user)
    try:
        return simulation_page(request, cycle_id, user)
    except CapabilityError as exc:
        flash(request, str(exc))
        return RedirectResponse(f"/cap/cycles/{cycle_id}", status_code=303)


@router.post("/cap/cycles/{cycle_id}/simulation/respond")
async def cap_simulation_respond(request: Request, cycle_id: str, user: dict = Depends(auth.require_user)):
    form = await request.form()
    security.validate_csrf(request, form.get("csrf_token", ""))
    cycle_id = security.clean_form_text(cycle_id, 40)
    # Browser typing telemetry for the AI-use check (as in the skill assessment); anything malformed is dropped.
    meta = {k: min(int(str(form.get(k))), cap) for k, cap in (
        ("paste_chars", 100_000), ("paste_events", 1_000), ("active_seconds", 86_400), ("typed_chars", 100_000),
        ("inserted_chars", 100_000), ("corrections", 100_000), ("long_pauses", 1_000)) if str(form.get(k) or "").strip().isdigit()}
    try:
        _guard(lambda: capability.simulation_respond(
            cycle_id, security.clean_form_text(form.get("question_id"), 120), security.clean_multiline_text(form.get("response"), 3000),
            meta, user, timed_out=bool(form.get("timed_out"))))
    except CapabilityError as exc:
        return simulation_page(request, cycle_id, user, status_code=_error_status(exc), error=str(exc))
    return RedirectResponse(f"/cap/cycles/{cycle_id}/simulation#latest", status_code=303)


@router.post("/cap/cycles/{cycle_id}/simulation/finish")
def cap_simulation_finish(request: Request, cycle_id: str, question_id: Annotated[str, Form()] = "",
                          csrf_token: Annotated[str, Form()] = "", user: dict = Depends(auth.require_user)):
    security.validate_csrf(request, csrf_token)
    cycle_id = security.clean_form_text(cycle_id, 40)
    try:
        _guard(lambda: capability.simulation_finish(cycle_id, security.clean_form_text(question_id, 120), user))
    except CapabilityError as exc:
        return simulation_page(request, cycle_id, user, status_code=_error_status(exc), error=str(exc))
    return RedirectResponse(f"/cap/cycles/{cycle_id}/simulation#latest", status_code=303)


@router.post("/cap/cycles/{cycle_id}/simulation/submit")
def cap_simulation_submit(request: Request, cycle_id: str, csrf_token: Annotated[str, Form()] = "",
                          user: dict = Depends(auth.require_user)):
    security.validate_csrf(request, csrf_token)
    cycle_id = security.clean_form_text(cycle_id, 40)
    try:
        notice = _guard(lambda: capability.simulation_submit(cycle_id, user))
    except CapabilityError as exc:
        return simulation_page(request, cycle_id, user, status_code=_error_status(exc), error=str(exc))
    flash(request, notice)
    return RedirectResponse(f"/cap/cycles/{cycle_id}", status_code=303)


@router.post("/cap/cycles/{cycle_id}/exit")
def cap_exit(request: Request, cycle_id: str, csrf_token: Annotated[str, Form()] = "", user: dict = Depends(auth.require_user)):
    """Exit from inside the proctored interview (offered on every warning and pause screen)."""
    security.validate_csrf(request, csrf_token)
    try:
        target = _guard(lambda: capability.exit_stage(security.clean_form_text(cycle_id, 40), user))
    except CapabilityError as exc:
        raise HTTPException(_error_status(exc), str(exc)) from None
    flash(request, "You exited the workplace simulation. What you answered was kept and goes to your assessor.")
    return RedirectResponse(target, status_code=303)


@router.post("/cap/integrity/{cycle_id}")
async def cap_integrity_events(request: Request, cycle_id: str, user: dict = Depends(auth.require_user)):
    """Proctoring reports from Tier 1 and the Tier 2 interview (static/js/proctor.js), with the same
    rules, strikes and penalties as the skill assessment."""
    body = await request.body()
    if len(body) > 16_000:
        raise HTTPException(413, "Too much data")
    try:
        payload = json.loads(body or b"{}")
    except ValueError:
        raise HTTPException(400, "Malformed report") from None
    if not isinstance(payload, dict):
        raise HTTPException(400, "Malformed report")
    security.validate_csrf(request, str(payload.get("csrf_token") or ""))
    stage = payload.get("stage")
    if stage not in integrity.CAP_STAGE_STATUS:
        raise HTTPException(400, "Unknown stage")
    cycle = store.get_cycle(security.clean_form_text(cycle_id, 40))
    if not cycle or cycle["user_id"] != user["id"] or cycle["status"] != integrity.CAP_STAGE_STATUS[stage]:
        return JSONResponse({"ignored": True})  # e.g. a closing page's beacon after the stage moved on
    events = payload.get("events") if isinstance(payload.get("events"), list) else []
    result = integrity.record(capability.integrity_subject(cycle), stage, events)
    if result["limit"]:
        governance.record_audit(user["id"], user["role"], "integrity_strike_limit", f"/cap/integrity/{cycle['cap_cycle_id']}",
                                details={"stage": stage, "strikes": result["strikes"]})
        if stage == "interview":
            result["redirect"] = _guard(lambda: capability.end_for_integrity(cycle["cap_cycle_id"], stage, user))
            flash(request, LIMIT_FLASH)
        else:
            result["action"] = "submit_mcq"  # the page submits Tier 1 as it stands
    return JSONResponse(result)


@router.post("/cap/cycles/{cycle_id}/interview/{comp_id}")
def cap_interview_post(request: Request, cycle_id: str, comp_id: str, answer: Annotated[str, Form()] = "",
                       finish: Annotated[str, Form()] = "", timed_out: Annotated[str, Form()] = "",
                       csrf_token: Annotated[str, Form()] = "", user: dict = Depends(auth.require_user)):
    security.validate_csrf(request, csrf_token)
    cycle_id, comp_id = security.clean_form_text(cycle_id, 40), security.clean_form_text(comp_id, 4)
    try:
        notice = _guard(lambda: capability.interview_answer(cycle_id, comp_id, security.clean_multiline_text(answer, 3000), user,
                                                            finish=bool(finish), timed_out=bool(timed_out)))
    except CapabilityError as exc:
        flash(request, str(exc))
        return RedirectResponse(f"/cap/cycles/{cycle_id}/interview/{comp_id}", status_code=303)
    if notice:
        flash(request, notice)
    iv = store.get_interview(cycle_id, comp_id)
    if iv and iv["status"] != "open":
        nxt = next((t for t in capability.interview_targets(store.get_cycle(cycle_id))
                    if t["interview"] and t["interview"]["status"] == "open"), None)
        if nxt:
            return RedirectResponse(f"/cap/cycles/{cycle_id}/interview/{nxt['comp_id']}", status_code=303)
        return RedirectResponse(f"/cap/cycles/{cycle_id}", status_code=303)
    return RedirectResponse(f"/cap/cycles/{cycle_id}/interview/{comp_id}#latest", status_code=303)


# ---------------------------------------------------------------------------
# Assessor: confirm, second score, decide
# ---------------------------------------------------------------------------

def confirm_page(request: Request, cycle_id: str, user: dict, status_code: int = 200, error: str | None = None):
    view = _guard(lambda: capability.confirm_view(security.clean_form_text(cycle_id, 40), user))
    return render(request, "capability/confirm.html", status_code=status_code, view=view, error=error,
                  verdict=capability.verdict_text(view["readiness"]), notice=pop_flash(request))


@router.get("/cap/cycles/{cycle_id}/confirm")
def cap_confirm(request: Request, cycle_id: str, user: dict = Depends(auth.require_user)):
    # The manager's review page replaced the separate confirm step.
    cycle_id = security.clean_form_text(cycle_id, 40)
    try:
        _guard(lambda: capability.confirm_view(cycle_id, user))
    except CapabilityError as exc:
        raise HTTPException(_error_status(exc), str(exc)) from None
    return RedirectResponse(f"/cap/cycles/{cycle_id}/review", status_code=303)


def review_page(request: Request, cycle_id: str, user: dict, status_code: int = 200, error: str | None = None):
    view = _guard(lambda: capability.review_view(security.clean_form_text(cycle_id, 40), user))
    return render(request, "capability/review.html", status_code=status_code, view=view, error=error,
                  notice=pop_flash(request),
                  verdict=capability.verdict_text(view["verdict"]) if view["verdict"] else None)


@router.get("/cap/cycles/{cycle_id}/review")
def cap_review(request: Request, cycle_id: str, user: dict = Depends(auth.require_user)):
    try:
        return review_page(request, cycle_id, user)
    except CapabilityError as exc:
        raise HTTPException(_error_status(exc), str(exc)) from None


@router.post("/cap/cycles/{cycle_id}/review")
async def cap_review_post(request: Request, cycle_id: str, user: dict = Depends(auth.require_user)):
    form = await request.form()
    security.validate_csrf(request, form.get("csrf_token", ""))
    cycle_id = security.clean_form_text(cycle_id, 40)
    certify = [security.clean_form_text(c, 200) for c in form.getlist("certify")[:40]]
    try:
        result = _guard(lambda: capability.review_decide(cycle_id, dict(form), certify, user))
    except CapabilityError as exc:
        return review_page(request, cycle_id, user, status_code=_error_status(exc), error=str(exc))
    person = (store.get_cycle(cycle_id) or {}).get("person_name") or "the employee"
    certified = sum(1 for r in result["recorded"] if r["basis"] == "certified")
    gaps = sum(1 for r in result["recorded"] if r["basis"] == "gap")
    msg = {"approved": f"Approved {person}: {certified} skill level(s) certified" + (f", {gaps} gap(s) recorded" if gaps else ""),
           "rejected": f"Reviewed {person}: {gaps} confirmed gap(s) recorded",
           "sent_back": f"Sent {person}'s assessment back for a retake"}[result["decision"]]
    if result["training"]:
        msg += f"; {len(result['training'])} training session(s) from the catalogue booked on their calendar"
    flash(request, msg + ".")
    return RedirectResponse("/manager/validations" if user["role"] == "manager" else f"/cap/cycles/{cycle_id}", status_code=303)


@router.post("/cap/cycles/{cycle_id}/confirm")
async def cap_confirm_post(request: Request, cycle_id: str, user: dict = Depends(auth.require_user)):
    form = await request.form()
    security.validate_csrf(request, form.get("csrf_token", ""))
    try:
        written = _guard(lambda: capability.confirm_scores(security.clean_form_text(cycle_id, 40), dict(form), user))
        levels = _guard(lambda: capability.confirm_skill_levels(security.clean_form_text(cycle_id, 40), dict(form), user))
    except CapabilityError as exc:
        return confirm_page(request, cycle_id, user, status_code=_error_status(exc), error=str(exc))
    flash(request, f"Saved {written} capability score(s) and {levels} job-skill level(s).")
    return RedirectResponse(f"/cap/cycles/{security.clean_form_text(cycle_id, 40)}/confirm", status_code=303)


@router.post("/cap/cycles/{cycle_id}/second-score")
async def cap_second_score(request: Request, cycle_id: str, user: dict = Depends(auth.require_role("manager", "leader", "hr"))):
    form = await request.form()
    security.validate_csrf(request, form.get("csrf_token", ""))
    cycle_id = security.clean_form_text(cycle_id, 40)
    try:
        written = _guard(lambda: capability.second_score(cycle_id, security.clean_form_text(form.get("comp_id"), 4), dict(form), user))
    except CapabilityError as exc:
        flash(request, str(exc))
        return RedirectResponse(f"/cap/cycles/{cycle_id}", status_code=303)
    flash(request, f"Second score recorded ({written} skill(s)). It feeds assessor agreement only, never the verdict.")
    return RedirectResponse(f"/cap/cycles/{cycle_id}", status_code=303)


@router.post("/cap/cycles/{cycle_id}/decide")
def cap_decide(request: Request, cycle_id: str, override: Annotated[str, Form()] = "", csrf_token: Annotated[str, Form()] = "",
               user: dict = Depends(auth.require_user)):
    security.validate_csrf(request, csrf_token)
    cycle_id = security.clean_form_text(cycle_id, 40)
    try:
        _guard(lambda: capability.decide_cycle(cycle_id, user, override=override))
    except CapabilityError as exc:
        return confirm_page(request, cycle_id, user, status_code=_error_status(exc), error=str(exc))
    verdict = capability.verdict_text(json.loads(store.get_cycle(cycle_id)["verdict_json"]))
    flash(request, f"Decided: {verdict}. The verdict is frozen; the job-skill levels went to the skill record and "
                   "the gaps became development actions.")
    return RedirectResponse(f"/cap/cycles/{security.clean_form_text(cycle_id, 40)}", status_code=303)


# ---------------------------------------------------------------------------
# Heatmap, metrics, framework
# ---------------------------------------------------------------------------

@router.get("/cap/heatmap")
def cap_heatmap(request: Request, band: str = "", dept: str = "", user: dict = Depends(auth.require_role(*MANAGERS))):
    band, dept = security.clean_form_text(band, 4), security.clean_form_text(dept, 40)
    try:
        if user["role"] == "manager":
            data = capability.team_heatmap(user["id"], None, band or None)
        elif user["role"] == "leader":
            led = lifecycle_store.departments_led_by(user["id"])
            chosen = dept if dept in led else (led[0] if len(led) == 1 and not dept else (dept or None))
            if led and chosen not in led:
                chosen = led[0]
            data = capability.team_heatmap(None, chosen, band or None)
        else:
            data = capability.team_heatmap(None, dept or None, band or None)
    except CapabilityError as exc:
        raise HTTPException(_error_status(exc), str(exc)) from None
    return render(request, "capability/heatmap.html", data=data, selected_band=band, selected_dept=dept,
                  departments=lifecycle_store.list_departments() if user["role"] in ("leader", "hr", "admin") else [])


@router.get("/cap/metrics")
def cap_metrics(request: Request, dept: str = "", user: dict = Depends(auth.require_role("leader", "hr", "admin"))):
    try:
        metrics = capability.leader_metrics(security.clean_form_text(dept, 40) or None)
    except CapabilityError as exc:
        raise HTTPException(_error_status(exc), str(exc)) from None
    return render(request, "capability/metrics.html", m=metrics, departments=lifecycle_store.list_departments(),
                  selected_dept=security.clean_form_text(dept, 40))


@router.get("/cap/framework")
def cap_framework(request: Request, user: dict = Depends(auth.require_user)):
    try:
        fw = store.require_framework()
    except CapabilityError as exc:
        raise HTTPException(_error_status(exc), str(exc)) from None
    return render(request, "capability/framework.html", fw=fw, comps=store.competencies(fw["framework_id"]),
                  bands=store.bands(fw["framework_id"]), expectations=store.all_expectations(fw["framework_id"]))


# ---------------------------------------------------------------------------
# Capability training catalogue (generated from the framework)
# ---------------------------------------------------------------------------

# Internal: leaders, HR and admins review the catalogue; employees and managers get the courses through
# their training plan and the assignments, not by browsing it.
CATALOGUE_ROLES = ("leader", "hr", "admin")


@router.get("/cap/training")
def cap_training(request: Request, comp: str = "", tier: str = "", user: dict = Depends(auth.require_role(*CATALOGUE_ROLES))):
    comp = comp if comp in {f"C{n}" for n in range(1, 13)} else ""
    tier = tier if tier in ("F", "P", "A") else ""
    try:
        fw = store.require_framework()
    except CapabilityError as exc:
        raise HTTPException(_error_status(exc), str(exc)) from None
    if not capability_training.courses():
        capability_training.generate(fw["framework_id"])  # first visit on a database seeded before the catalogue existed
    listed = capability_training.courses(comp or None, tier or None)
    return render(request, "capability/training.html", groups=capability_training.by_pillar(listed), total=len(listed),
                  comps=store.competencies(fw["framework_id"]), tiers=capability_training.TIERS, comp=comp, tier=tier,
                  mine=capability_training.recommended(user["id"]), band=store.get_band(user["id"]), notice=pop_flash(request))


@router.get("/cap/training/{course_id}")
def cap_training_course(request: Request, course_id: str, user: dict = Depends(auth.require_role(*CATALOGUE_ROLES))):
    course = capability_training.get_course(security.clean_form_text(course_id, 20))
    if not course:
        raise HTTPException(404, "Course not found")
    return render(request, "capability/course.html", course=course)


@router.post("/cap/training/regenerate")
def cap_training_regenerate(request: Request, csrf_token: Annotated[str, Form()] = "",
                            user: dict = Depends(auth.require_role(*CATALOGUE_ROLES))):
    security.validate_csrf(request, csrf_token)
    capability_training.generate()
    governance.record_audit(user["id"], user["role"], "cap_training_generated", "/cap/training")
    flash(request, "The training catalogue is up to date with the active framework.")
    return RedirectResponse("/cap/training", status_code=303)


# ---------------------------------------------------------------------------
# SME: capability Tier 1 items
# ---------------------------------------------------------------------------

def items_page(request: Request, status_code: int = 200, error: str | None = None):
    fw = store.require_framework()
    return render(request, "capability/items.html", status_code=status_code, error=error, notice=pop_flash(request),
                  pending=store.cap_items(status="pending"), approved=store.cap_items(status="approved"),
                  comps=store.competencies(fw["framework_id"]), bands=store.bands(fw["framework_id"]))


@router.get("/cap/items")
def cap_items(request: Request, user: dict = Depends(auth.require_role(*SME))):
    try:
        return items_page(request)
    except CapabilityError as exc:
        raise HTTPException(_error_status(exc), str(exc)) from None


@router.post("/cap/items/generate")
def cap_items_generate(request: Request, comp_skill: Annotated[str, Form()] = "", band_id: Annotated[str, Form()] = "",
                       item_type: Annotated[str, Form()] = "mcq", n: Annotated[int, Form()] = 3,
                       csrf_token: Annotated[str, Form()] = "", user: dict = Depends(auth.require_role(*SME))):
    security.validate_csrf(request, csrf_token)
    fw = store.require_framework()
    comp_id, _, code = security.clean_form_text(comp_skill, 8).partition("/")
    item_type = item_type if item_type in ("mcq", "sjt", "policy") else "mcq"
    comp = next((c for c in store.competencies(fw["framework_id"]) if c["comp_id"] == comp_id), None)
    skill = next((s for s in (comp or {}).get("skills", []) if s["skill_code"] == code), None)
    band = store.band(fw["framework_id"], security.clean_form_text(band_id, 4))
    if not comp or not skill or not band:
        return items_page(request, status_code=400, error="Choose a competency skill and a band.")
    if item_type == "policy" and comp_id != "C3":
        return items_page(request, status_code=400, error="Policy items belong to C3 (the Responsible-AI gate).")
    exp = store.expectations(fw["framework_id"], band["band_id"])[comp_id]
    anchor = store.anchors(fw["framework_id"], comp_id).get(exp["expected_level"], {})
    payload = {"comp": {"comp_id": comp_id, "name": comp["name"], "question": comp["question"],
                        "skills": [{"skill_code": s["skill_code"], "kind": s["kind"], "name": s["name"]} for s in comp["skills"]]},
               "skill": {"skill_code": code, "kind": skill["kind"], "name": skill["name"]},
               "band": {"band_id": band["band_id"], "title": band["title"], "scope": band["scope"],
                        "expected_level": exp["expected_level"], "depth": exp["depth"]},
               "anchor": {"level": exp["expected_level"], **anchor}, "item_type": item_type, "n": max(1, min(5, int(n or 3)))}
    try:
        result = api_client.backend_cap_items(payload) or {}
    except BackendAPIError:
        return items_page(request, status_code=503, error="The AI item writer is unavailable right now. Try again shortly.")
    items = [i for i in result.get("items") or [] if isinstance(i, dict) and i.get("stem") and len(i.get("options") or []) == 4]
    ids = store.insert_cap_items(items, created_by=user["id"], status="pending", source="generated")
    governance.record_audit(user["id"], user["role"], "cap_items_generated", "/cap/items/generate",
                            details={"comp": comp_id, "skill": code, "type": item_type, "count": len(ids)})
    flash(request, f"Agent 2 wrote {len(ids)} item(s). Review each below; nothing is used until an SME approves it.")
    return RedirectResponse("/cap/items", status_code=303)


@router.post("/cap/items/{question_id}/{decision}")
def cap_item_decide(request: Request, question_id: str, decision: str, csrf_token: Annotated[str, Form()] = "",
                    user: dict = Depends(auth.require_role(*SME))):
    security.validate_csrf(request, csrf_token)
    if decision not in ("approve", "reject"):
        raise HTTPException(404, "Not found")
    if not db.decide_bank_question(security.clean_form_text(question_id, 40), "approved" if decision == "approve" else "rejected",
                                   user["id"]):
        raise HTTPException(404, "Item not found or already decided")
    governance.record_audit(user["id"], user["role"], f"cap_item_{decision}", f"/cap/items/{question_id}")
    return RedirectResponse("/cap/items", status_code=303)
