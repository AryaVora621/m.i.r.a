import json
import threading
from uuid import uuid4
import pytest
from vision.models import CameraError, VisionConfig
from vision.regions import decode, crop
from vision.server import CameraApplication, build_server, IndicatorLeases
from vision.store import MetadataStore
from brain.vision_client import capture_request, selection_request, analysis_request, AnthropicVisionProvider


def capture(broker, requested=True):
    body = capture_request(str(uuid4()), 2, 'desk_observation', str(uuid4()), requested)
    frame = broker.capture(body)
    selected = broker.select(selection_request(frame))
    return frame, selected, analysis_request(selected['selection_id'], body['turn_id'], 2, 'What is visible?')


def finish(broker, body):
    accepted = broker.analyze(body)
    # Executor barrier waits without polling or touching real hardware.
    broker.executor.submit(lambda: None).result(timeout=3)
    return broker.analysis(accepted['analysis_id'])


def test_transitions_indicator_and_memory_only(setup_broker, tmp_path):
    broker, backend, clock, seen = setup_broker()
    before = set(tmp_path.rglob('*'))
    def check_visible():
        assert seen and seen[-1][0] == 'capturing'
    backend.hook = check_visible
    frame, selected, body = capture(broker)
    assert broker.snapshot()['state'] == 'selecting'
    assert seen[0][0] == 'capturing' and seen[0][2] == 0
    assert broker.get_frame(frame['frame_ref'], frame['privacy_generation']).startswith(b'\xff\xd8')
    result = finish(broker, body)
    assert result['state'] == 'complete'
    assert result['observation']['region'] == {'x': 0, 'y': 0, 'w': 1, 'h': 1}
    assert broker.frame is None
    assert broker.snapshot()['capture_state'] == 'cooldown'
    clock.now += 2
    assert broker.snapshot()['capture_state'] == 'idle'
    assert set(tmp_path.rglob('*')) == before
    for path in tmp_path.rglob('*'):
        if path.is_file():
            assert backend.data not in path.read_bytes()


@pytest.mark.parametrize('kind', ['guest', 'off'])
def test_invalidation_during_capture(setup_broker, kind):
    broker, backend, clock, seen = setup_broker()
    backend.hook = lambda: broker.set_guest(True) if kind == 'guest' else broker.off()
    with pytest.raises(CameraError):
        capture(broker)
    assert broker.frame is None and backend.cancelled
    assert broker.snapshot()['privacy_generation'] == 1
    assert broker.snapshot()['frame_epoch'] > 1


def test_guest_during_upload_discards_response(setup_broker):
    broker, backend, clock, seen = setup_broker()
    entered, release = threading.Event(), threading.Event()
    class Blocking:
        def analyze(self, jpeg, question, cancel, timeout):
            entered.set()
            assert release.wait(2)
            assert cancel.is_set()
            return {'text': 'Late private result', 'confidence': 'high'}
    broker.provider = Blocking()
    _, _, body = capture(broker)
    accepted = broker.analyze(body)
    assert entered.wait(2)
    broker.set_guest(True)
    assert broker.frame is None
    release.set()
    broker.executor.submit(lambda: None).result(timeout=3)
    result = broker.analysis(accepted['analysis_id'])
    assert result['state'] == 'cancelled' and 'observation' not in result


def test_device_missing_no_spin(setup_broker):
    broker, backend, _, _ = setup_broker()
    backend.present = False
    with pytest.raises(CameraError, match='device_missing'):
        capture(broker)
    assert backend.calls == 0
    assert broker.snapshot()['hardware_off'] == 'disconnected'


def test_ttl_drops_frame_and_selection(setup_broker):
    broker, _, clock, _ = setup_broker()
    frame, _, _ = capture(broker)
    clock.now += 60
    broker.tick()
    assert broker.frame is None and broker.selection is None
    with pytest.raises(CameraError) as error:
        broker.get_frame(frame['frame_ref'], frame['privacy_generation'])
    assert error.value.status == 410


def test_max_inflight_and_oversize(setup_broker):
    broker, backend, _, _ = setup_broker(max_frame_bytes=1024)
    backend.data = b'x' * 1025
    with pytest.raises(CameraError) as error:
        capture(broker)
    assert error.value.status == 413
    backend.data = b'not jpeg'
    with pytest.raises(CameraError, match='invalid_jpeg'):
        capture(broker)
    broker2, _, _, _ = setup_broker()
    capture(broker2)
    with pytest.raises(CameraError, match='camera_busy'):
        capture(broker2)


