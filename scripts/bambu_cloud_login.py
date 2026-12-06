#!/usr/bin/env python3
"""Run this yourself: `python3 bambu_cloud_login.py`. Do NOT ask Claude to run it.

It logs into your Bambu Lab account (the same login as Bambu Handy / the Bambu Studio
cloud sign-in) and saves an access token so bambu-mcp can start prints over Bambu's cloud
MQTT broker -- the same channel Bambu Handy uses -- instead of needing Developer Mode.

Your email and password go straight from this script to Bambu's own login server
(api.bambulab.com). They are never sent to Claude, never written to any file, and never
leave this process. Only the resulting access token is saved, to:
    ~/Documents/3d printing/bambu-mcp/.cache/cloud_auth.json  (readable by you only)

This is a best-effort implementation based on reverse-engineered, third-party docs of
Bambu's cloud API (not official Bambu documentation), since Bambu does not publish one.
It may break if Bambu changes their login flow. If it fails, nothing on your account or
printer is changed; just tell Claude and keep using Developer Mode or Bambu Studio instead.
"""
from __future__ import annotations

import base64
import getpass
import json
import sys
import time
from pathlib import Path
from urllib import error, request

API = "https://api.bambulab.com"
OUT = Path(__file__).resolve().parent.parent / ".cache/cloud_auth.json"

# Bambu's cloud sits behind Cloudflare, which rejects requests with no client identity (e.g. Python's default
# User-Agent): a blocked request gets back a 403. This script identifies itself honestly as its own client
# ("bambu-mcp") using the same X-BBL-* header layout the other open-source clients use. It does NOT pretend to be
# OrcaSlicer or Bambu Studio: Bambu blocked that identity in Nov 2026 after third-party tools reused it.
HEADERS = {
    "User-Agent": "bambu-mcp/0.1",
    "X-BBL-Client-Name": "bambu-mcp",
    "X-BBL-Client-Type": "homeautomation",
    "X-BBL-Client-Version": "00.01.00.00",
    "X-BBL-Language": "en-US",
    "X-BBL-OS-Type": "macos",
    "X-BBL-Agent-Version": "00.01.00.00",
    "X-BBL-Executable-info": "{}",
    "X-BBL-Agent-OS-Type": "macos",
    "Accept": "application/json",
}


def blocked_page_hint(raw: bytes) -> str:
    """Safe one-line description of a non-JSON error page (title/first words only)."""
    import re
    t = raw.decode("utf-8", "ignore")
    m = re.search(r"<title>(.*?)</title>", t, re.S | re.I)
    text = m.group(1) if m else re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", t))
    return text.strip()[:100] or "empty"


def post(path: str, body: dict | None, headers: dict | None = None, method: str = "POST") -> tuple[int, dict, dict, bytes]:
    data = json.dumps(body).encode() if body is not None else None
    req = request.Request(API + path, data=data, method=method,
                          headers={**({"Content-Type": "application/json"} if data is not None else {}), **HEADERS, **(headers or {})})
    try:
        with request.urlopen(req, timeout=15) as r:
            raw = r.read()
            return r.status, dict(r.headers), (json.loads(raw) if raw else {}), raw
    except error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, dict(e.headers), (json.loads(raw) if raw else {}), raw
        except Exception:
            return e.code, dict(e.headers), {}, raw


def expiry_from(resp: dict, token: str) -> float | None:
    """When the login stops working: Bambu's own expiresIn, else the token's exp claim. None if unknown."""
    try:
        if resp.get("expiresIn"):
            return time.time() + float(resp["expiresIn"])
        parts = token.split(".")
        if len(parts) == 3:
            claims = json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)))
            if claims.get("exp"):
                return float(claims["exp"])
    except Exception:  # noqa: BLE001
        pass
    return None


def _as_username(v) -> str:
    s = str(v).strip()
    if s.startswith("u_") and s[2:].isdigit():
        return s
    return f"u_{s}" if s.isdigit() else ""


def find_username(token: str, notes: list[str]) -> str:
    """Work out the cloud MQTT username (u_<digits>). `notes` collects safe diagnostics: shapes only, never values."""
    parts = token.split(".")
    notes.append(f"token has {len(parts)} dot-separated part(s)")
    if len(parts) == 3:
        try:
            payload = parts[1] + "=" * (-len(parts[1]) % 4)
            claims = json.loads(base64.urlsafe_b64decode(payload))
            notes.append(f"token claim names: {sorted(claims)}")
            for k in ("username", "uid", "userId", "user_id", "sub"):
                if claims.get(k) and _as_username(claims[k]):
                    return _as_username(claims[k])
        except Exception as e:  # noqa: BLE001
            notes.append(f"could not decode token payload ({type(e).__name__})")
    auth = {"Authorization": f"Bearer {token}"}
    for path in ("/v1/design-user-service/my/preference", "/v1/design-user-service/my/profile",
                 "/v1/user-service/my/profile"):
        status, _, body, raw = post(path, None, auth, method="GET")
        shape = sorted(body) if isinstance(body, dict) else type(body).__name__
        notes.append(f"GET {path} -> HTTP {status}, " + (f"fields {shape}" if body else f"{len(raw)} bytes, not JSON, page says: {blocked_page_hint(raw)!r}"))
        if isinstance(body, dict):
            for k in ("uid", "userId", "user_id", "id", "uidStr"):
                if body.get(k) and _as_username(body[k]):
                    return _as_username(body[k])
    return ""


