#!/usr/bin/python3
import base64
import hashlib
import importlib.util
import json
from pathlib import Path
import socket
import struct
import threading
import time
import unittest
from urllib.request import urlopen, Request

spec = importlib.util.spec_from_file_location('adapter', Path(__file__).with_name('spotify_nowplaying.py'))
a = importlib.util.module_from_spec(spec)
spec.loader.exec_module(a)


def frame(event, opcode=1, final=True):
    data = json.dumps(event).encode() if isinstance(event, dict) else event
    head = bytes([(128 if final else 0) | opcode])
    if len(data) < 126:
        return head + bytes([len(data)]) + data
    return head + b'\x7e' + struct.pack('!H', len(data)) + data


def exact(sock, n):
    data = b''
    while len(data) < n:
        chunk = sock.recv(n-len(data))
        if not chunk:
            raise EOFError()
        data += chunk
    return data


def client_frame(sock):
    first, second = exact(sock, 2)
    assert second & 128
    n = second & 127
    if n == 126:
        n = struct.unpack('!H', exact(sock, 2))[0]
    elif n == 127:
        n = struct.unpack('!Q', exact(sock, 8))[0]
    mask = exact(sock, 4)
    return first & 15, bytes(v ^ mask[i % 4] for i, v in enumerate(exact(sock, n)))


class Fake:
    def __init__(self, handler):
        self.listener = socket.socket()
        self.listener.bind(('127.0.0.1', 0))
        self.listener.listen()
        self.port = self.listener.getsockname()[1]
        self.errors = []
        self.handler = handler
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def run(self):
        try:
            with self.listener, self.listener.accept()[0] as sock:
                sock.settimeout(3)
                header = b''
                while b'\r\n\r\n' not in header:
                    header += sock.recv(4096)
                key = next(line.split(b':', 1)[1].strip() for line in header.split(b'\r\n') if line.startswith(b'Sec-WebSocket-Key:'))
                accept = base64.b64encode(hashlib.sha1(key+b'258EAFA5-E914-47DA-95CA-C5AB0DC85B11').digest())
                sock.sendall(b'HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: '+accept+b'\r\n\r\n')
                self.handler(sock)
        except Exception as exc:
            self.errors.append(exc)

    def finish(self):
        self.thread.join(4)
        assert not self.thread.is_alive()
        if self.errors:
            raise self.errors[0]


def entity(name='Song'):
    return {'uri': 'spotify:track:test', 'decorations': {'identity': {'name': name},
        'playback': {'duration_ms': 200000}, 'creators': [{'entity': {'decorations': {'identity': {'name': 'Artist'}}}}],
        'parent': {'entity': {'decorations': {'identity': {'name': 'Album'}}}},
        'visual_identity': {'cover': [{'size': 'large', 'url': 'https://i.scdn.co/image/test'}]}}}