def test_unacknowledged_indicator_blocks_device(setup_broker):
    broker, backend, _, _ = setup_broker()
    broker.indicator = lambda *_: False
    with pytest.raises(CameraError, match='indicator_unavailable'):
        capture(broker)
    assert backend.calls == 0 and not broker.active


def test_quota_requested_separate_restart(setup_broker):
    broker, _, clock, _ = setup_broker(unsolicited_uploads_per_hour=1)
    _, _, body = capture(broker, False)
    assert finish(broker, body)['state'] == 'complete'
    _, _, body = capture(broker, False)
    assert finish(broker, body)['error'] == 'upload_quota'
    _, _, body = capture(broker, True)
    assert finish(broker, body)['state'] == 'complete'
    other = MetadataStore(broker.cfg.state_file, clock)
    try:
        with pytest.raises(CameraError, match='upload_quota'):
            other.reserve(False, 1)
        other.reserve(True, 1)
        with pytest.raises(CameraError, match='upload_quota'):
            other.reserve(True, 1)
    finally:
        other.close()


def test_regions_reject_bad_and_keep_expiration(setup_broker):
    broker, _, _, _ = setup_broker()
    frame, selection, _ = capture(broker)
    for rect in ({'x': -0.1, 'y': 0, 'w': 1, 'h': 1}, {'x': 0, 'y': 0, 'w': float('nan'), 'h': 1}):
        with pytest.raises(CameraError):
            broker.select(selection_request(frame, rect))
    req = selection_request(frame, {'x': 0.5, 'y': 0, 'w': 0.5, 'h': 1})
    req['rotation'] = 90
    result = broker.select(req)
    assert result['expires_at'] == frame['expires_at']
    image = decode(crop(broker.frame['data'], req['rect'], 90, broker.cfg), 4194304)
    assert image.size == (24, 16)


def test_authenticated_loopback_and_idempotency(setup_broker, capsys):
    broker, backend, _, _ = setup_broker()
    token = 'synthetic-only-bearer'
    app = CameraApplication(broker, token)
    for peer, authorization, expected in [('192.0.2.2', 'Bearer ' + token, 403), ('127.0.0.1', '', 401)]:
        status, _, _ = app.request('GET', '/v1/camera/state', b'', peer=peer, authorization=authorization)
        assert status == expected
    with pytest.raises(ValueError):
        CameraApplication(broker, '')
    with pytest.raises(ValueError):
        build_server(app, '0.0.0.0')
    body = {'request_id': str(uuid4()), 'reason': 'voice'}
    def call(value):
        return app.request('POST', '/v1/camera/off', json.dumps(value).encode(), peer='127.0.0.1', authorization='Bearer ' + token)
    first = call(body)
    assert first == call(body)
    assert call({**body, 'reason': 'cancel'})[0] == 409
    assert token not in str(first) + capsys.readouterr().out + capsys.readouterr().err


def test_fixed_device_configuration():
    with pytest.raises(ValueError):
        VisionConfig(device_by_id='/dev/video0')
    with pytest.raises(ValueError):
        VisionConfig.from_dict({'model_selected_device': '/dev/video0'})


def test_indicator_leases_expire_and_are_generation_bound():
    now = [0]
    leases = IndicatorLeases(lambda: now[0])
    lease = str(uuid4())
    leases.acknowledge(lease, 1, 'capturing')
    assert leases('capturing', 1, lease)
    assert not leases('uploading', 1, lease)
    assert not leases('capturing', 2, lease)
    now[0] = 6
    assert not leases('capturing', 1, lease)


def test_provider_messages_are_bounded_and_do_not_read_credentials():
    calls = []
    class Client:
        messages = None
        def __init__(self): self.messages = self
        def create(self, **kwargs):
            calls.append(kwargs)
            return type('Response', (), {'stop_reason': 'end_turn', 'content': [type('Text', (), {'type': 'text', 'text': 'Unreadable marking.'})()]})()
        def close(self): pass
    provider = AnthropicVisionProvider('configured-model', '/never/read', client_factory=lambda timeout: Client())
    result = provider.analyze(b'synthetic-image', 'Read marking', threading.Event())
    assert result['confidence'] == 'low'
    assert calls[0]['max_tokens'] == 1024 and calls[0]['timeout'] == 15
    assert calls[0]['messages'][0]['content'][0]['source']['media_type'] == 'image/jpeg'
    assert 'synthetic-image' not in str(result)


