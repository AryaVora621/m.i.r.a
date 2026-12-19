"""Loopback attention bridge with durable receipts and metadata-only outcome retries."""
import json
import math
import os
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from .attention_queue import AttentionQueue, QueueError, _epoch, _uuid


PATHS = {'/v1/attention/preflight', '/v1/attention/speak', '/v1/attention/cancel', '/v1/privacy'}


def error(code, request_id=None):
    return {'error': {'code': code, 'message': code.replace('_', ' '), 'retryable': False},
            'request_id': request_id}


def utc(now):
    return datetime.fromtimestamp(now, timezone.utc).isoformat().replace('+00:00', 'Z')


class BridgeStore:
    """Seven-day receipts and 24-hour outbox. No speech text is stored."""
    def __init__(self, path, *, clock=time.time):
        import hashlib
        self.digest = lambda value: hashlib.sha256(value.encode()).hexdigest()
        self.clock, self.lock = clock, threading.RLock()
        path = Path(path).expanduser()
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        os.close(fd)
        os.chmod(path, 0o600)
        self.db = sqlite3.connect(str(path), check_same_thread=False, timeout=2)
        self.db.executescript('''
            CREATE TABLE IF NOT EXISTS receipts (id TEXT PRIMARY KEY, digest TEXT, status INTEGER, result TEXT, at REAL);
            CREATE TABLE IF NOT EXISTS deliveries (id TEXT PRIMARY KEY, at REAL, terminal INTEGER DEFAULT 0);
            CREATE TABLE IF NOT EXISTS outbox (id TEXT PRIMARY KEY, delivery TEXT UNIQUE, body TEXT, at REAL, next REAL, attempts INTEGER DEFAULT 0);
        ''')
        # Never replay a queued or interrupted delivery after a process restart.
        for (delivery,) in self.db.execute('SELECT id FROM deliveries WHERE terminal=0').fetchall():
            self.outcome(delivery, 'failed', 'listener_restarted')

    def prune(self):
        now = self.clock()
        self.db.execute('DELETE FROM receipts WHERE at < ?', (now - 7 * 86400,))
        self.db.execute('DELETE FROM deliveries WHERE terminal=1 AND at < ?', (now - 7 * 86400,))
        self.db.execute('DELETE FROM outbox WHERE at <= ?', (now - 86400,))

    def receipt(self, request_id, encoded):
        row = self.db.execute('SELECT digest,status,result FROM receipts WHERE id=?', (request_id,)).fetchone()
        if row:
            if row[0] != self.digest(encoded):
                raise QueueError('idempotency_conflict', 409)
            return row[1], json.loads(row[2])

    def save(self, request_id, encoded, status, result):
        self.db.execute('INSERT INTO receipts VALUES (?,?,?,?,?)',
                        (request_id, self.digest(encoded), status, json.dumps(result), self.clock()))

    def outcome(self, delivery, outcome, reason):
        with self.lock, self.db:
            row = self.db.execute('SELECT terminal FROM deliveries WHERE id=?', (delivery,)).fetchone()
            if row and row[0]:
                return
            now = self.clock()
            body = dict(request_id=str(uuid4()), outcome=outcome, reason=reason or outcome, at=utc(now))
            self.db.execute('INSERT OR IGNORE INTO outbox(id,delivery,body,at,next) VALUES (?,?,?,?,?)',
                            (body['request_id'], delivery, json.dumps(body), now, now))
            self.db.execute('UPDATE deliveries SET terminal=1 WHERE id=?', (delivery,))

    def flush(self, post):
        """post(path, body) returns HTTP status; only exactly 200 retires a row."""
        with self.lock, self.db:
            self.prune()
            rows = self.db.execute('SELECT id,delivery,body,attempts FROM outbox WHERE next<=? LIMIT 16',
                                   (self.clock(),)).fetchall()
        for rid, delivery, encoded, attempts in rows:
            try:
                status = post('/api/attention/deliveries/' + delivery + '/outcome', json.loads(encoded))
            except Exception:
                status = None
            with self.lock, self.db:
                if status == 200:
                    self.db.execute('DELETE FROM outbox WHERE id=?', (rid,))
                else:
                    self.db.execute('UPDATE outbox SET attempts=attempts+1,next=? WHERE id=?',
                                    (self.clock() + min(300, 2 ** min(attempts, 8)), rid))

    def close(self):
        with self.lock:
            self.db.close()


