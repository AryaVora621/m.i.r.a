"""Local-only, best-effort post-turn observations. Never participates in routing."""
import collections
import http.client
import json
import logging
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

from mirakit.plugin import ConfigError, Knob, PluginBase, PluginSpec

RUBRIC = {
    'small_local': 'A small fast local model. Greetings, smalltalk, thanks, simple chit-chat, short general-knowledge facts, simple definitions or conversions, anything a 1 to 4B model can answer well in one or two sentences with no live data.',
    'p40': 'A Qwen 27B model on a Tesla P40 at about 20 tokens per second (slow but decent). Longer explanations, advice, brainstorming, planning, writing, summarising what the owner says, private or personal topics that should stay on their machines, anything needing real reasoning but no tools, live data or actions.',
    'claude': 'Claude with tools. Anything needing live data, tools or actions (3D printers SV08 and P2S, calendar, email, messages, files, the web, the camera, smart home, timers that need the agent, Agent OS, coding, CAD), hard multi-step work, or where a wrong answer is costly.',
}
PRECEDENCE = 'Tools, live data, coding, CAD, hard multi-step work and high-stakes decisions take claude. Otherwise substantive reasoning or private personal discussion takes p40; simple static responses take small_local. Privacy does not override a required tool or high-stakes escalation.'
TOOLS = 'True when fulfilling the request requires external state, retrieval, live observation or an action. False for text-only reasoning, including high-stakes requests routed to claude. Route is not a synonym for tools.'
QUESTIONS = {
    'route': {'type': 'choice', 'instructions': 'Choose the appropriate destination for this request. ' + ' '.join(f'{k}: {v}' for k, v in RUBRIC.items()) + ' ' + PRECEDENCE, 'criteria': RUBRIC},
    'needs_tools': {'type': 'noul', 'instructions': 'Does fulfilling this request require live data, tools or actions? ' + TOOLS},
    'addressed_to_mira': {'type': 'noul', 'instructions': 'Is this spoken to the assistant Mira as a request or reply, rather than background talk?'},
}