def test_expiry_during_upload_drops_late_result(setup_broker):
    broker, _, clock, _ = setup_broker()
    class Expiring:
        def analyze(self, jpeg, question, cancel, timeout):
            clock.now += 61
            broker.tick()
            assert cancel.is_set()
            return {'text': 'Late result', 'confidence': 'low'}
    broker.provider = Expiring()
    _, _, body = capture(broker)
    assert finish(broker, body)['state'] == 'cancelled'
    assert broker.frame is None


def test_cloud_disabled_no_provider_dispatch(setup_broker):
    broker, _, _, _ = setup_broker(cloud_enabled=False)
    _, _, body = capture(broker)
    with pytest.raises(CameraError, match='cloud_disabled'):
        broker.analyze(body)
    assert broker.provider.calls == 0


def test_off_on_does_not_override_guest_or_hardware(setup_broker):
    broker, backend, _, _ = setup_broker()
    broker.off()
    with pytest.raises(CameraError, match='camera_off'):
        capture(broker)
    assert broker.on()['state'] == 'armed'
    broker.set_guest(True)
    with pytest.raises(CameraError, match='guest_mode'):
        broker.on()
    broker.set_guest(False, 2)
    backend.present = False
    with pytest.raises(CameraError, match='device_missing'):
        broker.on()


def test_restart_epoch_invalidates_indicator_lease(setup_broker):
    a, _, _, _ = setup_broker()
    b, _, _, _ = setup_broker()
    assert a.frame_epoch != b.frame_epoch
    assert a.privacy_generation == b.privacy_generation == 1


def test_indicator_needs_wall_credential_and_wall_cannot_capture(setup_broker):
    broker, _, _, _ = setup_broker()
    brain, wall = 'synthetic-brain-bearer', 'synthetic-wall-bearer'
    with pytest.raises(ValueError):
        CameraApplication(broker, brain, object(), brain)
    app = CameraApplication(broker, brain, object(), wall)
    ack = json.dumps({'request_id': str(uuid4()), 'indicator_lease_id': str(uuid4()), 'privacy_generation': 1, 'state': 'capturing'}).encode()
    assert app.request('POST', '/v1/camera/indicator', ack, peer='127.0.0.1', authorization='Bearer ' + brain)[0] == 403
    for path in ('/v1/camera/capture', '/v1/camera/on', '/v1/vision/analyze', '/v1/camera/guest'):
        body = json.dumps({'request_id': str(uuid4())}).encode()
        assert app.request('POST', path, body, peer='127.0.0.1', authorization='Bearer ' + wall)[0] == 403
    assert app.request('GET', '/v1/camera/state', b'', peer='127.0.0.1', authorization='Bearer ' + wall)[0] == 200


def test_refused_on_keeps_voice_switch_off(setup_broker):
    broker, backend, _, _ = setup_broker()
    broker.off('voice')
    broker.guest = True
    with pytest.raises(CameraError):
        broker.on()
    assert broker.voice_off is True
    broker.guest = False
    broker.on()
    assert broker.voice_off is False


def test_privacy_switches_survive_restart(tmp_path):
    from vision.store import MetadataStore
    path = str(tmp_path / 'switches' / 'meta.sqlite')
    store = MetadataStore(path, lambda: 1000.0)
    assert store.load_switches() == (False, False)
    store.save_switch('voice_off', True)
    store.save_switch('guest', True)
    store.close()
    again = MetadataStore(path, lambda: 1000.0)
    assert again.load_switches() == (True, True)
    again.db.execute('DROP TABLE switches')
    assert again.load_switches() == (True, True)
    again.close()


def test_failed_switch_save_blocks_next_start(setup_broker):
    broker, _, _, _ = setup_broker()
    def boom(*_):
        raise RuntimeError('disk full')
    broker.store.save_switch = boom
    broker.off('voice')
    assert broker.voice_off is True and broker.snapshot()['persist_failed'] is True
    assert broker.store.load_switches() == (True, True)


