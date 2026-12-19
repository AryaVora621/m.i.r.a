"""Synthetic loopback R2 contract fixture. Never starts the real host."""
import asyncio
import json
import re
import threading
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from uuid import uuid4

import pytest

from agent_view_client import AgentViewClient, Config, Fence, start_payload, tool_payload


def rid():
    return str(uuid4())


def metadata(active=True):
    return {"session_id": "a" * 32 if active else None, "session_epoch": "b" * 32,
            "command_generation": 2, "document_generation": 1, "privacy_generation": 1,
            "geometry_id": 3, "state": "ready" if active else "closed",
            "source_id": "ender3-repository" if active else None, "agent": "Mira" if active else None,
            "frame_seq": None, "captured_at": None,
            "viewport": {"width": 1280, "height": 720, "device_scale": 1},
            "content_transform": {"scale": 1, "offset_x": 0, "offset_y": 0}, "action": None,
            "board": {}, "cad_enabled": False,
            "presentation_lease": {"owner": "agent-view", "intent": "interrupt_airplay",
                                   "requested": active, "priority": "below_voice_alert_guest_night"}}


class FakeR2:
    def __init__(self):
        self.token = "synthetic-test-token-" + "x" * 32
        self.current = metadata(False)
        self.calls = []
        self.post_code = 200
        self.delay = False
        self.dispatched = threading.Event()
        self.release = threading.Event()

    def validate(self, operation, body):
        # Independent closed-shape checks copied from inspected R2 models.
        identity = {"session_id", "session_epoch", "command_generation"}
        optional = {"source_id", "handle", "text", "delta", "scale", "board_revision"}
        if operation == "start":
            if set(body) - {"source_id", "agent", "board_revision", "photo_ref"}:
                return 422
            if body.get("source_id", "ender3-repository") not in ("ender3-repository", "ender3-pcb-v112"):
                return 422
            if body.get("agent", "Mira") not in ("Mira", "Hermes", "Claude", "Codex"):
                return 422
            if body.get("board_revision", "unknown") not in ("unknown", "1.1.2", "4.2.2", "4.2.7", "other"):
                return 422
            if body.get("photo_ref") is not None and not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", body["photo_ref"]):
                return 422
            return 409 if self.current["session_id"] else 200
        required = identity | ({"tool", "document_generation", "geometry_id"} if operation == "continue" else set())
        allowed = required | (optional if operation == "continue" else {"mode"})
        if set(body) - allowed or not required <= set(body):
            return 422
        for key in ("session_id", "session_epoch"):
            if not isinstance(body[key], str) or not re.fullmatch(r"[a-f0-9]{32}", body[key]):
                return 422
        for key in required - {"session_id", "session_epoch", "tool"}:
            if type(body[key]) is not int or body[key] < (1 if key == "command_generation" else 0):
                return 422
        if any(body[key] != self.current[key] for key in identity):
            return 409
        if operation == "stop":
            return 200 if body.get("mode", "close") in ("close", "pause") else 422
        tool = body["tool"]
        if tool == "rotate_drag":
            return 409
        try:
            tool_payload(Fence.from_state(self.current), tool, {k: v for k, v in body.items() if k in optional})
        except ValueError:
            return 422
        if any(body[key] != self.current[key] for key in ("document_generation", "geometry_id")):
            return 409
        if tool in ("click", "highlight", "report_rect") and body.get("handle") != "c" * 16:
            return 409
        return 200


@pytest.fixture
def fake(tmp_path):
    api = FakeR2()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def respond(self, code, data):
            raw = json.dumps(data).encode()
            try:
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def auth(self):
            if any(self.headers.get(k) for k in ("Origin", "Cookie", "Forwarded", "X-Forwarded-For", "CF-Connecting-IP")):
                return 403
            return 200 if self.headers.get("Authorization") == "Bearer " + api.token else 401

        def do_GET(self):
            api.calls.append(("state", None))
            code = self.auth()
            if self.path != "/api/hooks/agent-view/state":
                code = 404
            self.respond(code, api.current if code == 200 else {"detail": "refused"})

        def do_POST(self):
            operation = self.path.removeprefix("/api/hooks/agent-view/")
            size = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(size))
            api.calls.append((operation, body))
            code = self.auth()
            if code == 200:
                code = 413 if size > 16384 else api.validate(operation, body) if operation in ("start", "continue", "stop") else 404
            if code == 200:
                code = api.post_code
            if code == 200:
                if operation == "start":
                    api.current = metadata()
                elif operation == "stop":
                    api.current = {**api.current, "command_generation": api.current["command_generation"] + 1,
                                   "state": "paused" if body["mode"] == "pause" else "closed",
                                   "session_id": api.current["session_id"] if body["mode"] == "pause" else None}
                api.dispatched.set()
                if api.delay and operation != "stop":
                    api.release.wait(2)
            self.respond(code, api.current if code == 200 else {"detail": "refused"})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    token = tmp_path / "synthetic.auth"
    token.write_text(api.token)
    token.chmod(0o600)
    cfg = Config(str(token), str(tmp_path / "private" / "journal.sqlite"), enabled=True,
                 base_url=f"http://127.0.0.1:{server.server_port}", request_timeout_s=.1, start_timeout_s=.1)
    client = AgentViewClient(cfg)
    yield api, client
    api.release.set()
    client.close()
    server.shutdown()
    server.server_close()
    thread.join()


