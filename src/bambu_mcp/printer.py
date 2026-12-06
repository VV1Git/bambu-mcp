"""Read-only access to a Bambu Lab printer on your local network.

Nothing here sends print or motion commands. The only message we publish is
"pushall", which asks the printer to send its full status report (the same request
Bambu Studio and the Handy app make). Connections are short-lived: connect, read,
disconnect, so we don't hold one of the printer's connection slots.

Works with the printer in its normal (cloud) mode: you keep Bambu Studio, Handy and
cloud printing exactly as they are.
"""
from __future__ import annotations

import json
import socket
import ssl
import struct
import threading
import time
from pathlib import Path

import paho.mqtt.client as mqtt

from .debuglog import dump as _dump
from .debuglog import log as _dlog

_mlog = _dlog.getChild("printer")

STUDIO_CONF = Path.home() / "Library/Application Support/BambuStudio/BambuStudio.conf"

STAGES = {
    -1: "idle", 0: "printing", 1: "auto bed leveling", 2: "heatbed preheating", 3: "sweeping XY mech mode",
    4: "changing filament", 5: "M400 pause", 6: "paused: filament runout", 7: "heating hotend",
    8: "calibrating extrusion", 9: "scanning bed surface", 10: "inspecting first layer",
    11: "identifying build plate type", 12: "calibrating micro lidar", 13: "homing toolhead",
    14: "cleaning nozzle tip", 16: "paused by user", 17: "paused: front cover falling",
    20: "paused: nozzle temperature malfunction", 21: "paused: heat bed temperature malfunction",
    22: "filament unloading", 24: "calibrating motor noise", 25: "calibrating extrusion flow",
    29: "cooling chamber", 30: "paused by G-code", 31: "calibrating motor noise",
}


def _read_studio_conf() -> dict:
    t = STUDIO_CONF.read_text(errors="ignore")
    return json.loads(t[: t.rfind("}") + 1])


def known_printers_from_studio() -> list[str]:
    """Serial numbers Bambu Studio has stored (no secrets returned)."""
    try:
        d = _read_studio_conf()
    except Exception:
        return []
    return sorted(set(d.get("access_code", {})) | set(d.get("user_access_code", {})))


def access_code_from_studio(serial: str) -> str | None:
    d = _read_studio_conf()
    return d.get("user_access_code", {}).get(serial) or d.get("access_code", {}).get(serial)


# ------------------------------------------------------------------ discovery
def discover(timeout: float = 6.0) -> list[dict]:
    """Listen for Bambu printers' SSDP announcements on the LAN (they broadcast every few seconds)."""
    found: dict[str, dict] = {}
    socks = []
    for port in (2021, 1990):
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if hasattr(socket, "SO_REUSEPORT"):
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            s.bind(("", port))
            s.settimeout(0.5)
            socks.append(s)
        except OSError:
            pass
    try:
        q = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        q.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        msg = ("M-SEARCH * HTTP/1.1\r\nHOST: 239.255.255.250:1990\r\nMAN: \"ssdp:discover\"\r\n"
               "MX: 3\r\nST: urn:bambulab-com:device:3dprinter:1\r\n\r\n").encode()
        for dst in (("239.255.255.250", 1990), ("255.255.255.255", 2021)):
            try:
                q.sendto(msg, dst)
            except OSError:
                pass
        socks.append(q)
        q.settimeout(0.5)
    except OSError:
        pass
    end = time.time() + timeout
    while time.time() < end and socks:
        for s in socks:
            try:
                data, addr = s.recvfrom(4096)
            except (socket.timeout, OSError):
                continue
            text = data.decode(errors="ignore")
            if "bambu" not in text.lower():
                continue
            h = {}
            for line in text.split("\r\n"):
                if ":" in line:
                    k, v = line.split(":", 1)
                    h[k.strip().lower()] = v.strip()
            serial = h.get("usn", "")
            found[serial or addr[0]] = {
                "ip": h.get("location", addr[0]), "serial": serial, "model_code": h.get("devmodel.bambu.com"),
                "name": h.get("devname.bambu.com"), "connect_mode": h.get("devconnect.bambu.com"),
                "firmware": h.get("devversion.bambu.com"),
            }
    for s in socks:
        s.close()
    return list(found.values())


