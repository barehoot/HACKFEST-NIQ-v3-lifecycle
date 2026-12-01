"""
Combined roles on one account (design section 6): a primary role plus granted roles, one ACTIVE
role at a time in user["role"], GET links auto-switch hats, form posts never do, grants expire and
can be revoked, who-holds-a-role lookups include grantees, and separation of duties.

Plus the pilot licence (3-week lock from first launch, password renewal, clock rollback).

Uses the lifecycle suite's throwaway database.
"""
import json
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from test_lifecycle import CSRF, PASSWORD, _token, portal  # noqa: F401 -- portal: the shared fixture

ADMIN = {"id": "A-ONE", "user_id": "A-ONE", "role": "admin", "roles": ["admin"]}
REASON = "14-day capability pilot, lead acts as HRBP, Leader and SME"


@pytest.fixture(scope="module")
def rg(portal):  # noqa: F811
    from services import auth, role_grants
    lead = portal.db.create_user(username="lead.one", email="lead.one@test.local", password=PASSWORD, full_name="Lead One",
                                 role="manager", roles=["hr", "leader", "sme"], grant_reason=REASON, granted_by=ADMIN)
    return SimpleNamespace(portal=portal, grants=role_grants, auth=auth, lead=lead)


def _fake_request(user_id, active=None):
    now = datetime.now().timestamp()
    session = {"user_id": user_id, "login_at": now, "last_seen": now}
    if active:
        session["active_role"] = active
    return SimpleNamespace(session=session)


def test_create_user_with_extra_roles(rg):  # RG-01
    assert rg.grants.effective_roles(rg.lead["user_id"], "manager") == ("manager", "hr", "leader", "sme")
    assert {g["role"] for g in rg.grants.list_grants(rg.lead["user_id"])} == {"hr", "leader", "sme"}


def test_invalid_grant_rolls_back_account(rg):  # RG-02
    with pytest.raises(rg.grants.RoleGrantError) as err:
        rg.portal.db.create_user(username="bad.combo", email="bad.combo@test.local", password=PASSWORD, full_name="Bad Combo",
                                 role="manager", roles=["admin"], grant_reason=REASON, granted_by=ADMIN)
    assert err.value.code == "RG_ADMIN"
    assert not [u for u in rg.portal.db.list_users() if u["username"] == "bad.combo"]


def test_active_role_drives_user_role(rg):  # RG-03
    request = _fake_request(rg.lead["user_id"])
    user = rg.grants.switch(request, "sme")
    assert user["role"] == "sme" and user["primary_role"] == "manager" and request.session["active_role"] == "sme"
    assert rg.auth.get_current_user(request)["role"] == "sme"


def test_get_autoswitches_post_does_not(rg):  # RG-04
    client = rg.portal.login("lead.one")
    page = client.get("/sme/dashboard")
    assert page.status_code == 200 and "Opened as Subject Matter Expert" in page.text
    token = _token(client)
    assert client.post("/account/role", data={"role": "manager", "csrf_token": token}).status_code == 303
    denied = client.post("/sme/questions/Q-NOPE/approve", data={"csrf_token": token})
    assert denied.status_code == 403 and "Switch to Subject Matter Expert and go back" in denied.text


def test_switch_to_unheld_role_refused(rg):  # RG-05
    client = rg.portal.login("lead.one")
    assert client.post("/account/role", data={"role": "admin", "csrf_token": _token(client)}).status_code == 403


def test_expired_grant_drops_role(rg):  # RG-06
    later = (datetime.now(timezone.utc) + timedelta(days=30)).isoformat(timespec="seconds")
    temp = rg.portal.db.create_user(username="temp.sme", email="temp.sme@test.local", password=PASSWORD, full_name="Temp Sme",
                                    role="manager", roles=["sme"], grant_reason=REASON,
                                    grant_expires_at=(datetime.now(timezone.utc) + timedelta(days=14)).date().isoformat(), granted_by=ADMIN)
    assert rg.grants.effective_roles(temp["user_id"], "manager") == ("manager", "sme")
    assert rg.grants.effective_roles(temp["user_id"], "manager", now=later) == ("manager",)
    # A session whose active hat expired falls back to the primary role.
    conn = rg.portal.db.get_conn()
    conn.execute("UPDATE user_role_grant SET expires_at = '2000-01-01T00:00:00+00:00' WHERE user_id = ?", (temp["user_id"],))
    conn.commit()
    conn.close()
    request = _fake_request(temp["user_id"], active="sme")
    assert rg.auth.get_current_user(request)["role"] == "manager" and request.session["active_role"] == "manager"


def test_revoke_active_role_resets_session(rg):  # RG-07
    user = rg.portal.db.create_user(username="revoke.me", email="revoke.me@test.local", password=PASSWORD, full_name="Revoke Me",
                                    role="manager", roles=["sme"], grant_reason=REASON, granted_by=ADMIN)
    client = rg.portal.login("revoke.me")
    assert client.post("/account/role", data={"role": "sme", "csrf_token": _token(client)}).status_code == 303
    grant = rg.grants.list_grants(user["user_id"])[0]
    rg.grants.revoke(grant["grant_id"], by=ADMIN, reason="pilot finished early")
    assert client.get("/sme/dashboard").status_code == 403
    assert client.get("/manager/dashboard").status_code == 200


