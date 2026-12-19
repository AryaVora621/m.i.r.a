"""Synthetic bridge tests. No credentials, sockets, devices or live services."""
import json
import threading
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest

from listener_plugins.attention_bridge import AttentionBridge, BridgeStore, utc
from listener_plugins.usefulness_runtime import UsefulnessRuntime


def uid():
    return str(uuid4())


@pytest.fixture
def bridge(tmp_path):
    runtime = SimpleNamespace(guest=False, privacy_generation=1,
        config={'attention': {'speech_enabled': True}})
    room = dict(muted=False, physical_mute=False, active_turn=False, confirmation=False, music=False)
    store = BridgeStore(tmp_path / 'outbox.sqlite3')
    obj = AttentionBridge(runtime, store, room=lambda: room)
    yield obj, room
    obj.close()


def speech(**changes):
    body = dict(request_id=uid(), delivery_id=uid(), event_id=uid(), revision=1,
                text='A timer finished.', max_s=8, duck_music=True, expires_at=utc(time.time()+60))
    body.update(changes)
    return body


@pytest.mark.parametrize('flag,reason', [('muted', 'muted'), ('physical_mute', 'muted'), ('active_turn', 'in_turn')])
def test_refusals(bridge, flag, reason):
    obj, room = bridge
    room[flag] = True
    assert obj.preflight()['reason'] == reason
    status, body = obj.request('POST', '/v1/attention/speak', speech())
    assert status == 409 and body['error']['code'] == reason


def test_unknown_generation_and_guest_fail_closed(bridge):
    obj, _ = bridge
    obj.runtime.privacy_generation = None
    assert obj.preflight()['reason'] == 'guest'
    assert obj.request('POST', '/v1/attention/speak', speech())[0] == 409


def test_cancel_fast_and_idempotent(bridge):
    obj, _ = bridge
    body = speech()
    assert obj.request('POST', '/v1/attention/speak', body)[0] == 202
    assert obj.request('POST', '/v1/attention/speak', body)[0] == 202
    assert obj.request('POST', '/v1/attention/speak', dict(body, text='Changed'))[0] == 409
    item = obj.queue.claim_at_turn_boundary(obj.room_state())
    stopped = threading.Event()
    obj.queue.stop = lambda delivery: stopped.set()
    cancel = dict(request_id=uid(), delivery_id=item['delivery_id'])
    start = time.monotonic()
    assert obj.request('POST', '/v1/attention/cancel', cancel) == (200, {'state': 'cancelled'})
    assert stopped.is_set() and time.monotonic() - start < .1
    assert obj.request('POST', '/v1/attention/cancel', cancel) == (200, {'state': 'cancelled'})
    assert obj.request('POST', '/v1/attention/cancel', dict(cancel, request_id=uid()))[1]['state'] == 'already_done'


def test_outbox_restart_and_exact_200(tmp_path):
    now = [1000.]
    path = tmp_path / 'outbox.sqlite3'
    store = BridgeStore(path, clock=lambda: now[0])
    delivery = uid()
    store.outcome(delivery, 'spoken', 'completed')
    seen = []
    def post(path, body):
        assert path == '/api/attention/deliveries/' + delivery + '/outcome'
        assert set(body) == {'request_id', 'outcome', 'reason', 'at'}
        seen.append(body)
        return 202
    store.flush(post)
    store.close()
    assert path.stat().st_mode & 0o777 == 0o600
    store = BridgeStore(path, clock=lambda: now[0])
    now[0] += 10
    store.flush(lambda path, body: seen.append(body) or 200)
    assert seen[0] == seen[1]
    assert store.db.execute('SELECT count(*) FROM outbox').fetchone()[0] == 0
    store.close()


def test_expiry_unknown_keys_and_bounds(bridge):
    obj, _ = bridge
    for changes, status in [({'extra': 1}, 400), ({'text': 'a'*161}, 400),
                            ({'max_s': 9}, 400), ({'expires_at': utc(time.time()-1)}, 409)]:
        assert obj.request('POST', '/v1/attention/speak', speech(**changes))[0] == status


def test_privacy_push_clears_and_cancels(tmp_path):
    clears, stops = [], []
    loop = SimpleNamespace(conversation=SimpleNamespace(clear=lambda: clears.append(True)))
    runtime = UsefulnessRuntime({'enabled': False}, loop)
    runtime.cancel = threading.Event()
    runtime.cancel_active = lambda: stops.append(True)
    store = BridgeStore(tmp_path / 'outbox.sqlite3')
    runtime.bridge = AttentionBridge(runtime, store)
    body = dict(request_id=uid(), guest=False, privacy_generation=4)
    assert runtime.bridge.request('POST', '/v1/privacy', body) == (200, {'applied': True})
    assert clears and stops and runtime.cancel.is_set()
    assert runtime.refresh_privacy() and runtime.privacy_generation == 4
    assert runtime.bridge.request('POST', '/v1/privacy', dict(body, request_id=uid(), privacy_generation=3))[0] == 409
    runtime.bridge.close()


def test_no_capture_without_indicator():
    from brain.vision_client import VisionClient
    from vision.models import CameraError
    calls = []
    class Broker:
        def call(self, method, path, body=None):
            calls.append(path)
            return {'privacy_generation': 7}
    with pytest.raises(CameraError):
        VisionClient(Broker(), lambda *args: None).observe('Describe', turn_id=uid(), generation=1)
    assert calls == ['/v1/camera/state']


def test_privacy_generation_never_rolls_back_and_poll_only_revokes():
    from listener_plugins.usefulness_runtime import UsefulnessRuntime
    class Loop:
        conversation = None
        def configure_usefulness(self, **kw): pass
    class Probe:
        def __init__(self, mode=None, fail=False): self.mode, self.fail = mode, fail
        def call(self, method, path, body=None):
            if self.fail: raise OSError("down")
            return {"mode": self.mode}
    rt = UsefulnessRuntime({"enabled": True}, Loop())
    rt.apply_privacy(False, 5)
    with pytest.raises(ValueError):
        rt.apply_privacy(False, 4)
    rt.privacy_probe = Probe(fail=True)
    assert rt.refresh_privacy() is False and rt.guest is False
    rt.privacy_probe = Probe({"guest": True, "privacy_generation": 6})
    assert rt.refresh_privacy() is False and rt.guest is True and rt.privacy_generation == 6
    rt.privacy_probe = Probe({"guest": False, "privacy_generation": 7})
    assert rt.refresh_privacy() is False and rt.guest is True