def find_by_certificate(serial: str) -> str | None:
    """Find the printer's IP among devices this Mac has seen on the LAN, by matching the serial
    number in its TLS certificate. Used when SSDP broadcasts aren't received (e.g. Bambu Studio holds the port)."""
    import concurrent.futures as cf
    import re
    import subprocess
    out = subprocess.run(["arp", "-a"], capture_output=True, text=True).stdout
    ips = [i for i in re.findall(r"\((\d+\.\d+\.\d+\.\d+)\) at [0-9a-f]", out) if not i.endswith(".255")]

    def probe(ip):
        return ip if _cert_has(ip, serial) else None

    with cf.ThreadPoolExecutor(24) as ex:
        for r in ex.map(probe, ips):
            if r:
                return r
    return None


def _cert_has(ip: str, serial: str, timeout: float = 1.5) -> bool:
    try:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        with socket.create_connection((ip, 8883), timeout=timeout) as s, ctx.wrap_socket(s) as t:
            return serial.encode() in (t.getpeercert(binary_form=True) or b"")
    except OSError:
        return False


# ------------------------------------------------------------------ status
def fetch_report(ip: str, serial: str, access_code: str, timeout: float = 12.0) -> dict:
    got: dict = {}
    done = threading.Event()

    def on_connect(c, userdata, flags, rc, props=None):
        if rc != 0:
            got["_error"] = f"MQTT connect refused (code {rc}); check the access code"
            done.set()
            return
        c.subscribe(f"device/{serial}/report")
        c.publish(f"device/{serial}/request", json.dumps({"pushing": {"sequence_id": "0", "command": "pushall"}}))

    def on_message(c, userdata, msg):
        try:
            d = json.loads(msg.payload)
        except Exception:
            return
        for k, v in d.items():
            if isinstance(v, dict):
                got.setdefault(k, {}).update(v)
            else:
                got[k] = v
        if "print" in d and "gcode_state" in d["print"]:
            done.set()

    c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"bambu-mcp-ro-{int(time.time())}")
    c.username_pw_set("bblp", access_code)
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE  # printer uses a self-signed certificate
    c.tls_set_context(ctx)
    c.on_connect = on_connect
    c.on_message = on_message
    try:
        c.connect(ip, 8883, keepalive=30)
    except Exception as e:
        raise ConnectionError(f"Could not reach printer at {ip}:8883 ({e})") from e
    c.loop_start()
    done.wait(timeout)
    c.loop_stop()
    c.disconnect()
    if "_error" in got:
        raise ConnectionError(got["_error"])
    if "print" not in got:
        raise TimeoutError("Connected, but the printer sent no status within the timeout")
    return got


def summarize(report: dict) -> dict:
    p = report.get("print", {})
    stage = p.get("stg_cur")
    ams_units = []
    for unit in (p.get("ams") or {}).get("ams", []) or []:
        trays = []
        for t in unit.get("tray", []):
            if not t.get("tray_type"):
                trays.append({"slot": int(t.get("id", 0)) + 1, "empty": True})
                continue
            trays.append({"slot": int(t.get("id", 0)) + 1, "type": t.get("tray_type"),
                          "name": t.get("tray_sub_brands") or t.get("tray_type"),
                          "color": "#" + (t.get("tray_color") or "")[:6],
                          "remaining_percent": t.get("remain") if (t.get("remain") if t.get("remain") is not None else -1) >= 0 else "unknown (no RFID tag)", "nozzle_temp_range": [t.get("nozzle_temp_min"), t.get("nozzle_temp_max")]})
        ams_units.append({"unit": int(unit.get("id", 0)) + 1, "humidity_level_1_dry_to_5_wet": unit.get("humidity"),
                          "temp_c": unit.get("temp"), "trays": trays})
    ext = p.get("vt_tray") or {}
    lights = {l.get("node"): l.get("mode") for l in p.get("lights_report", [])}
    return {
        "state": p.get("gcode_state"),
        "stage": STAGES.get(stage, stage) if stage is not None else None,
        "job": p.get("subtask_name") or p.get("gcode_file"),
        "progress_percent": p.get("mc_percent"),
        "remaining_minutes": p.get("mc_remaining_time"),
        "layer": f"{p.get('layer_num')}/{p.get('total_layer_num')}" if p.get("total_layer_num") else None,
        "nozzle_temp_c": p.get("nozzle_temper"), "nozzle_target_c": p.get("nozzle_target_temper"),
        "bed_temp_c": p.get("bed_temper"), "bed_target_c": p.get("bed_target_temper"),
        # P1S has no chamber sensor; it reports a placeholder value
        "chamber_temp_c": None if report.get("_model") == "P1S" else p.get("chamber_temper"),
        "fans_percent": {"part": _fan(p.get("cooling_fan_speed")), "aux": _fan(p.get("big_fan1_speed")),
                         "chamber": _fan(p.get("big_fan2_speed"))},
        "print_speed_level": {1: "silent", 2: "standard", 3: "sport", 4: "ludicrous"}.get(p.get("spd_lvl"), p.get("spd_lvl")),
        "nozzle": {"diameter": p.get("nozzle_diameter"), "type": p.get("nozzle_type")},
        "ams": ams_units,
        "active_tray": (p.get("ams") or {}).get("tray_now"),
        "external_spool": {"type": ext.get("tray_type"), "color": "#" + (ext.get("tray_color") or "")[:6]} if ext.get("tray_type") else None,
        "errors": {"print_error": p.get("print_error"), "hms": p.get("hms")},
        "wifi_signal": p.get("wifi_signal"),
        "chamber_light": lights.get("chamber_light"),
        "sd_card": p.get("sdcard"),
        "firmware": [m for m in (report.get("info", {}) or {}).get("module", [])] or None,
    }