def test_shapes_idempotency_and_restart(fake):
    api, client = fake
    request = rid()
    result = asyncio.run(client.start(request_id=request, explicit_owner=True))
    assert result.status == "accepted" and result.fence
    assert api.calls[-1] == ("start", {"source_id": "ender3-repository", "agent": "Mira", "board_revision": "unknown"})
    again = asyncio.run(client.start(request_id=request, explicit_owner=True))
    assert again == result
    other = AgentViewClient(client.config)
    assert asyncio.run(other.start(request_id=request, explicit_owner=True)) == result
    conflict = asyncio.run(other.start(request_id=request, explicit_owner=True, source_id="ender3-pcb-v112"))
    other.close()
    assert conflict.http_status == 409
    assert len([x for x in api.calls if x[0] == "start"]) == 1


@pytest.mark.parametrize("code,error", [(401, "unauthorized"), (403, "unauthorized"), (409, "stale_context"),
    (413, "oversized"), (422, "unsupported"), (429, "quota"), (503, "unavailable")])
def test_error_mapping(fake, code, error):
    api, client = fake
    api.post_code = code
    result = asyncio.run(client.start(request_id=rid(), explicit_owner=True))
    assert result.error["code"] == error
    assert set(result.envelope()) == {"error", "request_id"}
    if code == 503:
        assert result.error["message"] == "Agent View is offline"
        before = len(api.calls)
        asyncio.run(client.start(request_id=rid(), explicit_owner=True))
        assert len(api.calls) == before
        client.clock = lambda: client._offline_until + 1
        asyncio.run(client.start(request_id=rid(), explicit_owner=True))
        assert len(api.calls) > before


def test_nudge_and_unsupported_never_dispatch(fake):
    api, client = fake
    assert asyncio.run(client.start(request_id=rid(), explicit_owner=False)).http_status == 403
    fence = Fence.from_state(metadata())
    result = asyncio.run(client.continue_action(fence, "rotate_drag", request_id=rid(), explicit_owner=True))
    assert result.status == "unsupported"
    assert not api.calls


def test_stale_fence_never_retargets(fake):
    api, client = fake
    old = Fence.from_state(metadata())
    api.current = {**metadata(), "session_epoch": "d" * 32}
    result = asyncio.run(client.continue_action(old, "screenshot", request_id=rid(), explicit_owner=True))
    assert result.http_status == 409
    assert all(call[0] == "state" for call in api.calls)
    result = asyncio.run(client.stop(old, request_id=rid()))
    assert result.http_status == 409
    assert api.current["session_epoch"] == "d" * 32


def test_timeout_reconciles_without_resend(fake):
    api, client = fake
    api.delay = True
    request = rid()
    result = asyncio.run(client.start(request_id=request, explicit_owner=True))
    assert result.status == "unknown" and result.fence
    assert [x[0] for x in api.calls] == ["state", "start", "state"]
    assert asyncio.run(client.start(request_id=request, explicit_owner=True)) == result
    assert len(api.calls) == 3


def test_stop_bypasses_tool_lock_and_fences_queued_action(fake):
    api, client = fake
    api.current = metadata()
    api.delay = True
    fence = Fence.from_state(api.current)

    async def scenario():
        running = asyncio.create_task(client.continue_action(fence, "screenshot", request_id=rid(), explicit_owner=True))
        assert await asyncio.to_thread(api.dispatched.wait, 1)
        queued = asyncio.create_task(client.continue_action(fence, "screenshot", request_id=rid(), explicit_owner=True))
        stopped = await client.stop(fence, request_id=rid())
        api.release.set()
        assert stopped.status == "accepted"
        assert (await running).http_status == 409
        assert (await queued).http_status == 409
    asyncio.run(scenario())
    assert len([x for x in api.calls if x[0] == "continue"]) == 1


@pytest.mark.parametrize("tool,args", [("find_text", {"text": "x" * 101}), ("find_text", {"text": "<bad>"}),
    ("scroll", {"delta": 601}), ("scroll", {"delta": True}), ("zoom", {"scale": float("nan")}),
    ("zoom", {"scale": 3}), ("highlight", {"handle": "not-a-handle"}), ("screenshot", {"url": "https://example.org"})])
def test_invalid_local_arguments(fake, tool, args):
    api, client = fake
    result = asyncio.run(client.continue_action(Fence.from_state(metadata()), tool, request_id=rid(), explicit_owner=True, **args))
    assert result.http_status == 422 and not api.calls


def test_fake_rejects_unknown_auth_and_limits(fake):
    api, client = fake
    assert client._http("start", {"request_id": rid()}, 1)[0] == 422
    assert client._http("start", {"photo_ref": "/private/path"}, 1)[0] == 422
    assert client._http("start", {"agent": "unknown"}, 1)[0] == 422
    assert client._http("start", {"photo_ref": "x" * 17000}, 1)[0] == 413
    api.token = "different-synthetic-token"
    assert client._http("start", {}, 1)[0] == 401


def test_token_never_logged(fake, caplog, capsys):
    api, client = fake
    api.post_code = 401
    result = asyncio.run(client.start(request_id=rid(), explicit_owner=True))
    assert api.token not in repr(result)
    assert api.token not in caplog.text + capsys.readouterr().out
    assert api.token.encode() not in open(client.config.journal_path, "rb").read()


def test_config_no_remote_or_redirect_authority(tmp_path):
    for url in ("http://example.org", "http://127.0.0.1@evil.test", "http://localhost", "http://127.0.0.1/?token=x"):
        with pytest.raises(ValueError):
            Config("unused", str(tmp_path / "db"), base_url=url)
    assert start_payload("ender3-repository", "unknown", None) == {
        "source_id": "ender3-repository", "agent": "Mira", "board_revision": "unknown"}