class AttentionBridge:
    def __init__(self, runtime, store, *, room=None, stop=None, duck=None, restore=None):
        self.runtime, self.store = runtime, store
        self.lock = threading.RLock()
        self.room = room or (lambda: {'muted': True, 'physical_mute': True, 'active_turn': True,
                                      'confirmation': False, 'music': False})
        self.queue = AttentionQueue(acknowledge=self._ack, recheck=lambda *args: True,
                                    stop=stop, duck=duck, restore=restore)
        self.queue.clock = store.clock
        self.closed = threading.Event()
        self.worker = None

    def room_state(self):
        state = dict(self.room())
        state['guest'] = self.runtime.guest or self.runtime.privacy_generation is None
        return state

    def preflight(self):
        room = self.room_state()
        reason = 'ok'
        if room.get('muted') is not False or room.get('physical_mute') is not False:
            reason = 'muted'
        elif room.get('active_turn') is not False or room.get('confirmation') is not False:
            reason = 'in_turn'
        elif room['guest']:
            reason = 'guest'
        elif self.queue._items:
            reason = 'speaking'
        elif self.runtime.config.get('attention', {}).get('speech_enabled') is not True:
            reason = 'disabled'
        return dict(can_speak=reason == 'ok', reason=reason, music_playing=room.get('music') is True)

    def request(self, method, path, body=None):
        rid = body.get('request_id') if isinstance(body, dict) else None
        try:
            if path not in PATHS:
                raise QueueError('not_found', 404)
            if method == 'GET' and path == '/v1/attention/preflight':
                with self.lock:
                    return 200, self.preflight()
            if method != 'POST' or path == '/v1/attention/preflight':
                raise QueueError('method_not_allowed', 405)
            if not isinstance(body, dict):
                raise QueueError('invalid_body')
            _uuid(rid)
            encoded = json.dumps([path, body], sort_keys=True, allow_nan=False)
            if len(encoded.encode()) > 4096:
                raise QueueError('too_large', 413)
            with self.lock, self.store.lock, self.store.db:
                self.store.prune()
                old = self.store.receipt(rid, encoded)
                if old:
                    return old
                # Bound metadata growth; existing receipts always remain replayable.
                if self.store.db.execute('SELECT count(*) FROM receipts').fetchone()[0] >= 100000:
                    raise QueueError('busy', 409)
                try:
                    status, result = self._mutate(path, body)
                except QueueError as exc:
                    status, result = exc.status, error(exc.code, rid)
                self.store.save(rid, encoded, status, result)
                return status, result
        except QueueError as exc:
            return exc.status, error(exc.code, rid)
        except (ValueError, TypeError, OverflowError, AttributeError):
            return 400, error('invalid_body', rid)

    def _mutate(self, path, body):
        if path == '/v1/privacy':
            if body.keys() != {'request_id', 'guest', 'privacy_generation'} or type(body['guest']) is not bool:
                raise QueueError('invalid_keys')
            generation = body['privacy_generation']
            if type(generation) is not int or not 0 <= generation <= 2147483647:
                raise QueueError('invalid_generation')
            previous = self.runtime.privacy_generation
            if previous is not None and (generation < previous or
                    (generation == previous and body['guest'] != self.runtime.guest)):
                raise QueueError('stale_generation', 409)
            self.runtime.apply_privacy(body['guest'], generation)
            return 200, {'applied': True}
        if path == '/v1/attention/cancel':
            if body.keys() != {'request_id', 'delivery_id'}:
                raise QueueError('invalid_keys')
            _uuid(body['delivery_id'])
            if body['delivery_id'] not in self.queue._items:
                return 200, {'state': 'already_done'}
            self.queue.cancel(body['delivery_id'])
            return 200, {'state': 'cancelled'}
        required = {'request_id', 'delivery_id', 'event_id', 'revision', 'text', 'max_s', 'duck_music', 'expires_at'}
        if not required <= body.keys() or body.keys() - required - {'kind'}:
            raise QueueError('invalid_keys')
        morning = body.get('kind') == 'morning_brief'
        if 'kind' in body and not isinstance(body['kind'], str):
            raise QueueError('invalid_body')
        for key in ('delivery_id', 'event_id'):
            _uuid(body[key])
        if (type(body['revision']) is not int or body['revision'] < 1 or
                not isinstance(body['text'], str) or not 1 <= len(body['text']) <= (300 if morning else 160) or
                type(body['max_s']) not in (int, float) or not math.isfinite(body['max_s']) or
                not 0 < body['max_s'] <= (15 if morning else 8) or type(body['duck_music']) is not bool):
            raise QueueError('invalid_body')
        if not self.store.clock() < _epoch(body['expires_at']) <= self.store.clock() + 86400:
            raise QueueError('expired', 409)
        reason = self.preflight()['reason']
        if reason != 'ok':
            raise QueueError(reason if reason in {'muted', 'guest', 'in_turn'} else 'busy', 409)
        if self.store.db.execute('SELECT 1 FROM deliveries WHERE id=?', (body['delivery_id'],)).fetchone():
            raise QueueError('busy', 409)
        self.store.db.execute('INSERT INTO deliveries(id,at) VALUES (?,?)', (body['delivery_id'], self.store.clock()))
        result = self.queue.enqueue_bridge(body)
        return 202, result

    def _ack(self, receipt):
        if receipt['phase'] == 'started':
            return
        outcome = {'completed': 'spoken', 'failed': 'failed', 'cancelled': 'cancelled'}[receipt['phase']]
        if receipt.get('reason') in {'expired', 'policy_changed'}:
            outcome = 'skipped'
        self.store.outcome(receipt['attempt_id'], outcome, receipt.get('reason'))

    def cancel_all(self, reason='privacy_changed'):
        with self.lock:
            for delivery in list(self.queue._items):
                self.queue.cancel(delivery, reason)

    def start_outbox(self, post):
        def run():
            while not self.closed.wait(0.5):
                self.store.flush(post)
        self.worker = threading.Thread(target=run, name='attention-outbox', daemon=True)
        self.worker.start()

    def close(self):
        self.cancel_all('shutdown')
        self.closed.set()
        if self.worker:
            self.worker.join(timeout=35)
        if not self.worker or not self.worker.is_alive():
            self.store.close()
