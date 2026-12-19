from datetime import datetime, timezone
from uuid import uuid4

import pytest

from listener_plugins.attention_queue import AttentionQueue, QueueError, SPEC as QUEUE_SPEC
from listener_plugins.intent_attention import AttentionIntent, parse_attention, SPEC as INTENT_SPEC
from mirakit.testkit import run_plugin_contract

NOW = 1797703200.0


def envelope(**updates):
    result = dict(request_id=str(uuid4()), event_id=str(uuid4()), revision=2,
        attempt_id=str(uuid4()), expires_at=datetime.fromtimestamp(NOW + 60, timezone.utc).isoformat(),
        text='Your print is finished.', privacy='private', urgency='normal')
    result.update(updates)
    return result


def room(**updates):
    return dict(physical_mute=False, muted=False, guest=False, active_turn=False, confirmation=False, music=False) | updates


def test_specs_contract():
    run_plugin_contract(QUEUE_SPEC)
    run_plugin_contract(INTENT_SPEC)


def test_queue_idempotency_overflow_and_expiry():
    clock = [NOW]
    queue = AttentionQueue(clock=lambda: clock[0], monotonic=lambda: clock[0], recheck=lambda *args: True)
    body = envelope()
    assert queue.enqueue(body) == queue.enqueue(body)
    with pytest.raises(QueueError) as exc:
        queue.enqueue(body | {'text': 'Different'})
    assert exc.value.status == 409
    for _ in range(9):
        queue.enqueue(envelope())
    with pytest.raises(QueueError) as exc:
        queue.enqueue(envelope())
    assert exc.value.status == 429
    clock[0] += 61
    assert queue.claim_at_turn_boundary(room()) is None
    assert not queue._items


@pytest.mark.parametrize('mode', ['physical_mute', 'muted', 'guest', 'active_turn', 'confirmation'])
def test_listener_rechecks_after_synthesis(mode):
    acks = []
    queue = AttentionQueue(clock=lambda: NOW, recheck=lambda *args: True, acknowledge=acks.append)
    result = queue.enqueue(envelope())
    assert queue.claim_at_turn_boundary(room())
    assert not queue.before_playback(result['delivery_id'], room(**{mode: True}))
    assert acks[-1]['phase'] == 'cancelled'
    assert queue.active is None


def test_music_duck_version_restore_and_actual_start():
    acks, restored = [], []
    queue = AttentionQueue(clock=lambda: NOW, recheck=lambda *args: True, acknowledge=acks.append,
        duck=lambda: {'version': 3, 'gain': 0.7}, restore=restored.append)
    delivery = queue.enqueue(envelope())['delivery_id']
    assert queue.claim_at_turn_boundary(room(music=True))
    assert acks == []
    assert queue.before_playback(delivery, room(music=True))
    queue.started(delivery)
    assert queue.selection['expected_revision'] == 2
    assert acks[-1]['phase'] == 'started'
    queue.terminal(delivery)
    assert acks[-1]['phase'] == 'completed'
    assert restored == [{'version': 3, 'gain': 0.7}]


def test_fail_closed_recheck_and_cancel_midplay():
    stopped = []
    queue = AttentionQueue(clock=lambda: NOW, stop=stopped.append)
    delivery = queue.enqueue(envelope())['delivery_id']
    assert queue.claim_at_turn_boundary(room()) is None
    queue.recheck = lambda *args: True
    assert queue.claim_at_turn_boundary(room())
    assert queue.before_playback(delivery, room())
    queue.started(delivery)
    queue.enforce_room(room(guest=True))
    assert stopped == [delivery] and queue.active is None


def test_voice_selection_is_captured_and_modes_are_explicit():
    selected = {'event_id': str(uuid4()), 'expected_revision': 2, 'kind': 'print_complete'}
    calls = []
    def control(body):
        calls.append(body)
        return {'status': 'deferred'}
    intent = AttentionIntent(control=control, selection=lambda: selected)
    command = intent.match('not now')
    selected['expected_revision'] = 9
    assert intent.handle(command) == 'Attention item snoozed.'
    assert calls[-1]['expected_revision'] == 2 and calls[-1]['seconds'] == 1800
    assert intent.handle(intent.match('quiet for an hour')) == 'Nudges are quiet for an hour.'
    assert calls[-1]['seconds'] == 3600 and 'event_id' not in calls[-1]
    assert intent.handle(intent.match('only show that')) == 'That kind of nudge is wall only.'
    assert calls[-1]['category'] == 'print_complete'
    assert parse_attention('send') is None
    assert parse_attention('forget that') is None
    assert parse_attention('louder nudges') == ('volume', 0.1)


def test_no_selection_and_guest_summary():
    intent = AttentionIntent(control=lambda body: {}, inbox=lambda: {'items': [], 'count': 2, 'mode': {'guest': True}})
    assert intent.handle(intent.match('dismiss')) == 'Which attention item do you mean?'
    assert 'Private details are hidden' in intent.handle(intent.match('what needs me'))


def test_voice_cannot_turn_guest_mode_off():
    calls = []
    intent = AttentionIntent(control=lambda body: calls.append(body) or {}, inbox=lambda: {'items': [], 'count': 0, 'mode': {}})
    reply = intent.handle(parse_attention('Guest mode off.'))
    assert calls == [] and 'stays on' in reply
