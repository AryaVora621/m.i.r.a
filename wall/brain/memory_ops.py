"""Explicit memory commands. No ambient capture and no model-selected filesystem paths."""
import re
import threading
import uuid

from notes import FactStore
from receipts import ActionAdapter
from tasks import Conflict, digest, utc


class MemoryCoordinator:
    """A trusted optional writer exposes save(fact), read(fact_id), delete(fact, revision).

    Without a writer, owned facts live in notes.FactStore, not in arbitrary vault files.
    invalidate() must recycle warm model sessions AND rebuild task/context summaries.
    """
    def __init__(self, receipts, *, notes_index=None, writer=None, invalidate=None,
                 writes_enabled=True, scopes=('personal',)):
        # The notes index hides files by vault-relative path, so a vault writer must say which path a fact lives at;
        # without that, a forgotten fact written to the vault would stay retrievable.
        if writer is not None and not callable(getattr(writer, 'note_rel', None)):
            raise ValueError('memory writer must provide note_rel(fact)')
        self.receipts, self.writer, self.index = receipts, writer, notes_index
        self.facts = FactStore(receipts.store)
        self.invalidate = invalidate or (lambda: None)
        self.writes_enabled, self.scopes = writes_enabled, frozenset(scopes)
        self.guest = False
        self.lock = threading.RLock()
        self.last_fact = None
        receipts.adapters['remember'] = ActionAdapter(
            self._save, self._read_saved, lambda payload: payload['requires_confirmation'])
        receipts.adapters['forget'] = ActionAdapter(self._delete, self._read_deleted, False)
        if self.index:
            for fact in self.facts.hidden():
                self.index.invalidate(self._index_key(fact), tombstone=True)

    def _index_key(self, fact):
        return self.writer.note_rel(fact) if self.writer is not None else fact['note_ref']

    def set_guest(self, guest):
        with self.lock:
            self.guest = bool(guest)
            self.last_fact = None
            if self.index:
                self.index.set_guest(guest)
            self.invalidate()

    def retrieve(self, scope):
        with self.lock:
            return [] if self.guest or scope not in self.scopes else self.facts.retrieve(scope)

    def _check(self, scope, *, forgetting=False):
        if self.guest:
            raise PermissionError('privacy_blocked')
        if scope not in self.scopes:
            raise ValueError('unsupported scope')
        if not forgetting and not self.writes_enabled:
            raise PermissionError('memory writes disabled')

    def remember(self, request_id, text, *, scope='personal', source='explicit owner request', clear=True):
        with self.lock:
            self._check(scope)
            if not isinstance(text, str) or not 1 <= len(text.strip()) <= 4000:
                raise ValueError('invalid fact text')
            text = text.strip()
            # Stable IDs permit retry/restart reconciliation without creating another block.
            fact_id = str(uuid.uuid5(uuid.NAMESPACE_URL, 'mira-fact:' + request_id))
            payload = dict(fact_id=fact_id, scope=scope, text=text, source=source,
                           note_ref='memory:' + fact_id, revision=1, content_hash=digest(text),
                           requires_confirmation=not clear)
            receipt = self.receipts.prepare(request_id, 'remember', scope, payload)
            if not clear:
                return dict(state=receipt['state'], receipt=receipt, preview=text, target_ref=scope)
            return self.receipts.execute(receipt['receipt_id'])

    def confirm(self, receipt_id, confirmation_id, payload_hash):
        with self.lock:
            if self.guest:
                raise PermissionError('privacy_blocked')
            r = self.receipts.get(receipt_id)
            if not r or r['action_kind'] not in ('remember', 'forget'):
                raise ValueError('not a memory operation')
            self._check(r['target_id'] if r['action_kind'] == 'remember' else
                        self.facts.get(r['target_id'], include_hidden=True)['scope'],
                        forgetting=r['action_kind'] == 'forget')
            self.receipts.confirm(receipt_id, confirmation_id, payload_hash)
            return self.receipts.execute(receipt_id)

    def forget(self, request_id, fact_id=None, *, scope='personal', expected_revision=None):
        with self.lock:
            self._check(scope, forgetting=True)
            fact_id = fact_id or self.last_fact
            if not fact_id:
                self.invalidate()
                return {'state': 'cancelled', 'scope': 'conversation',
                        'summary': 'Conversation context cleared. Saved facts were not changed.'}
            fact = self.facts.get(fact_id, include_hidden=True)
            if not fact or fact['scope'] != scope:
                raise ValueError('fact not in selected scope')
            revision = fact['revision'] if expected_revision is None else expected_revision
            if revision != fact['revision']:
                raise Conflict('stale_revision')
            payload = dict(fact_id=fact_id, scope=scope, revision=revision, note_ref=fact['note_ref'])
            r = self.receipts.prepare(request_id, 'forget', fact_id, payload, target_revision=revision)
            # Privacy takes effect even if the durable writer is offline.
            self.facts.tombstone(fact_id)
            if self.index:
                self.index.invalidate(self._index_key(fact), tombstone=True)
            self.invalidate()
            self.last_fact = None
            return self.receipts.execute(r['receipt_id'])

    def handle(self, text, request_id, *, scope='personal', selected_text=None, selected_fact_id=None):
        """Narrow explicit voice parser; unrelated utterances return None."""
        value = text.strip().rstrip('.!?')
        if value.lower() in ('forget that', 'forget this conversation'):
            if value.lower() == 'forget this conversation':
                with self.lock:
                    self.last_fact = None
                    self.invalidate()
                return {'state': 'cancelled', 'scope': 'conversation'}
            return self.forget(request_id, selected_fact_id, scope=scope)
        match = re.fullmatch(r'remember\s+(.+)', value, re.I)
        if not match:
            return None
        fact = match[1]
        unclear = fact.lower() in ('this', 'that', 'it') or fact.lower().startswith(('this for ', 'that for '))
        return self.remember(request_id, selected_text or fact if unclear else fact,
                             scope=scope, clear=not unclear)

    def _save(self, receipt, payload):
        with self.lock:
            self._check(payload['scope'])
            fact = dict(payload, saved_at=utc(self.receipts.clock()))
            existing = self.facts.get(fact['fact_id'], include_hidden=True)
            if existing is None:
                self.facts.save(fact, hidden=self.writer is not None)
            if self.writer:
                self.writer.save(fact)
            return True

    def _read_saved(self, receipt, payload):
        with self.lock:
            if self.guest:
                return None
            fact = self.writer.read(payload['fact_id']) if self.writer else self.facts.get(payload['fact_id'])
            if not fact or fact.get('text') != payload['text'] or fact.get('scope') != payload['scope']:
                return None
            self.facts.reveal(payload['fact_id'])
            if self.facts.get(payload['fact_id']) is None:
                return None
            self.last_fact = payload['fact_id']
            if self.index:
                self.index.invalidate()
            return self._evidence(receipt, payload, 'Saved fact read back.')

    def _delete(self, receipt, payload):
        with self.lock:
            self._check(payload['scope'], forgetting=True)
            if self.writer:
                self.writer.delete(self.facts.get(payload['fact_id'], include_hidden=True), payload['revision'])
            return True

    def _read_deleted(self, receipt, payload):
        with self.lock:
            if self.guest:
                return None
            fact = self.writer.read(payload['fact_id']) if self.writer else self.facts.get(payload['fact_id'])
            if fact is not None:
                return None
            return self._evidence(receipt, payload,
                                  'Fact excluded locally; source absence verified. Backups and provider logs are outside this scope.')

    @staticmethod
    def _evidence(receipt, payload, summary):
        return dict(kind='readback', source_id=payload['fact_id'], source_revision=str(payload['revision']),
                    summary=summary, receipt_id=receipt['receipt_id'], intent_hash=receipt['intent_hash'])
