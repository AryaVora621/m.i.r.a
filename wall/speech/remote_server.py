"""Private PCM service. Run from wall: python -m speech.remote_server --config PATH."""
import argparse
import hmac
import ipaddress
import json
import os
from pathlib import Path
import select
import socket
import stat
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from .providers.base import parse_request, MAX_AUDIO_BYTES
from .providers.framing import encode_frame


def load_token(path):
    """Deployment-only: never log contents, path, or exception details."""
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600:
            raise ValueError("token requires mode 0600")
        value = os.read(fd, 4097).decode().strip()
        if not 32 <= len(value) <= 4096 or any(c.isspace() for c in value):
            raise ValueError("invalid token")
        return value
    finally:
        os.close(fd)


class GPUAdmission:
    """Shared advisory lock and fail-closed telemetry. Never manipulates other jobs.

The lock is held for model residency, not just synthesis. BlockCast must honor it.
An external scheduler provides an idle marker; absent marker refuses admission.
"""
    def __init__(self, gpu_uuid, lock_path, idle_marker):
        self.gpu_uuid, self.lock_path, self.idle_marker = gpu_uuid, lock_path, idle_marker
        self.lock_file = None

    def sample(self):
        result = subprocess.run(["nvidia-smi", "-i", self.gpu_uuid,
                                 "--query-gpu=memory.free,temperature.gpu,utilization.gpu",
                                 "--format=csv,noheader,nounits"], capture_output=True,
                                text=True, timeout=2, check=True)
        free, temperature, utilization = [int(x.strip()) for x in result.stdout.strip().split(",")]
        return free, temperature, utilization

    def allowed(self, loading=False):
        import time
        try:
            marker = Path(self.idle_marker).stat()
            if time.time() - marker.st_mtime > 3:
                return False
            free, temperature, utilization = self.sample()
            processes = subprocess.run([
                "nvidia-smi", "-i", self.gpu_uuid,
                "--query-compute-apps=pid,process_name", "--format=csv,noheader,nounits"
            ], capture_output=True, text=True, timeout=2, check=True)
            for line in processes.stdout.splitlines():
                pid, name = line.split(",", 1)
                if int(pid.strip()) == os.getpid():
                    continue
                # Scheduler marker still proves idleness; a process name alone does not.
                if Path(name.strip()).name not in ("ollama", "ollama_llama_server", "llama-server"):
                    return False
            return free >= (3440 if loading else 750) and temperature < 80 and utilization < 20
        except (OSError, ValueError, subprocess.SubprocessError):
            return False

    def acquire(self):
        import fcntl
        self.lock_file = open(self.lock_path, "a")
        try:
            fcntl.flock(self.lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if not self.allowed(loading=True):
                raise RuntimeError("GPU admission unavailable")
        except Exception:
            self.release()
            raise

    def release(self):
        if self.lock_file:
            self.lock_file.close()
            self.lock_file = None


class SpeechService:
    def __init__(self, provider, token, peers, admission=lambda: True, queue_timeout_s=1.0):
        self.provider, self.token = provider, token
        self.peers = {str(ipaddress.ip_address(peer)) for peer in peers}
        self.admission, self.queue_timeout_s = admission, queue_timeout_s
        self.capacity = threading.BoundedSemaphore(2)
        self.worker = threading.Lock()
        self.active = {}
        self.lock = threading.Lock()

    def authorize(self, peer, authorization):
        if peer not in self.peers:
            return 403
        if not hmac.compare_digest(authorization or "", "Bearer " + self.token):
            return 401
        return 200

    def health(self):
        with self.lock:
            depth = max(0, len(self.active) - 1)
        return {"ready": bool(self.provider.health()["ready"]), "provider": self.provider.identity,
                "voice": "marius", "streaming": True, "sample_rates": [24000],
                "queue_depth": depth, "busy": self.worker.locked()}


def make_handler(service):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"
        server_version = "MiraTTS/1"
        sys_version = ""

        def setup(self):
            super().setup()
            self.connection.settimeout(2)

        def log_message(self, *_):
            pass  # no request lines, bodies, headers, peer identities, or tokens

        def reply(self, status, body):
            encoded = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def authenticated(self):
            status = service.authorize(self.client_address[0], self.headers.get("Authorization"))
            if status != 200:
                self.reply(status, {"error": "unauthorized"})
                return False
            return True

        def do_GET(self):
            if not self.authenticated():
                return
            if self.path in ("/v1/health", "/v1/tts/health"):
                self.reply(200, service.health())
            else:
                self.reply(404, {"error": "not_found"})

        def do_POST(self):
            if not self.authenticated():
                return
            if self.path != "/v1/tts":
                self.reply(404, {"error": "not_found"})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 8192 or self.headers.get("Transfer-Encoding"):
                    self.reply(413, {"error": "request_size"})
                    return
                if self.headers.get_content_type() != "application/json":
                    self.reply(400, {"error": "content_type"})
                    return
                body = json.loads(self.rfile.read(length))
                if isinstance(body, dict) and isinstance(body.get("text"), str) and len(body["text"]) > 600:
                    self.reply(413, {"error": "text_size"})
                    return
                request = parse_request(body)
            except (ValueError, KeyError, TypeError, OSError):
                self.reply(400, {"error": "invalid_request"})
                return
            if not service.capacity.acquire(False):
                self.reply(429, {"error": "busy"})
                return
            cancel = threading.Event()
            finished = threading.Event()
            acquired = False
            streaming = False
            with service.lock:
                if request.request_id in service.active:
                    service.capacity.release()
                    self.reply(409, {"error": "duplicate_active_request"})
                    return
                service.active[request.request_id] = cancel
            def disconnect_watch():
                while not finished.wait(.02):
                    try:
                        readable, _, _ = select.select([self.connection], [], [], 0)
                        if readable and not self.connection.recv(1, socket.MSG_PEEK):
                            cancel.set()
                            service.provider.cancel(request.request_id)
                            return
                    except OSError:
                        cancel.set()
                        return
            watcher = threading.Thread(target=disconnect_watch, daemon=True)
            watcher.start()
            try:
                acquired = service.worker.acquire(timeout=service.queue_timeout_s)
                if not acquired:
                    self.reply(429, {"error": "busy"})
                    return
                if cancel.is_set():
                    return
                if not service.provider.health()["ready"] or not service.admission():
                    self.reply(503, {"error": "unavailable"})
                    return
                self.send_response(200)
                for name, value in {"Content-Type": "application/octet-stream",
                                    "X-Audio-Format": "pcm_s16le", "X-Sample-Rate": "24000",
                                    "X-Channels": "1", "X-Stream-Version": "1",
                                    "X-Mira-Provider": service.provider.identity,
                                    "X-Mira-Voice": "marius", "Connection": "close"}.items():
                    self.send_header(name, value)
                self.end_headers()
                streaming = True
                total = seq = 0
                for chunk in service.provider.stream(request, cancel):
                    if cancel.is_set():
                        break
                    total += len(chunk.pcm)
                    if total > MAX_AUDIO_BYTES:
                        raise ValueError("duration exceeded")
                    self.wfile.write(encode_frame(request.request_id, request.sentence_index, seq, chunk.pcm))
                    self.wfile.flush()
                    seq += 1
                if not cancel.is_set():
                    self.wfile.write(encode_frame(request.request_id, request.sentence_index, seq, end=True))
                    self.wfile.flush()
            except Exception:
                cancel.set()
                service.provider.cancel(request.request_id)
                if not streaming:
                    try:
                        self.reply(503, {"error": "unavailable"})
                    except OSError:
                        pass
            finally:
                finished.set()
                if acquired:
                    service.worker.release()
                with service.lock:
                    service.active.pop(request.request_id, None)
                service.capacity.release()

    return Handler


class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 4

    def handle_error(self, request, client_address):
        pass  # exceptions must not leak request or machine data


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    args = parser.parse_args()
    cfg = json.loads(Path(args.config).read_text())
    allowed = {"bind", "port", "token_file", "peers", "gpu_uuid", "gpu_lock",
               "idle_marker", "root", "idle_unload_s"}
    if set(cfg) - allowed:
        raise ValueError("unknown configuration key")
    bind = ipaddress.ip_address(cfg["bind"])
    if not (bind.is_loopback or bind in ipaddress.ip_network("100.64.0.0/10")):
        raise ValueError("bind must use approved encrypted tailnet or loopback tunnel")
    token = load_token(cfg["token_file"])
    from .providers.chatterbox_nano import ChatterboxNanoProvider
    provider = ChatterboxNanoProvider(cfg.get("root", "/home/aiserver/tts-mira"))
    guard = GPUAdmission(cfg["gpu_uuid"], cfg["gpu_lock"], cfg["idle_marker"])
    service = SpeechService(provider, token, cfg["peers"], guard.allowed)
    # Loading is outside request handling: cold requests get 503, never wait for downloads.
    stop = threading.Event()
    def residency():
        import time
        last_busy = time.monotonic()
        while not stop.wait(.5):
            if not service.worker.acquire(False):
                last_busy = time.monotonic()
                try:
                    if guard.sample()[1] > 86:
                        # Only this service process; systemd handles recovery, never another GPU user.
                        os._exit(75)
                except (OSError, ValueError, subprocess.SubprocessError):
                    os._exit(75)
                continue
            try:
                if provider.model is None:
                    try:
                        guard.acquire()
                        provider.load()
                        last_busy = time.monotonic()
                    except Exception:
                        if provider.model is not None:
                            provider.unload()
                        guard.release()
                elif not guard.allowed() or time.monotonic() - last_busy > cfg.get("idle_unload_s", 120):
                    provider.unload()
                    guard.release()
            finally:
                service.worker.release()
    thread = threading.Thread(target=residency, daemon=True)
    thread.start()
    server = Server((str(bind), cfg.get("port", 8772)), make_handler(service))
    try:
        server.serve_forever()
    finally:
        stop.set()
        server.server_close()
        guard.release()


if __name__ == "__main__":
    main()
