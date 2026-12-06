"""Reads the token file scripts/bambu_cloud_login.py writes, and can silently refresh
an expiring token using the saved refresh_token (no re-login, no password, doesn't kick
Bambu Studio's session).

This module never asks for, collects, or transmits the user's Bambu account password --
only the user's own login script (run by them, in their own terminal) does that."""
from __future__ import annotations

import json
import time
from pathlib import Path
from urllib import error, request

from .debuglog import log as _dlog

_log = _dlog.getChild("cloud_auth")

TOKEN_FILE = Path(__file__).resolve().parents[2] / ".cache/cloud_auth.json"
API = "https://api.bambulab.com"

_HEADERS = {
    "User-Agent": "bambu-mcp/0.1",
    "X-BBL-Client-Name": "bambu-mcp",
    "X-BBL-Client-Type": "homeautomation",
    "X-BBL-Client-Version": "00.01.00.00",
    "Content-Type": "application/json",
    "Accept": "application/json",
}


def _save(d: dict) -> None:
    TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    TOKEN_FILE.write_text(json.dumps(d))
    TOKEN_FILE.chmod(0o600)


def load() -> dict | None:
    if not TOKEN_FILE.exists():
        return None
    try:
        d = json.loads(TOKEN_FILE.read_text())
    except Exception:
        return None
    if not d.get("username") or not d.get("access_token"):
        return None
    return d


def token_age_hours() -> float | None:
    if not TOKEN_FILE.exists():
        return None
    return (time.time() - TOKEN_FILE.stat().st_mtime) / 3600


def hours_left() -> float | None:
    """Hours until the saved login expires (Bambu's own figure if the login script recorded one, else a 23h guess)."""
    d = load()
    if not d:
        return None
    if d.get("expires_at"):
        return (float(d["expires_at"]) - time.time()) / 3600
    return 23 - (token_age_hours() or 0)


def refresh_if_needed() -> dict | None:
    """If the token is about to expire (< 24h left) and we have a refresh_token, silently
    get a new access_token without a full re-login. This doesn't create a new session,
    so it won't kick Bambu Studio out. Returns the (possibly refreshed) auth dict, or None."""
    d = load()
    if not d:
        return None
    left = hours_left()
    if left is not None and left > 24:
        return d
    rt = d.get("refresh_token")
    if not rt:
        _log.info("Token expiring in %.1fh but no refresh_token saved", left or 0)
        return d
    _log.info("Token expiring in %.1fh, attempting refresh", left or 0)
    try:
        body = json.dumps({"refreshToken": rt}).encode()
        req = request.Request(f"{API}/v1/user-service/user/refreshtoken", data=body,
                              method="POST", headers=_HEADERS)
        with request.urlopen(req, timeout=15) as resp:
            rdata = json.loads(resp.read())
    except error.HTTPError as e:
        _log.warning("Token refresh failed (HTTP %d)", e.code)
        return d
    except Exception as e:  # noqa: BLE001
        _log.warning("Token refresh failed: %s: %s", type(e).__name__, e)
        return d
    new_token = rdata.get("accessToken")
    if not new_token:
        _log.warning("Refresh response had no accessToken (fields: %s)", sorted(rdata))
        return d
    d["access_token"] = new_token
    if rdata.get("refreshToken"):
        d["refresh_token"] = rdata["refreshToken"]
    if rdata.get("expiresIn"):
        d["expires_at"] = time.time() + float(rdata["expiresIn"])
    d["last_refreshed"] = time.time()
    _save(d)
    _log.info("Token refreshed successfully, new expiry in %.0fh",
              (d.get("expires_at", 0) - time.time()) / 3600 if d.get("expires_at") else 0)
    return d
