import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest
from listener_plugins.kev_shadow import QUESTIONS, Shadow, SPEC, validate
from mirakit.plugin import ConfigError


def wait_for(fn, timeout=3):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if fn():
            return
        time.sleep(.005)
    assert fn()


@pytest.fixture
def server():
    calls, release = [], threading.Event()
    mode = ['ok']
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass
        def do_POST(self):
            calls.append(json.loads(self.rfile.read(int(self.headers['Content-Length']))))
            if mode[0] == 'hang':
                release.wait(2)
            self.send_response(500 if mode[0] == '500' else 200)
            self.end_headers()
            try:
                self.wfile.write(json.dumps({'answers': {'route': {'choice': 'small_local'}}}).encode())
            except (BrokenPipeError, ConnectionResetError):
                pass
    http = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=http.serve_forever, daemon=True)
    thread.start()
    yield f'http://127.0.0.1:{http.server_port}', calls, mode
    release.set()
    http.shutdown()
    http.server_close()
    thread.join()


def record(i=0):
    return dict(time=time.time(), heard=f'hello {i}', live_path='intent:time', reply_length=12,
                guest=True, total_ms=123, brain_fast_route=None, hermes_handoff=False)


def test_record_written(tmp_path, server):
    url, calls, _ = server
    path = tmp_path / 'state/log.jsonl'
    shadow = Shadow(path, url)
    shadow.start()
    try:
        row = record()
        shadow.enqueue(row.copy())
        wait_for(lambda: path.exists() and path.stat().st_size)
        result = json.loads(path.read_text())
        assert all(result[k] == v for k, v in row.items())
        assert result['kev']['answers']['route']['choice'] == 'small_local'
        assert result['kev_latency_ms'] > 0
        assert calls[0]['questions'] == QUESTIONS
        assert calls[0]['state'] == row['heard']
        assert path.stat().st_mode & 0o777 == 0o600
    finally:
        shadow.close()


@pytest.mark.parametrize('failure', ['hang', '500'])
def test_failure_does_not_block_enqueue(tmp_path, server, failure):
    url, calls, mode = server
    mode[0] = failure
    path = tmp_path / 'log'
    shadow = Shadow(path, url, timeout=.1)
    shadow.start()
    try:
        shadow.enqueue(record())
        wait_for(lambda: calls)
        times = []
        for i in range(100):
            start = time.perf_counter()
            shadow.enqueue(record(i))
            times.append(time.perf_counter() - start)
        assert max(times) < .005
        wait_for(lambda: path.exists() and path.stat().st_size)
        assert json.loads(path.read_text().splitlines()[0])['kev_error']
    finally:
        shadow.close()


def test_active_wait_and_disable(tmp_path, server):
    url, calls, _ = server
    shadow = Shadow(tmp_path / 'log', url)
    shadow.active = 1
    shadow.start()
    try:
        shadow.enqueue(record())
        time.sleep(.08)
        assert calls == []
        shadow.active = 0
        shadow.on_state('speaking')
        time.sleep(.08)
        assert calls == []
        shadow.on_state('idle')
        wait_for(lambda: len(calls) == 1)
        shadow.enabled = False
        shadow.enqueue(record(1))
        time.sleep(.08)
        assert len(calls) == 1
    finally:
        shadow.close()


def test_queue_drops_oldest_and_rotation(tmp_path):
    shadow = Shadow(tmp_path / 'log', rotate_bytes=500)
    for i in range(25):
        shadow.enqueue(record(i))
    assert len(shadow.queue) == 20
    assert shadow.queue[0]['heard'] == 'hello 5'
    for i in range(10):
        shadow.write(record(i))
    assert shadow.path.stat().st_size <= 500
    assert shadow.path.with_name('log.1').stat().st_size <= 500
    assert len(list(tmp_path.iterdir())) == 2
    shadow.close()
    shadow.enqueue(record())
    assert not shadow.queue


def test_disabled_from_start_never_requests(tmp_path, server):
    url, calls, _ = server
    shadow = Shadow(tmp_path / 'log', url, enabled=False)
    shadow.start()
    try:
        shadow.enqueue(record())
        time.sleep(.08)
        assert not calls and not shadow.queue
    finally:
        shadow.close()


def test_new_turn_during_request_blocks_next(tmp_path, server):
    url, calls, mode = server
    mode[0] = 'hang'
    shadow = Shadow(tmp_path / 'log', url, timeout=.1)
    shadow.start()
    try:
        shadow.enqueue(record())
        wait_for(lambda: len(calls) == 1)
        shadow.active = 1
        shadow.enqueue(record(1))
        time.sleep(.2)
        assert len(calls) == 1 and len(shadow.queue) == 1
    finally:
        shadow.close()


def test_loopback_validation():
    for url in ('http://example.com', 'https://127.0.0.1', 'http://127.0.0.1@evil.test', 'http://127.0.0.1/path'):
        with pytest.raises(ConfigError):
            validate({'url': url})
    validate({'url': 'http://127.0.0.1:8009'})
    assert SPEC.default_enabled is False


def test_finished_turn_observer_and_no_reply(tmp_path):
    shadow = Shadow(tmp_path / 'log')
    brain = SimpleNamespace(last_route='escalate')
    runtime = SimpleNamespace(guest=True)
    hermes = SimpleNamespace(ask=lambda *a, **k: 'answer')
    core = SimpleNamespace(service=lambda key, default=None: {'brain-fast': brain, 'usefulness': runtime, 'brain': hermes}.get(key, default))
    listener = SimpleNamespace(core=core, intents=[SimpleNamespace(mark='time', log_name='time')],
                               _mark=lambda *a: None, capture=lambda: None)
    listener.hermes = SimpleNamespace(ask=lambda *a, **kw: hermes.ask(*a, **kw))
    def handle(text):
        assert len(shadow._activity) == 1
        assert not shadow.queue
        listener._mark('heard', text)
        if text == 'silent':
            return
        if text == 'time':
            listener._mark('time', 'intent')
        else:
            listener.hermes.ask(text)
        listener._mark('reply', 'answer')
        assert not shadow.queue  # playback has not finished
    listener.handle_clip = handle
    listener.stt = SimpleNamespace(stt=lambda text: text)
    shadow.attach(listener)
    listener.handle_clip('hello')
    row = shadow.queue.popleft()
    assert row['heard'] == 'hello' and row['reply_length'] == 6
    assert row['brain_fast_route'] == 'escalate' and row['hermes_handoff']
    assert row['live_path'] == 'brain_fast' and row['guest']
    listener.handle_clip('time')
    assert shadow.queue.popleft()['live_path'] == 'intent:time'
    listener.handle_clip('silent')
    assert shadow.queue.popleft()['reply_length'] == 0
    assert shadow.active == 0


def test_original_error_propagates_but_shadow_does_not(tmp_path):
    shadow = Shadow(tmp_path / 'log')
    listener = SimpleNamespace(core=SimpleNamespace(service=lambda *a: None), intents=[],
                               _mark=lambda *a: None, capture=lambda: None, hermes=SimpleNamespace(ask=lambda: None))
    def fail():
        raise ValueError('original')
    listener.handle_clip = fail
    listener.stt = SimpleNamespace(stt=lambda text: text)
    shadow.attach(listener)
    with pytest.raises(ValueError, match='original'):
        listener.handle_clip()
    assert shadow.active == 0 and len(shadow.queue) == 1