class Shadow:
    def __init__(self, path, url='http://127.0.0.1:8009', *, enabled=True, timeout=8, rotate_bytes=5 * 1024 * 1024):
        self.path, self.url = Path(path), url
        self.enabled, self.timeout, self.rotate_bytes = enabled, timeout, rotate_bytes
        self.queue = collections.deque(maxlen=20)
        self.active = 0
        self.state = 'idle'
        self._activity = set()
        self.closed = threading.Event()
        self.last_error = float('-inf')
        self.errors = collections.deque(maxlen=1)
        self.thread = None
        self.local = threading.local()

    def error(self, exc):
        # Logging handlers can block. The turn path only leaves an error class for the worker.
        self.errors.append(type(exc).__name__)

    def log_errors(self):
        if self.errors and time.monotonic() - self.last_error >= 60:
            self.last_error = time.monotonic()
            logging.getLogger(__name__).warning('kev shadow: %s', self.errors.popleft())

    def start(self):
        self.thread = threading.Thread(target=self.run, name='kev-shadow', daemon=True)
        self.thread.start()

    def enqueue(self, record):
        # deque append is atomic on CPython; no network, file IO or contended lock on the turn path.
        if self.enabled and not self.closed.is_set():
            self.queue.append(record)

    def on_state(self, state, wake=False):
        self.state = state

    def idle(self):
        return self.active == 0 and not self._activity and self.state == 'idle'

    def request(self, record):
        parts = urlsplit(self.url)
        conn = http.client.HTTPConnection(parts.hostname, parts.port, timeout=self.timeout)
        try:
            body = json.dumps({'state': record['heard'], 'model': 'kev-latest', 'questions': QUESTIONS})
            conn.request('POST', '/v1/systemone', body, {'Content-Type': 'application/json'})
            response = conn.getresponse()
            if response.status != 200:
                raise RuntimeError(f'HTTP {response.status}')
            return json.loads(response.read(1024 * 1024))
        finally:
            conn.close()

    def write(self, record):
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        line = json.dumps(record, ensure_ascii=False) + '\n'
        if self.path.exists() and self.path.stat().st_size + len(line.encode()) > self.rotate_bytes:
            self.path.replace(str(self.path) + '.1')
        import os
        fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        with os.fdopen(fd, 'a', encoding='utf-8') as stream:
            stream.write(line)

    def run(self):
        while not self.closed.wait(.02):
            try:
                self.log_errors()
            except Exception:
                pass
            if not self.enabled or not self.idle() or not self.queue:
                continue
            try:
                record = self.queue.popleft()
            except IndexError:  # disable/stop may clear the queue between the checks
                continue
            if not self.enabled or self.closed.is_set():
                continue
            if not self.idle():
                # A capture started since the first check. Restore only if there is room,
                # otherwise this oldest record is the one the bounded queue would drop.
                if len(self.queue) < self.queue.maxlen:
                    self.queue.appendleft(record)
                continue
            started = time.monotonic()
            try:
                record['kev'] = self.request(record)
                record['kev_error'] = None
            except Exception as exc:
                record['kev'], record['kev_error'] = None, type(exc).__name__
                self.error(exc)
            record['kev_latency_ms'] = (time.monotonic() - started) * 1000
            try:
                self.write(record)
            except Exception as exc:
                self.error(exc)

    def close(self):
        self.enabled = False
        self.closed.set()
        self.queue.clear()

    def attach(self, listener):
        """One optional facade hook. Wrappers always call the original exactly once.

        handle_clip's return is after playback even for silent/rejected/error turns.
        Thread-local marks avoid attributing an interrupted turn's words to its successor.
        Reporter state covers capture and unsolicited audio; active covers STT through playback.
        """
        original, mark = listener.handle_clip, listener._mark
        capture = listener.capture
        ask = listener.hermes.ask
        stt = listener.stt
        transcribe = stt.stt
        hermes = listener.core.service('brain', None)
        hermes_ask = getattr(hermes, 'ask', None)

        def wrapped_stt(*args, **kwargs):
            text = transcribe(*args, **kwargs)
            try:
                row = getattr(self.local, 'record', None)
                if row is not None:
                    row['heard'] = text
            except Exception as exc:
                self.error(exc)
            return text

        def wrapped_hermes(*args, **kwargs):
            try:
                row = getattr(self.local, 'record', None)
                if row is not None:
                    row['hermes_handoff'] = True
            except Exception as exc:
                self.error(exc)
            return hermes_ask(*args, **kwargs)

        def wrapped_ask(*args, **kwargs):
            row = getattr(self.local, 'record', None)
            try:
                return ask(*args, **kwargs)
            finally:
                try:
                    if row is not None:
                        brain = listener.core.service('brain-fast', None)
                        row['brain_fast_route'] = getattr(brain, 'last_route', None)
                        row['live_path'] = 'brain_fast' if brain is not None else 'hermes'
                except Exception as exc:
                    self.error(exc)

        def wrapped_mark(kind, detail=''):
            try:
                row = getattr(self.local, 'record', None)
                if row is not None:
                    if kind == 'heard':
                        row['heard'] = detail
                    elif kind == 'cancel':
                        row['live_path'] = 'cancel'
                    elif kind == 'wake_rejected':
                        row['live_path'] = 'wake_rejected'
                    elif kind == 'offline':
                        row['live_path'] = 'offline'
                    elif kind == 'reply':
                        row['reply_length'] = len(detail)
                    else:
                        for intent in listener.intents:
                            if intent.mark == kind:
                                row['live_path'] = 'intent:' + intent.log_name
                                break
            except Exception as exc:
                self.error(exc)
            return mark(kind, detail)

        def wrapped_capture(*args, **kwargs):
            activity = object()
            self._activity.add(activity)
            try:
                return capture(*args, **kwargs)
            finally:
                self._activity.discard(activity)

        def wrapped(*args, **kwargs):
            activity = object()
            self._activity.add(activity)
            start = time.monotonic()
            row = {'time': time.time(), 'heard': '', 'live_path': 'no_reply', 'reply_length': 0,
                   'guest': True, 'total_ms': None, 'brain_fast_route': None, 'hermes_handoff': False}
            self.local.record = row
            try:
                runtime = listener.core.service('usefulness', None)
                row['guest'] = bool(getattr(runtime, 'guest', True))
            except Exception as exc:
                self.error(exc)
            try:
                return original(*args, **kwargs)
            finally:
                try:
                    row['total_ms'] = (time.monotonic() - start) * 1000
                    self.enqueue(row)
                except Exception as exc:
                    self.error(exc)
                finally:
                    self.local.record = None
                    self._activity.discard(activity)
        listener.handle_clip, listener._mark, listener.capture = wrapped, wrapped_mark, wrapped_capture
        stt.stt = wrapped_stt
        object.__setattr__(listener.hermes, 'ask', wrapped_ask)
        if hermes_ask is not None:
            hermes.ask = wrapped_hermes


class KevShadow(PluginBase):
    def start(self):
        self.shadow = Shadow(self.cfg.path, self.cfg.url)
        self.reporter = self.ctx.get('reporter', None)
        if self.reporter is not None:
            self.reporter.on_state.append(self.shadow.on_state)
        self.ctx.provide('kev-shadow', self.shadow)
        self.shadow.start()

    def apply(self, changed, cfg):
        self.cfg = cfg

    def stop(self):
        self.shadow.close()
        if self.reporter is not None and self.shadow.on_state in self.reporter.on_state:
            self.reporter.on_state.remove(self.shadow.on_state)


def attach(listener):
    shadow = listener.core.service('kev-shadow', None)
    if shadow is not None:
        shadow.attach(listener)


def validate(values):
    parts = urlsplit(values['url'])
    if parts.scheme != 'http' or parts.hostname not in ('127.0.0.1', '::1') or parts.username or parts.password or parts.path not in ('', '/') or parts.query or parts.fragment:
        raise ConfigError('Kev must use an HTTP loopback origin', 'url')


SPEC = PluginSpec(
    name='kev_shadow', kind='kev_shadow', version='1', machine='listener', provides=('kev-shadow',),
    needs=('reporter',), required=False, default_enabled=False, order=190,
    summary='Local idle-only shadow decisions, never used by live routing.',
    create=lambda ctx, cfg: KevShadow(ctx, cfg), validate=validate,
    knobs=(Knob('url', 'url', 'http://127.0.0.1:8009', 'Loopback Kev server.', applies='restart'),
           Knob('path', 'path', '/home/mira/.local/state/mira/kev-shadow.jsonl', 'Local shadow log.', applies='restart')),
    tests=('wall/tests/test_kev_shadow.py',))
