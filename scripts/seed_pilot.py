"""
seed_pilot.py

One-laptop capability pilot set-up (design 6, 8.3), idempotent -- run on every start of the
packaged build, it only does something the first time:

  - the pilot lead's ONE account: primary role manager, granted HR, Leader and SME roles that
    expire 14 days after this first run (combined roles; the admin can revoke or extend them)
  - a "GDO Capability Pilot" department led by that account, and the lead's band (M5)
  - bands for the demo manager's synthetic team (B2 / P3 / P5), so cycles, the scorecard and the
    heatmap can be tried on day one; the real team is added in Admin -> Users with the lead as manager

    python scripts/seed_pilot.py      (needs TALENT360_PILOT_LEAD_PASSWORD in .env)
"""
from __future__ import annotations

import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
PORTAL = ROOT / "Talent360i_phase11C_fixed_remote_hybrid"
sys.path.insert(0, str(PORTAL))
load_dotenv(ROOT / ".env")

from services import capability_store, db, lifecycle_store, role_grants  # noqa: E402

LEAD_USERNAME = "pilot.lead"
GRANTS = ("hr", "leader", "sme")
REASON = "14-day capability pilot: the lead acts as HR Business Partner, Leader and SME on one account"
DEMO_TEAM_BANDS = ("P3", "P5", "B2")
SYSTEM_ADMIN = {"id": "A001", "user_id": "A001", "role": "admin", "roles": ["admin"]}


def main() -> int:
    password = os.getenv("TALENT360_PILOT_LEAD_PASSWORD", "")
    if len(password) < 12:
        print("seed_pilot: TALENT360_PILOT_LEAD_PASSWORD is not set; skipping the pilot lead account.")
        return 0
    lifecycle_store.ensure_schema()
    role_grants.ensure_schema()
    capability_store.ensure_schema()
    users = {u["username"]: u for u in db.list_users()}
    if not db.get_user(SYSTEM_ADMIN["id"]):
        print("seed_pilot: the demo admin account (A001) is missing; run seed_users.py first.")
        return 1
    lead = users.get(LEAD_USERNAME)
    if not lead:
        expiry = (datetime.now(timezone.utc) + timedelta(days=14)).isoformat(timespec="seconds")
        lead = db.create_user(username=LEAD_USERNAME, email="pilot.lead@talent360.local", password=password, full_name="Pilot Lead",
                              role="manager", department="GDO Capability Pilot", job_title="Team Lead (M5)", roles=list(GRANTS),
                              grant_reason=REASON, grant_expires_at=expiry, granted_by=SYSTEM_ADMIN)
        print(f"seed_pilot: created {LEAD_USERNAME} (manager + {', '.join(GRANTS)} until {expiry[:10]}).")
    if not capability_store.get_band(lead["user_id"]):
        capability_store.set_band(lead["user_id"], "M5", SYSTEM_ADMIN["id"])
    departments = {d["name"]: d for d in lifecycle_store.list_departments()}
    if "GDO Capability Pilot" not in departments:
        lifecycle_store.create_department(name="GDO Capability Pilot", tower=None, description="One-laptop capability pilot",
                                          leader_id=lead["user_id"], created_by=SYSTEM_ADMIN["id"])
    team = [u for u in db.list_users() if u.get("manager_id") == "M001" and u["role"] == "employee"]
    banded = capability_store.bands_for([u["user_id"] for u in team])
    for n, person in enumerate(team):
        if person["user_id"] not in banded:
            capability_store.set_band(person["user_id"], DEMO_TEAM_BANDS[n % len(DEMO_TEAM_BANDS)], SYSTEM_ADMIN["id"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