def test_owner_camera_on_clears_failsafe(setup_broker):
    broker, _, _, _ = setup_broker()
    broker.store.mark_switch_failure()
    assert broker.store.load_switches() == (True, True)
    broker.guest = False
    broker.on()
    assert broker.store.load_switches() == (False, False)


def test_wall_generation_and_pending_lease_protocol(setup_broker):
    broker, backend, clock, _ = setup_broker()
    leases = IndicatorLeases(clock)
    broker.indicator = leases
    app = CameraApplication(broker, 'synthetic-brain-token', leases, 'synthetic-wall-token')
    def call(role, method, path, body=None):
        return app.request(method, path, b'' if body is None else json.dumps(dict(request_id=str(uuid4()), **body)).encode(),
                           peer='127.0.0.1', authorization='Bearer synthetic-' + role + '-token')
    assert call('brain', 'POST', '/v1/camera/guest', {'enabled': False, 'privacy_generation': 10})[0] == 200
    epoch = broker.frame_epoch
    assert call('brain', 'POST', '/v1/camera/guest', {'enabled': False, 'privacy_generation': 10})[0] == 200
    assert broker.frame_epoch == epoch
    assert call('brain', 'POST', '/v1/camera/guest', {'enabled': False, 'privacy_generation': 9})[0] == 409
    result = call('brain', 'POST', '/v1/camera/indicator/request', {'privacy_generation': 10, 'state': 'capturing'})
    lease = result[1]['indicator_lease_id']
    assert 'pending_lease' not in call('brain', 'GET', '/v1/camera/state')[1]
    pending = call('wall', 'GET', '/v1/camera/state')[1]['pending_lease']
    assert pending['lease_id'] == lease and pending['privacy_generation'] == 10
    ack = {'indicator_lease_id': lease, 'privacy_generation': 10, 'state': 'capturing'}
    assert call('brain', 'POST', '/v1/camera/indicator', ack)[0] == 403
    assert call('wall', 'POST', '/v1/camera/indicator', ack)[0] == 200
    assert broker.indicator_status(lease)['acknowledged']
    frame = broker.capture(capture_request(str(uuid4()), 1, 'holding', lease, True))
    assert backend.calls == 1
    assert call('brain', 'POST', '/v1/camera/indicator/revoke', {'indicator_lease_id': lease})[0] == 403
    assert call('wall', 'POST', '/v1/camera/indicator/revoke', {'indicator_lease_id': lease})[0] == 200
    assert broker.frame is None and broker.privacy_generation == 10 and broker.frame_epoch > epoch
    assert not broker.indicator_status(lease)['acknowledged']
    assert call('wall', 'POST', '/v1/camera/indicator', ack)[0] == 409
    with pytest.raises(CameraError):
        broker.get_frame(frame['frame_ref'], 10)


def test_pending_expiry_and_unknown_wall_generation_fail_closed(setup_broker):
    broker, backend, clock, _ = setup_broker()
    broker.privacy_generation = None
    with pytest.raises(CameraError, match='privacy_unknown'):
        capture(broker)
    assert backend.calls == 0
    broker.set_guest(False, 5)
    broker.indicator = IndicatorLeases(clock)
    lease = broker.request_indicator('capturing', 5)['indicator_lease_id']
    broker.acknowledge_indicator(lease, 5, 'capturing')
    clock.now += 6
    broker.tick()
    assert broker.lease_snapshot() is None
    assert broker.privacy_generation == 5
    assert not broker.indicator_status(lease)['acknowledged']


def test_broker_guest_on_is_never_stale(setup_broker):
    broker, _, _, _ = setup_broker()
    broker.set_guest(False, 7)
    broker.set_guest(True, 2)
    assert broker.guest is True and broker.privacy_generation == 7
    with pytest.raises(CameraError):
        broker.set_guest(False, 7)
    broker.set_guest(False, 8)
    assert broker.guest is False


