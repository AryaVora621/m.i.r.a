"""Synthetic, offline contract gates. These are not runtime acceptance tests."""
import copy
import json
from pathlib import Path
import re

import pytest

from shared.usefulness.v1 import contract as c

ROOT = Path(__file__).resolve().parents[3]
SCHEMAS = ROOT / 'shared/usefulness/v1'
MANIFEST = c.load_fixture('manifest')


@pytest.mark.parametrize('name,entry', MANIFEST.items())
def test_packaged_fixtures(name, entry):
    errors = c.validate(entry['kind'], c.load_fixture(name))
    if entry['valid']:
        assert errors == []
    else:
        assert errors
        assert any(entry['expected_error'] in e for e in errors), errors


@pytest.mark.parametrize('kind', c.KINDS)
def test_fixture_counts_and_strict_envelope(kind):
    entries = [entry for entry in MANIFEST.values() if entry['kind'] == kind]
    assert sum(e['valid'] for e in entries) >= 2
    assert sum(not e['valid'] for e in entries) >= 2
    original = c.load_fixture(f'{kind}.valid-001')
    for key, value in [('unexpected', 1), ('schema', 2), ('request_id', 'not-a-uuid')]:
        changed = dict(original, **{key: value})
        assert c.validate(kind, changed)
    changed = dict(original)
    del changed['request_id']
    assert any('required' in e for e in c.validate(kind, changed))
    assert c.validate(kind, original) == []


@pytest.mark.parametrize('kind,path', [
    ('Event', ('status',)), ('Context', ('selected', 'kind')),
    ('Receipt', ('state',)), ('Result', ('status',)),
    ('CameraObservation', ('source',)), ('Error', ('error', 'code')),
    ('SpeechEnvelope', ('format', 'encoding')),
])
def test_unknown_enum_fails_closed(kind, path):
    payload = c.load_fixture(f'{kind}.valid-001')
    node = payload
    for key in path[:-1]:
        node = node[key]
    node[path[-1]] = 'future-not-registered'
    assert any('enum' in error for error in c.validate(kind, payload))


def schema_nodes(schema):
    yield schema
    for child in schema.get('properties', {}).values():
        yield from schema_nodes(child)
    if 'items' in schema:
        yield from schema_nodes(schema['items'])
    for keyword in ('oneOf', 'anyOf'):
        for child in schema.get(keyword, []):
            yield from schema_nodes(child)


@pytest.mark.parametrize('kind', c.KINDS)
def test_all_schema_keywords_implemented_and_objects_closed(kind):
    schema = json.loads((SCHEMAS / f'{kind}.schema.json').read_text())
    assert c.check_schema(schema) == []
    for node in schema_nodes(schema):
        if node.get('type') == 'object':
            assert node['additionalProperties'] is False
    altered = copy.deepcopy(schema)
    altered['not'] = {'type': 'string'}
    assert c.check_schema(altered) == ['$: unsupported keyword not']


@pytest.mark.parametrize('schema,value,rule', [
    ({'type': 'integer'}, True, 'type'),
    ({'type': 'number'}, float('inf'), 'type'),
    ({'const': 1}, True, 'const'),
    ({'enum': [1]}, True, 'enum'),
    ({'type': 'string', 'minLength': 2}, 'a', 'minLength'),
    ({'type': 'string', 'maxLength': 2}, 'abc', 'maxLength'),
    ({'type': 'number', 'minimum': 0}, -1, 'minimum'),
    ({'type': 'number', 'maximum': 1}, 2, 'maximum'),
    ({'type': 'number', 'exclusiveMinimum': 0}, 0, 'exclusiveMinimum'),
    ({'type': 'string', 'pattern': '^x$'}, 'y', 'pattern'),
    ({'type': 'string', 'format': 'uuid'}, 'bad', 'format'),
    ({'type': 'string', 'format': 'date-time'}, '2026-02-30T12:00:00Z', 'format'),
    ({'type': 'array', 'maxItems': 1}, [1, 2], 'maxItems'),
    ({'type': 'array', 'items': {'type': 'integer'}}, ['a'], 'type'),
    ({'type': 'object', 'required': ['x']}, {}, 'required'),
    ({'type': 'object', 'properties': {'x': {'type': 'integer'}}}, {'x': 'a'}, 'type'),
    ({'type': 'object', 'properties': {}, 'additionalProperties': False}, {'x': 1}, 'additionalProperties'),
    ({'oneOf': [{'type': 'number'}, {'type': 'integer'}]}, 1, 'oneOf'),
    ({'anyOf': [{'type': 'null'}, {'type': 'integer'}]}, 'a', 'anyOf'),
])
def test_keyword_negative_controls(schema, value, rule):
    assert c.check_schema(schema) == []
    assert any(rule in e for e in c._walk(schema, value, '$'))


def test_mutating_schema_breaks_known_valid_fixture(monkeypatch):
    payload = c.load_fixture('Event.valid-001')
    schema = copy.deepcopy(c._schema('Event'))
    schema['properties']['title']['maxLength'] = 1
    monkeypatch.setattr(c, '_schema', lambda kind: schema)
    with pytest.raises(AssertionError):
        assert c.validate('Event', payload) == []
    assert '$.title: maxLength exceeded' in c.validate('Event', payload)


