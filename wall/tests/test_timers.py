from datetime import datetime, timezone
import os
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest

from mirakit.timers import TimerStore, TimerConflict
from listener_plugins.intent_timers import TimerIntent, timer_intent


def rid():
    return str(uuid4())


class Clock:
    utc = 1800000000.0
    mono = 10.0

    def advance(self, seconds):
        self.utc += seconds
        self.mono += seconds


def store(tmp_path, clock):
    return TimerStore(tmp_path / 'private' / 'timers.sqlite3', utc=lambda: clock.utc, monotonic=lambda: clock.mono)


def test_permissions_and_restart(tmp_path):
    clock = Clock()
    s = store(tmp_path, clock)
    timer = s.create_timer(60, 'Pasta', request_id=rid())
    assert os.stat(tmp_path / 'private').st_mode & 0o777 == 0o700
    for path in (tmp_path / 'private').iterdir():
        assert path.stat().st_mode & 0o777 == 0o600
    s.close()
    clock.advance(70)
    s = store(tmp_path, clock)
    calls = []
    assert s.due_timers()[0]['timer_id'] == timer['timer_id']
    s.tick(calls.append, can_ring=False)
    assert calls == []
    s.tick(calls.append, can_ring=True)
    s.tick(calls.append, can_ring=True)
    assert len(calls) == 1
    s.close()
    s = store(tmp_path, clock)
    s.tick(calls.append, can_ring=True)
    assert len(calls) == 1
    s.close()


def test_missed_and_crash_claim(tmp_path):
    clock = Clock()
    s = store(tmp_path, clock)
    s.create_timer(1, request_id=rid())
    s.close()
    clock.advance(302)
    s = store(tmp_path, clock)
    assert s.list_timers(active_only=False)[0]['status'] == 'missed'
    s.create_timer(1, request_id=rid())
    clock.advance(1)
    def crash(timer):
        raise KeyboardInterrupt()
    with pytest.raises(KeyboardInterrupt):
        s.tick(crash, can_ring=True)
    s.close()
    s = store(tmp_path, clock)
    assert s.list_timers()[0]['status'] == 'uncertain'
    assert s.due_timers() == []
    s.close()


@pytest.mark.parametrize('jump', [3600, -3600])
def test_clock_jumps_preserve_relative_deadline_across_restart(tmp_path, jump):
    clock = Clock()
    s = store(tmp_path, clock)
    s.create_timer(60, request_id=rid())
    clock.advance(20)
    clock.utc += jump
    assert s.due_timers() == []
    assert s.last_clock_jump_s == jump
    s.close()
    s = store(tmp_path, clock)
    clock.advance(39)
    assert s.due_timers() == []
    clock.advance(1)
    assert len(s.due_timers()) == 1
    s.close()


def test_alarm_clock_forward_and_backward(tmp_path):
    clock = Clock()
    s = store(tmp_path, clock)
    s.create_alarm(datetime.fromtimestamp(clock.utc + 60, timezone.utc), request_id=rid())
    clock.utc -= 3600
    assert not s.due_timers()
    clock.utc += 3660
    assert len(s.due_timers()) == 1
    s.close()


def test_dst_fold_two_absolute_instants(tmp_path):
    clock = Clock()
    zone = ZoneInfo('America/New_York')
    first = datetime(2026, 11, 1, 1, 30, tzinfo=zone, fold=0)
    second = first.replace(fold=1)
    clock.utc = first.timestamp() - 60
    s = store(tmp_path, clock)
    a = s.create_alarm(first, 'First', request_id=rid())
    b = s.create_alarm(second, 'Second', request_id=rid())
    assert a['due_at'] != b['due_at']
    clock.advance(60)
    assert len(s.due_timers()) == 1
    clock.advance(3600)
    assert len(s.due_timers()) == 2
    with pytest.raises(ValueError):
        s.create_alarm(datetime(2026, 11, 1, 1, 30), request_id=rid())
    s.close()


def test_dst_spring_gap_rejected(tmp_path):
    clock = Clock()
    zone = ZoneInfo('America/New_York')
    clock.utc = datetime(2026, 3, 8, 0, 0, tzinfo=zone).timestamp()
    s = store(tmp_path, clock)
    with pytest.raises(ValueError, match='nonexistent'):
        s.create_alarm(datetime(2026, 3, 8, 2, 30, tzinfo=zone), request_id=rid())
    s.close()


def test_duplicate_names_are_not_ambiguous_mutations(tmp_path):
    clock = Clock()
    s = store(tmp_path, clock)
    intent = TimerIntent(s)
    for _ in range(2):
        assert intent.handle(intent.match('set a pasta timer for five minutes')) == 'Timer set.'
    assert 'More than one' in intent.handle(intent.match('cancel the pasta timer'))
    assert len(s.list_timers()) == 2
    s.close()


def test_idempotency_conflicts_revisions_snooze_stop(tmp_path):
    clock = Clock()
    s = store(tmp_path, clock)
    request = rid()
    a = s.create_timer(5, request_id=request)
    clock.advance(1)
    assert s.create_timer(5, request_id=request) == a
    with pytest.raises(TimerConflict):
        s.create_timer(10, request_id=request)
    control = rid()
    b = s.snooze_timer(a['timer_id'], 60, request_id=control, expected_revision=1)
    assert s.snooze_timer(a['timer_id'], 60, request_id=control, expected_revision=1) == b
    with pytest.raises(TimerConflict):
        s.cancel_timer(a['timer_id'], request_id=rid(), expected_revision=1)
    s.stop_timer(a['timer_id'], request_id=rid(), expected_revision=b['revision'])
    assert not s.list_timers()
    s.close()


def test_guest_dispatch_fence_and_callback_failure(tmp_path):
    clock = Clock()
    s = store(tmp_path, clock)
    a = s.create_timer(1, 'Private task', request_id=rid())
    clock.advance(1)
    calls = []
    s.tick(calls.append, can_ring=True, guest=True)
    assert calls[0]['label'] == 'Timer'
    s.cancel_timer(a['timer_id'], request_id=rid(), expected_revision=calls[0]['revision'])
    assert not s.dispatch_if_current(a['timer_id'], calls[0]['revision'], calls.append, 'late')
    s.create_timer(1, request_id=rid())
    clock.advance(1)
    def failed(timer):
        raise RuntimeError('synthetic')
    with pytest.raises(RuntimeError):
        s.tick(failed, can_ring=True)
    assert s.list_timers()[0]['status'] == 'uncertain'
    s.close()


def test_duration_limits_and_capacity(tmp_path):
    clock = Clock()
    s = store(tmp_path, clock)
    for seconds in (0, -1, 604801, float('nan'), True):
        with pytest.raises(ValueError):
            s.create_timer(seconds, request_id=rid())
    for _ in range(20):
        s.create_timer(10, request_id=rid())
    with pytest.raises(ValueError):
        s.create_timer(10, request_id=rid())
    s.close()


@pytest.mark.parametrize('text,op', [('set a timer for 5 minutes', 'create'),
    ('start a timer for twenty five minutes named pasta', 'create'),
    ('what timers', 'list'), ('cancel the pasta timer', 'cancel'),
    ('stop the alarm', 'stop'), ('snooze', 'snooze'), ('snooze for ten minutes', 'snooze'),
    ('play music', None), ('set a timer for zero minutes', 'invalid')])
def test_parser(text, op):
    result = timer_intent(text)
    assert (result['op'] if result else None) == op