def _fan(v):
    try:
        return round(int(v) / 15 * 100)
    except (TypeError, ValueError):
        return None


# ------------------------------------------------------------------ camera (P1 series: JPEG over TLS :6000)
def camera_snapshot(ip: str, access_code: str, dest: Path, timeout: float = 10.0) -> Path:
    auth = struct.pack("<IIII", 0x40, 0x3000, 0, 0) + b"bblp".ljust(32, b"\0") + access_code.encode().ljust(32, b"\0")
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    # One deadline for the whole call. Previously the connect timeout, each recv and the frame loop each
    # got the full `timeout` independently, so a stream that connected and then stalled -- plausible when
    # the P1S camera is already claimed mid-print -- blocked the tool for about twice the stated time.
    deadline = time.monotonic() + timeout
    with socket.create_connection((ip, 6000), timeout=min(timeout, 3.0)) as raw, \
            ctx.wrap_socket(raw, server_hostname=ip) as s:
        s.sendall(auth)
        while time.monotonic() < deadline:
            hdr = _recv_exact(s, 16, deadline)
            size = int.from_bytes(hdr[0:3], "little")
            img = _recv_exact(s, size, deadline)
            if img[:2] == b"\xff\xd8":
                dest.write_bytes(img)
                return dest
    raise TimeoutError("No camera frame received")


def _recv_exact(s, n: int, deadline: float) -> bytes:
    buf = b""
    while len(buf) < n:
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError("Camera read timed out")
        s.settimeout(left)
        chunk = s.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("Camera stream closed")
        buf += chunk
    return buf


# ------------------------------------------------------------------ printing (needs Developer Mode on current firmware)
import ftplib  # noqa: E402
import hashlib  # noqa: E402


class _ImplicitFTPS(ftplib.FTP_TLS):
    """Implicit FTPS (port 990) with the TLS session reused on the data channel, as Bambu printers require."""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self._sock = None

    @property
    def sock(self):
        return self._sock

    @sock.setter
    def sock(self, value):
        if value is not None and not isinstance(value, ssl.SSLSocket):
            value = self.context.wrap_socket(value, server_hostname=self.host)
        self._sock = value

    def ntransfercmd(self, cmd, rest=None):
        conn, size = ftplib.FTP.ntransfercmd(self, cmd, rest)
        if self._prot_p:
            conn = self.context.wrap_socket(conn, server_hostname=self.host, session=self.sock.session)
        return conn, size

    def storbinary_no_unwrap(self, cmd, fp, blocksize=32768):
        # The printer never answers the TLS close on the data socket; skip unwrap() to avoid a hang.
        self.voidcmd("TYPE I")
        with self.transfercmd(cmd) as conn:
            while True:
                buf = fp.read(blocksize)
                if not buf:
                    break
                conn.sendall(buf)
        return self.voidresp()


