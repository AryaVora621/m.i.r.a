"""Durable single-dispatch receipts. Transport acceptance is not delivery."""
import json
import time
import uuid
from dataclasses import dataclass

from tasks import Conflict, TaskStore, canonical, digest, identifier, utc

KINDS = {'session_reply', 'music', 'printer', 'account', 'send', 'delete', 'purchase', 'share',
         'wall', 'research', 'remember', 'forget', 'agent_view_start', 'agent_view_continue',
         'agent_view_stop', 'agent_view_resume'}


@dataclass(frozen=True)
class ActionAdapter:
    """Trusted registration, never populated from model output.

    dispatch(receipt, payload) returns True for handoff, False for definite rejection.
    readback(receipt, payload) returns correlated evidence or None, never resends.
    validate_target(payload) rechecks target revision before dispatch.
    """
    dispatch: object
    readback: object
    requires_confirmation: bool = True
    validate_target: object = None


class ReceiptStore:
    def __init__(self, path, *, adapters=None, retention_days=30, clock=time.time):
        self.store = path if isinstance(path, TaskStore) else TaskStore(path, retention_days, clock)
        self.clock, self.retention_days = clock, retention_days
        if retention_days < 7:
            raise ValueError('retention must cover retry window')
        self.adapters = dict(adapters or {})
        with self.store.transaction() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS receipts (
                receipt_id TEXT PRIMARY KEY, request_id TEXT UNIQUE NOT NULL,
                intent TEXT NOT NULL, body TEXT NOT NULL, payload TEXT NOT NULL,
                expires REAL NOT NULL, updated REAL NOT NULL)''')

    def close(self):
        self.store.close()

    def get(self, receipt_id):
        with self.store.lock:
            row = self.store.db.execute('SELECT body FROM receipts WHERE receipt_id=?', (receipt_id,)).fetchone()
            return json.loads(row[0]) if row else None

    def _save(self, db, receipt):
        db.execute('UPDATE receipts SET body=?,updated=? WHERE receipt_id=?',
                   (canonical(receipt), self.clock(), receipt['receipt_id']))

    def prepare(self, request_id, action_kind, target_id, payload, *, task_id=None,
                target_revision=None, confirmation_ttl_s=120):
        identifier(request_id)
        if task_id is not None:
            identifier(task_id)
        if action_kind not in KINDS or action_kind not in self.adapters:
            raise ValueError('unsupported')
        if not isinstance(target_id, str) or not 1 <= len(target_id) <= 128:
            raise ValueError('invalid target')
        if not isinstance(payload, dict) or len(canonical(payload)) > 16000:
            raise ValueError('oversized or malformed payload')
        if not 0 < confirmation_ttl_s <= 600:
            raise ValueError('invalid confirmation ttl')
        intent = digest(dict(kind=action_kind, target=target_id, task=task_id,
                             revision=target_revision, payload=payload))
        with self.store.transaction() as db:
            old = db.execute('SELECT * FROM receipts WHERE request_id=?', (request_id,)).fetchone()
            if old:
                if old['intent'] != intent:
                    raise Conflict('idempotency_conflict')
                return json.loads(old['body'])
            policy = self.adapters[action_kind].requires_confirmation
            confirmed = not (policy(payload) if callable(policy) else policy)
            receipt = dict(schema=1, receipt_id=str(uuid.uuid4()), task_id=task_id, request_id=request_id,
                           action_kind=action_kind, target_id=target_id, state='confirmed' if confirmed else 'prepared',
                           intent_hash=intent, confirmation_id=None if confirmed else str(uuid.uuid4()),
                           submitted_at=None, verified_at=None, evidence=None, error_code=None)
            db.execute('INSERT INTO receipts VALUES (?,?,?,?,?,?,?)',
                       (receipt['receipt_id'], request_id, intent, canonical(receipt),
                        canonical(dict(payload=payload, target_revision=target_revision)),
                        self.clock() + confirmation_ttl_s, self.clock()))
            return receipt

    def confirm(self, receipt_id, confirmation_id, payload_hash):
        with self.store.transaction() as db:
            row = db.execute('SELECT * FROM receipts WHERE receipt_id=?', (receipt_id,)).fetchone()
            if not row:
                raise KeyError(receipt_id)
            r = json.loads(row['body'])
            if r['confirmation_id'] != confirmation_id or r['intent_hash'] != payload_hash:
                raise Conflict('confirmation_mismatch')
            if r['state'] != 'prepared':
                return r
            if self.clock() > row['expires'] or self.clock() < row['expires'] - 600:
                raise Conflict('expired')
            r['state'] = 'confirmed'
            self._save(db, r)
            return r

    def execute(self, receipt_id):
        # Commit the claim BEFORE calling the provider. A crash on either side of
        # dispatch leaves submitted, which can only be read back, never resent.
        with self.store.transaction() as db:
            row = db.execute('SELECT * FROM receipts WHERE receipt_id=?', (receipt_id,)).fetchone()
            if not row:
                raise KeyError(receipt_id)
            r, data = json.loads(row['body']), json.loads(row['payload'])
            if r['state'] != 'confirmed':
                return r
            adapter = self.adapters[r['action_kind']]
            if adapter.validate_target and not adapter.validate_target(data):
                r.update(state='failed', error_code='stale_revision')
                self._save(db, r)
                return r
            r.update(state='submitted', submitted_at=utc(self.clock()))
            self._save(db, r)
        try:
            accepted = adapter.dispatch(r, data['payload'])
        except Exception:
            return self._outcome(receipt_id, 'unknown', 'unknown_outcome')
        if accepted is False:
            return self._outcome(receipt_id, 'failed', 'provider_unavailable')
        return self.reconcile(receipt_id)

    def _outcome(self, receipt_id, state, error=None, evidence=None):
        with self.store.transaction() as db:
            r = self.get(receipt_id)
            if r['state'] not in ('submitted', 'unknown'):
                return r
            r.update(state=state, error_code=error, evidence=evidence)
            if state == 'verified':
                r['verified_at'] = utc(self.clock())
            self._save(db, r)
            return r

    def reconcile(self, receipt_id):
        with self.store.lock:
            row = self.store.db.execute('SELECT * FROM receipts WHERE receipt_id=?', (receipt_id,)).fetchone()
            if not row:
                raise KeyError(receipt_id)
            r, data = json.loads(row['body']), json.loads(row['payload'])
        if r['state'] not in ('submitted', 'unknown'):
            return r
        adapter = self.adapters[r['action_kind']]
        try:
            evidence = adapter.readback(r, data['payload'])
        except Exception:
            evidence = None
        if evidence and self._valid_evidence(r, evidence):
            clean = {k: evidence[k] for k in ('kind', 'source_id', 'source_revision', 'summary')}
            return self._outcome(receipt_id, 'verified', evidence=clean)
        return r

    @staticmethod
    def _valid_evidence(r, e):
        return (isinstance(e, dict) and e.get('intent_hash') == r['intent_hash']
                and e.get('receipt_id') == r['receipt_id']
                and e.get('kind') in {'readback', 'acknowledgement', 'presentation', 'source'}
                and isinstance(e.get('source_id'), str) and 0 < len(e['source_id']) <= 128
                and (e.get('source_revision') is None or
                     isinstance(e['source_revision'], str) and 0 < len(e['source_revision']) <= 128)
                and isinstance(e.get('summary'), str) and 0 < len(e['summary']) <= 600)

    def reconcile_pending(self):
        with self.store.lock:
            ids = [row[0] for row in self.store.db.execute('SELECT receipt_id FROM receipts')]
        return [self.reconcile(rid) for rid in ids if self.get(rid)['state'] in ('submitted', 'unknown')]

    def purge(self):
        with self.store.transaction() as db:
            # Unresolved dispatches retain their idempotency keys until owner review.
            rows = db.execute('SELECT receipt_id,body FROM receipts WHERE updated < ?',
                              (self.clock() - self.retention_days * 86400,)).fetchall()
            ids = [r[0] for r in rows if json.loads(r[1])['state'] not in ('submitted', 'unknown')]
            db.executemany('DELETE FROM receipts WHERE receipt_id=?', [(rid,) for rid in ids])
            return len(ids)


def receipt_summary(receipt):
    return {'verified': 'Verified.', 'failed': 'The action failed.', 'prepared': 'Confirmation required.',
            'confirmed': 'Ready to submit.', 'cancelled': 'Cancelled.'}.get(
                receipt['state'], 'Submitted, delivery not confirmed')
