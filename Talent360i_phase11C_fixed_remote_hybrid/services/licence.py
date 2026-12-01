"""Pilot licence: the packaged one-laptop build runs for a fixed period (21 days) from its FIRST
launch, then locks until someone enters the unlock password, which renews it for another period.

Active only when licence_config.json exists next to start.py (the Windows build writes it); a
developer checkout and the test suite never see a lock.

  start / renewal time  kept in three places, each HMAC-signed: %LOCALAPPDATA%\\Talent360i\\licence.json,
                        the registry (HKCU\\Software\\Talent360i\\Pilot) and the app database. The earliest
                        valid start wins, so deleting one copy doesn't reset the clock.
  clock rollback        the latest time ever seen is stored too; a clock more than a day behind it locks
                        the app (setting the PC's date back doesn't extend the pilot).
  unlock password       only a PBKDF2-SHA256 hash and salt are stored; 5 wrong attempts lock the form
                        for 5 minutes.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CONFIG_PATH = Path(os.getenv("TALENT360_LICENCE_CONFIG") or ROOT / "licence_config.json")
STATE_DIR = Path(os.getenv("TALENT360_LICENCE_DIR") or Path(os.getenv("LOCALAPPDATA") or Path.home()) / "Talent360i")
REG_PATH = r"Software\Talent360i\Pilot"
ROLLBACK_TOLERANCE = timedelta(days=1)
MAX_ATTEMPTS, ATTEMPT_WINDOW = 5, 300
_LOCK = threading.Lock()
_attempts: list[float] = []
_cache: dict = {"at": 0.0, "status": None}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def config() -> dict | None:
    try:
        cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return cfg if cfg.get("enabled") and cfg.get("pw_hash") and cfg.get("secret") else None


def enabled() -> bool:
    return config() is not None


def _sign(cfg: dict, payload: dict) -> str:
    body = json.dumps(payload, sort_keys=True).encode()
    return hmac.new(bytes.fromhex(cfg["secret"]), body, hashlib.sha256).hexdigest()


def _pack(cfg: dict, state: dict) -> str:
    return json.dumps({**state, "sig": _sign(cfg, state)}, sort_keys=True)


def _unpack(cfg: dict, raw: str | None) -> dict | None:
    if not raw:
        return None
    try:
        data = json.loads(raw)
        sig = data.pop("sig")
    except (ValueError, KeyError, TypeError, AttributeError):
        return None
    if not isinstance(sig, str) or not hmac.compare_digest(sig, _sign(cfg, data)) or data.get("build") != cfg.get("build_id"):
        return None
    return data


# ---------------------------------------------------------------------------
# The three copies of the state
# ---------------------------------------------------------------------------

def _read_file() -> str | None:
    try:
        return (STATE_DIR / "licence.json").read_text(encoding="utf-8")
    except OSError:
        return None


def _write_file(raw: str) -> None:
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        (STATE_DIR / "licence.json").write_text(raw, encoding="utf-8")
    except OSError:
        pass


def _read_registry() -> str | None:
    try:
        import winreg  # Windows only

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, REG_PATH) as key:
            return winreg.QueryValueEx(key, "state")[0]
    except (ImportError, OSError):
        return None


def _write_registry(raw: str) -> None:
    try:
        import winreg

        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, REG_PATH) as key:
            winreg.SetValueEx(key, "state", 0, winreg.REG_SZ, raw)
    except (ImportError, OSError):
        pass


def _db_path() -> Path:
    return Path(os.getenv("TALENT360_DB_PATH") or ROOT / "db" / "talent360i.sqlite")


def _read_db() -> str | None:
    try:
        conn = sqlite3.connect(_db_path(), timeout=5)
        try:
            conn.execute("CREATE TABLE IF NOT EXISTS licence_state (id INTEGER PRIMARY KEY CHECK(id = 1), state TEXT NOT NULL)")
            row = conn.execute("SELECT state FROM licence_state WHERE id = 1").fetchone()
            return row[0] if row else None
        finally:
            conn.close()
    except sqlite3.Error:
        return None


def _write_db(raw: str) -> None:
    try:
        conn = sqlite3.connect(_db_path(), timeout=5)
        try:
            conn.execute("CREATE TABLE IF NOT EXISTS licence_state (id INTEGER PRIMARY KEY CHECK(id = 1), state TEXT NOT NULL)")
            conn.execute("INSERT INTO licence_state (id, state) VALUES (1, ?) ON CONFLICT(id) DO UPDATE SET state = excluded.state", (raw,))
            conn.commit()
        finally:
            conn.close()
    except sqlite3.Error:
        pass


def _load(cfg: dict) -> dict | None:
    states = [s for s in (_unpack(cfg, r) for r in (_read_file(), _read_registry(), _read_db())) if s]
    if not states:
        return None
    # The earliest period start and the latest time ever seen, across every surviving copy.
    period = min(states, key=lambda s: s["period_start"])
    if any(s.get("renewals", 0) > period.get("renewals", 0) for s in states):
        period = max(states, key=lambda s: (s.get("renewals", 0), s["period_start"]))
    return {**period, "first_launch": min(s["first_launch"] for s in states), "max_seen": max(s["max_seen"] for s in states)}


def _save(cfg: dict, state: dict) -> None:
    raw = _pack(cfg, state)
    _write_file(raw)
    _write_registry(raw)
    _write_db(raw)


# ---------------------------------------------------------------------------
# Status, unlock, banner
# ---------------------------------------------------------------------------

def status(*, now: datetime | None = None, refresh: bool = False) -> dict:
    """{"enabled", "locked", "reason", "expires_at", "days_left"}; cached for 30 s."""
    cfg = config()
    if not cfg:
        return {"enabled": False, "locked": False}
    if now is None and not refresh and _cache["status"] and time.monotonic() - _cache["at"] < 30:
        return _cache["status"]
    moment = now or _now()
    stamp = moment.isoformat(timespec="seconds")
    with _LOCK:
        state = _load(cfg)
        if state is None:
            state = {"build": cfg["build_id"], "first_launch": stamp, "period_start": stamp, "max_seen": stamp, "renewals": 0}
        period = timedelta(days=int(cfg.get("period_days", 21)))
        expires = datetime.fromisoformat(state["period_start"]) + period
        rolled_back = moment + ROLLBACK_TOLERANCE < datetime.fromisoformat(state["max_seen"])
        state["max_seen"] = max(state["max_seen"], stamp)
        _save(cfg, state)
    locked = rolled_back or moment >= expires
    result = {"enabled": True, "locked": locked, "reason": "clock" if rolled_back else ("expired" if locked else ""),
              "expires_at": expires, "days_left": max(0, (expires - moment).days + (1 if (expires - moment).seconds else 0)),
              "first_launch": state["first_launch"], "renewals": state.get("renewals", 0)}
    if now is None:
        _cache.update(at=time.monotonic(), status=result)
    return result


def _hash(cfg: dict, password: str) -> str:
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(cfg["pw_salt"]), int(cfg.get("iterations", 300_000))).hex()


def attempts_blocked() -> bool:
    cutoff = time.monotonic() - ATTEMPT_WINDOW
    with _LOCK:
        _attempts[:] = [t for t in _attempts if t > cutoff]
        return len(_attempts) >= MAX_ATTEMPTS


def unlock(password: str, *, now: datetime | None = None) -> bool:
    """Right password -> a new period starts now (another period_days). Wrong -> False."""
    cfg = config()
    if not cfg:
        return True
    if attempts_blocked():
        return False
    if not hmac.compare_digest(_hash(cfg, password[:200]), cfg["pw_hash"]):
        with _LOCK:
            _attempts.append(time.monotonic())
        return False
    moment = (now or _now()).isoformat(timespec="seconds")
    with _LOCK:
        state = _load(cfg) or {"build": cfg["build_id"], "first_launch": moment, "renewals": 0}
        state.update(period_start=moment, max_seen=max(state.get("max_seen", moment), moment), renewals=state.get("renewals", 0) + 1)
        _save(cfg, state)
        _attempts.clear()
    _cache.update(at=0.0, status=None)
    return True


def banner() -> dict | None:
    """A warning on every page in the last 5 days of the period."""
    try:
        s = status()
    except Exception:  # noqa: BLE001 -- the banner never breaks a page
        return None
    if not s.get("enabled") or s.get("locked") or s["days_left"] > 5:
        return None
    when = s["expires_at"].astimezone().strftime("%a %d %b %Y, %H:%M")
    return {"urgent": s["days_left"] <= 2,
            "text": f"Pilot licence: {s['days_left']} day(s) left. Talent 360i locks on {when} until the unlock password is entered."}


def make_config(password: str, *, period_days: int = 21, build_id: str | None = None) -> dict:
    """Used by the Windows build script: the config with only the password's hash."""
    salt = secrets.token_bytes(16)
    iterations = 300_000
    return {"enabled": True, "period_days": period_days, "build_id": build_id or secrets.token_hex(8),
            "secret": secrets.token_hex(32), "pw_salt": salt.hex(), "iterations": iterations,
            "pw_hash": hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations).hex()}
