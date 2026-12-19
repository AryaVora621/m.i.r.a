"""Deterministic attention controls with selection captured at speech start."""
import re
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from uuid import uuid4


def resolve_quiet_until(value, now=None, timezone='America/New_York'):
    """Choose the next matching local clock time, checking both DST folds."""
    now = time.time() if now is None else now
    local = datetime.fromtimestamp(now, ZoneInfo(timezone))
    hour, minute, meridiem = value
    hours = [hour % 12 + (12 if meridiem == 'pm' else 0)] if meridiem else [hour % 12, hour % 12 + 12]
    candidates = []
    for days in (0, 1):
        day = local.date() + timedelta(days=days)
        for candidate_hour in hours:
            for fold in (0, 1):
                target = datetime(day.year, day.month, day.day, candidate_hour, minute, tzinfo=local.tzinfo, fold=fold)
                stamp = target.timestamp()
                back = datetime.fromtimestamp(stamp, local.tzinfo)
                if back.hour == candidate_hour and back.minute == minute and 60 <= stamp - now <= 86400:
                    candidates.append(stamp)
    if not candidates:
        raise ValueError('No matching quiet deadline')
    target = min(candidates)
    return int(target - now), datetime.fromtimestamp(target, local.tzinfo).strftime('%I:%M %p %Z')

from mirakit.plugin import PluginBase, PluginSpec

LEGACY_CLASSES = ()


def parse_attention(text):
    text = re.sub(r'[?.!,]', '', text.lower()).strip()
    commands = {
        'what needs me': ('list', None), 'dismiss': ('ack', None), 'done': ('ack', None),
        'not now': ('snooze', 1800), 'remind me in ten minutes': ('snooze', 600),
        'snooze for ten minutes': ('snooze', 600), 'quiet for an hour': ('set_quiet', 3600),
        'focus for 45 minutes': ('set_focus', 2700), 'guests are here': ('set_guest', True),
        # Anyone in the room can speak, so voice may raise privacy but never lower it.
        'guest mode off': ('guest_off_refused', None), 'stop that kind of nudge': ('category_mute', None),
        'only show that': ('category_wall_only', None), 'louder nudges': ('volume', 0.1),
        'quieter nudges': ('volume', -0.1), 'make nudges louder': ('volume', 0.1),
        'make nudges quieter': ('volume', -0.1),
    }
    if text in commands:
        return commands[text]
    match = re.fullmatch(r'quiet until (six|seven|eight|nine|ten|eleven|twelve|one|two|three|four|five|\d{1,2})(?::(\d{2}))?(?: (am|pm))?', text)
    if match:
        words = {'one': 1, 'two': 2, 'three': 3, 'four': 4, 'five': 5, 'six': 6,
                 'seven': 7, 'eight': 8, 'nine': 9, 'ten': 10, 'eleven': 11, 'twelve': 12}
        hour = words.get(match[1], int(match[1]) if match[1].isdigit() else 0)
        minute = int(match[2] or 0)
        if 1 <= hour <= 12 and 0 <= minute < 60:
            return 'quiet_until', (hour, minute, match[3])
    match = re.fullmatch(r'(?:snooze|remind me) (?:for|in) (\d+) minutes', text)
    if match and 1 <= int(match[1]) <= 1440:
        return 'snooze', int(match[1]) * 60
    return None


class AttentionIntent:
    name, mark, log_name = 'intent.attention', 'attention', 'attention'
    done_reply = 'Attention request handled.'
    fail_reply = 'Attention controls are unavailable.'
    priority = 110

    def __init__(self, *, control=None, inbox=None, selection=lambda: None, volume=None, quiet_until=None):
        self.control, self.inbox, self.selection, self.volume = control, inbox, selection, volume
        self.quiet_until = quiet_until or resolve_quiet_until
        self._selected = None

    def match(self, text):
        command = parse_attention(text)
        if command:
            selected = self.selection()
            self._selected = dict(selected) if selected else None
        return command

    def handle(self, intent):
        if not intent:
            return None
        op, value = intent
        if op == 'guest_off_refused':
            return 'Guest mode stays on. Turn it off from the wall settings.'
        try:
            if op == 'list':
                if not self.inbox:
                    return 'The attention inbox is unavailable.'
                data = self.inbox()
                if data.get('mode', {}).get('guest') is not False:
                    return f"There are {data.get('count', 0)} items. Private details are hidden."
                items = data.get('items', [])
                return 'Nothing needs your attention.' if not items else ' '.join(str(item['title']) for item in items[:3])
            if op == 'volume':
                return 'Nudge volume updated.' if self.volume and self.volume(value) is True else 'Nudge volume is unavailable.'
            if not self.control:
                return 'Attention controls are unavailable.'
            quiet_receipt = None
            if op == 'quiet_until':
                value, label = self.quiet_until(value)
                op = 'set_quiet'
                quiet_receipt = f'Nudges are quiet until {label}.'
            body = {'request_id': str(uuid4()), 'op': op}
            if op in {'ack', 'snooze', 'category_mute', 'category_wall_only'}:
                selection = self._selected
                if not selection:
                    return 'Which attention item do you mean?'
                if op.startswith('category_'):
                    if not selection.get('kind'):
                        return 'Which kind of nudge do you mean?'
                    body['category'] = selection['kind']
                else:
                    body.update(event_id=selection['event_id'], expected_revision=selection['expected_revision'])
            if op in {'snooze', 'set_focus', 'set_quiet'}:
                body['seconds'] = value
            if op == 'set_guest':
                body['enabled'] = value
            result = self.control(body)
            if not isinstance(result, dict) or 'error' in result:
                return 'That attention change was not confirmed.'
            if quiet_receipt:
                return quiet_receipt
            return {'ack': 'Acknowledged, without changing the source.', 'snooze': 'Attention item snoozed.',
                    'set_quiet': 'Nudges are quiet for an hour.', 'set_focus': 'Focus mode updated.',
                    'set_guest': 'Guest mode updated.', 'category_mute': 'That kind of nudge is muted.',
                    'category_wall_only': 'That kind of nudge is wall only.'}[op]
        except Exception:
            return 'That attention change was not confirmed.'


class IntentAttention(PluginBase):
    def start(self):
        self.intent = AttentionIntent()
        self.ctx.provide('intent', self.intent)


SPEC = PluginSpec(name='intent.attention', kind='intent', version='1', machine='listener',
    summary='Deterministic attention inbox, snooze and mode controls.', provides=('intent',),
    create=lambda ctx, cfg: IntentAttention(ctx, cfg), required=False, default_enabled=False,
    toggle='live', tests=('wall/tests/plugins/test_lp_attention.py',))
