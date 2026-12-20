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


@pytest.mark.parametrize('kind,text,max_s,status', [
    ('morning_brief', 'a' * 300, 15, 202),
    ('morning_brief', 'a' * 301, 15, 400),
    ('morning_brief', 'short', 15.1, 400),
    ('other', 'short', 9, 400),
    ('other', 'a' * 161, 8, 400),
])
def test_morning_limits(bridge, kind, text, max_s, status):
    obj, _ = bridge
    assert obj.request('POST', '/v1/attention/speak', speech(kind=kind, text=text, max_s=max_s))[0] == status


def test_privacy_generation_replay_does_not_cancel_again(tmp_path):
    calls = []
    loop = SimpleNamespace(conversation=SimpleNamespace(clear=lambda: calls.append('clear')))
    runtime = UsefulnessRuntime({'enabled': False}, loop)
    runtime.bridge = AttentionBridge(runtime, BridgeStore(tmp_path / 'replay.sqlite'))
    try:
        for _ in range(2):
            assert runtime.bridge.request('POST', '/v1/privacy',
                dict(request_id=uid(), guest=False, privacy_generation=5)) == (200, {'applied': True})
        assert calls == ['clear']
    finally:
        runtime.bridge.close()


def test_guest_voice_route_only_raises_privacy():
    calls = []
    runtime = UsefulnessRuntime({'enabled': False}, SimpleNamespace(conversation=None),
        attention=SimpleNamespace(call=lambda *args: calls.append(args) or {'guest': True, 'privacy_generation': 9}))
    rid = uid()
    runtime.attention_control({'request_id': rid, 'op': 'set_guest', 'enabled': True})
    assert calls == [('POST', '/api/attention/guest', {'request_id': rid, 'guest': True})]
    with pytest.raises(ValueError):
        runtime.attention_control({'request_id': uid(), 'op': 'set_guest', 'enabled': False})
    assert len(calls) == 1


def test_camera_delivery_failure_can_retry_same_privacy_generation():
    calls = []
    class Camera:
        def call(self, *args):
            if args[0] == 'GET':
                return {'privacy_generation': 9}
            calls.append(args)
            if len(calls) == 1:
                raise RuntimeError('synthetic outage')
            return {}
    runtime = UsefulnessRuntime({'enabled': False, 'camera': {'enabled': True}},
        SimpleNamespace(conversation=None), camera=Camera())
    with pytest.raises(RuntimeError):
        runtime.apply_privacy(False, 9)
    assert runtime.guest and runtime.privacy_generation is None
    runtime.apply_privacy(False, 9)
    runtime.apply_privacy(False, 9)
    # The repeat finds the broker already at generation 9, so it is not pushed again.
    assert len(calls) == 2
    assert calls[-1][2]['privacy_generation'] == 9
    assert runtime.guest is False and runtime.privacy_generation == 9


def test_repeat_push_resyncs_a_restarted_camera_broker():
    posts, broker = [], {'privacy_generation': 4, 'down': False}
    class Camera:
        def call(self, method, path, body=None):
            if method == 'GET':
                if broker['down']:
                    raise ConnectionError('broker restarting')
                return {'privacy_generation': broker['privacy_generation']}
            posts.append(body)
            broker['privacy_generation'] = body['privacy_generation']
            return {}
    cleared = []
    runtime = UsefulnessRuntime({'enabled': False, 'camera': {'enabled': True}},
        SimpleNamespace(conversation=SimpleNamespace(clear=lambda: cleared.append(1))), camera=Camera())
    runtime.apply_privacy(False, 4)
    assert len(posts) == 1
    broker['privacy_generation'] = None  # broker restarted and forgot
    runtime.apply_privacy(False, 4)
    assert len(posts) == 2 and posts[-1] == {'request_id': posts[-1]['request_id'], 'enabled': False, 'privacy_generation': 4}
    # A resync is not a privacy change: the conversation is not cleared again.
    assert cleared == [1]
    broker['down'] = True
    runtime.apply_privacy(False, 4)
    assert len(posts) == 2 and runtime.guest is False and runtime.privacy_generation == 4
    broker['down'] = False
    runtime.apply_privacy(True, 4)
    assert posts[-1]['enabled'] is True and runtime.guest is True
    broker['privacy_generation'] = None
    runtime.apply_privacy(True, 4)
    assert posts[-1]['enabled'] is True and len(posts) == 4


def test_brain_cannot_substitute_callback_for_broker_ack():
    from brain.vision_client import VisionClient
    from vision.models import CameraError
    calls, now = [], [0]
    class Broker:
        def call(self, method, path, body=None):
            calls.append(path)
            if path.endswith('/state'):
                return {'privacy_generation': 7}
            if path.endswith('/request'):
                return {'indicator_lease_id': uid()}
            return {'privacy_generation': 7, 'state': 'capturing', 'acknowledged': False}
    def wait(seconds):
        now[0] += seconds
    client = VisionClient(Broker(), lambda *args: uid(), wait=wait, monotonic=lambda: now[0])
    with pytest.raises(CameraError, match='indicator_unavailable'):
        client.observe('Describe', turn_id=uid(), generation=1, privacy_generation=7)
    assert '/v1/camera/capture' not in calls


def test_guest_push_is_never_stale():
    from listener_plugins.usefulness_runtime import UsefulnessRuntime
    class Loop:
        conversation = None
        def configure_usefulness(self, **kw): pass
    rt = UsefulnessRuntime({"enabled": True}, Loop())
    rt.apply_privacy(False, 9)
    rt.apply_privacy(True, 3)
    assert rt.guest is True and rt.privacy_generation == 9
    with pytest.raises(ValueError):
        rt.apply_privacy(False, 9)
    rt.apply_privacy(False, 10)
    assert rt.guest is False
