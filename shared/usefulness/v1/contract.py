"""Small, fail-closed validator for this package's JSON Schema subset.

This is not a general JSON Schema implementation. Unsupported schema keywords
are configuration errors, never silently ignored. Payload errors contain paths
and rule names, not private values. No network or third-party dependencies.
"""
from __future__ import annotations

import base64
import binascii
from datetime import datetime
from functools import lru_cache
import json
import math
from pathlib import Path
import re
from typing import Any
from uuid import UUID

SCHEMA_VERSION = 1
KINDS = ('Event', 'Context', 'Receipt', 'Result', 'CameraObservation', 'SpeechEnvelope', 'Error')
SUPPORTED_KEYWORDS = frozenset({
    '$schema', 'title', 'description', 'type', 'const', 'enum', 'properties',
    'required', 'additionalProperties', 'items', 'maxItems', 'minLength',
    'maxLength', 'minimum', 'maximum', 'exclusiveMinimum', 'pattern', 'format',
    'oneOf', 'anyOf',
})
_ROOT = Path(__file__).resolve().parent
_TYPES = {'object', 'array', 'string', 'integer', 'number', 'boolean', 'null'}


def check_schema(schema: dict, path: str = '$') -> list[str]:
    """Return unsupported/malformed schema rule errors, recursively."""
    if not isinstance(schema, dict):
        return [f'{path}: schema must be an object']
    errors = [f'{path}: unsupported keyword {k}' for k in schema if k not in SUPPORTED_KEYWORDS]
    if 'type' in schema and schema['type'] not in _TYPES:
        errors.append(f'{path}: unsupported type')
    if 'format' in schema and schema['format'] not in ('uuid', 'date-time'):
        errors.append(f'{path}: unsupported format')
    if 'additionalProperties' in schema and schema['additionalProperties'] is not False:
        errors.append(f'{path}: only additionalProperties false is supported')
    if '$schema' in schema and schema['$schema'] != 'https://json-schema.org/draft/2020-12/schema':
        errors.append(f'{path}: unsupported dialect')
    for key, child in schema.get('properties', {}).items():
        errors.extend(check_schema(child, f'{path}.properties.{key}'))
    if 'items' in schema:
        errors.extend(check_schema(schema['items'], f'{path}.items'))
    for keyword in ('oneOf', 'anyOf'):
        for index, child in enumerate(schema.get(keyword, [])):
            errors.extend(check_schema(child, f'{path}.{keyword}[{index}]'))
    return errors


@lru_cache(maxsize=len(KINDS))
def _schema(kind: str) -> dict:
    schema = json.loads((_ROOT / f'{kind}.schema.json').read_text(encoding='utf-8'))
    errors = check_schema(schema)
    if errors:
        raise ValueError('; '.join(errors))
    return schema


def load_fixture(name: str) -> Any:
    """Read a named packaged fixture, with or without .json; no paths allowed."""
    if not isinstance(name, str) or not re.fullmatch(r'[A-Za-z][A-Za-z0-9_.-]*', name) or '..' in name:
        raise ValueError('fixture name must be a simple filename')
    filename = name if name.endswith('.json') else name + '.json'
    return json.loads((_ROOT / 'fixtures' / filename).read_text(encoding='utf-8'))


def _is_type(value: Any, kind: str) -> bool:
    if kind == 'number':
        return type(value) in (int, float) and (type(value) is int or math.isfinite(value))
    if kind == 'integer':
        return _is_type(value, 'number') and (type(value) is int or value.is_integer())
    return {'object': type(value) is dict, 'array': type(value) is list,
            'string': type(value) is str, 'boolean': type(value) is bool,
            'null': value is None}.get(kind, False)


def _equal(a: Any, b: Any) -> bool:
    if type(a) is bool or type(b) is bool:
        return type(a) is type(b) and a == b
    return a == b


def _format(value: str, kind: str) -> bool:
    try:
        if kind == 'uuid':
            UUID(value)
        else:
            # The accompanying schema pattern limits timestamps to UTC.
            datetime.fromisoformat(value.replace('Z', '+00:00'))
        return True
    except (ValueError, OverflowError):
        return False


