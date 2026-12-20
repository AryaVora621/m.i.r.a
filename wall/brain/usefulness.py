"""Opt-in brain orchestration. All authority comes from trusted turn provenance."""
import asyncio
import json
import os
import re
import threading
import time
import uuid
from datetime import datetime, timezone

from common import ConfigError
from feed_context import FeedContext
from memory_ops import MemoryCoordinator
from receipts import ActionAdapter, ReceiptStore, receipt_summary
from tasks import TaskStore
from turn_contract import result_payload, validate

# Speech-to-text writes "what's", "whats" or "what is"; a look costs a cloud call and shows the indicator, so the
# objects are named (desk, print) instead of matching any "what's on my ..." (calendar, list) or "look at my ...".
_IS = r"(?:'s|\u2019s|s| is)"
VISION_REQUEST = re.compile(
    r"\b(?:what am i holding|what" + _IS + r" (?:this )?in my hands?"
    r"|check (?:the|my) print|how" + _IS + r" (?:the|my) print(?: looking)?|how does (?:the|my) print look"
    r"|look at (?:this|that|it|(?:my|the) (?:desk|print|table|bench|board))|take a look|have a look"
    r"|what (?:do|can) you see|(?:can|do) you see (?:this|that|it|me|my desk|the desk|anything|what)"
    r"|what" + _IS + r" (?:on|sitting on) (?:my|the) (?:desk|table|bench|workbench|work mat|mat)"
    r"|what" + _IS + r" in front of (?:me|you|the camera)|describe (?:my|the) desk|describe what you see)\b")


def is_vision_request(word):
    return bool(VISION_REQUEST.search(word))


