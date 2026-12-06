"""Cloud print via Bambu Lab's cloud MQTT broker -- the same channel Bambu Handy uses.

Flow:
  1. Get presigned S3 URLs from Bambu's cloud REST API
  2. Upload the sliced 3MF to S3
  3. Publish a project_file MQTT command through Bambu's cloud broker
     (us.mqtt.bambulab.com), which authorises and relays it to the printer.

This keeps the printer in normal (cloud) mode: Bambu Studio, Handy, and cloud printing
all work normally.  No Developer Mode or LAN-only needed.

Auth: the user's Bambu account access token (from scripts/bambu_cloud_login.py).
Every request and response is logged (redacted) through debuglog; see debuglog.py.
"""
from __future__ import annotations

import http.client
import json
import re
import ssl
import threading
import time
import traceback
from pathlib import Path
from urllib import error, parse, request

import paho.mqtt.client as mqtt

from .debuglog import dump, log as _root_log, redact_str

log = _root_log.getChild("cloud")

API_US = "https://api.bambulab.com"
API_CN = "https://api.bambulab.cn"

# Honest client identity — same headers the login script uses.
_HEADERS = {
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
# Response headers worth keeping in the log (Cloudflare / request ids help tell a block from an API error)
_KEEP_RESP_HEADERS = {"date", "content-type", "content-length", "server", "cf-ray", "cf-mitigated",
                      "x-request-id", "x-amz-request-id", "x-amz-id-2", "retry-after", "www-authenticate"}


def _api(region: str = "US") -> str:
    return API_CN if region == "China" else API_US


def _resp_headers(h) -> dict:
    try:
        return {k: v for k, v in dict(h).items() if k.lower() in _KEEP_RESP_HEADERS}
    except Exception:  # noqa: BLE001
        return {}


def _parse_json(raw: bytes) -> dict:
    """Always return a dict: non-object JSON is wrapped, non-JSON gives {}."""
    if not raw:
        return {}
    try:
        v = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return {}
    return v if isinstance(v, dict) else {"_value": v}


def _page_hint(raw: bytes) -> str:
    """Title / first words of an HTML error page (e.g. a Cloudflare block), for the log."""
    t = raw[:20000].decode("utf-8", "ignore")
    m = re.search(r"<title>(.*?)</title>", t, re.S | re.I)
    text = m.group(1) if m else re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", t))
    return text.strip()[:150]


def _req(method: str, url: str, body: dict | bytes | None = None,
         token: str | None = None, content_type: str | None = None,
         timeout: float = 30) -> tuple[int, dict, bytes]:
    """Low-level HTTP helper for Bambu's API. Returns (status, response_dict, raw_bytes).
    Network errors (DNS, timeout, TLS) are logged and re-raised."""
    if isinstance(body, dict):
        data = json.dumps(body).encode()
        ct = "application/json"
    elif isinstance(body, bytes):
        data = body
        ct = content_type or "application/octet-stream"
    else:
        data = None
        ct = None

    headers = {**_HEADERS}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if ct:
        headers["Content-Type"] = ct

    log.debug("HTTP %s %s | headers=%s | body=%s", method, url, dump(headers),
              dump(body) if isinstance(body, dict) else (f"<{len(data)} bytes>" if data else "none"))
    r = request.Request(url, data=data, method=method, headers=headers)
    t0 = time.monotonic()
    try:
        with request.urlopen(r, timeout=timeout) as resp:
            raw = resp.read()
            status, rh = resp.status, resp.headers
    except error.HTTPError as e:
        raw = e.read() or b""
        status, rh = e.code, e.headers
    except Exception as e:  # noqa: BLE001
        log.error("HTTP %s %s failed after %.2fs: %s: %s\n%s", method, url, time.monotonic() - t0,
                  type(e).__name__, e, traceback.format_exc())
        raise
    parsed = _parse_json(raw)
    log.debug("HTTP %s %s -> %d in %.2fs | resp_headers=%s | body=%s", method, url, status,
              time.monotonic() - t0, dump(_resp_headers(rh)),
              dump(parsed) if parsed or not raw else f"<{len(raw)} bytes non-JSON: {_page_hint(raw)!r}>")
    return status, parsed, raw


def _put_presigned(url: str, data: bytes, content_type: str | None, timeout: float) -> tuple[int, bytes, dict]:
    """PUT to an S3 presigned URL sending exactly Host, Content-Length and (optionally) Content-Type.
    urllib can't do this: it always adds a Content-Type, which can break the presigned signature."""
    p = parse.urlsplit(url)
    path = p.path + (f"?{p.query}" if p.query else "")
    conn_cls = http.client.HTTPSConnection if p.scheme == "https" else http.client.HTTPConnection
    kw = {"context": ssl.create_default_context()} if p.scheme == "https" else {}
    conn = conn_cls(p.netloc, timeout=timeout, **kw)
    sent_headers = {"Content-Length": str(len(data))}
    if content_type:
        sent_headers["Content-Type"] = content_type
    log.debug("S3 PUT %s | %d bytes | headers=%s", url, len(data), sent_headers)
    t0 = time.monotonic()
    try:
        conn.putrequest("PUT", path, skip_accept_encoding=True)
        for k, v in sent_headers.items():
            conn.putheader(k, v)
        conn.endheaders()
        conn.send(data)
        resp = conn.getresponse()
        body = resp.read()
        rh = _resp_headers(resp.headers)
        status = resp.status
    except Exception as e:  # noqa: BLE001
        log.error("S3 PUT %s failed after %.2fs: %s: %s\n%s", url, time.monotonic() - t0, type(e).__name__, e,
                  traceback.format_exc())
        raise
    finally:
        conn.close()
    log.debug("S3 PUT -> %d in %.2fs | resp_headers=%s | s3_error=%s", status, time.monotonic() - t0,
              dump(rh), _s3_error(body) if status >= 300 else "-")
    return status, body, rh


def _s3_error(body: bytes) -> str:
    """Just the <Code> and <Message> of an S3 XML error (the rest can echo signed request details)."""
    t = body[:8000].decode("utf-8", "ignore")
    code = re.search(r"<Code>(.*?)</Code>", t, re.S)
    msg = re.search(r"<Message>(.*?)</Message>", t, re.S)
    if code or msg:
        return f"{code.group(1) if code else '?'}: {msg.group(1) if msg else ''}".strip()
    return redact_str(t[:300]) or "empty body"


# ------------------------------------------------------------------ device lookup

def get_bound_devices(token: str, region: str = "US") -> list[dict]:
    """List the user's bound printers (dev_id, name, model, online status)."""
    status, body, raw = _req("GET", f"{_api(region)}/v1/iot-service/api/user/bind", token=token)
    if status != 200:
        raise RuntimeError(f"GET bind failed (HTTP {status}): {body or _page_hint(raw)}")
    devices = body.get("devices") or (body.get("data") or {}).get("devices") or []
    if not devices:
        for v in body.values():
            if isinstance(v, list) and v and isinstance(v[0], dict) and "dev_id" in v[0]:
                devices = v
                break
    return [d for d in devices if isinstance(d, dict)]


# ------------------------------------------------------------------ upload to S3

def get_upload_urls(token: str, filename: str, size: int, region: str = "US") -> dict:
    """Get presigned S3 upload URLs from Bambu's cloud."""
    query = parse.urlencode({"filename": filename, "size": size})
    url = f"{_api(region)}/v1/iot-service/api/user/upload?{query}"
    status, body, raw = _req("GET", url, token=token)
    if status != 200:
        raise RuntimeError(f"GET upload URLs failed (HTTP {status}): "
                           f"{redact_str(json.dumps(body)) if body else _page_hint(raw)}")
    return body


def upload_file(token: str, local_path: Path, region: str = "US") -> dict:
    """Upload a 3MF to Bambu's cloud via S3 presigned URLs. Returns upload metadata."""
    file_bytes = local_path.read_bytes()
    file_size = len(file_bytes)
    filename = local_path.name
    log.info("Cloud upload: %s (%d bytes)", filename, file_size)

    urls_resp = get_upload_urls(token, filename, file_size, region)
    urls = urls_resp.get("urls") or (urls_resp.get("data") or {}).get("urls") or []
    urls = [u for u in urls if isinstance(u, dict)]
    log.debug("Upload URL entries: %s", dump([{k: v for k, v in u.items()} for u in urls]))
    if not urls:
        raise RuntimeError(f"No upload URLs in Bambu's reply (fields: {sorted(urls_resp)})")

    file_url = next((u.get("url") for u in urls if u.get("type") == "filename"), None)
    size_url = next((u.get("url") for u in urls if u.get("type") == "size"), None)
    if not file_url:
        file_url = urls[0].get("url")
        log.warning("No url of type 'filename'; using the first entry (type %r)", urls[0].get("type"))
    if not file_url:
        raise RuntimeError(f"Could not find a file upload URL (entry types: {[u.get('type') for u in urls]})")

    # PUT the file bytes with no Content-Type, matching what the presigned URL was signed for.
    status, body, _ = _put_presigned(file_url, file_bytes, None, timeout=300)
    if status not in (200, 201, 204):
        raise RuntimeError(f"S3 file upload failed (HTTP {status}): {_s3_error(body)}")

    if size_url:
        try:
            s_status, s_body, _ = _put_presigned(size_url, str(file_size).encode(), "text/plain", timeout=30)
            if s_status not in (200, 201, 204):
                log.warning("Size PUT returned HTTP %d (%s); continuing", s_status, _s3_error(s_body))
        except Exception as e:  # noqa: BLE001
            log.warning("Size PUT failed (non-fatal): %s: %s", type(e).__name__, e)
    else:
        log.info("No url of type 'size' returned; skipped the size PUT")

    return {**urls_resp, "uploaded": True, "filename": filename, "size": file_size, "file_url": file_url}


# ------------------------------------------------------------------ cloud MQTT print start

MQTT_US = "us.mqtt.bambulab.com"
MQTT_CN = "cn.mqtt.bambulab.com"


def _mqtt_host(region: str = "US") -> str:
    return MQTT_CN if region == "China" else MQTT_US


def mqtt_start_print(username: str, token: str, device_id: str, *,
                     file_url: str, filename: str, plate: int = 1,
                     job_name: str = "", md5: str = "",
                     use_ams: bool = False, ams_mapping: list[int] | None = None,
                     bed_leveling: bool = True, timelapse: bool = False,
                     flow_calibration: bool = False,
                     region: str = "US", wait: float = 30.0) -> dict:
    """Publish a project_file command through Bambu's cloud MQTT broker.

    This is the same channel Bambu Handy uses: authenticate with the user's cloud
    username (u_<digits>) and access token, publish to device/<serial>/request.
    The cloud broker authorises the command and relays it to the printer.
    """
    seq = str(int(time.time()))
    mapping = list(ams_mapping) if ams_mapping is not None else []

    cmd = {"print": {
        "sequence_id": seq,
        "command": "project_file",
        "param": f"Metadata/plate_{plate}.gcode",
        "url": file_url,
        "file": filename,
        "subtask_name": job_name or filename,
        "md5": md5,
        "project_id": "0",
        "profile_id": "0",
        "task_id": "0",
        "subtask_id": "0",
        "bed_type": "auto",
        "bed_leveling": bed_leveling,
        "flow_cali": flow_calibration,
        "vibration_cali": True,
        "layer_inspect": False,
        "timelapse": timelapse,
        "use_ams": use_ams,
        "ams_mapping": mapping,
    }}

    out: dict = {"replies": [], "state": None, "sent": False}
    done = threading.Event()
    baseline = threading.Event()
    pushall = json.dumps({"pushing": {"sequence_id": "0", "command": "pushall", "version": 1, "push_target": 1}})
    sent_at = 0.0

    def on_connect(c, userdata, flags, rc, props=None):
        log.debug("cloud MQTT connected: rc=%s flags=%s", rc, flags)
        if rc != 0:
            rc_map = {1: "wrong protocol", 2: "rejected id", 3: "server unavailable",
                      4: "bad username/password", 5: "not authorised"}
            out["error"] = f"Cloud MQTT connect refused (rc {rc}: {rc_map.get(rc, 'unknown')})"
            baseline.set()
            done.set()
            return
        c.subscribe(f"device/{device_id}/report")
        c.publish(f"device/{device_id}/request", pushall)

    def on_message(c, userdata, msg):
        try:
            full = json.loads(msg.payload)
            d = full.get("print", {}) if isinstance(full, dict) else {}
        except Exception:
            return
        interesting = {k: d[k] for k in ("command", "result", "reason", "sequence_id", "gcode_state",
                                          "print_error", "hms", "mc_print_stage", "subtask_name",
                                          "err_code") if k in d}
        if interesting or not d:
            log.debug("cloud MQTT recv: %s", dump(interesting or {"keys": list(full)}))

        if not baseline.is_set():
            if "gcode_state" in d:
                out["state_before"] = d["gcode_state"]
                baseline.set()
            return

        if d.get("command") == "project_file":
            out["replies"].append({k: d.get(k) for k in ("result", "reason", "sequence_id") if k in d})
            if str(d.get("result", "")).lower() == "fail":
                out["fail_reason"] = d.get("reason", "unknown")
                done.set()
            elif str(d.get("result", "")).lower() == "success":
                done.set()

        st = d.get("gcode_state")
        if st:
            out["state"] = st
            if st in ("PREPARE", "RUNNING"):
                done.set()

        if d.get("print_error"):
            out["print_error"] = d["print_error"]

        for h in d.get("hms") or []:
            try:
                if (int(h.get("attr", -1)), int(h.get("code", -1))) == (0x05000500, 0x00010007):
                    ts = int(h.get("timestamp", 0) or 0)
                    if ts >= int(sent_at) - 5 or not out.get("had_verify_fail"):
                        out["rejected"] = ("HMS 0500-0500-0001-0007: MQTT command verification failed. "
                                           "The firmware rejected the print command.")
                        done.set()
            except (TypeError, ValueError):
                pass

    host = _mqtt_host(region)
    c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"bambu-mcp-cloud-{seq}")
    c.username_pw_set(username, token)
    ctx = ssl.create_default_context()
    c.tls_set_context(ctx)
    c.on_connect = on_connect
    c.on_message = on_message

    log.info("cloud MQTT: connecting to %s as %s", host, username)
    try:
        c.connect(host, 8883, keepalive=30)
    except Exception as e:  # noqa: BLE001
        out["error"] = f"Could not connect to {host}:8883 ({e})"
        log.error("cloud MQTT connect failed: %s: %s", type(e).__name__, e)
        return out

    c.loop_start()
    try:
        baseline.wait(10)
        if out.get("error"):
            return out
        baseline.set()

        sent_at = time.time()
        info = c.publish(f"device/{device_id}/request", json.dumps(cmd))
        log.info("cloud MQTT: published project_file (rc=%s): %s", getattr(info, "rc", "?"), dump(cmd))
        out["sent"] = True

        if not done.wait(8):
            c.publish(f"device/{device_id}/request", pushall)
            done.wait(max(wait - 8, 5))
    finally:
        c.loop_stop()
        c.disconnect()

    log.info("cloud MQTT result: %s", dump({k: v for k, v in out.items() if k != "replies"}))
    return out


