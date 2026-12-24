#!/usr/bin/python3
"""Loopback compatibility API for the wall and Mira. No Spotify Web API credentials."""
import hashlib
import json
import math
import threading
import time
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


IMAGE_HTTP = build_opener(NoRedirect())

"""Small loopback RFC 6455 client and Soloist state source, stdlib only."""
import base64
import hashlib
import json
import os
import socket
import select
import struct
import threading
import time


class WebSocket:
    def __init__(self, host='127.0.0.1', port=4540):
        self.sock = socket.create_connection((host, port), timeout=5)
        self.buffer = bytearray()
        self.send_lock = threading.Lock()
        try:
            key = base64.b64encode(os.urandom(16)).decode()
            request = (f'GET / HTTP/1.1\r\nHost: {host}:{port}\r\nUpgrade: websocket\r\n'
                       f'Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n')
            self.sock.sendall(request.encode())
            while b'\r\n\r\n' not in self.buffer:
                chunk = self.sock.recv(4096)
                if not chunk or len(self.buffer) > 16384:
                    raise OSError('Invalid WebSocket handshake')
                self.buffer.extend(chunk)
            header, rest = bytes(self.buffer).split(b'\r\n\r\n', 1)
            self.buffer = bytearray(rest)
            lines = header.decode('ascii').split('\r\n')
            headers = {k.lower(): v.strip() for k, v in (line.split(':', 1) for line in lines[1:] if ':' in line)}
            accept = base64.b64encode(hashlib.sha1((key + '258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest()).decode()
            if (lines[0].split()[1] != '101' or headers.get('sec-websocket-accept', '').strip() != accept
                    or headers.get('upgrade', '').lower() != 'websocket'):
                raise OSError('Invalid WebSocket upgrade')
        except Exception:
            self.close()
            raise

    def close(self):
        self.sock.close()

    def read(self, n):
        while len(self.buffer) < n:
            chunk = self.sock.recv(max(4096, n - len(self.buffer)))
            if not chunk:
                raise OSError('WebSocket disconnected')
            self.buffer.extend(chunk)
        result = bytes(self.buffer[:n])
        del self.buffer[:n]
        return result

    def send(self, payload, opcode=1):
        if isinstance(payload, dict):
            payload = json.dumps(payload).encode()
        mask = os.urandom(4)
        n = len(payload)
        header = bytes([0x80 | opcode])
        if n < 126:
            header += bytes([0x80 | n])
        elif n < 65536:
            header += bytes([0x80 | 126]) + struct.pack('!H', n)
        else:
            header += bytes([0x80 | 127]) + struct.pack('!Q', n)
        with self.send_lock:
            self.sock.sendall(header + mask + bytes(v ^ mask[i % 4] for i, v in enumerate(payload)))

    def receive(self):
        fragments = bytearray()
        started = False
        while True:
            a, b = self.read(2)
            opcode, final = a & 15, bool(a & 128)
            if a & 112 or b & 128:
                raise OSError('Unsupported WebSocket frame')
            n = b & 127
            if n == 126:
                n = struct.unpack('!H', self.read(2))[0]
            elif n == 127:
                n = struct.unpack('!Q', self.read(8))[0]
            if n + len(fragments) > 1048576:
                raise OSError('WebSocket message too large')
            payload = self.read(n)
            if opcode >= 8 and (not final or n > 125):
                raise OSError('Invalid control frame')
            if opcode == 8:
                raise OSError('WebSocket closed')
            if opcode == 9:
                self.send(payload, 10)
                continue
            if opcode == 10:
                continue
            if opcode == 1 and not started:
                started = True
            elif opcode != 0 or not started:
                raise OSError('Invalid text continuation')
            fragments.extend(payload)
            if final:
                result = json.loads(fragments)
                if not isinstance(result, dict):
                    raise ValueError('Expected event object')
                return result


# Soloist can sit in "buffering" at speed 0 forever (2026-12-23: pause and play did not help, only a restart did). A
# short buffer at every track start is normal, so only this long without progress counts as stuck.
STALL_AFTER_S = 20


def empty():
    return {'songId': None, 'title': '', 'artist': '', 'album': '', 'cover': None,
            'duration': 0, 'position': 0, 'state': 'stopped', 'volume': 60,
            'device': 'Wall', 'output': 'Wall', 'connected': False,
            'stalled': False, 'stalled_s': 0}


class SoloistSource:
    def __init__(self, host='127.0.0.1', port=4540):
        self.host, self.port = host, port
        self.lock = threading.RLock()
        self.online = False
        self.logged_in = False
        self.state = empty()
        self.anchor = time.monotonic()
        self.speed = 0
        self.stop = threading.Event()
        self.clock = time.monotonic
        self.clear_stall()

    def clear_stall(self):
        # raw_status keeps Soloist's own word ("buffering"), which state folds into "stopped"
        self.raw_status = None
        self.raw_position_ms = None
        self.device_active = True
        self.stall_since = None

    def _stall_tick(self, progressed):
        stuck = self.raw_status == 'buffering' and self.speed == 0 and self.device_active
        if not stuck:
            self.stall_since = None
        elif progressed or self.stall_since is None:
            self.stall_since = self.clock()

    def snapshot(self):
        with self.lock:
            if not self.online or not self.logged_in:
                return empty()
            state = dict(self.state)
            if state['state'] == 'playing':
                state['position'] += max(0, time.monotonic() - self.anchor) * self.speed
            state['position'] = max(0, min(state['duration'], state['position']))
            state['connected'] = True
            stalled_s = 0 if self.stall_since is None else round(max(0, self.clock() - self.stall_since), 1)
            state['stalled_s'] = stalled_s
            state['stalled'] = stalled_s >= STALL_AFTER_S
            return state

    def event(self, event):
        with self.lock:
            kind = event.get('type')
            now = time.monotonic()
            song_before = self.state.get('songId')
            progressed = False
            if kind == 'auth_state':
                self.logged_in = bool(event.get('logged_in'))
                if not self.logged_in:
                    self.state, self.speed = empty(), 0
                    self.clear_stall()
                return
            if kind in ('playback_state', 'track_changed'):
                item = event.get('item') or {}
                d = item.get('decorations') or {}
                name = lambda entity: (entity.get('decorations') or {}).get('identity', {}).get('name', '')
                title = name(item)
                covers = d.get('visual_identity', {}).get('cover', [])
                cover = next((c.get('url') for c in covers if c.get('size') == 'large'), None)
                cover = cover or next((c.get('url') for c in covers if c.get('url')), None)
                ident = item.get('uri') or title
                self.state.update(songId=hashlib.sha256(ident.encode()).hexdigest()[:32] if ident else None,
                                  title=title, artist=', '.join(filter(None, (name(c.get('entity', {})) for c in d.get('creators', [])))),
                                  album=name(d.get('parent', {}).get('entity', {})), cover=cover,
                                  duration=max(0, d.get('playback', {}).get('duration_ms', 0) / 1000), position=0)
                self.anchor = now
                # The 30 s idle refresh repeats the same item; only a different track is progress.
                progressed = self.state['songId'] != song_before
            if kind in ('playback_state', 'playback_changed'):
                self.state['position'] = self.snapshot()['position']
                self.anchor = now
                self.state['state'] = {'playing': 'playing', 'paused': 'paused'}.get(event.get('status'), 'stopped')
                self.speed = 1 if self.state['state'] == 'playing' else 0
                self.raw_status = event.get('status')
            if kind in ('playback_state', 'volume_changed') and 'volume' in event:
                self.state['volume'] = round(max(0, min(100, event['volume'])))
            if kind in ('playback_state', 'position_sync') and 'position' in event:
                p = event['position']
                self.speed = max(0, p.get('speed', 0))
                raw_ms = p.get('position_ms', 0)
                progressed = progressed or (self.raw_position_ms is not None and raw_ms != self.raw_position_ms)
                self.raw_position_ms = raw_ms
                lag = max(0, min(30, time.time() - p.get('timestamp_ms', time.time() * 1000) / 1000))
                self.state['position'] = max(0, p.get('position_ms', 0) / 1000 + lag * self.speed)
                self.anchor = now
            if kind == 'device_changed' and not event.get('is_active', True):
                self.state['position'] = self.snapshot()['position']
                self.state['state'], self.speed = 'stopped', 0
                self.anchor = now
                self.clear_stall()
                self.device_active = False
            elif kind == 'device_changed':
                self.device_active = True
            self._stall_tick(progressed)

    def run(self):
        while not self.stop.is_set():
            ws = None
            try:
                ws = WebSocket(self.host, self.port)
                ws.sock.settimeout(90)
                with self.lock:
                    self.online = True
                print('Soloist WebSocket connected', flush=True)
                while not self.stop.is_set():
                    # Refresh quietly when idle, without dropping valid state every socket timeout.
                    if not ws.buffer and not select.select([ws.sock], [], [], 30)[0]:
                        ws.send({'type': 'command', 'command': 'get_state' if self.logged_in else 'get_auth_state'})
                    # A partial-frame timeout reconnects for a fresh snapshot.
                    self.event(ws.receive())
            except (OSError, ValueError, TypeError, KeyError, AttributeError):
                pass
            finally:
                if ws:
                    ws.close()
                with self.lock:
                    was_online = self.online
                    self.online = self.logged_in = False
                    self.state = empty()
                    self.clear_stall()
                if was_online:
                    print('Soloist WebSocket disconnected; reconnecting', flush=True)
            self.stop.wait(2)

    def command(self, command, **fields):
        # A separate connection correlates errors without ambiguous concurrent command replies.
        ws = WebSocket(self.host, self.port)
        try:
            ws.send({'type': 'command', 'command': command, **fields})
            deadline = time.monotonic() + 4
            while time.monotonic() < deadline:
                event = ws.receive()
                if event.get('type') == 'error':
                    raise OSError('Soloist rejected command')
                if event.get('type') == 'command_result' and event.get('command') == command:
                    return
            raise OSError('Soloist command timed out')
        finally:
            ws.close()


LOCK = threading.RLock()
TRACKS = OrderedDict()
SOURCE = SoloistSource()


def idle():
    return empty()


def status():
    result = SOURCE.snapshot()
    if result['songId']:
        with LOCK:
            TRACKS[result['songId']] = dict(result)
            TRACKS.move_to_end(result['songId'])
            while len(TRACKS) > 128:
                TRACKS.popitem(last=False)
    return result


def control(action, body):
    if action in ('play', 'resume') and body:
        return 501, {'error': 'not_supported', 'message': 'Playing music by name is not supported. Pick music in the Spotify app.'}
    if action not in ('play', 'resume', 'pause', 'next', 'previous', 'volume'):
        return 404, {'error': 'not_found'}
    fields = {}
    if action == 'volume':
        value = body.get('volume')
        if isinstance(value, bool) or not isinstance(value, (float, int)) or not math.isfinite(value) or not 0 <= value <= 100:
            return 400, {'error': 'volume must be a number from 0 to 100'}
        fields['volume'] = value
    if not SOURCE.snapshot()['connected']:
        return 409, {'error': 'not_connected', 'message': 'Pick Wall in the Spotify app first.'}
    try:
        command = {'play': 'play', 'resume': 'play', 'pause': 'pause', 'next': 'skip_next', 'previous': 'skip_prev', 'volume': 'set_volume'}[action]
        SOURCE.command(command, **fields)
        return 200, {'ok': True, 'player': status()}
    except (OSError, ValueError, TypeError):
        return 503, {'error': 'player_unavailable', 'message': 'Pick Wall in the Spotify app.'}


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        super().setup()
        self.connection.settimeout(5)

    def log_message(self, fmt, *args):
        # Never log query strings or the legacy authentication headers.
        pass

    def send(self, code, body, media='application/json'):
        raw = json.dumps(body).encode() if media == 'application/json' else body
        self.send_response(code)
        self.send_header('Content-Type', media)
        self.send_header('Content-Length', str(len(raw)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        url = urlsplit(self.path)
        path = url.path.rstrip('/')
        if path in ('/health', '/x/echo/status', '/status'):
            return self.send(200, {'ok': True, 'player': status(), 'device': 'Wall'})
        if path.startswith('/x/lyrics/'):
            return self.send(200, {'kind': 'none', 'synced': False, 'lines': []})
        if path.startswith('/x/viz/'):
            return self.send(200, b'', 'application/octet-stream')
        if path.startswith('/rest/'):
            method = path.rsplit('/', 1)[1].removesuffix('.view')
            song_id = parse_qs(url.query).get('id', [''])[0]
            status()
            with LOCK:
                song = dict(TRACKS.get(song_id, idle()))
            envelope = {'status': 'ok', 'version': '1.16.1', 'type': 'spotify-wall', 'serverVersion': '1'}
            if method == 'getSong':
                envelope['song'] = {'id': song_id, 'title': song['title'], 'artist': song['artist'],
                                    'album': song['album'], 'duration': song['duration'], 'coverArt': song_id}
            elif method == 'getLyricsBySongId':
                envelope['lyricsList'] = {'structuredLyrics': []}
            elif method == 'getCoverArt':
                cover = song.get('cover')
                # Only Spotify's image CDN is accepted, never caller-supplied URLs.
                parsed = urlsplit(cover or '')
                if parsed.scheme == 'https' and parsed.hostname == 'i.scdn.co' and not parsed.username and not parsed.port:
                    try:
                        with IMAGE_HTTP.open(Request(cover, headers={'User-Agent': 'spotify-wall/1'}), timeout=3) as response:
                            final = urlsplit(response.url)
                            data = response.read(4 * 1024 * 1024 + 1)
                            media = response.headers.get_content_type()
                            if final.hostname == 'i.scdn.co' and final.scheme == 'https' and media in ('image/jpeg', 'image/png') and len(data) <= 4 * 1024 * 1024:
                                return self.send(200, data, media)
                    except (OSError, ValueError):
                        pass
                envelope.update(status='failed', error={'code': 70, 'message': 'No cover'})
            else:
                return self.send(404, {'error': 'not_found'})
            return self.send(200, {'subsonic-response': envelope})
        self.send(404, {'error': 'not_found'})

    def do_POST(self):
        # Reject browser-origin requests while allowing local non-browser clients.
        if self.headers.get('Origin') or self.headers.get('Sec-Fetch-Site'):
            return self.send(403, {'error': 'local_clients_only'})
        try:
            size = int(self.headers.get('Content-Length', '0'))
            if not 0 <= size <= 4096:
                raise ValueError()
            body = json.loads(self.rfile.read(size) or b'{}')
            if not isinstance(body, dict):
                raise ValueError()
        except (ValueError, UnicodeError):
            return self.send(400, {'error': 'invalid_json'})
        path = urlsplit(self.path).path
        if not path.startswith('/x/echo/'):
            return self.send(404, {'error': 'not_found'})
        code, data = control(path.rsplit('/', 1)[1], body)
        self.send(code, data)


if __name__ == '__main__':
    threading.Thread(target=SOURCE.run, daemon=True).start()
    # 4533 is a compatibility listener, not a restarted Navidrome service.
    servers = [ThreadingHTTPServer(('127.0.0.1', port), Handler) for port in (4534, 4533)]
    threading.Thread(target=servers[1].serve_forever, daemon=True).start()
    servers[0].serve_forever()
