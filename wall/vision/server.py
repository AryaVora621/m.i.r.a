"""Authenticated loopback HTTP shell. No body, token, frame or URL logging."""
import argparse
import hashlib
import hmac
import ipaddress
import json
import resource
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit, parse_qs
from .models import CameraError, VisionConfig, strict, uuid_field
from .broker import CameraBroker
from .v4l2_capture import V4L2Capture

MAX_BODY = 16384


def loopback(host):
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class IndicatorLeases:
    """Wall proxy acknowledges a visible capture/upload indicator before requesting work."""
    def __init__(self, monotonic=time.monotonic):
        self.clock, self.leases, self.lock = monotonic, {}, threading.Lock()

    def acknowledge(self, lease_id, generation, state):
        uuid_field(lease_id)
        if type(generation) is not int or state not in ('capturing', 'uploading'):
            raise CameraError('invalid_indicator', 400)
        with self.lock:
            self.leases = {lease_id: (generation, state, self.clock() + 5)}
        return {'accepted': True}

    def clear(self):
        with self.lock:
            self.leases.clear()

    def __call__(self, state, generation, lease):
        if state not in ('capturing', 'uploading'):
            return True
        with self.lock:
            saved = self.leases.get(lease)
            return bool(saved and saved[0] == generation and saved[1] == state and saved[2] > self.clock())


