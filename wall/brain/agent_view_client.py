"""Restricted R2 adapter. No browser control, frame fetching or service management.

R2 rejects request_id on the wire. The private SQLite journal provides local
at-most-once dispatch, including after restart. Unknown outcomes stay unknown:
R2 state has no request correlation with which to prove completion.
"""
from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
import math
import os
import re
import sqlite3
import stat
import threading
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit
from uuid import UUID

SOURCES = ("ender3-repository", "ender3-pcb-v112")
REVISIONS = ("unknown", "1.1.2", "4.2.2", "4.2.7", "other")
CAPABILITIES = {"document_view": True, "document_text_highlight": True,
                "cad_rotate": False, "cad_highlight": False, "verified_ports": False,
                "catalog_search": False, "pdf": False}
TOOLS = {"navigate", "click", "scroll", "type", "zoom", "find_text", "screenshot",
         "report_rect", "highlight", "close", "hide", "show", "pause", "resume", "identify_board"}
ERRORS = {400: ("malformed", "Invalid Agent View request", False),
          401: ("unauthorized", "Agent View authorization failed", False),
          403: ("unauthorized", "Agent View is blocked by policy", False),
          409: ("stale_context", "Select the item again", False),
          413: ("oversized", "Agent View request is too large", False),
          422: ("unsupported", "Agent View does not support that request", False),
          429: ("quota", "Agent View is busy", True),
          503: ("unavailable", "Agent View is offline", True)}


@dataclass(frozen=True)
class Config:
    token_file: str
    journal_path: str
    enabled: bool = False
    base_url: str = "http://127.0.0.1:3456"
    request_timeout_s: float = 13
    start_timeout_s: float = 20
    state_timeout_s: float = 2
    offline_retry_s: float = 60
    max_sessions: int = 1

    def __post_init__(self):
        url = urlsplit(self.base_url)
        try:
            local = ipaddress.ip_address(url.hostname or "").is_loopback
        except ValueError:
            local = False
        if not local or url.scheme != "http" or url.username or url.password or url.path not in ("", "/") or url.query or url.fragment:
            raise ValueError("Agent View requires an administrator-configured numeric loopback URL")
        if type(self.enabled) is not bool or self.max_sessions != 1:
            raise ValueError("Invalid Agent View configuration")
        for value in (self.request_timeout_s, self.start_timeout_s, self.state_timeout_s, self.offline_retry_s):
            if isinstance(value, bool) or not math.isfinite(value) or value <= 0:
                raise ValueError("Timeouts must be finite and positive")


@dataclass(frozen=True)
class Fence:
    session_id: str
    session_epoch: str
    command_generation: int
    document_generation: int
    geometry_id: int
    privacy_generation: int

    @classmethod
    def from_state(cls, data: dict) -> Fence:
        for key in ("session_id", "session_epoch"):
            if not isinstance(data.get(key), str) or not re.fullmatch(r"[a-f0-9]{32}", data[key]):
                raise ValueError("No current session")
        for key in ("command_generation", "document_generation", "geometry_id", "privacy_generation"):
            if type(data.get(key)) is not int or data[key] < (1 if key == "command_generation" else 0):
                raise ValueError("Invalid generation")
        return cls(**{key: data[key] for key in cls.__dataclass_fields__})


@dataclass(frozen=True)
class Result:
    request_id: str
    status: str
    metadata: dict | None = None
    error: dict | None = None
    http_status: int | None = None

    def envelope(self) -> dict:
        return {"error": self.error, "request_id": self.request_id} if self.error else {
            "request_id": self.request_id, "status": self.status, "metadata": self.metadata}

    @property
    def fence(self) -> Fence | None:
        try:
            return Fence.from_state(self.metadata or {})
        except ValueError:
            return None


def failure(request_id: str, http_status: int, *, code: str | None = None,
            message: str | None = None, status: str = "failed") -> Result:
    c, m, retry = ERRORS.get(http_status, ERRORS[503])
    return Result(request_id, status, error={"code": code or c, "message": message or m,
                                           "retryable": retry}, http_status=http_status)