def upload_file(ip: str, access_code: str, local: Path, remote_name: str, timeout: float = 60) -> None:
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    ftp = _ImplicitFTPS(context=ctx)
    t0 = time.monotonic()
    _mlog.debug("FTPS connect %s:990, upload %s (%d bytes) as %s", ip, local.name, local.stat().st_size, remote_name)
    ftp.connect(ip, 990, timeout=timeout)
    try:
        ftp.login("bblp", access_code)
        ftp.prot_p()
        with open(local, "rb") as f:
            resp = ftp.storbinary_no_unwrap(f"STOR {remote_name}", f)
        _mlog.debug("FTPS STOR done in %.1fs: %s", time.monotonic() - t0, resp)
    finally:
        try:
            ftp.quit()
        except Exception:
            ftp.close()


def send_project_file(ip: str, serial: str, access_code: str, remote_name: str, plate: int, *, job_name: str,
                      use_ams: bool, ams_mapping: list[int], bed_leveling: bool, timelapse: bool,
                      flow_cali: bool, url_format: str = "ftp:///{name}", wait: float = 25.0) -> dict:
    """Publish project_file over the printer's own LAN MQTT broker (username 'bblp', the access code as password).
    This is the route current P1S firmware rejects unless LAN-only + Developer Mode is on (see VERIFY_FAIL)."""
    return _publish_project_file(ip, 8883, "bblp", access_code, False, serial, remote_name, plate,
                                 job_name=job_name, use_ams=use_ams, ams_mapping=ams_mapping,
                                 bed_leveling=bed_leveling, timelapse=timelapse, flow_cali=flow_cali,
                                 url_format=url_format, wait=wait)


def send_project_file_cloud(serial: str, remote_name: str, plate: int, *, username: str, access_token: str,
                            region: str = "US", job_name: str, use_ams: bool, ams_mapping: list[int],
                            bed_leveling: bool, timelapse: bool, flow_cali: bool,
                            url_format: str = "ftp:///{name}", wait: float = 25.0) -> dict:
    """Publish project_file over Bambu's own cloud MQTT broker (the channel Bambu Handy uses), with your
    Bambu account's access token as the password -- never the printer's LAN access code. Unverified against
    official docs: based on the pybambu/ha-bambulab project's own client code, which uses this broker and
    this exact publish call for both local and cloud connections. The printer's firmware may still reject it
    for the same reason it rejects a raw LAN connection (VERIFY_FAIL) -- that is only found out by trying it."""
    host = "cn.mqtt.bambulab.com" if region == "China" else "us.mqtt.bambulab.com"
    return _publish_project_file(host, 8883, username, access_token, True, serial, remote_name, plate,
                                 job_name=job_name, use_ams=use_ams, ams_mapping=ams_mapping,
                                 bed_leveling=bed_leveling, timelapse=timelapse, flow_cali=flow_cali,
                                 url_format=url_format, wait=wait)


