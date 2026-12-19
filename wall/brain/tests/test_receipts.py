import sys
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from shared.usefulness.v1.contract import validate
from receipts import ActionAdapter, ReceiptStore, receipt_summary
from relay import relay_adapter, relay_with_receipt
from tasks import Conflict


def uid():
    return str(uuid.uuid4())


def evidence(r, p):
    return dict(kind='readback', source_id=r['target_id'], source_revision='1', summary='Observed synthetic effect.',
                receipt_id=r['receipt_id'], intent_hash=r['intent_hash'])


def confirmed(store):
    r = store.prepare(uid(), 'send', 'test', {'text': 'hello'})
    assert validate('Receipt', r) == []
    return store.confirm(r['receipt_id'], r['confirmation_id'], r['intent_hash'])


def test_duplicate_dispatch_and_schema(tmp_path):
    calls = []
    store = ReceiptStore(tmp_path / 'state' / 'tasks.sqlite3', adapters={
        'send': ActionAdapter(lambda r, p: calls.append(p) or True, evidence)})
    r = confirmed(store)
    done = store.execute(r['receipt_id'])
    assert done['state'] == 'verified' and validate('Receipt', done) == []
    assert store.execute(r['receipt_id']) == done and len(calls) == 1
    with pytest.raises(Conflict):
        store.prepare(r['request_id'], 'send', 'test', {'text': 'different'})
    store.close()


def test_timeout_restart_reconciliation_never_resends(tmp_path):
    calls = []
    def timeout(r, p):
        calls.append(p)
        raise TimeoutError()
    path = tmp_path / 'state' / 'tasks.sqlite3'
    store = ReceiptStore(path, adapters={'send': ActionAdapter(timeout, lambda r, p: None)})
    r = confirmed(store)
    unknown = store.execute(r['receipt_id'])
    assert unknown['state'] == 'unknown'
    assert validate('Receipt', unknown) == []
    assert 'not confirmed' in receipt_summary(unknown)
    store.close()
    store = ReceiptStore(path, adapters={'send': ActionAdapter(timeout, evidence)})
    assert store.execute(r['receipt_id'])['state'] == 'unknown'
    assert store.reconcile_pending()[0]['state'] == 'verified'
    assert len(calls) == 1
    store.close()


@pytest.mark.parametrize('accepted,state', [(True, 'submitted'), (False, 'failed')])
def test_relay_handoff_and_outage(tmp_path, accepted, state):
    calls = []
    def send(target, text, **kwargs):
        calls.append(text)
        return accepted
    store = ReceiptStore(tmp_path / 'state' / 'tasks.sqlite3', adapters={
        'session_reply': relay_adapter(send=send)})
    request, target = uid(), {'session_id': 'synthetic-session'}
    r = relay_with_receipt(store, request, target, 'Synthetic reply')
    result = relay_with_receipt(store, request, target, 'Synthetic reply',
                                confirmation_id=r['confirmation_id'], payload_hash=r['intent_hash'])
    assert result['state'] == state and validate('Receipt', result) == []
    store.execute(r['receipt_id'])
    assert len(calls) == 1
    store.close()


def test_changed_target_expiry_and_handoff_not_verification(tmp_path):
    now = [1000.0]
    store = ReceiptStore(tmp_path / 'state' / 'tasks.sqlite3', clock=lambda: now[0], adapters={
        'send': ActionAdapter(lambda r, p: True, lambda r, p: dict(evidence(r, p), kind='handoff'))})
    r = confirmed(store)
    assert store.execute(r['receipt_id'])['state'] == 'submitted'
    expired = store.prepare(uid(), 'send', 'other', {})
    now[0] += 121
    with pytest.raises(Conflict):
        store.confirm(expired['receipt_id'], expired['confirmation_id'], expired['intent_hash'])
    store.adapters['send'] = ActionAdapter(lambda r, p: pytest.fail('must not dispatch'), evidence,
                                           validate_target=lambda p: False)
    changed = confirmed(store)
    assert store.execute(changed['receipt_id'])['error_code'] == 'stale_revision'
    now[0] += 31 * 86400
    assert store.purge() == 2
    assert store.get(r['receipt_id'])['state'] == 'submitted'
    store.close()


def test_music_verified_uses_observed_not_requested():
    import importlib.util
    root = str(Path(__file__).resolve().parents[2])
    sys.path.insert(0, root)
    from listener_plugins.intent_music import Music
    music = Music('http://unused', 'unused')
    calls = []
    def fake(method, path, body=None):
        calls.append((method, path, body))
        return {'player': {'state': 'playing', 'volume': 20,
                           'track': {'title': 'Actual song', 'artist': 'Test artist'}}}
    music.call = fake
    assert music.handle_verified('pause') == 'Playing Actual song by Test artist.'
    assert calls[-1][:2] == ('GET', '/x/echo/status')
    assert music.handle_verified('volume_up') == 'Volume 20.'
    assert 'not confirmed' in music.handle_verified('next')