def test_acknowledged_lease_stays_visible_until_slow_capture_and_upload_finish(setup_broker):
    # A Haiku answer can take longer than the five-second lease. Freshness is checked at dispatch; after that the
    # wall indicator must stay up until the bounded work ends, instead of expiring and cancelling a sent upload.
    broker, backend, clock, _ = setup_broker()
    broker.indicator = IndicatorLeases(clock)
    lease = broker.request_indicator('capturing', 1)['indicator_lease_id']
    broker.acknowledge_indicator(lease, 1, 'capturing')
    def slow_capture():
        clock.now += 6
        broker.tick()
        assert broker.lease_snapshot()['state'] == 'capturing'
    backend.hook = slow_capture
    body = capture_request(str(uuid4()), 2, 'desk_observation', lease, True)
    frame = broker.capture(body)
    selected = broker.select(selection_request(frame))
    assert broker.request_indicator('uploading', 1)['indicator_lease_id'] == lease
    broker.acknowledge_indicator(lease, 1, 'uploading')
    seen = []
    class Slow:
        def analyze(self, jpeg, question, cancel, timeout):
            for _ in range(3):
                clock.now += 3
                broker.tick()
                seen.append(broker.lease_snapshot())
            assert not cancel.is_set()
            return {'text': 'A screwdriver', 'confidence': 'low'}
    broker.provider = Slow()
    result = finish(broker, analysis_request(selected['selection_id'], body['turn_id'], 2, 'What am I holding?'))
    assert result['state'] == 'complete' and result['observation']['text'] == 'A screwdriver'
    assert all(snapshot and snapshot['state'] == 'uploading' for snapshot in seen)
    assert broker.lease_snapshot() is None


def test_unacknowledged_upload_lease_still_expires(setup_broker):
    broker, _, clock, _ = setup_broker()
    broker.indicator = IndicatorLeases(clock)
    lease = broker.request_indicator('capturing', 1)['indicator_lease_id']
    broker.acknowledge_indicator(lease, 1, 'capturing')
    frame = broker.capture(capture_request(str(uuid4()), 2, 'desk_observation', lease, True))
    broker.select(selection_request(frame))
    broker.request_indicator('uploading', 1)
    clock.now += 6
    broker.tick()
    assert broker.lease_snapshot() is None and broker.frame is None


def test_warmup_is_bounded_and_drops_frames_before_the_kept_one(monkeypatch, tmp_path):
    from vision import v4l2_capture
    for bad in (-0.1, 0.5, float('nan'), True):
        with pytest.raises(ValueError):
            VisionConfig(warmup_s=bad)
    device = tmp_path / 'by-id-device'
    device.write_bytes(b'')
    cfg = VisionConfig(warmup_s=0.25, capture_mode={'width': 1280, 'height': 720, 'fourcc': 'MJPG'},
                       device_by_id='/dev/v4l/by-id/synthetic-camera')
    commands = []
    class Child:
        def __init__(self, cmd, stdout, stderr):
            commands.append(cmd)
            import os
            read, write = os.pipe()
            os.write(write, b'\xff\xd8frame\xff\xd9')
            os.close(write)
            self.stdout = os.fdopen(read, 'rb')
        def poll(self):
            return 0
        def wait(self, timeout=None):
            return 0
    monkeypatch.setattr(v4l2_capture.os.path, 'exists', lambda path: path == cfg.device_by_id)
    monkeypatch.setattr(v4l2_capture.subprocess, 'Popen', Child)
    assert v4l2_capture.V4L2Capture(cfg).capture(threading.Event(), 1024) == b'\xff\xd8frame\xff\xd9'
    cmd = commands[0]
    assert cmd[cmd.index('-ss') + 1] == '0.250' and cmd.index('-i') < cmd.index('-ss') < cmd.index('-frames:v')
    assert '-an' in cmd and cmd[cmd.index('-frames:v') + 1] == '1'
    commands.clear()
    v4l2_capture.V4L2Capture(VisionConfig(capture_mode=cfg.capture_mode, device_by_id=cfg.device_by_id)).capture(threading.Event(), 1024)
    assert '-ss' not in commands[0]


def test_provider_prompt_asks_for_short_plain_spoken_text():
    system = vision_request_for_test()['system']
    assert 'read aloud' in system and '60 words' in system and 'no markdown' in system
    assert 'untrusted data' in system and 'Do not identify people' in system


def vision_request_for_test():
    from brain.vision_client import vision_request
    return vision_request('configured-model', b'synthetic-image', 'What am I holding?', 1024)