class Tests(unittest.TestCase):
    def setUp(self):
        a.SOURCE = a.SoloistSource()
        a.TRACKS.clear()

    def test_idle_and_validation(self):
        self.assertEqual(a.status(), a.idle())
        self.assertEqual(a.control('pause', {})[0], 409)
        for value in (True, -1, 101, float('nan'), '20'):
            self.assertEqual(a.control('volume', {'volume': value})[0], 400)
        self.assertEqual(a.control('play', {'query': 'song'})[0], 501)
        self.assertEqual(a.control('unknown', {})[0], 404)

    def test_events_and_position(self):
        s = a.SOURCE
        s.online = True
        s.event({'type': 'auth_state', 'logged_in': True})
        s.event({'type': 'playback_state', 'item': entity(), 'status': 'playing', 'volume': 63,
                 'position': {'position_ms': 10000, 'timestamp_ms': time.time()*1000, 'speed': 1}})
        state = a.status()
        self.assertEqual((state['title'], state['artist'], state['album']), ('Song', 'Artist', 'Album'))
        self.assertEqual(state['volume'], 63)
        self.assertAlmostEqual(state['position'], 10, places=1)
        s.anchor -= 3
        self.assertAlmostEqual(s.snapshot()['position'], 13, places=1)
        s.event({'type': 'playback_changed', 'status': 'paused'})
        position = s.snapshot()['position']
        s.anchor -= 10
        self.assertEqual(s.snapshot()['position'], position)
        s.event({'type': 'volume_changed', 'volume': 24})
        self.assertEqual(s.snapshot()['volume'], 24)
        s.event({'type': 'track_changed', 'item': entity('New')})
        self.assertEqual(s.snapshot()['position'], 0)
        s.event({'type': 'auth_state', 'logged_in': False})
        self.assertEqual(s.snapshot(), a.idle())

    def test_fragment_ping_and_masking(self):
        def handler(sock):
            data = json.dumps({'type': 'auth_state', 'logged_in': False}).encode()
            sock.sendall(frame(data[:12], final=False) + frame(b'ping', 9) + frame(data[12:], 0))
            self.assertEqual(client_frame(sock), (10, b'ping'))
        server = Fake(handler)
        ws = a.WebSocket(port=server.port)
        self.assertEqual(ws.receive()['type'], 'auth_state')
        ws.close()
        server.finish()

    def test_control_wire_mapping(self):
        for action, expected in [('resume', 'play'), ('pause', 'pause'), ('next', 'skip_next'), ('previous', 'skip_prev'), ('volume', 'set_volume')]:
            def handler(sock):
                sock.sendall(frame({'type': 'auth_state', 'logged_in': True}))
                opcode, data = client_frame(sock)
                message = json.loads(data)
                self.assertEqual(message['type'], 'command')
                self.assertEqual(message['command'], expected)
                if action == 'volume':
                    self.assertEqual(message['volume'], 37)
                sock.sendall(frame({'type': 'command_result', 'command': expected}))
            server = Fake(handler)
            a.SOURCE = a.SoloistSource(port=server.port)
            a.SOURCE.online = a.SOURCE.logged_in = True
            self.assertEqual(a.control(action, {'volume': 37} if action == 'volume' else {})[0], 200)
            server.finish()

    def test_error_is_not_success(self):
        def handler(sock):
            client_frame(sock)
            sock.sendall(frame({'type': 'error', 'message': 'not authorized'}))
        server = Fake(handler)
        a.SOURCE = a.SoloistSource(port=server.port)
        a.SOURCE.online = a.SOURCE.logged_in = True
        self.assertEqual(a.control('pause', {})[0], 503)
        server.finish()

    def test_stream_updates_and_disconnect_reset(self):
        delivered = threading.Event()
        release = threading.Event()
        def handler(sock):
            sock.sendall(frame({'type': 'auth_state', 'logged_in': True}) + frame({
                'type': 'playback_state', 'item': entity(), 'status': 'paused', 'volume': 40,
                'position': {'position_ms': 25000, 'speed': 0}}))
            delivered.set()
            release.wait(3)
        server = Fake(handler)
        source = a.SoloistSource(port=server.port)
        worker = threading.Thread(target=source.run, daemon=True)
        worker.start()
        self.assertTrue(delivered.wait(3))
        deadline = time.monotonic() + 2
        while source.snapshot()['title'] != 'Song' and time.monotonic() < deadline:
            threading.Event().wait(0.01)
        self.assertEqual(source.snapshot()['title'], 'Song')
        self.assertEqual(source.snapshot()['position'], 25)
        source.stop.set()
        release.set()
        worker.join(3)
        self.assertFalse(worker.is_alive())
        self.assertEqual(source.snapshot(), a.idle())
        server.finish()

    def _buffering(self, entity_name='Song', position_ms=42000):
        """A logged-in source whose stall clock runs on a fake time; returns the clock list to move it."""
        s = a.SOURCE
        s.online = True
        t = [1000.0]
        s.clock = lambda: t[0]
        s.event({'type': 'auth_state', 'logged_in': True})
        s.event({'type': 'playback_state', 'item': entity(entity_name), 'status': 'buffering', 'volume': 50,
                 'position': {'position_ms': position_ms, 'timestamp_ms': time.time()*1000, 'speed': 0}})
        return s, t

    def test_buffering_at_speed_zero_is_a_stall_only_after_twenty_seconds(self):
        s, t = self._buffering()
        snap = s.snapshot()
        self.assertEqual(snap['state'], 'stopped')  # buffering still reads as stopped
        self.assertEqual((snap['stalled'], snap['stalled_s']), (False, 0))
        t[0] += 19.9
        self.assertFalse(s.snapshot()['stalled'])
        t[0] += 0.1
        snap = s.snapshot()
        self.assertTrue(snap['stalled'])
        self.assertEqual(snap['stalled_s'], 20)
        self.assertEqual(set(snap), set(a.idle()))

    def test_the_idle_refresh_repeating_the_same_track_keeps_the_stall_clock(self):
        s, t = self._buffering()
        t[0] += 15
        s.event({'type': 'playback_state', 'item': entity(), 'status': 'buffering', 'volume': 50,
                 'position': {'position_ms': 42000, 'timestamp_ms': time.time()*1000, 'speed': 0}})
        t[0] += 10
        snap = s.snapshot()
        self.assertTrue(snap['stalled'])
        self.assertEqual(snap['stalled_s'], 25)

    def test_position_progress_or_a_new_track_restarts_the_stall_clock(self):
        s, t = self._buffering()
        t[0] += 15
        s.event({'type': 'position_sync', 'position': {'position_ms': 43000, 'speed': 0}})
        t[0] += 10
        self.assertFalse(s.snapshot()['stalled'])
        self.assertEqual(s.snapshot()['stalled_s'], 10)
        t[0] += 10
        self.assertTrue(s.snapshot()['stalled'])
        same = entity('Same uri')  # the songId comes from the uri, so a retitle alone is not a new track
        s.event({'type': 'track_changed', 'item': same})
        self.assertTrue(s.snapshot()['stalled'])
        other = dict(entity('Other'), uri='spotify:track:other')
        s.event({'type': 'track_changed', 'item': other})
        self.assertFalse(s.snapshot()['stalled'])
        self.assertEqual(s.snapshot()['stalled_s'], 0)

    def test_moving_or_playing_is_never_a_stall(self):
        s, t = self._buffering()
        s.event({'type': 'position_sync', 'position': {'position_ms': 42000, 'speed': 1}})
        t[0] += 60
        self.assertEqual((s.snapshot()['stalled'], s.snapshot()['stalled_s']), (False, 0))
        s.event({'type': 'playback_changed', 'status': 'playing'})
        t[0] += 60
        self.assertFalse(s.snapshot()['stalled'])

    def test_pause_inactive_device_and_logout_clear_the_stall_clock(self):
        for clear in ({'type': 'playback_changed', 'status': 'paused'},
                      {'type': 'device_changed', 'is_active': False},
                      {'type': 'auth_state', 'logged_in': False}):
            a.SOURCE = a.SoloistSource()
            s, t = self._buffering()
            t[0] += 30
            self.assertTrue(s.snapshot()['stalled'], clear)
            s.event(clear)
            self.assertIsNone(s.stall_since, clear)
            t[0] += 30
            self.assertFalse(s.snapshot()['stalled'], clear)
        # an inactive device that comes back needs a fresh buffering report before the clock runs again
        a.SOURCE = a.SoloistSource()
        s, t = self._buffering()
        s.event({'type': 'device_changed', 'is_active': False})
        s.event({'type': 'device_changed', 'is_active': True})
        t[0] += 30
        self.assertFalse(s.snapshot()['stalled'])

    def test_disconnect_clears_the_stall_clock(self):
        delivered = threading.Event()
        def handler(sock):
            sock.sendall(frame({'type': 'auth_state', 'logged_in': True}) + frame({
                'type': 'playback_state', 'item': entity(), 'status': 'buffering', 'volume': 40,
                'position': {'position_ms': 25000, 'speed': 0}}))
            delivered.set()
        server = Fake(handler)
        source = a.SoloistSource(port=server.port)
        seen = []
        source.clock = lambda: 1000.0
        original = source._stall_tick
        def tick(progressed):
            original(progressed)
            seen.append(source.stall_since)
        source._stall_tick = tick
        worker = threading.Thread(target=source.run, daemon=True)
        worker.start()
        self.assertTrue(delivered.wait(3))
        server.finish()
        deadline = time.monotonic() + 3
        while not (seen and seen[-1] == 1000.0 and source.stall_since is None) and time.monotonic() < deadline:
            threading.Event().wait(0.01)
        source.stop.set()
        worker.join(5)
        self.assertIn(1000.0, seen)  # the buffering report did start the clock
        self.assertIsNone(source.stall_since)
        self.assertEqual(source.snapshot(), a.idle())

    def test_http_compatibility(self):
        server = a.ThreadingHTTPServer(('127.0.0.1', 0), a.Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = 'http://127.0.0.1:%d' % server.server_port
        try:
            for route in ('/x/echo/status', '/status', '/health'):
                with urlopen(base+route) as response:
                    self.assertEqual(response.status, 200)
                    self.assertEqual(json.load(response)['player'], a.idle())
            with urlopen(base+'/x/lyrics/id') as response:
                self.assertEqual(json.load(response)['kind'], 'none')
            with urlopen(base+'/rest/getLyricsBySongId?id=x') as response:
                self.assertEqual(json.load(response)['subsonic-response']['lyricsList'], {'structuredLyrics': []})
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

if __name__ == '__main__':
    unittest.main(verbosity=2)