# ------------------------------------------------------------------ combined flow

def cloud_print(username: str, token: str, device_id: str, sliced_path: Path, *,
                region: str = "US", plate: int = 1, job_name: str = "",
                use_ams: bool = False, ams_mapping: list[int] | None = None,
                bed_leveling: bool = True, timelapse: bool = False,
                flow_calibration: bool = False) -> dict:
    """Full cloud print flow: upload to S3 → start via cloud MQTT.

    `mqtt_sent` is True once the MQTT print command was published (even if the printer
    hasn't responded yet): callers must check the printer before trying any other route.
    """
    result: dict = {"steps": [], "status": "PENDING", "mqtt_sent": False}
    log.info("cloud_print: device=%s file=%s region=%s plate=%s use_ams=%s mapping=%s",
             device_id, sliced_path.name, region, plate, use_ams, ams_mapping)

    # Step 1: upload to S3
    try:
        upload_info = upload_file(token, sliced_path, region)
        result["steps"].append({"step": "upload", "ok": True, "filename": upload_info["filename"]})
    except Exception as e:  # noqa: BLE001
        log.error("Cloud upload failed: %s: %s", type(e).__name__, e)
        result["steps"].append({"step": "upload", "ok": False, "error": f"{type(e).__name__}: {e}"})
        result["status"] = "UPLOAD_FAILED"
        result["error"] = f"Cloud upload failed: {type(e).__name__}: {e}"
        return result

    file_url = upload_info.get("file_url", "")
    if not file_url:
        result["status"] = "UPLOAD_FAILED"
        result["error"] = "No file URL returned from upload"
        return result

    # Step 2: start the print via cloud MQTT
    import hashlib
    md5 = hashlib.md5(sliced_path.read_bytes()).hexdigest()

    result["mqtt_sent"] = True
    try:
        mqtt_res = mqtt_start_print(
            username, token, device_id,
            file_url=file_url, filename=upload_info["filename"],
            plate=plate, job_name=job_name or sliced_path.stem,
            md5=md5, use_ams=use_ams, ams_mapping=ams_mapping,
            bed_leveling=bed_leveling, timelapse=timelapse,
            flow_calibration=flow_calibration, region=region)
    except Exception as e:  # noqa: BLE001
        log.error("Cloud MQTT print failed: %s: %s", type(e).__name__, e)
        result["steps"].append({"step": "mqtt_start", "ok": False, "error": f"{type(e).__name__}: {e}"})
        result["status"] = "START_FAILED"
        result["error"] = f"Cloud MQTT failed: {type(e).__name__}: {e}"
        return result

    result["steps"].append({"step": "mqtt_start", "ok": not mqtt_res.get("error"),
                            "state": mqtt_res.get("state"), "replies": mqtt_res.get("replies")})

    if mqtt_res.get("error"):
        if "bad username/password" in (mqtt_res.get("error") or "") or "not authorised" in (mqtt_res.get("error") or ""):
            result["status"] = "AUTH_EXPIRED"
            result["error"] = f"Cloud login rejected: {mqtt_res['error']}. Re-run scripts/bambu_cloud_login.py"
        else:
            result["status"] = "START_FAILED"
            result["error"] = mqtt_res["error"]
        return result

    if mqtt_res.get("rejected"):
        result["status"] = "REJECTED"
        result["error"] = mqtt_res["rejected"]
        return result

    if mqtt_res.get("fail_reason"):
        result["status"] = "REJECTED"
        result["error"] = f"Printer replied 'fail': {mqtt_res['fail_reason']}"
        return result

    state = mqtt_res.get("state")
    if state in ("PREPARE", "RUNNING"):
        result["status"] = "STARTED"
        result["printer_state"] = state
    elif mqtt_res.get("sent") and not mqtt_res.get("error"):
        replies = mqtt_res.get("replies", [])
        success_reply = any(str(r.get("result", "")).lower() == "success" for r in replies)
        if success_reply:
            result["status"] = "STARTED"
            result["note"] = "Printer accepted the command"
        else:
            result["status"] = "SENT"
            result["note"] = ("Command sent via cloud MQTT; no explicit accept/reject from the printer "
                              "within the wait window. Check printer_status.")
    else:
        result["status"] = "UNKNOWN"
        result["error"] = "MQTT command may not have been delivered"

    log.info("cloud_print result: %s", dump({k: v for k, v in result.items() if k != "steps"}))
    return result
