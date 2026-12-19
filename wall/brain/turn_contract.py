"""Brain transport adaptation for the frozen shared context schema."""
import sys
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[2]
for directory in (ROOT / 'wall', ROOT):
    if str(directory) not in sys.path:
        sys.path.insert(0, str(directory))
from shared.usefulness.v1.contract import validate


def context_errors(context):
    # Guest and privacy_generation are transport privacy extensions the listener adds to every turn, not stored
    # Context fields; rejecting them as unknown keys made every voice turn fail (2026-12-19).
    if not isinstance(context, dict):
        return ['context must be an object']
    core = dict(context)
    guest = core.pop('guest', False)
    generation = core.pop('privacy_generation', None)
    errors = ['guest must be boolean'] if type(guest) is not bool else []
    if generation is not None and (type(generation) is not int or generation < 0):
        errors.append('privacy_generation must be a non-negative integer or null')
    return errors + validate('Context', core)


def error_envelope(code='malformed', message='Invalid turn context', request_id=None):
    return {'schema': 1, 'request_id': request_id or str(uuid4()),
            'error': {'code': code, 'message': message, 'retryable': False}}


def result_payload(context, text, *, status='complete', task_id=None, receipts=()):
    result = dict(schema=1, request_id=context['request_id'], result_id=str(uuid4()),
                  task_id=task_id, status=status, spoken_summary=text[:600],
                  display={'title': 'Mira', 'blocks': [{'type': 'paragraph', 'text': text[:12000]}],
                           'references': []}, receipt_ids=[r['receipt_id'] for r in receipts])
    errors = validate('Result', result)
    if errors:
        raise ValueError('invalid result contract')
    return result