def start_payload(source_id: str, board_revision: str, photo_ref: str | None) -> dict:
    if source_id not in SOURCES or board_revision not in REVISIONS:
        raise ValueError("Invalid source or revision")
    body = {"source_id": source_id, "agent": "Mira", "board_revision": board_revision}
    if photo_ref is not None:
        if not isinstance(photo_ref, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", photo_ref):
            raise ValueError("Invalid intake reference")
        body["photo_ref"] = photo_ref
    return body


def stop_payload(fence: Fence, mode: str) -> dict:
    if mode not in ("pause", "close"):
        raise ValueError("Invalid stop mode")
    return {key: getattr(fence, key) for key in ("session_id", "session_epoch", "command_generation")} | {"mode": mode}


def tool_payload(fence: Fence, tool: str, arguments: dict) -> dict:
    if tool not in TOOLS or set(arguments) - {"source_id", "handle", "text", "delta", "scale", "board_revision"}:
        raise ValueError("Unsupported tool or arguments")
    for key, value in arguments.items():
        if key == "source_id" and value not in SOURCES:
            raise ValueError("Invalid source")
        if key == "board_revision" and value not in REVISIONS[1:]:
            raise ValueError("Invalid revision")
        if key == "handle" and (not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{16}", value)):
            raise ValueError("Invalid handle")
        if key == "text" and (not isinstance(value, str) or not 1 <= len(value) <= 100 or not value.isprintable() or any(c in value for c in "<>@\\")):
            raise ValueError("Invalid public query")
        if key == "delta" and (type(value) is not int or not -600 <= value <= 600):
            raise ValueError("Invalid scroll delta")
        if key == "scale" and (type(value) not in (int, float) or not math.isfinite(value) or not .5 <= value <= 2):
            raise ValueError("Invalid zoom scale")
    required = {"navigate": "source_id", "identify_board": "board_revision", "find_text": "text",
                "type": "text", "click": "handle", "highlight": "handle", "report_rect": "handle"}
    if tool in required and required[tool] not in arguments:
        raise ValueError("Missing tool argument")
    return {key: getattr(fence, key) for key in ("session_id", "session_epoch", "command_generation", "document_generation", "geometry_id")} | {"tool": tool} | arguments


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _token(path: str) -> str:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "r", encoding="ascii") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o027 or info.st_size > 256:
            raise ValueError("Credential unavailable")
        value = stream.read(257).strip()
        if not 32 <= len(value) <= 128 or not value.isascii() or not value.isprintable():
            raise ValueError("Credential unavailable")
        return value


class AgentViewClient:
    def __init__(self, config: Config, *, clock: Callable[[], float] = time.monotonic):
        self.config, self.clock = config, clock
        self._offline_until = 0.0
        self._serial = asyncio.Lock()
        self._fence_version = 0
        self._db_lock = threading.Lock()
        path = Path(config.journal_path)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        os.close(fd)
        os.chmod(path, 0o600)
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("CREATE TABLE IF NOT EXISTS agent_view_requests (id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, result TEXT NOT NULL)")
        self._db.commit()

    def close(self) -> None:
        self._db.close()

    def _reserve(self, request_id: str, operation: str, payload: dict) -> Result | None:
        UUID(request_id)
        fingerprint = hashlib.sha256(json.dumps([operation, payload], sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        with self._db_lock:
            row = self._db.execute("SELECT fingerprint,result FROM agent_view_requests WHERE id=?", (request_id,)).fetchone()
            if row:
                return Result(**json.loads(row[1])) if row[0] == fingerprint else failure(request_id, 409)
            unknown = failure(request_id, 409, code="unknown", message="Agent View outcome is unknown; checking state is required", status="unknown")
            inserted = self._db.execute("INSERT OR IGNORE INTO agent_view_requests VALUES (?,?,?)", (request_id, fingerprint, json.dumps(asdict(unknown)))).rowcount
            self._db.commit()
            if not inserted:
                row = self._db.execute("SELECT fingerprint,result FROM agent_view_requests WHERE id=?", (request_id,)).fetchone()
                return Result(**json.loads(row[1])) if row[0] == fingerprint else failure(request_id, 409)
        return None

    def _record(self, result: Result) -> Result:
        # Persist exact receipts, never pixels, query bodies or board observations.
        if result.metadata is not None:
            metadata = dict(result.metadata)
            metadata.pop("board", None)
            result = Result(result.request_id, result.status, metadata, result.error, result.http_status)
        saved = asdict(result)
        with self._db_lock:
            self._db.execute("UPDATE agent_view_requests SET result=? WHERE id=?", (json.dumps(saved), result.request_id))
            self._db.commit()
        return result

    def _http(self, operation: str, payload: dict | None, timeout: float) -> tuple[int, dict]:
        token = _token(self.config.token_file)
        request = urllib.request.Request(self.config.base_url.rstrip("/") + "/api/hooks/agent-view/" + operation,
            data=None if payload is None else json.dumps(payload).encode(),
            headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"},
            method="GET" if payload is None else "POST")
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
        try:
            with opener.open(request, timeout=timeout) as response:
                raw = response.read(131073)
                if len(raw) > 131072:
                    raise ValueError("Response too large")
                data = json.loads(raw)
                if not isinstance(data, dict) or "jpeg" in data:
                    raise ValueError("Invalid metadata")
                return response.status, data
        except urllib.error.HTTPError as exc:
            # Do not read or log server errors: validation errors can echo inputs.
            exc.close()
            return exc.code, {}

    async def state(self, *, request_id: str) -> Result:
        if not self.config.enabled or self.clock() < self._offline_until:
            return failure(request_id, 503, status="offline")
        try:
            code, data = await asyncio.to_thread(self._http, "state", None, self.config.state_timeout_s)
        except (OSError, ValueError, UnicodeError):
            code, data = 503, {}
        if code == 503:
            self._offline_until = self.clock() + self.config.offline_retry_s
        return Result(request_id, "observed", data, http_status=code) if code == 200 else failure(request_id, code, status="offline" if code == 503 else "failed")

    async def _mutate(self, operation: str, payload: dict, request_id: str, *,
                      expected: Fence | None = None, owner: bool = False, version: int) -> Result:
        try:
            previous = self._reserve(request_id, operation, {"body": payload, "explicit_owner": owner})
        except (ValueError, TypeError, AttributeError):
            return failure(str(request_id), 400)
        if previous is not None:
            return previous
        if not self.config.enabled or self.clock() < self._offline_until:
            return self._record(failure(request_id, 503, status="offline"))
        if operation != "stop":
            observed = await self.state(request_id=request_id)
            if observed.error:
                return self._record(observed)
            if version != self._fence_version or (expected is not None and expected != observed.fence):
                return self._record(failure(request_id, 409))
            if operation == "start" and observed.fence is not None:
                return self._record(failure(request_id, 409))
        try:
            timeout = self.config.start_timeout_s if operation == "start" else self.config.request_timeout_s
            code, data = await asyncio.to_thread(self._http, operation, payload, timeout)
        except (OSError, ValueError, UnicodeError):
            # A response may have been lost after dispatch. Never replay mutation.
            readback = await self.state(request_id=request_id)
            unknown = failure(request_id, 409, code="unknown", message="Agent View outcome is unknown; state was checked", status="unknown")
            return self._record(Result(request_id, unknown.status, readback.metadata, unknown.error))
        if code == 503:
            self._offline_until = self.clock() + self.config.offline_retry_s
        if version != self._fence_version:
            return self._record(failure(request_id, 409))
        return self._record(Result(request_id, "accepted", data, http_status=code) if code in (200, 202) else failure(request_id, code, status="offline" if code == 503 else "failed"))

    async def start(self, *, request_id: str, explicit_owner: bool, source_id: str = SOURCES[0],
                    board_revision: str = "unknown", photo_ref: str | None = None) -> Result:
        if explicit_owner is not True:
            return failure(request_id, 403, message="Only an explicit owner request can open Agent View")
        try:
            body = start_payload(source_id, board_revision, photo_ref)
        except ValueError:
            return failure(request_id, 422)
        version = self._fence_version
        async with self._serial:
            return await self._mutate("start", body, request_id, owner=True, version=version)

    async def continue_action(self, fence: Fence, tool: str, *, request_id: str,
                              explicit_owner: bool, **arguments: Any) -> Result:
        if explicit_owner is not True:
            return failure(request_id, 403)
        if tool in ("rotate_drag", "cad_highlight"):
            return failure(request_id, 422, code="unsupported_capability", message="CAD rotation and CAD highlighting are not supported; a static reference is available", status="unsupported")
        if tool in ("close", "pause"):
            return await self.stop(fence, request_id=request_id, mode=tool)
        try:
            body = tool_payload(fence, tool, arguments)
        except ValueError:
            return failure(request_id, 422)
        version = self._fence_version
        async with self._serial:
            return await self._mutate("continue", body, request_id, expected=fence, owner=True, version=version)

    async def stop(self, fence: Fence, *, request_id: str, mode: str = "close") -> Result:
        try:
            body = stop_payload(fence, mode)
        except ValueError:
            return failure(request_id, 422)
        # Bypass local action lock. Server validates the exact old identity and
        # cannot apply this stop to a replacement session.
        self._fence_version += 1
        return await self._mutate("stop", body, request_id, version=self._fence_version)

    async def resume(self, fence: Fence, *, request_id: str, explicit_owner: bool) -> Result:
        return await self.continue_action(fence, "resume", request_id=request_id, explicit_owner=explicit_owner)