def test_grantee_receives_role_notifications(rg):  # RG-08
    before = rg.portal.store.unread_count(rg.lead["user_id"])
    from services import skill_advisor
    assert skill_advisor.notify_smes_new_role("AP_sa", "P2P Senior Associate") >= 2
    assert rg.portal.store.unread_count(rg.lead["user_id"]) == before + 1


def test_granted_leader_can_lead_department(rg):  # RG-09
    dept = rg.portal.job_profiles.create_department(name="Pilot Department", tower="AP", description="pilot",
                                                    leader_id=rg.lead["user_id"], user={**ADMIN})
    assert rg.portal.store.departments_led_by(rg.lead["user_id"]) == [dept]


def test_headcount_ignores_grants(rg):  # RG-10
    before = rg.portal.store.headcount()
    rg.grants.grant("M-TWO", "sme", reason=REASON, expires_at=None, by=ADMIN)
    assert rg.portal.store.headcount() == before
    assert "M-TWO" in rg.portal.store.user_ids_with_role("sme")


def test_self_scoring_blocked_in_pilot(rg, monkeypatch):  # RG-11
    monkeypatch.setenv("TALENT360_SOD", "pilot")
    with pytest.raises(rg.grants.SoDError):
        rg.grants.sod_check("cap_confirm", "M-ONE", subject_id="M-ONE")
    assert rg.grants.sod_check("requirement_change_decide", "M-ONE", origin_id="M-ONE", item_id="CHG-X") is True  # flagged, allowed
    monkeypatch.setenv("TALENT360_SOD", "strict")
    with pytest.raises(rg.grants.SoDError):
        rg.grants.sod_check("requirement_change_decide", "M-ONE", origin_id="M-ONE", item_id="CHG-Y")


def test_audit_records_active_role(rg):  # RG-12
    governance = sys.modules["domain.governance"]
    client = rg.portal.login("lead.one")
    assert client.post("/account/role", data={"role": "leader", "csrf_token": _token(client)}).status_code == 303
    events = governance.get_audit_events(20)
    switch = next(e for e in events if e["action"] == "role_switched")
    assert switch["actor_role"] == "leader" and switch["actor_id"] == rg.lead["user_id"]
    post = next(e for e in events if e["action"] == "POST" and e["resource"] == "/account/role")
    assert post["actor_role"] == "leader"


# ---------------------------------------------------------------------------
# Pilot licence (beyond the design's named tests)
# ---------------------------------------------------------------------------

@pytest.fixture()
def lic(rg, tmp_path, monkeypatch):
    from services import licence
    cfg = licence.make_config("Unlock-Pilot-2026!", period_days=21, build_id="test-build")
    path = tmp_path / "licence_config.json"
    path.write_text(json.dumps(cfg), encoding="utf-8")
    monkeypatch.setattr(licence, "CONFIG_PATH", path)
    monkeypatch.setattr(licence, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(licence, "_read_registry", lambda: None)
    monkeypatch.setattr(licence, "_write_registry", lambda raw: None)
    monkeypatch.setattr(licence, "_db_path", lambda: tmp_path / "lic.sqlite")
    licence._cache.update(at=0.0, status=None)
    licence._attempts.clear()
    yield licence
    licence._cache.update(at=0.0, status=None)


def test_licence_locks_after_three_weeks_and_password_renews(lic):
    start = datetime(2026, 12, 1, 9, tzinfo=timezone.utc)
    assert lic.status(now=start)["locked"] is False
    assert lic.status(now=start + timedelta(days=20))["locked"] is False
    assert lic.status(now=start + timedelta(days=21, minutes=1))["locked"] is True
    assert lic.unlock("wrong password", now=start + timedelta(days=22)) is False
    assert lic.unlock("Unlock-Pilot-2026!", now=start + timedelta(days=22)) is True
    renewed = lic.status(now=start + timedelta(days=30))
    assert renewed["locked"] is False and renewed["renewals"] == 1
    assert lic.status(now=start + timedelta(days=43, minutes=1))["locked"] is True


def test_licence_clock_rollback_locks(lic):
    start = datetime(2026, 12, 1, 9, tzinfo=timezone.utc)
    lic.status(now=start + timedelta(days=10))
    assert lic.status(now=start + timedelta(days=2))["reason"] == "clock"


def test_licence_state_survives_one_copy_deleted(lic, tmp_path):
    start = datetime(2026, 12, 1, 9, tzinfo=timezone.utc)
    lic.status(now=start)
    (tmp_path / "state" / "licence.json").unlink()
    assert lic.status(now=start + timedelta(days=22))["locked"] is True  # the database copy still holds the start


def test_licence_gate_redirects_every_page(rg, lic, monkeypatch):
    client = rg.portal.login("lead.one")
    token = _token(client)
    monkeypatch.setattr(lic, "status", lambda **k: {"enabled": True, "locked": True, "reason": "expired",
                                                     "expires_at": datetime.now(timezone.utc), "days_left": 0, "renewals": 0})
    assert client.get("/manager/dashboard").headers["location"] == "/licence"
    assert client.post("/account/role", data={"role": "sme", "csrf_token": token}).status_code == 423
    page = client.get("/licence")
    assert page.status_code == 423 and "pilot period has ended" in page.text and "/licence/unlock" in page.text
