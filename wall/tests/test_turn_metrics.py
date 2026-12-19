import json
from uuid import uuid4

import pytest
from mirakit.turn_metrics import TurnMetrics


def test_whole_turn_percentiles_and_no_text():
    metrics = TurnMetrics()
    for i in range(1, 101):
        tid = str(uuid4())
        metrics.begin(tid, text='private transcript', cold=i > 50, path='remote')
        metrics.mark(tid, 'speech_end', at=10)
        metrics.mark(tid, 'stt_done', at=10.01)
        metrics.mark(tid, 'first_audible', at=10 + i)
        row = metrics.finish(tid)
        assert 'private' not in json.dumps(row)
        assert 'stamps' not in row
    assert metrics.summary() == {'count': 100, 'p50_ms': 50000, 'p95_ms': 95000}
    assert metrics.summary(cold=False, path='remote')['count'] == 50
    assert metrics.summary(path='fallback')['p95_ms'] is None


def test_missing_cancelled_duplicate_and_negative_times():
    metrics = TurnMetrics()
    for mode in ('missing', 'cancelled', 'negative'):
        tid = str(uuid4())
        metrics.begin(tid)
        metrics.mark(tid, 'speech_end', at=10)
        assert not metrics.mark(tid, 'speech_end', at=20)
        if mode != 'missing':
            metrics.mark(tid, 'first_audible', at=9 if mode == 'negative' else 11)
        assert metrics.finish(tid, cancelled=mode == 'cancelled') is None
    assert metrics.summary()['count'] == 0


def test_bounds_opt_in_and_separate_speaker_estimate():
    metrics = TurnMetrics(max_turns=2, log_text=True)
    for _ in range(3):
        tid = str(uuid4())
        metrics.begin(tid, text='allowed')
        metrics.mark(tid, 'speech_end', at=0)
        metrics.mark(tid, 'first_audible', at=1)
        row = metrics.finish(tid, speaker_latency_ms=50)
    assert row['text'] == 'allowed'
    assert row['latency_ms'] == 1000 and row['speaker_latency_ms'] == 50
    assert metrics.summary()['count'] == 2
    with pytest.raises(ValueError):
        metrics.mark(str(uuid4()), 'transcript')
    with pytest.raises(ValueError):
        metrics.mark(str(uuid4()), 'speech_end', at=float('nan'))