class CameraApplication:
    def __init__(self, broker, token, indicator=None, wall_token=None):
        if not isinstance(token, str) or len(token.strip()) < 16:
            raise ValueError('dedicated camera token is required')
        if wall_token is not None and (not isinstance(wall_token, str) or len(wall_token.strip()) < 16
                                       or hmac.compare_digest(wall_token.strip(), token.strip())):
            raise ValueError('separate wall indicator token is required')
        self.broker, self._token, self.indicator = broker, token.strip(), indicator
        self._wall_token = wall_token.strip() if wall_token else None

    def role(self, authorization):
        # Two credentials so the brain can never fake the indicator acknowledgement and the wall can never capture.
        if hmac.compare_digest(authorization or '', 'Bearer ' + self._token):
            return 'brain'
        if self._wall_token and hmac.compare_digest(authorization or '', 'Bearer ' + self._wall_token):
            return 'wall'
        return None

    def request(self, method, target, body, *, peer, authorization):
        request_id = str(__import__('uuid').uuid4())
        try:
            if not loopback(peer):
                raise CameraError('loopback_required', 403)
            role = self.role(authorization)
            if role is None:
                raise CameraError('unauthorized', 401)
            if len(body) > MAX_BODY:
                raise CameraError('request_too_large', 413)
            url = urlsplit(target)
            path, query = url.path, parse_qs(url.query)
            if role == 'wall' and not ((method == 'GET' and path == '/v1/camera/state')
                                       or (method == 'POST' and path in ('/v1/camera/indicator', '/v1/camera/indicator/revoke'))):
                raise CameraError('forbidden_for_wall', 403)
            if role == 'brain' and method == 'POST' and path in ('/v1/camera/indicator', '/v1/camera/indicator/revoke'):
                raise CameraError('indicator_requires_wall', 403)
            if method == 'GET':
                if path == '/v1/camera/state':
                    result = self.broker.snapshot()
                    if role == 'wall':
                        result['pending_lease'] = self.broker.lease_snapshot()
                    return 200, result, {}
                if path.startswith('/v1/camera/indicator/status/'):
                    return 200, self.broker.indicator_status(path.rsplit('/', 1)[1]), {}
                if path.startswith('/v1/camera/frames/'):
                    if set(query) != {'privacy_generation'} or len(query['privacy_generation']) != 1:
                        raise CameraError('generation_required', 400)
                    data = self.broker.get_frame(path.rsplit('/', 1)[1], int(query['privacy_generation'][0]))
                    return 200, data, {'Content-Type': 'image/jpeg'}
                if path.startswith('/v1/vision/analyses/'):
                    return 200, self.broker.analysis(path.rsplit('/', 1)[1]), {}
                raise CameraError('route_missing', 404)
            if method != 'POST' or query:
                raise CameraError('route_missing', 404)
            payload = json.loads(body)
            if not isinstance(payload, dict):
                raise CameraError('invalid_fields', 400)
            request_id = uuid_field(payload.get('request_id'))
            fingerprint = hashlib.sha256(path.encode() + json.dumps(payload, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
            previous = self.broker.store.begin(request_id, fingerprint)
            if previous:
                return previous[0], previous[1], {}
            try:
                status, result = self._mutate(path, payload)
            except CameraError as exc:
                status, result = exc.status, error_payload(exc.code, request_id)
            self.broker.store.finish(request_id, status, result)
            return status, result, {}
        except (ValueError, TypeError, UnicodeError):
            return 400, error_payload('malformed', request_id), {}
        except CameraError as exc:
            return exc.status, error_payload(exc.code, request_id), {}
        except Exception:
            return 503, error_payload('camera_unavailable', request_id), {}

    def _mutate(self, path, payload):
        if path == '/v1/camera/capture':
            return 201, self.broker.capture(payload)
        if path == '/v1/camera/select':
            return 200, self.broker.select(payload)
        if path == '/v1/vision/analyze':
            return 202, self.broker.analyze(payload)
        if path == '/v1/camera/off':
            strict(payload, ('request_id', 'reason'))
            return 200, self.broker.off(payload['reason'])
        if path == '/v1/camera/on':
            strict(payload, ('request_id',))
            return 200, self.broker.on()
        if path == '/v1/camera/guest':
            strict(payload, ('request_id', 'enabled', 'privacy_generation'))
            return 200, self.broker.set_guest(payload['enabled'], payload['privacy_generation'])
        if path == '/v1/camera/indicator/request':
            strict(payload, ('request_id', 'privacy_generation', 'state'))
            return 200, self.broker.request_indicator(payload['state'], payload['privacy_generation'])
        if path == '/v1/camera/indicator/revoke':
            strict(payload, ('request_id', 'indicator_lease_id'))
            return 200, self.broker.revoke_indicator(payload['indicator_lease_id'])
        if path == '/v1/camera/indicator':
            strict(payload, ('request_id', 'indicator_lease_id', 'privacy_generation', 'state'))
            if self.indicator is None:
                raise CameraError('indicator_unavailable', 503)
            return 200, self.broker.acknowledge_indicator(payload['indicator_lease_id'], payload['privacy_generation'], payload['state'])
        if path == '/v1/vision/analyses/cancel':
            strict(payload, ('request_id', 'analysis_id', 'generation'))
            return 200, self.broker.cancel_analysis(payload['analysis_id'], payload['generation'])
        raise CameraError('route_missing', 404)


def error_payload(code, request_id):
    return {'error': {'code': code, 'message': code.replace('_', ' '), 'retryable': False}, 'request_id': request_id}


def make_handler(application):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def setup(self):
            super().setup()
            self.connection.settimeout(3)

        def do_GET(self):
            self._serve()

        def do_POST(self):
            self._serve()

        def _serve(self):
            # Authenticate before reading any body, including a slow sender.
            authorized = loopback(self.client_address[0]) and application.role(self.headers.get('Authorization', '')) is not None
            try:
                size = int(self.headers.get('Content-Length', '0'))
                if self.headers.get('Transfer-Encoding') or not 0 <= size <= MAX_BODY:
                    raise ValueError()
            except ValueError:
                size = MAX_BODY + 1
            body = self.rfile.read(size) if authorized and size <= MAX_BODY else b'x' * (MAX_BODY + 1)
            status, result, headers = application.request(self.command, self.path, body,
                                                         peer=self.client_address[0], authorization=self.headers.get('Authorization'))
            raw = result if isinstance(result, bytes) else json.dumps(result).encode()
            self.send_response(status)
            for key, value in {'Content-Type': 'application/json', 'Content-Length': str(len(raw)),
                               'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer',
                               'X-Content-Type-Options': 'nosniff', 'Connection': 'close', **headers}.items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(raw)
            self.close_connection = True
    return Handler


def build_server(application, host='127.0.0.1', port=8773):
    if host != '127.0.0.1':
        raise ValueError('camera server binds only IPv4 loopback')
    return ThreadingHTTPServer((host, port), make_handler(application))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--config', required=True)
    args = parser.parse_args()
    cfg = VisionConfig.from_dict(json.loads(Path(args.config).read_text())['vision'])
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    # Credentials are read only by the deployed service, never printed or returned.
    token = Path(cfg.token_file).expanduser().read_text().strip()
    # Cooperating service instances cannot contend for the device, even on another port.
    import fcntl
    state_dir = Path(cfg.state_file).parent
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    owner_lock = (state_dir / 'camera-owner.lock').open('a')
    fcntl.flock(owner_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    indicator = IndicatorLeases()
    provider = None
    if cfg.cloud_enabled:
        if cfg.provider != 'anthropic' or not cfg.provider_model or not cfg.api_key_file:
            raise ValueError('configured Anthropic provider required')
        from brain.vision_client import AnthropicVisionProvider
        provider = AnthropicVisionProvider(cfg.provider_model, cfg.api_key_file)
    broker = CameraBroker(cfg, V4L2Capture(cfg), indicator, provider)
    # Without a wall credential the indicator can never be acknowledged, so capture stays refused (fail closed).
    wall_token = Path(cfg.wall_token_file).expanduser().read_text().strip() if cfg.wall_token_file else None
    app = CameraApplication(broker, token, indicator, wall_token)
    server = build_server(app)
    stop = threading.Event()
    def reaper():
        while not stop.wait(0.1):
            broker.tick()
    thread = threading.Thread(target=reaper, daemon=True)
    thread.start()
    try:
        server.serve_forever()
    finally:
        stop.set()
        server.server_close()
        broker.close()
        thread.join()


if __name__ == '__main__':
    main()
