"""Bounded listener nudge queue with explicit playback and cancellation receipts.

No background audio thread. The listener calls claim_at_turn_boundary and the
speaker calls started only at its actual first audible output boundary.
"""
import json
import threading
import time
from datetime import datetime
from uuid import UUID, uuid4

from mirakit.plugin import PluginBase, PluginSpec


class QueueError(ValueError):
    def __init__(self, code, status=400):
        super().__init__(code)
        self.code, self.status = code, status


def _uuid(value):
    if not isinstance(value, str) or str(UUID(value)) != value.lower():
        raise QueueError('invalid_uuid')


def _epoch(value):
    result = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if result.utcoffset() is None or result.utcoffset().total_seconds() != 0:
        raise QueueError('invalid_expiry')
    return result.timestamp()


class AttentionQueue:
    def __init__(self, *, clock=time.time, monotonic=time.monotonic, acknowledge=None,
                 recheck=None, duck=None, restore=None, stop=None):
        self.clock, self.monotonic = clock, monotonic
        self.acknowledge, self.recheck = acknowledge, recheck
        self.duck, self.restore, self.stop = duck, restore, stop
        self._lock = threading.RLock()
        self._items, self._requests = {}, {}
        self.active = None
        self.selection = None
        self.level = 1.0

    def adjust_volume(self, delta):
        """Update only nudge gain; speaker consumes level without altering music volume."""
        if type(delta) not in (int, float) or not -0.1 <= delta <= 0.1:
            return False
        with self._lock:
            self.level = min(1.0, max(0.1, self.level + delta))
        return True

    def enqueue(self, body):
        required = {'request_id', 'event_id', 'revision', 'expires_at', 'text', 'privacy', 'urgency'}
        if not isinstance(body, dict) or not required <= body.keys() or body.keys() - required - {'attempt_id'}:
            raise QueueError('invalid_keys')
        for key in ('request_id', 'event_id'):
            _uuid(body[key])
        if 'attempt_id' in body:
            _uuid(body['attempt_id'])
        if type(body['revision']) is not int or body['revision'] < 1 or body['privacy'] not in {'public', 'private'} or body['urgency'] not in {'normal', 'urgent'}:
            raise QueueError('invalid_envelope')
        if not isinstance(body['text'], str) or not 1 <= len(body['text']) <= 240 or len(body['text'].split()) > 20:
            raise QueueError('speech_too_long')
        encoded = json.dumps(body, sort_keys=True, allow_nan=False)
        if len(encoded.encode()) > 16384:
            raise QueueError('too_large', 413)
        expires = _epoch(body['expires_at'])
        with self._lock:
            now = self.clock()
            old = self._requests.get(body['request_id'])
            if old:
                if old[0] != encoded:
                    raise QueueError('idempotency_conflict', 409)
                return dict(old[1])
            if not now < expires <= now + 86400:
                raise QueueError('expired', 409)
            self._expire()
            if len(self._items) >= 10:
                raise QueueError('queue_full', 429)
            delivery_id = body.get('attempt_id') or str(uuid4())
            if delivery_id in self._items:
                raise QueueError('duplicate_delivery', 409)
            item = dict(body, delivery_id=delivery_id, state='queued',
                        deadline=self.monotonic() + min(expires - now, 86400), duck_token=None)
            self._items[delivery_id] = item
            result = {'delivery_id': delivery_id, 'state': 'queued'}
            self._requests[body['request_id']] = (encoded, result, now)
            self._requests = {key: value for key, value in self._requests.items() if value[2] >= now - 7 * 86400}
            return dict(result)

    def enqueue_bridge(self, body):
        """Validated v1 bridge envelope; the bridge owns durable idempotency."""
        with self._lock:
            self._expire()
            if self._items:
                raise QueueError('busy', 409)
            delivery = body['delivery_id']
            self._items[delivery] = dict(body, state='queued', duck_token=None,
                deadline=self.monotonic() + (_epoch(body['expires_at']) - self.clock()))
            return {'delivery_id': delivery, 'state': 'queued'}

    def _allowed(self, item, room):
        required = {'physical_mute', 'muted', 'guest', 'active_turn', 'confirmation', 'music'}
        if not required <= room.keys() or any(type(room[k]) is not bool for k in required):
            return False
        if any(room[k] for k in required - {'music'}):
            return False
        if self.monotonic() >= item['deadline'] or self.clock() >= _epoch(item['expires_at']):
            return False
        if room['music'] and item.get('duck_music', True) and (self.duck is None or self.restore is None):
            return False
        # Agent OS owns final freshness, night, presentation and quota policy.
        if self.recheck is None:
            return False
        try:
            return self.recheck(item['event_id'], item['revision'], item['delivery_id']) is True
        except Exception:
            return False

    def _expire(self):
        for delivery_id, item in list(self._items.items()):
            if self.monotonic() >= item['deadline'] or self.clock() >= _epoch(item['expires_at']):
                self.cancel(delivery_id, 'expired')

    def claim_at_turn_boundary(self, room):
        with self._lock:
            self._expire()
            if self.active:
                return None
            for item in list(self._items.values()):
                if self._allowed(item, room):
                    self.active = item['delivery_id']
                    item['state'] = 'claimed'
                    return dict(item)
            return None

    def before_playback(self, delivery_id, room):
        """Recheck immediately before output, after synthesis; duck without overwriting user changes."""
        with self._lock:
            item = self._items.get(delivery_id)
            if not item or self.active != delivery_id or not self._allowed(item, room):
                if item:
                    self.cancel(delivery_id, 'policy_changed')
                return False
            if room['music'] and item.get('duck_music', True) and item['duck_token'] is None:
                try:
                    item['duck_token'] = self.duck()
                except Exception:
                    self.cancel(delivery_id, 'duck_failed')
                    return False
                if item['duck_token'] is None:
                    self.cancel(delivery_id, 'duck_failed')
                    return False
            return True

    def _ack(self, item, phase, reason=None):
        if self.acknowledge:
            self.acknowledge(dict(request_id=str(uuid4()), event_id=item['event_id'], revision=item['revision'],
                attempt_id=item['delivery_id'], channel='speech', phase=phase, reason=reason))

    def started(self, delivery_id):
        with self._lock:
            item = self._items[delivery_id]
            if self.active != delivery_id or item['state'] != 'claimed':
                raise QueueError('invalid_phase', 409)
            item['state'] = 'started'
            self.selection = {'event_id': item['event_id'], 'expected_revision': item['revision']}
            self._ack(item, 'started')

    def terminal(self, delivery_id, phase='completed', reason=None):
        if phase not in {'completed', 'cancelled', 'failed'}:
            raise QueueError('invalid_phase')
        with self._lock:
            item = self._items.get(delivery_id)
            if not item:
                return {'state': 'cancelled'}
            if phase == 'completed' and item['state'] != 'started':
                raise QueueError('invalid_phase', 409)
            try:
                self._ack(item, phase, reason)
            finally:
                if item['duck_token'] is not None and self.restore:
                    # restore(token) must compare the captured music version before changing gain.
                    self.restore(item['duck_token'])
                self._items.pop(delivery_id, None)
                if self.active == delivery_id:
                    self.active = None
            return {'state': phase}

    def cancel(self, delivery_id, reason='cancelled'):
        with self._lock:
            if self.active == delivery_id and self.stop:
                self.stop(delivery_id)
            return self.terminal(delivery_id, 'cancelled', reason)

    def enforce_room(self, room):
        """Call on mute, guest and turn changes, including during synthesis/playback."""
        with self._lock:
            if self.active:
                item = self._items[self.active]
                # Once started, the server claim is consumed; local privacy still wins.
                if any(room.get(k) is not False for k in ('physical_mute', 'muted', 'guest', 'active_turn', 'confirmation')):
                    self.cancel(self.active, 'policy_changed')


class QueuePlugin(PluginBase):
    def start(self):
        self.queue = AttentionQueue()
        self.ctx.provide('attention_queue', self.queue)

    def stop(self):
        for delivery_id in list(self.queue._items):
            self.queue.cancel(delivery_id, 'shutdown')


SPEC = PluginSpec(name='attention.queue', kind='attention', version='1', machine='listener',
    summary='Bounded proactive speech queue; disabled until playback boundaries are wired.',
    create=lambda ctx, cfg: QueuePlugin(ctx, cfg), provides=('attention_queue',),
    required=False, default_enabled=False, toggle='restart',
    tests=('wall/tests/plugins/test_lp_attention.py',))