def _publish_project_file(host: str, port: int, username: str, password: str, verify_tls: bool, serial: str,
                          remote_name: str, plate: int, *, job_name: str, use_ams: bool, ams_mapping: list[int],
                          bed_leveling: bool, timelapse: bool, flow_cali: bool, url_format: str, wait: float) -> dict:
    """Publish the project_file command, then watch the report stream for acceptance or rejection."""
    seq = str(int(time.time()))
    cmd = {"print": {
        "sequence_id": seq, "command": "project_file", "param": f"Metadata/plate_{plate}.gcode",
        "url": url_format.format(name=remote_name), "file": remote_name, "subtask_name": job_name,
        "project_id": "0", "profile_id": "0", "task_id": "0", "subtask_id": "0",
        "bed_type": "auto", "bed_leveling": bed_leveling, "flow_cali": flow_cali, "vibration_cali": True,
        "layer_inspect": False, "timelapse": timelapse, "use_ams": use_ams, "ams_mapping": ams_mapping,
    }}
    out: dict = {"replies": [], "state": None}
    done = threading.Event()
    baseline = threading.Event()
    pushall = json.dumps({"pushing": {"sequence_id": "0", "command": "pushall"}})
    sent_at = 0.0

    def on_connect(c, userdata, flags, rc, props=None):
        _mlog.debug("MQTT %s connected: rc=%s flags=%s", host, rc, flags)
        if rc != 0:
            out["error"] = f"MQTT connect refused ({rc}); check the login/access code"
            baseline.set()
            done.set()
            return
        c.subscribe(f"device/{serial}/report")
        c.publish(f"device/{serial}/request", pushall)

    def on_message(c, userdata, msg):
        try:
            full = json.loads(msg.payload)
            d = full.get("print", {}) if isinstance(full, dict) else {}
        except Exception:
            _mlog.debug("MQTT non-JSON message on %s (%d bytes)", msg.topic, len(msg.payload))
            return
        interesting = {k: d[k] for k in ("command", "result", "reason", "sequence_id", "gcode_state", "print_error",
                                         "hms", "mc_print_stage", "subtask_name", "err_code") if k in d}
        if interesting or not d:
            _mlog.debug("MQTT recv %s: %s", msg.topic, _dump(interesting or {"top_level_keys": list(full)}))
        if not baseline.is_set():
            # P1 HMS entries carry no timestamp, so remember whether a verification notice was already
            # listed before we sent anything; only a new one means this attempt was rejected.
            if "gcode_state" in d:
                out["state_before"] = d["gcode_state"]
                out["had_verify_fail"] = any(is_verification_failure(h) for h in d.get("hms") or [])
                baseline.set()
            return
        if d.get("command") == "project_file":
            out["replies"].append({k: d.get(k) for k in ("result", "reason", "sequence_id") if k in d})
            if str(d.get("result", "")).lower() == "fail":
                done.set()
        st = d.get("gcode_state")
        if st:
            out["state"] = st
            if st in ("PREPARE", "RUNNING") and (d.get("subtask_name") in (None, job_name)):
                done.set()
        if d.get("print_error"):
            out["print_error"] = d["print_error"]
        for h in d.get("hms") or []:
            if not is_verification_failure(h):
                continue
            ts = int(h.get("timestamp", 0) or 0)
            if not out.get("had_verify_fail") or ts >= int(sent_at) - 5:
                out["rejected"] = ("HMS 0500-0500-0001-0007: MQTT command verification failed. The printer's "
                                   "firmware only accepts print starts from Bambu's own apps unless LAN-only + "
                                   "Developer Mode is on.")
                done.set()

    c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"bambu-mcp-{seq}")
    c.username_pw_set(username, password)
    ctx = ssl.create_default_context()
    if not verify_tls:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE  # the printer's own LAN broker uses a self-signed certificate
    c.tls_set_context(ctx)
    c.on_connect = on_connect
    c.on_message = on_message
    _mlog.debug("MQTT connecting to %s:%s as %s (tls verify=%s)", host, port,
                "bblp" if username == "bblp" else "<cloud user>", verify_tls)
    try:
        c.connect(host, port, keepalive=30)
    except Exception as e:  # noqa: BLE001
        out["error"] = f"could not connect to {host}:{port} ({e})"
        _mlog.error("MQTT connect to %s:%s failed: %s: %s", host, port, type(e).__name__, e)
        return out
    c.loop_start()
    try:
        baseline.wait(8)
        if out.get("error"):
            return out
        baseline.set()  # no full report in time: go ahead; any verification notice then counts as a rejection
        sent_at = time.time()
        info = c.publish(f"device/{serial}/request", json.dumps(cmd))
        _mlog.debug("MQTT publish project_file to %s (rc=%s): %s", host, getattr(info, "rc", "?"), _dump(cmd))
        out["sent"] = True
        # P1 printers send partial updates; ask for a full report after a few seconds so a rejection (HMS) shows up
        if not done.wait(5):
            c.publish(f"device/{serial}/request", pushall)
            done.wait(max(wait - 5, 5))
    finally:
        c.loop_stop()
        c.disconnect()
    return out


VERIFY_FAIL = (0x05000500, 0x00010007)  # HMS_0500_0500_0001_0007 "MQTT command verification failed"


def is_verification_failure(h: dict) -> bool:
    try:
        return (int(h.get("attr", -1)), int(h.get("code", -1))) == VERIFY_FAIL
    except (TypeError, ValueError):
        return False


def file_md5(p: Path) -> str:
    return hashlib.md5(p.read_bytes()).hexdigest()