def _walk(schema: dict, value: Any, path: str) -> list[str]:
    errors = []
    for keyword in ('oneOf', 'anyOf'):
        if keyword in schema:
            branches = [_walk(child, value, path) for child in schema[keyword]]
            matches = sum(not result for result in branches)
            if (keyword == 'oneOf' and matches != 1) or (keyword == 'anyOf' and matches == 0):
                errors.append(f'{path}: {keyword} no unique matching shape' if keyword == 'oneOf' else f'{path}: anyOf no matching shape')
                errors.extend(min(branches, key=len))
    if 'type' in schema and not _is_type(value, schema['type']):
        return errors + [f'{path}: type must be {schema["type"]}']
    if 'const' in schema and not _equal(value, schema['const']):
        errors.append(f'{path}: const mismatch')
    if 'enum' in schema and not any(_equal(value, item) for item in schema['enum']):
        errors.append(f'{path}: enum unknown value')
    if type(value) is dict:
        properties = schema.get('properties', {})
        for key in schema.get('required', []):
            if key not in value:
                errors.append(f'{path}.{key}: required')
        if schema.get('additionalProperties') is False and any(key not in properties for key in value):
            errors.append(f'{path}: additionalProperties unknown key')
        for key, child in properties.items():
            if key in value:
                errors.extend(_walk(child, value[key], f'{path}.{key}'))
    if type(value) is list:
        if 'maxItems' in schema and len(value) > schema['maxItems']:
            errors.append(f'{path}: maxItems exceeded')
        if 'items' in schema:
            for index, item in enumerate(value):
                errors.extend(_walk(schema['items'], item, f'{path}[{index}]'))
    if type(value) is str:
        for keyword, invalid in (('minLength', len(value) < schema.get('minLength', 0)),
                                 ('maxLength', len(value) > schema.get('maxLength', math.inf))):
            if invalid:
                errors.append(f'{path}: {keyword} exceeded')
        if 'pattern' in schema and re.search(schema['pattern'], value) is None:
            errors.append(f'{path}: pattern mismatch')
        if 'format' in schema and not _format(value, schema['format']):
            errors.append(f'{path}: format invalid {schema["format"]}')
    if _is_type(value, 'number'):
        for keyword, invalid in (('minimum', value < schema.get('minimum', -math.inf)),
                                 ('maximum', value > schema.get('maximum', math.inf)),
                                 ('exclusiveMinimum', value <= schema.get('exclusiveMinimum', -math.inf))):
            if invalid:
                errors.append(f'{path}: {keyword} exceeded')
    return errors


def _text_size(value: Any) -> int:
    if isinstance(value, str):
        return len(value)
    if isinstance(value, list):
        return sum(_text_size(item) for item in value)
    if isinstance(value, dict):
        return sum(_text_size(item) for key, item in value.items() if key in ('text', 'items'))
    return 0


def _bounds(kind: str, obj: dict, size: int) -> list[str]:
    """Cross-field and encoded-size rules beyond the JSON Schema vocabulary."""
    errors = []
    if kind == 'Event' and size > 16384:
        errors.append('$: body exceeds 16384 bytes')
    if kind == 'Context' and sum(len(f['text']) for f in obj['facts']) > 6000:
        errors.append('$.facts: aggregate text exceeds 6000 characters')
    if kind == 'Result' and _text_size(obj['display']['blocks']) > 12000:
        errors.append('$.display.blocks: aggregate text exceeds 12000 characters')
    if kind == 'CameraObservation':
        rects = [obj['transform']['rect']] + [item['rect'] for item in obj['markings'] + obj['objects']]
        if any(r['x'] + r['w'] > 1 or r['y'] + r['h'] > 1 for r in rects):
            errors.append('$: rect extends outside original photo')
    if kind == 'SpeechEnvelope':
        if size > 65536:
            errors.append('$: speech record exceeds 65536 bytes')
        if obj.get('type') == 'audio':
            try:
                pcm = base64.b64decode(obj['pcm_b64'], validate=True)
                if len(pcm) != obj['samples'] * 2:
                    errors.append('$.pcm_b64: decoded length must equal samples * 2')
            except (ValueError, binascii.Error):
                errors.append('$.pcm_b64: invalid base64')
    return errors


def validate(kind: str, obj: Any) -> list[str]:
    """Validate a v1 payload; [] means structurally valid, not authorized/fresh.

    Kind is a case-sensitive schema title. Mutating producer payloads must carry
    request_id. Stream order, authorization, idempotency, freshness and readback
    remain service responsibilities. Never log the supplied object on failure.
    """
    if kind not in KINDS:
        return ['$: unknown contract kind']
    try:
        encoded = json.dumps(obj, ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode('utf-8')
    except (TypeError, ValueError, OverflowError, UnicodeError, RecursionError):
        return ['$: value is not finite JSON']
    if len(encoded) > 262144:
        return ['$: payload exceeds 262144 bytes']
    try:
        errors = _walk(_schema(kind), obj, '$')
        if not errors:
            errors.extend(_bounds(kind, obj, len(encoded)))
        return errors
    except RecursionError:
        return ['$: payload nesting too deep']