class Usefulness:
    def __init__(self, engine):
        self.engine = engine
        path = engine.cfg.get('usefulness_config_file')
        self.config = {}
        if path:
            try:
                with open(os.path.expanduser(path), encoding='utf-8') as stream:
                    self.config = json.load(stream)
                for section, flags in {'memory': ('writes_enabled',), 'vision': ('enabled', 'cloud_enabled'),
                                       'agent_view': ('enabled',)}.items():
                    values = self.config.get(section, {})
                    if not isinstance(values, dict) or any(type(values.get(k, False)) is not bool for k in flags):
                        raise ValueError('invalid switches')
            except (OSError, ValueError, TypeError, AttributeError) as exc:
                raise ConfigError('cannot load usefulness configuration') from exc
        self.enabled = any(self.config.get(section, {}).get(flag, False) for section, flag in
                           (('memory', 'writes_enabled'), ('vision', 'enabled'), ('agent_view', 'enabled')))
        self.lock = threading.RLock()
        self.local = threading.local()
        self.store = self.receipts = self.memory = None
        self.vision = self.agent_view = None
        self.loop = None
        self.thread = None
        self.epoch = 0
        self.guest = False
        self.feed = FeedContext(retrieval_max_chars=self.config.get('memory', {}).get('retrieval_max_chars', 6000))
        self.indicator_ready = lambda state, generation: None
        self.presentation_ready = lambda: False
        self.listener_idle = lambda: False
        self.last_facts = {}

    def stores(self):
        if self.store is None:
            memory = self.config.get('memory', {})
            self.store = TaskStore(os.path.join(self.engine.cfg['state_dir'], 'tasks.sqlite3'),
                                   retention_days=memory.get('task_retention_days', 30))
            self.receipts = ReceiptStore(self.store, retention_days=memory.get('receipt_retention_days', 30))
            self.memory = MemoryCoordinator(self.receipts, notes_index=self.engine.notes,
                invalidate=self.invalidate, writes_enabled=memory.get('writes_enabled', False))
            self.receipts.adapters['session_reply'] = ActionAdapter(
                lambda receipt, payload: self.engine.relay_fn(payload['target'], payload['text']),
                lambda receipt, payload: None, True, self.valid_target)

    def valid_target(self, data):
        target = data['payload']['target']
        if self.engine.sessions is None:
            return False
        current = self.engine.sessions._fetch()
        return bool(current.ok and any(not row.get('_stale') and
            row.get('session_id') == target.get('session_id') and
            row.get('_host') == target.get('host') and
            (row.get('bridge_session_id') or '') == target.get('bridge_session_id', '') and
            row.get('pending_question') == data['payload'].get('question')
            for row in current.sessions))

    def prepare_relay(self, conv, target, text):
        context = getattr(self.local, 'context', None)
        if context is None or not self.enabled:
            return None
        if self.local.source != 'voice' or context.get('guest'):
            return False
        self.stores()
        current = self.engine.sessions._fetch() if self.engine.sessions else None
        rows = current.sessions if current and current.ok else []
        selected = next((row for row in rows if not row.get('_stale') and
                         row.get('session_id') == target.get('session_id') and
                         row.get('_host') == target.get('host')), None)
        if selected is None:
            return False
        request_id = str(uuid.uuid5(uuid.UUID(context['request_id']), 'session-reply'))
        task = self.store.create(str(uuid.uuid5(uuid.UUID(request_id), 'task')), 'Session reply')
        receipt = self.receipts.prepare(request_id, 'session_reply', target['session_id'],
            {'target': target, 'text': text, 'question': selected.get('pending_question')},
            task_id=task['task_id'], confirmation_ttl_s=60)
        self.local.receipts.append(receipt)
        self.local.task = task
        return receipt

    def confirm_relay(self, pending, conv, said, t0, emit, rec):
        context = getattr(self.local, 'context', None)
        if context is None or self.local.source != 'voice' or context.get('guest'):
            return self.engine._say('Send confirmation requires an owner voice turn.', t0, emit, rec, [])
        receipt = pending['receipt']
        self.receipts.confirm(receipt['receipt_id'], receipt['confirmation_id'], receipt['intent_hash'])
        receipt = self.receipts.execute(receipt['receipt_id'])
        self.local.receipts.append(receipt)
        self.local.status = 'complete' if receipt['state'] == 'verified' else 'partial'
        self.engine._say(receipt_summary(receipt), t0, emit, rec, [])

    def invalidate(self):
        self.epoch += 1
        self.last_facts.clear()
        with self.engine.convs_lock:
            for conv in self.engine.convs.values():
                conv.history, conv.pending, conv.last_note = [], None, None
        pool = self.engine.pool
        if hasattr(pool, 'bound'):
            with pool.lock:
                old = list(pool.bound.values())
            for proc in old:
                pool.discard(proc)

    def close(self):
        if self.loop:
            self.loop.call_soon_threadsafe(self.loop.stop)
            self.thread.join(timeout=5)
            self.loop.close()
        if self.agent_view:
            self.agent_view.client.close()
        if self.store:
            self.store.close()

    def await_result(self, coro):
        if self.loop is None:
            self.loop = asyncio.new_event_loop()
            self.thread = threading.Thread(target=self.loop.run_forever, daemon=True, name='brain-agent-view')
            self.thread.start()
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result()

    def extra_context(self, context):
        if context.get('guest'):
            return ''
        limit = min(6000, self.config.get('memory', {}).get('retrieval_max_chars', 6000))
        parts = [self.feed.render()]
        parts.extend(f['text'] for f in context['facts'])
        if self.memory:
            parts.extend(f['text'] for f in self.memory.retrieve('personal'))
        return '\n'.join(p for p in parts if p)[:limit]

    def run(self, text, conv_id, emit, cancelled, context, source):
        # Serialize privacy transitions with new-protocol turns. Legacy turns are
        # unchanged; guest context uses an isolated model identity and no retrieval.
        with self.lock:
            if context.get('guest', False) != self.guest:
                self.guest = context.get('guest', False)
                self.invalidate()
                self.feed.set_guest(self.guest)
                if self.memory:
                    self.memory.set_guest(self.guest)
            self.local.context = context
            self.local.source = source
            self.local.receipts = []
            self.local.task = None
            self.local.status = 'complete'
            def wrapped(event, data):
                if cancelled():
                    from engine import ClientGone
                    raise ClientGone()
                if event == 'done':
                    for receipt in self.local.receipts:
                        if validate('Receipt', receipt):
                            raise ValueError('invalid receipt contract')
                        emit('receipt', dict(receipt, turn_id=context['turn_id'], generation=context['generation']))
                    if self.local.task:
                        emit('task_status', dict(schema=1, task=self.local.task, turn_id=context['turn_id'],
                                                 generation=context['generation']))
                    result = result_payload(context, data['text'], status=self.local.status,
                        task_id=self.local.task['task_id'] if self.local.task else context['task_id'],
                        receipts=self.local.receipts)
                    emit('result', dict(result, turn_id=context['turn_id'], generation=context['generation']))
                emit(event, dict(data, turn_id=context['turn_id'], generation=context['generation']))
            try:
                if datetime.fromisoformat(context['expires_at'].replace('Z', '+00:00')) <= datetime.now(timezone.utc):
                    emit('error', {'code': 'stale_context', 'message': 'Select the item again',
                                   'turn_id': context['turn_id'], 'generation': context['generation']})
                    return
                cid = context['conversation_id'] + ('.guest' if self.guest else '.owner')
                self.engine._run_turn_legacy(text, cid, wrapped, cancelled)
                if self.guest:
                    self.invalidate()
            finally:
                self.local.context = None

    def dispatch(self, text, conv, t0, emit, cancelled, rec):
        context = getattr(self.local, 'context', None)
        if context is None:
            return False
        word = text.strip().lower().rstrip('.!?')
        guest = context.get('guest', False)
        owner = self.local.source == 'voice' and not guest
        request_id = context['request_id']
        memory_command = word.startswith('remember ') or word in ('forget that', 'forget this conversation')
        vision_command = is_vision_request(word)
        agent_command = 'agent view' in word or word == 'show that again' or ('cad' in word and ('rotate' in word or 'highlight' in word))
        def say(reply, status='complete'):
            self.local.status = status
            rec['route'] = 'usefulness'
            self.engine._say(reply, t0, emit, rec, [])
            return True
        if guest and (memory_command or vision_command or agent_command):
            return say('That capability is unavailable in guest mode.', 'failed')
        if memory_command and (self.enabled or word in ('forget that', 'forget this conversation')):
            if not owner:
                return say('Memory changes require an owner voice request.', 'failed')
            self.stores()
            selected = context.get('selected') or {}
            fact_id = selected.get('id') if selected.get('kind') == 'saved_fact' else self.last_facts.get(conv.id)
            self.memory.last_fact = fact_id
            if word.startswith('remember ') and not self.memory.writes_enabled:
                return False
            result = self.memory.handle(text, request_id, selected_fact_id=fact_id,
                                        selected_text=context['facts'][-1]['text'] if context['facts'] else None)
            receipt = result.get('receipt', result)
            if 'receipt_id' in receipt:
                self.local.receipts.append(receipt)
                if receipt['state'] == 'prepared':
                    conv.pending = {'memory_receipt': receipt, 'expires': time.time() + 60}
                if self.memory.last_fact:
                    self.last_facts[conv.id] = self.memory.last_fact
                return say(receipt_summary(receipt), 'complete' if receipt['state'] == 'verified' else 'partial')
            return say('Conversation context cleared. Saved facts were not changed.')
        if conv.pending and 'memory_receipt' in conv.pending:
            pending = conv.pending
            conv.pending = None
            if owner and word in ('confirm', 'yes', 'remember it') and time.time() <= pending['expires']:
                r = pending['memory_receipt']
                r = self.memory.confirm(r['receipt_id'], r['confirmation_id'], r['intent_hash'])
                self.local.receipts.append(r)
                return say(receipt_summary(r))
        if vision_command and self.config.get('vision', {}).get('enabled', False):
            if not self.config['vision'].get('cloud_enabled', False):
                return say('Cloud vision is disabled. Please read the marking aloud.', 'failed')
            if self.vision is None:
                from vision_client import BrokerHTTP, VisionClient
                self.vision = VisionClient(BrokerHTTP(self.engine.cfg.get('camera_token_file', '')),
                                           lambda state, generation: self.indicator_ready(state, generation))
            try:
                class Cancel:
                    def is_set(self):
                        return cancelled()
                # A look takes about 5-9 s (two wall acknowledgements, capture, Haiku). The listener hands a turn to
                # Hermes if no words arrive within brain.fast.first_wait_s (6 s), so say something first; the
                # listener's sentence splitter speaks the observation after it.
                emit('delta', {'text': 'Let me look. '})
                observation = self.vision.observe(text, turn_id=context['turn_id'], generation=context['generation'],
                    privacy_generation=context.get('privacy_generation'),
                    requested=owner, cancel=Cancel())
                return say(observation.get('text') or 'The markings are unclear. Please provide a closeup.')
            except Exception:
                return say('Vision is unavailable. Please read the marking aloud.', 'failed')
        if agent_command and self.config.get('agent_view', {}).get('enabled', False):
            if self.agent_view is None:
                from agent_view_client import AgentViewClient, Config
                from agent_view_tasks import AgentViewTasks
                values = dict(self.config['agent_view'])
                values.update(token_file=self.engine.cfg.get('agent_view_token_file', ''),
                              journal_path=os.path.join(self.engine.cfg['state_dir'], 'agent-view.sqlite3'))
                self.agent_view = AgentViewTasks(AgentViewClient(Config(**values)))
            self.stores()
            task = self.store.create(request_id, 'Agent View request')
            updates = []
            def dispatch(receipt, payload):
                update = self.await_result(self.agent_view.request(payload['text'], request_id=request_id,
                    explicit_owner=owner, listener_idle=self.listener_idle(), presentation_ready=self.presentation_ready()))
                updates.append(update)
                if update.receipt.get('status') == 'unknown':
                    raise TimeoutError('unknown Agent View outcome')
                return update.receipt.get('status') == 'accepted'
            kind = ('agent_view_stop' if word in ('stop agent view', 'close agent view', 'pause agent view') else
                    'agent_view_resume' if word in ('show that again', 'resume agent view') else 'agent_view_start')
            self.receipts.adapters[kind] = ActionAdapter(dispatch, lambda receipt, payload: None, False)
            receipt = self.receipts.prepare(request_id, kind, 'agent-view', {'text': text, 'source': self.local.source},
                                            task_id=task['task_id'])
            receipt = self.receipts.execute(receipt['receipt_id'])
            self.local.receipts.append(receipt)
            if not updates:
                self.local.task = task
                return say(receipt_summary(receipt), 'partial')
            update = updates[0]
            status = {'viewing': 'running', 'offline': 'failed', 'unsupported': 'failed',
                      'cancelled': 'cancelled'}.get(update.state, 'waiting_owner')
            self.local.task = self.store.update(task['task_id'], str(uuid.uuid5(uuid.UUID(request_id), 'status')),
                                               task['revision'], status=status, next_step=update.speech)
            return say(update.speech, 'failed' if status == 'failed' else 'partial')
        return False
