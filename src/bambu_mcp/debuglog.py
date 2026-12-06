"""Debug logging for bambu-mcp, safe to share.

Two places:
  .cache/logs/bambu-mcp.log           rolling log of everything (2 MB x 3 files)
  .cache/logs/print-<timestamp>.log   one file per confirmed start_print attempt; its path is returned
                                      in start_print's result as "debug_log" so the user can send it on.

Everything written goes through redact(): access tokens, passwords, the printer access code,
Authorization headers, JWT-looking strings and presigned-URL signatures are replaced with "***"
before they reach disk. Nothing here writes to stdout (stdout is the MCP protocol channel).
"""
from __future__ import annotations

import contextlib
import json
import logging
import logging.handlers
import os
import re
import time
from pathlib import Path
from urllib import parse

ROOT = Path(os.environ.get("BAMBU_MCP_HOME", Path(__file__).resolve().parents[2]))
LOG_DIR = ROOT / ".cache" / "logs"

log = logging.getLogger("bambu_mcp")

_SECRET_KEYS = {"access_token", "accesstoken", "refresh_token", "refreshtoken", "token", "password",
                "access_code", "dev_access_code", "authorization", "code_login", "tfakey", "ticket",
                "sign_string", "x-amz-signature", "x-amz-credential", "x-amz-security-token",
                "signature", "awsaccesskeyid"}
# Query parameters that are harmless and useful to keep in logged URLs
_SAFE_QUERY = {"filename", "size", "force", "dev_id", "dev_ids", "type", "name", "model_id", "action"}
_JWT = re.compile(r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}")
_BEARER = re.compile(r"(Bearer\s+)\S+", re.I)
_URL = re.compile(r"https?://[^\s\"'<>]+")
_secrets_seen: set[str] = set()


def add_secret(value: str | None) -> None:
    """Register a literal value (e.g. the access code) that must never appear in a log."""
    if value and len(value) >= 4:
        _secrets_seen.add(value)


def _redact_url(url: str) -> str:
    try:
        p = parse.urlsplit(url)
    except ValueError:
        return "<unparseable url>"
    if not p.query:
        return url
    kept = []
    dropped = 0
    for k, v in parse.parse_qsl(p.query, keep_blank_values=True):
        if k.lower() in _SAFE_QUERY:
            kept.append((k, v))
        else:
            dropped += 1
    q = parse.urlencode(kept)
    if dropped:
        q = (q + "&" if q else "") + f"<{dropped} signed/secret params redacted>"
    return parse.urlunsplit((p.scheme, p.netloc, p.path, q, ""))


def redact_str(s: str) -> str:
    s = _BEARER.sub(r"\1***", s)
    s = _JWT.sub("***jwt***", s)
    s = _URL.sub(lambda m: _redact_url(m.group(0)), s)
    for secret in _secrets_seen:
        s = s.replace(secret, "***")
    return s


def redact(obj, _depth: int = 0):
    """Recursively copy obj with secrets removed."""
    if _depth > 20:
        return "<too deep>"
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if str(k).lower() in _SECRET_KEYS:
                out[k] = "***" if v else v
            else:
                out[k] = redact(v, _depth + 1)
        return out
    if isinstance(obj, (list, tuple)):
        return [redact(v, _depth + 1) for v in obj]
    if isinstance(obj, bytes):
        return redact_str(obj[:4000].decode("utf-8", "replace")) + (f"... (+{len(obj) - 4000} bytes)" if len(obj) > 4000 else "")
    if isinstance(obj, str):
        s = redact_str(obj)
        return s if len(s) <= 4000 else s[:4000] + f"... (+{len(s) - 4000} chars)"
    return obj


def dump(obj) -> str:
    """Redacted, compact JSON for log lines."""
    try:
        return json.dumps(redact(obj), default=str, ensure_ascii=False)
    except Exception:  # noqa: BLE001
        return redact_str(repr(obj))


class _RedactingFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return redact_str(super().format(record))


_FMT = _RedactingFormatter("%(asctime)s.%(msecs)03d %(levelname)-5s %(name)s: %(message)s", "%Y-%m-%d %H:%M:%S")
_configured = False


def setup() -> None:
    """Attach the rolling file handler once. Safe to call repeatedly."""
    global _configured
    if _configured:
        return
    _configured = True
    log.setLevel(logging.DEBUG)
    log.propagate = False  # never let a root handler print to stdout (the MCP channel)
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        h = logging.handlers.RotatingFileHandler(LOG_DIR / "bambu-mcp.log", maxBytes=2_000_000, backupCount=3,
                                                 encoding="utf-8")
        h.setFormatter(_FMT)
        h.setLevel(logging.DEBUG)
        log.addHandler(h)
    except OSError:
        log.addHandler(logging.NullHandler())


@contextlib.contextmanager
def session(kind: str):
    """Also write every log line inside the block to its own file. Yields that file's path."""
    setup()
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    path = LOG_DIR / f"{kind}-{time.strftime('%Y%m%d-%H%M%S')}.log"
    h = logging.FileHandler(path, encoding="utf-8")
    h.setFormatter(_FMT)
    h.setLevel(logging.DEBUG)
    log.addHandler(h)
    log.info("==== %s session start (log file %s) ====", kind, path.name)
    try:
        yield path
    except Exception:
        log.exception("%s session ended with an exception", kind)
        raise
    finally:
        log.info("==== %s session end ====", kind)
        log.removeHandler(h)
        h.close()
