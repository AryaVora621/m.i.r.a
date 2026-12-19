"""Direct HTTP PCM transport with interruptible sockets and absolute deadlines."""
import http.client
import ipaddress
import json
import socket
import threading
import time
from urllib.parse import urlsplit
from .base import AudioChunk, request_payload
from .framing import FrameParser


class RemoteProvider:
    identity = "chatterbox-nano-fp32"

    def __init__(self, url, token, connect_timeout_s=.5, first_audio_timeout_s=1.5,
                 stall_timeout_s=2, connection_factory=None):
        parsed = urlsplit(url)
        if parsed.scheme not in ("https", "http") or not parsed.hostname or parsed.username or parsed.query or parsed.fragment:
            raise ValueError("invalid remote URL")
        if parsed.scheme == "http":
            address = ipaddress.ip_address(parsed.hostname)
            # Plain HTTP only to loopback, i.e. the local end of an SSH tunnel to aiserver; a 100.x address is not proof
            # the packets go through Tailscale, so the bearer token would cross the LAN in clear text.
            if not address.is_loopback:
                raise ValueError("plain HTTP requires loopback (SSH tunnel)")
        if parsed.path not in ("", "/"):
            raise ValueError("remote URL must be an origin")
        self.url, self.token = parsed, token
        self.connect_timeout_s = connect_timeout_s
        self.first_audio_timeout_s = first_audio_timeout_s
        self.stall_timeout_s = stall_timeout_s
        self.factory = connection_factory
        self._active = {}
        self._sockets = {}
        self._lock = threading.Lock()

    def health(self):
        return {"ready": True, "provider": self.identity}

    def cancel(self, utterance_id):
        with self._lock:
            conn = self._active.get(utterance_id)
            sock = self._sockets.get(utterance_id)
        if conn:
            try:
                sock = sock or conn.sock
                if sock:
                    sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            conn.close()

    def stream(self, request, cancel_event):
        factory = self.factory or (http.client.HTTPSConnection if self.url.scheme == "https" else http.client.HTTPConnection)
        conn = factory(self.url.hostname, self.url.port, timeout=self.connect_timeout_s)
        done = threading.Event()
        with self._lock:
            self._active[request.request_id] = conn
        def watch():
            while not done.wait(.01):
                if cancel_event.is_set():
                    self.cancel(request.request_id)
                    return
        watcher = threading.Thread(target=watch, daemon=True, name="tts-cancel")
        watcher.start()
        try:
            if cancel_event.is_set():
                return
            started = time.monotonic()
            conn.connect()
            with self._lock:
                self._sockets[request.request_id] = conn.sock
            conn.sock.settimeout(max(.001, self.first_audio_timeout_s - (time.monotonic() - started)))
            conn.request("POST", "/v1/tts", json.dumps(request_payload(request)).encode(),
                         {"Authorization": "Bearer " + self.token, "Content-Type": "application/json"})
            response = conn.getresponse()
            # Keep a socket reference: HTTP/1.0 responses can detach conn.sock.
            sock = conn.sock
            if sock is None:
                sock = response.fp.raw._sock
            with self._lock:
                self._sockets[request.request_id] = sock
            if response.status != 200:
                raise RuntimeError("remote unavailable")
            expected = {"X-Audio-Format": "pcm_s16le", "X-Sample-Rate": "24000",
                        "X-Channels": "1", "X-Mira-Provider": self.identity,
                        "X-Mira-Voice": request.voice, "X-Stream-Version": "1"}
            if any(response.getheader(key) != value for key, value in expected.items()):
                raise ValueError("remote format mismatch")
            parser = FrameParser(request)
            deadline = started + self.first_audio_timeout_s
            while not cancel_event.is_set():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("PCM deadline")
                sock.settimeout(remaining)
                data = response.read1(4834)
                if not data:
                    parser.finish()
                    break
                for pcm in parser.feed(data):
                    deadline = time.monotonic() + self.stall_timeout_s
                    yield AudioChunk(pcm, self.identity, request.voice, request.sample_rate, request.sentence_index)
                if parser.ended:
                    parser.finish()
                    break
        finally:
            done.set()
            conn.close()
            with self._lock:
                self._active.pop(request.request_id, None)
                self._sockets.pop(request.request_id, None)
            watcher.join(.05)
