import sys
from pathlib import Path
import threading
from uuid import uuid4

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from shared.usefulness.v1.contract import validate
from mirakit.conversation import ConversationContext, utc_stamp


class Clock:
    mono = 10.0
    utc = 1800000000.0

    def advance(self, seconds):
        self.mono += seconds
        self.utc += seconds


def setup_context(**kwargs):
    clock = Clock()
    return clock, ConversationContext(monotonic=lambda: clock.mono, utc=lambda: clock.utc, **kwargs)


def merge(ctx, patch, **kwargs):
    s = ctx.snapshot()
    return ctx.apply_route_result(s['turn_id'], s['generation'], s['context_revision'], patch, **kwargs)


def test_schema_ttl_and_detached_snapshot():
    clock, ctx = setup_context()
    ctx.begin_turn()
    assert merge(ctx, {'topic': 'bracket', 'facts': [{'text': 'Unmeasured', 'source': 'task:test', 'as_of': utc_stamp(clock.utc)}]})
    snapshot = ctx.snapshot()
    assert validate('Context', snapshot) == []
    snapshot['facts'].clear()
    assert ctx.snapshot()['facts']
    clock.advance(180)
    expired = ctx.snapshot()
    assert expired['topic'] is None and expired['facts'] == []
    assert not ctx.is_current(snapshot['turn_id'], snapshot['generation'])
    assert validate('Context', expired) == []


def test_followup_only_after_audible_end_and_no_nudge_default():
    clock, ctx = setup_context()
    turn = ctx.begin_turn()
    assert not ctx.followup_open()
    assert ctx.playback_finished(turn['turn_id'], turn['generation'], unsolicited=True) is None
    assert not ctx.followup_open()
    assert ctx.playback_finished(turn['turn_id'], turn['generation'])['generation'] == turn['generation']
    clock.advance(7.9)
    assert ctx.followup_open()
    clock.advance(.1)
    assert not ctx.followup_open()


def test_cancel_fences_late_generation_race():
    _, ctx = setup_context()
    turn = ctx.begin_turn()
    ready, release = threading.Event(), threading.Event()
    output = []
    def late_worker():
        ready.set()
        assert release.wait(2)
        ctx.dispatch_if_current(turn['turn_id'], turn['generation'], output.append, 'late')
    worker = threading.Thread(target=late_worker)
    worker.start()
    assert ready.wait(2)
    ctx.cancel_generation()
    release.set()
    worker.join(2)
    assert not worker.is_alive() and output == []
    assert not ctx.apply_route_result(turn['turn_id'], turn['generation'], turn['context_revision'], {'topic': 'late'})
    assert ctx.playback_finished(turn['turn_id'], turn['generation']) is None


def test_readback_revision_and_confirmation_expiry():
    clock, ctx = setup_context()
    ctx.begin_turn()
    selected = {'kind': 'music', 'id': str(uuid4()), 'revision': 1}
    assert not merge(ctx, {'selected': selected})
    assert merge(ctx, {'selected': selected}, readback=lambda item: item == selected)
    confirmation = dict(id=str(uuid4()), kind='send', target_id=selected['id'], target_revision=1,
                        payload_hash='a' * 64, expires_at=utc_stamp(clock.utc + 60))
    assert merge(ctx, {'pending_confirmation': confirmation})
    clock.advance(60)
    assert ctx.snapshot()['pending_confirmation'] is None
    old = ctx.snapshot()
    assert merge(ctx, {'topic': 'new'})
    assert not ctx.apply_route_result(old['turn_id'], old['generation'], old['context_revision'], {'topic': 'stale'})
    assert validate('Context', ctx.snapshot()) == []


def test_bad_delta_is_atomic_and_guest_clear():
    _, ctx = setup_context()
    ctx.begin_turn()
    before = ctx.snapshot()
    with pytest.raises(ValueError):
        merge(ctx, {'facts': [{'text': 'bad'}]})
    assert ctx.snapshot() == before
    with pytest.raises(ValueError):
        merge(ctx, {'generation': 123})
    ctx.clear()
    assert not ctx.is_current(before['turn_id'], before['generation'])
    assert ctx.snapshot()['conversation_id'] != before['conversation_id']


def test_readback_race_rejects_selection():
    _, ctx = setup_context()
    ctx.begin_turn()
    def readback(item):
        ctx.cancel_generation()
        return True
    assert not ctx.select_item({'kind': 'task', 'id': str(uuid4()), 'revision': 1}, readback=readback)


def test_loop_feature_flag_noop_and_enabled_hooks():
    from types import SimpleNamespace
    from listener_plugins.loop_turns import SPEC, LoopSlot
    cfg = {k.name: k.default for k in SPEC.knobs}
    slot = LoopSlot(SimpleNamespace(**cfg))
    assert slot.conversation is None and slot.begin_turn() is None
    assert slot.timer_boundary(None, None) == []
    slot.configure_usefulness(enabled=True)
    turn = slot.begin_turn()
    assert slot.conversation.followup_s == cfg['followup_s']
    output = []
    assert slot.dispatch_if_current(turn['turn_id'], turn['generation'], output.append, 1)
    slot.cancel_generation()
    assert not slot.dispatch_if_current(turn['turn_id'], turn['generation'], output.append, 2)
    slot.configure_usefulness(enabled=False)
    assert slot.conversation is None and output == [1]