def main() -> int:
    print(__doc__)
    email = input("Bambu Lab account email: ").strip()
    password = getpass.getpass("Password (not shown, not sent anywhere but Bambu's server): ")

    status, _, resp, raw = post("/v1/user-service/user/login", {"account": email, "password": password, "apiError": ""})
    token = resp.get("accessToken")

    if not token and resp.get("loginType") == "verifyCode":
        post("/v1/user-service/user/sendemail/code", {"email": email, "type": "codeLogin"})
        code = input("Bambu Lab emailed you a verification code. Enter it: ").strip()
        status, _, resp, raw = post("/v1/user-service/user/login", {"account": email, "code": code})
        token = resp.get("accessToken")

    if not token and resp.get("loginType") == "tfa":
        print("Your account has two-factor authentication on. This script doesn't support that yet.")
        print("Turn off 2FA temporarily, or use Developer Mode instead of the cloud route.")
        return 1

    if not token:
        if status == 403 and not raw:
            print("Login failed (HTTP 403, empty response) -- this is Cloudflare blocking the request before it "
                  "reaches Bambu's login code at all, not a wrong password (a wrong password gets a JSON error "
                  "with a message). This can happen if Bambu's Cloudflare rules change again; there's no "
                  "password issue to fix here. Nothing was saved. Your account and printer are unaffected.")
        else:
            print(f"Login failed (HTTP {status}): {resp or raw}")
            print("Nothing was saved. Your account and printer are unaffected.")
        return 1

    notes: list[str] = []
    username = find_username(token, notes)
    if not username:
        print("Logged in, but couldn't work out your MQTT username. Not saving anything. Diagnostics (field names "
              "only, no passwords, tokens or values) -- paste these to Claude:")
        for n in notes:
            print("  -", n)
        return 1

    expires_at = expiry_from(resp, token)
    saved = {"username": username, "access_token": token, "saved_at": time.time()}
    if expires_at:
        saved["expires_at"] = expires_at
    if resp.get("refreshToken"):
        saved["refresh_token"] = resp["refreshToken"]
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(saved))
    OUT.chmod(0o600)
    print(f"\nSaved. {OUT} now holds your cloud username and access token (mode 600, you only).")
    if expires_at:
        hrs = (expires_at - time.time()) / 3600
        print(f"Bambu says this login lasts about {hrs:.0f} hours ({hrs / 24:.1f} days). Re-run this script after that.")
    else:
        print("Bambu didn't say how long this login lasts; bambu-mcp will assume about 24 hours.")

    # Verify the token works with the cloud REST API (the new print path)
    print("\nVerifying cloud API access...")
    auth_hdr = {"Authorization": f"Bearer {token}"}
    try:
        bind_status, _, bind_resp, bind_raw = post("/v1/iot-service/api/user/bind", None, auth_hdr, method="GET")
    except Exception as e:  # noqa: BLE001  (login is already saved; a network hiccup here shouldn't look fatal)
        bind_status, bind_resp = 0, {}
        print(f"  ✗ Couldn't reach Bambu to check printers ({type(e).__name__}); login is saved anyway.")
    if not isinstance(bind_resp, dict):
        bind_resp = {"_value": bind_resp}
    if bind_status == 200:
        devices = bind_resp.get("devices") or []
        if not devices:
            for k, v in bind_resp.items():
                if isinstance(v, list) and v and isinstance(v[0], dict) and "dev_id" in v[0]:
                    devices = v
                    break
        if devices:
            print(f"  ✓ Found {len(devices)} bound printer(s):")
            for d in devices:
                print(f"    - {d.get('dev_name', '?')} ({d.get('dev_id', '?')}) "
                      f"model={d.get('dev_model_name', '?')} online={d.get('dev_online', '?')}")
        else:
            print("  ✓ API access works, but no printers found in response (fields: " + str(sorted(bind_resp)) + ")")
    else:
        print(f"  ✗ GET /bind returned HTTP {bind_status} — cloud print may not work, but login saved anyway. "
              f"Reply fields: {sorted(bind_resp) if bind_resp else 'none'}")

    try:
        upload_status, _, upload_resp, _ = post("/v1/iot-service/api/user/upload?filename=test.3mf&size=1024",
                                               None, auth_hdr, method="GET")
    except Exception as e:  # noqa: BLE001
        upload_status, upload_resp = 0, {}
        print(f"  Upload URL test couldn't connect ({type(e).__name__})")
    if not isinstance(upload_resp, dict):
        upload_resp = {"_value": upload_resp}
    if upload_status == 200 and (upload_resp.get("urls") or upload_resp.get("data")):
        print("  ✓ Upload URL endpoint works — cloud printing should work!")
    else:
        print(f"  Upload URL test: HTTP {upload_status}, response fields: {sorted(upload_resp) if upload_resp else 'none'}")

    print("\nTell Claude you've logged in; it can now start prints through Bambu's cloud REST API — "
          "the same path Studio uses. No Developer Mode needed.")
    print("Login response fields (names only):", sorted(resp))
    return 0


if __name__ == "__main__":
    sys.exit(main())
