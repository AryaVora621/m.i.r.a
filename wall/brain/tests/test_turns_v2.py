"""Synthetic brain HTTP integration. No runtime acceptance claims."""
import json
import uuid
from datetime import datetime, timedelta, timezone

from conftest import TOKEN, read_sse
from turn_contract import validate


def context(**changes):
    value = dict(schema=1, request_id=str(uuid.uuid4()), conversation_id=str(uuid.uuid4()),
                 turn_id=str(uuid.uuid4()), generation=1, context_revision=1, topic=None,
                 selected=None, task_id=None, facts=[], pending_confirmation=None,
                 expires_at=(datetime.now(timezone.utc) + timedelta(minutes=3)).isoformat())
    value.update(changes)
    return value


def post(rig, text, ctx, source='voice'):
    conn = rig.conn()
    conn.request('POST', '/v1/turn', json.dumps(dict(text=text, context=ctx, source=source)),
                 {'Authorization': 'Bearer ' + TOKEN, 'Content-Type': 'application/json'})
    response = conn.getresponse()
    status = response.status
    data = [(name, value) for name, value, _ in read_sse(response)] if status == 200 else json.loads(response.read())
    conn.close()
    return status, data


def enabled(rig, tmp_path, **sections):
    path = tmp_path / 'usefulness.json'
    path.write_text(json.dumps(sections))
    return rig(usefulness_config_file=str(path))


def test_legacy_off_unchanged(rig):
    r = rig()
    assert r.turn('hello').names == ['meta', 'delta', 'delta', 'done']


def test_validation_and_event_order(rig):
    r = rig()
    status, data = post(r, 'hello', {'schema': 9})
    assert status == 400 and not validate('Error', data)
    status, events = post(r, 'hello', context())
    names = [name for name, _ in events]
    assert status == 200 and names[0] == 'meta' and names[-2:] == ['result', 'done']
    result = next(value for name, value in events if name == 'result')
    assert not validate('Result', {k: v for k, v in result.items() if k not in ('turn_id', 'generation')})


def test_listener_privacy_fields_accepted(rig):
    # The listener's runtime sends guest and privacy_generation on every turn; the brain once refused them all.
    r = rig()
    for generation in (None, 0, 7):
        status, events = post(r, 'hello', context(guest=False, privacy_generation=generation))
        assert status == 200 and events[-1][0] == 'done'
    for bad in (-1, True, '3'):
        status, data = post(r, 'hello', context(guest=False, privacy_generation=bad))
        assert status == 400 and not validate('Error', data)


def test_remember_forget_and_guest(rig, tmp_path):
    r = enabled(rig, tmp_path, memory={'writes_enabled': True})
    ctx = context()
    _, events = post(r, 'remember hole spacing is 20 mm', ctx)
    receipt = next(v for k, v in events if k == 'receipt')
    assert receipt['state'] == 'verified'
    ctx.update(request_id=str(uuid.uuid4()), turn_id=str(uuid.uuid4()))
    _, events = post(r, 'forget that', ctx)
    assert next(v for k, v in events if k == 'receipt')['state'] == 'verified'
    _, events = post(r, 'remember private fact', context(guest=True))
    assert 'guest mode' in next(v for k, v in events if k == 'done')['text']
    assert not any(k == 'receipt' for k, _ in events)


def test_nudge_never_opens_agent_view(rig, tmp_path):
    r = enabled(rig, tmp_path, agent_view={'enabled': True})
    _, events = post(r, 'open agent view', context(), source='nudge')
    assert 'owner request' in next(v for k, v in events if k == 'done')['text']


def test_vision_dispatch_and_guest(rig, tmp_path):
    r = enabled(rig, tmp_path, vision={'enabled': True, 'cloud_enabled': True})
    calls = []
    class Camera:
        def observe(self, text, **kwargs):
            calls.append(kwargs)
            return {'text': 'A synthetic board.'}
    r.engine.usefulness.vision = Camera()
    for phrase in ('what am I holding', 'check the print', 'look at this board'):
        _, events = post(r, phrase, context())
        assert next(v for k, v in events if k == 'done')['text'] == 'A synthetic board.'
    post(r, 'look at this board', context(guest=True))
    assert len(calls) == 3 and all(c['requested'] for c in calls)


def test_feed_context_is_bounded(rig, tmp_path):
    r = enabled(rig, tmp_path, memory={'writes_enabled': False, 'retrieval_max_chars': 12})
    c = context(facts=[{'text': 'a' * 100, 'source': 'test', 'as_of': '2026-12-19T00:00:00Z'}])
    assert len(r.engine.usefulness.extra_context(c)) == 12
    assert r.engine.usefulness.extra_context(dict(c, guest=True)) == ''


def test_relay_receipt_is_handoff_not_delivery(rig, tmp_path):
    r = enabled(rig, tmp_path, memory={'writes_enabled': True})
    ctx = context()
    _, events = post(r, 'tell the build session to run tests', ctx)
    receipt = next(v for k, v in events if k == 'receipt')
    assert receipt['state'] == 'prepared'
    ctx.update(request_id=str(uuid.uuid4()), turn_id=str(uuid.uuid4()))
    _, events = post(r, 'send', ctx)
    assert next(v for k, v in events if k == 'receipt')['state'] == 'submitted'
    assert next(v for k, v in events if k == 'done')['text'] == 'Submitted, delivery not confirmed'


def test_agent_view_owner_gate_offline_and_sse(rig, tmp_path):
    from agent_view_client import Result, failure
    from agent_view_tasks import AgentViewTasks
    r = enabled(rig, tmp_path, agent_view={'enabled': True})
    calls = []
    class Client:
        def close(self):
            pass
        async def start(self, **kwargs):
            calls.append(kwargs)
            return failure(kwargs['request_id'], 503, status='offline')
    r.engine.usefulness.agent_view = AgentViewTasks(Client())
    r.engine.usefulness.listener_idle = lambda: True
    r.engine.usefulness.presentation_ready = lambda: True
    _, events = post(r, 'open agent view', context())
    assert calls[0]['explicit_owner'] is True
    assert next(v for k, v in events if k == 'done')['text'] == 'Agent View is offline'
    assert [k for k, _ in events] == ['meta', 'delta', 'receipt', 'task_status', 'result', 'done']
    post(r, 'open agent view', context(), source='proactive')
    assert len(calls) == 1


def test_guest_model_has_no_private_retrieval(rig, tmp_path):
    r = enabled(rig, tmp_path, memory={'writes_enabled': True})
    ctx = context(guest=True, facts=[{'text': 'private needle', 'source': 'test', 'as_of': '2026-12-19T00:00:00Z'}])
    post(r, 'hello', ctx)
    messages = json.dumps(r.fake())
    assert 'private needle' not in messages


def test_start_uses_separate_timeout_and_reconciles(tmp_path):
    import asyncio
    from agent_view_client import AgentViewClient, Config
    client = AgentViewClient(Config('unused', str(tmp_path / 'journal.sqlite'), enabled=True))
    calls = []
    def http(operation, payload, timeout):
        calls.append((operation, timeout))
        if operation == 'start':
            raise TimeoutError()
        return 200, {}
    client._http = http
    rid = str(uuid.uuid4())
    try:
        assert asyncio.run(client.start(request_id=rid, explicit_owner=True)).status == 'unknown'
        assert asyncio.run(client.start(request_id=rid, explicit_owner=True)).status == 'unknown'
        assert calls == [('state', 2), ('start', 20), ('state', 2)]
        assert client.config.request_timeout_s == 13
    finally:
        client.close()