@pytest.mark.parametrize('date', ['2026-02-30T12:00:00Z', '2026-12-18T12:00:00',
                                 '2026-12-18T12:00:00-05:00', '2026-12-18'])
def test_utc_dates(date):
    value = c.load_fixture('Event.valid-001')
    value['observed_at'] = date
    assert c.validate('Event', value)


def test_nested_unknown_keys_and_typed_action():
    value = c.load_fixture('Event.valid-001')
    value['action']['command'] = 'inert synthetic string'
    assert c.validate('Event', value)
    value['action'] = {'kind': 'open_printer', 'target_id': 'http://example.invalid'}
    assert c.validate('Event', value)


def test_aggregate_caps_geometry_and_audio():
    value = c.load_fixture('Context.valid-001')
    value['facts'] *= 2
    for fact in value['facts']:
        fact['text'] = 'x' * 3001
    assert any('aggregate' in e for e in c.validate('Context', value))
    value = c.load_fixture('Result.valid-001')
    value['display']['blocks'] = [{'type': 'paragraph', 'text': 'x' * 6001}] * 2
    assert any('aggregate' in e for e in c.validate('Result', value))
    value = c.load_fixture('CameraObservation.valid-001')
    value['markings'][0]['rect']['x'] = .9
    assert any('rect extends' in e for e in c.validate('CameraObservation', value))
    value = c.load_fixture('SpeechEnvelope.valid-003')
    value['samples'] = 3
    assert any('decoded length' in e for e in c.validate('SpeechEnvelope', value))


def test_object_size_and_collection_limits():
    value = c.load_fixture('Context.valid-001')
    value['facts'] *= 13
    assert any('maxItems' in e for e in c.validate('Context', value))
    value = c.load_fixture('SpeechEnvelope.valid-001')
    value['text'] = 'x' * 601
    assert any('maxLength' in e for e in c.validate('SpeechEnvelope', value))
    value = c.load_fixture('CameraObservation.valid-001')
    value['transform']['rect']['w'] = 0
    assert any('exclusiveMinimum' in e for e in c.validate('CameraObservation', value))
    assert c.validate('Event', {'summary': 'x' * 262145}) == ['$: payload exceeds 262144 bytes']


def test_utc_offset_and_integral_json_numbers_are_valid():
    value = c.load_fixture('Event.valid-001')
    value['observed_at'] = '2026-12-18T18:00:00.123+00:00'
    value['revision'] = 1.0
    assert c.validate('Event', value) == []
    value['schema'] = True
    assert c.validate('Event', value)


def test_error_output_does_not_echo_private_values():
    value = c.load_fixture('Error.valid-001')
    value['error']['code'] = 'synthetic-private-value'
    value['synthetic-private-key'] = 'synthetic-private-value'
    errors = c.validate('Error', value)
    assert errors
    assert 'synthetic-private' not in '\n'.join(errors)


def test_non_json_and_fixture_paths_are_rejected():
    assert c.validate('Event', {'x': float('nan')})
    assert c.validate('Event', {'x': object()})
    assert c.validate('../../escape', {})
    for name in ('../Event.valid-001', '/tmp/test', 'x/y', '..'):
        with pytest.raises(ValueError):
            c.load_fixture(name)


def test_example_has_all_spec_keys_and_decision_overrides():
    config = json.loads((ROOT / 'wall/config/usefulness.example.json').read_text())
    spec = (ROOT / 'wall/BUILDSPEC-mira-useful.md').read_text()
    section = spec.split('### 0.2 Ownership and services')[1].split('### 0.3')[0]
    for line in section.splitlines():
        match = re.match(r'- `([^`]+)`: (.*)', line)
        if not match:
            continue
        name, rest = match.groups()
        node = config
        for part in name.split('.'):
            node = node[part]
        for token in re.findall(r'`([^`]+)`', rest):
            key = token.split('=')[0]
            assert key in node, (name, key)
    attention = config['attention']
    assert (attention['night_start'], attention['night_end'], attention['timezone']) == ('22:00', '07:00', 'America/New_York')
    assert all(attention[k] is True for k in ('speak_during_focus', 'speak_during_music', 'duck_music'))
    assert config['memory']['confirm_policy'] == 'only_when_unclear'
    assert config['memory']['forget_always'] is True
    vision = config['vision']
    assert vision['unsolicited_enabled'] is True
    assert vision['unsolicited_uploads_per_hour'] == 6
    assert vision['indicator_required'] is True
    assert vision['store_frames'] is False and vision['guest_allowed'] is False
    for node, key in [(attention, 'enabled'), (attention, 'speech_enabled'), (config['memory'], 'writes_enabled'),
                      (vision, 'enabled'), (vision, 'cloud_enabled'), (vision, 'local_enabled'),
                      (vision, 'watch_enabled'), (config['agent_view'], 'enabled'), (config['tts']['streaming'], 'enabled')]:
        assert node[key] is False
    tts = config['tts']['streaming']
    assert (tts['remote_provider'], tts['voice_id'], tts['fallback'], tts['remote_url']) == ('chatterbox-nano-fp32', 'marius', 'pocket', None)
    assert config['agent_view']['base_url'] == 'http://127.0.0.1:3456'
