"""HTTP front of mira-brain: bearer auth, GET /health, POST /v1/turn as server-sent events."""

import hmac
import json
import select
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from common import ConfigError, read_secret, validate_bind
from engine import ClientGone
from turn_contract import context_errors, error_envelope

MAX_BODY = 64 * 1024
MAX_TEXT = 4000


def peer_closed(sock):
    """True once the client has hung up (EOF or reset). Never blocks, never consumes data."""
    try:
        r, _, _ = select.select([sock], [], [], 0)
        if not r:
            return False
        return sock.recv(1, socket.MSG_PEEK) == b""
    except (BlockingIOError, InterruptedError):
        return False
    except OSError:
        return True


class TokenStore:
    """The bearer token, re-read when its file changes so a rotation needs no restart."""

    def __init__(self, path):
        self.path, self.mtime, self.value = path, None, b""

    def get(self):
        import os
        try:
            m = os.stat(self.path).st_mtime
        except OSError:
            self.value, self.mtime = b"", None
            return self.value
        if m != self.mtime:
            self.value, self.mtime = read_secret(self.path).encode("utf-8"), m
        return self.value


class BrainServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 16

    def __init__(self, addr, engine, tokens):
        self.engine, self.tokens = engine, tokens
        super().__init__(addr, Handler)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "mira-brain"

    def log_message(self, fmt, *args):  # the engine's JSON log is the only log
        pass

    def setup(self):
        super().setup()
        try:
            self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass

    def _authorized(self):
        token = self.server.tokens.get()
        h = self.headers.get("Authorization", "")
        if not token or not h.startswith("Bearer "):
            return False
        return hmac.compare_digest(h[7:].strip().encode("utf-8"), token)

    def _json(self, code, obj):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        if code == 401:
            self.send_header("WWW-Authenticate", "Bearer")
        self.end_headers()
        self.wfile.write(body)
        self.close_connection = True

    def do_GET(self):
        if not self._authorized():
            return self._json(401, {"error": "unauthorized"})
        if self.path.split("?")[0] == "/health":
            return self._json(200, self.server.engine.health())
        self._json(404, {"error": "not found"})

    def do_POST(self):
        if not self._authorized():
            return self._json(401, {"error": "unauthorized"})
        if self.path.split("?")[0] != "/v1/turn":
            return self._json(404, {"error": "not found"})
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if not 0 < n <= MAX_BODY:
                raise ValueError("body size")
            body = json.loads(self.rfile.read(n))
            text = body["text"]
            conv = body.get("conversation")
            if not isinstance(text, str) or not text.strip() or len(text) > MAX_TEXT:
                raise ValueError("text")
            if conv is not None and not isinstance(conv, str):
                raise ValueError("conversation")
        except (ValueError, KeyError, TypeError):
            return self._json(400, {"error": "bad request"})
        context = body.get("context")
        if "context" in body and context_errors(context):
            return self._json(400, error_envelope())
        source = body.get("source", "unknown")
        if context is not None and source not in ("voice", "nudge", "proactive", "unknown"):
            return self._json(400, error_envelope(message="Invalid turn source"))
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        self.close_connection = True
        sock = self.connection

        def emit(event, data):
            try:
                self.wfile.write(("event: %s\ndata: %s\n\n" % (event, json.dumps(data, ensure_ascii=False))).encode("utf-8"))
                self.wfile.flush()
            except OSError:
                raise ClientGone()

        if context is None:
            self.server.engine.run_turn(text.strip(), conv, emit, lambda: peer_closed(sock))
        else:
            self.server.engine.run_turn(text.strip(), conv, emit, lambda: peer_closed(sock),
                                        context=context, source=source)


def make_servers(cfg, engine):
    """One listener per configured address. The loopback one must bind; a Tailscale address that is not up yet is
    retried in the background so a reboot with the tailnet still coming up does not crash-loop the service."""
    for a in cfg["bind"]:
        validate_bind(a)
    tokens = TokenStore(cfg["token_file"])
    servers, pending = [], []
    for a in cfg["bind"]:
        try:
            servers.append(BrainServer((a, cfg["port"]), engine, tokens))
        except OSError as e:
            if a.startswith("127.") or a == "::1":
                raise ConfigError("cannot bind %s:%s: %s" % (a, cfg["port"], e.strerror or e))
            pending.append(a)
    for s in servers:
        threading.Thread(target=s.serve_forever, daemon=True, name="http-%s" % s.server_address[0]).start()
    if pending:
        threading.Thread(target=_retry_binds, args=(cfg, engine, tokens, pending, servers), daemon=True).start()
    return servers


def _retry_binds(cfg, engine, tokens, pending, servers):
    while pending:
        time.sleep(15)
        for a in list(pending):
            try:
                s = BrainServer((a, cfg["port"]), engine, tokens)
            except OSError:
                continue
            pending.remove(a)
            servers.append(s)
            threading.Thread(target=s.serve_forever, daemon=True, name="http-%s" % a).start()
            engine.log.write(route="bind", addr=a, note="bound after retry")
