"""Private SQLite ledger for explicit tasks, not ambient conversation capture."""
import hashlib
import json
import os
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path


class Conflict(ValueError):
    """Map to HTTP 409 at the integration boundary."""


def utc(timestamp):
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat().replace('+00:00', 'Z')


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False)


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def identifier(value):
    uuid.UUID(value)
    return value


class TaskStore:
    STATUSES = {'open', 'waiting_owner', 'running', 'complete', 'failed', 'cancelled', 'unknown'}
    TERMINAL = {'complete', 'failed', 'cancelled'}
    TRANSITIONS = {
        'open': {'waiting_owner', 'running', 'cancelled', 'failed'},
        'waiting_owner': {'open', 'running', 'cancelled', 'failed'},
        'running': {'waiting_owner', 'complete', 'failed', 'cancelled', 'unknown'},
        'unknown': {'running', 'complete', 'failed', 'cancelled', 'waiting_owner'},
        'complete': set(), 'failed': set(), 'cancelled': set(),
    }

    def __init__(self, path, retention_days=30, clock=time.time):
        if retention_days < 7:
            raise ValueError('retention must cover the seven day retry window')
        self.path, self.retention_days, self.clock = Path(path), retention_days, clock
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        # Caller provides a dedicated state directory, never the repository root.
        os.chmod(self.path.parent, 0o700)
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        os.close(fd)
        os.chmod(self.path, 0o600)
        self.lock = threading.RLock()
        self.db = sqlite3.connect(str(self.path), timeout=5, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute('PRAGMA secure_delete=ON')
        self.db.executescript('''
            CREATE TABLE IF NOT EXISTS tasks (
                task_id TEXT PRIMARY KEY, body TEXT NOT NULL, updated REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS task_requests (
                request_id TEXT PRIMARY KEY, intent TEXT NOT NULL,
                result TEXT NOT NULL, created REAL NOT NULL);
        ''')
        self.db.commit()
        for suffix in ('-wal', '-shm'):
            p = Path(str(self.path) + suffix)
            if p.exists():
                os.chmod(p, 0o600)

    @contextmanager
    def transaction(self):
        with self.lock:
            self.db.execute('BEGIN IMMEDIATE')
            try:
                yield self.db
                self.db.commit()
            except BaseException:
                self.db.rollback()
                raise

    def close(self):
        with self.lock:
            self.db.close()

    def _cached(self, db, request_id, intent):
        identifier(request_id)
        row = db.execute('SELECT * FROM task_requests WHERE request_id=?', (request_id,)).fetchone()
        if row:
            if row['intent'] != intent:
                raise Conflict('idempotency_conflict')
            return json.loads(row['result'])

    def _record(self, db, request_id, intent, result):
        db.execute('INSERT INTO task_requests VALUES (?,?,?,?)',
                   (request_id, intent, canonical(result), self.clock()))

    def create(self, request_id, title, *, topic='', accepted_constraints=None,
               open_question=None, next_step=None, source_refs=None):
        if not isinstance(title, str) or not 1 <= len(title.strip()) <= 200:
            raise ValueError('title must contain 1 to 200 characters')
        fields = dict(title=title.strip(), topic=topic, accepted_constraints=accepted_constraints or [],
                      open_question=open_question, next_step=next_step, source_refs=source_refs or [])
        if len(canonical(fields)) > 16000:
            raise ValueError('oversized')
        intent = digest({'op': 'create', **fields})
        with self.transaction() as db:
            cached = self._cached(db, request_id, intent)
            if cached:
                return cached
            now = self.clock()
            task = dict(task_id=str(uuid.uuid4()), status='open', revision=1,
                        created_at=utc(now), updated_at=utc(now), **fields)
            db.execute('INSERT INTO tasks VALUES (?,?,?)', (task['task_id'], canonical(task), now))
            self._record(db, request_id, intent, task)
            return task

    def get(self, task_id, *, guest=False):
        if guest:
            return None
        with self.lock:
            row = self.db.execute('SELECT body FROM tasks WHERE task_id=?', (task_id,)).fetchone()
            return json.loads(row[0]) if row else None

    def update(self, task_id, request_id, expected_revision, **changes):
        allowed = {'title', 'topic', 'status', 'accepted_constraints', 'open_question', 'next_step', 'source_refs'}
        if not changes or set(changes) - allowed or len(canonical(changes)) > 16000:
            raise ValueError('invalid task changes')
        intent = digest(dict(op='update', task_id=task_id, revision=expected_revision, changes=changes))
        with self.transaction() as db:
            cached = self._cached(db, request_id, intent)
            if cached:
                return cached
            task = self.get(task_id)
            if not task:
                raise KeyError(task_id)
            if task['revision'] != expected_revision:
                raise Conflict('stale_revision')
            status = changes.get('status', task['status'])
            if status != task['status'] and status not in self.TRANSITIONS[task['status']]:
                raise Conflict('invalid_sequence')
            task.update(changes)
            task.update(revision=expected_revision + 1, updated_at=utc(self.clock()))
            db.execute('UPDATE tasks SET body=?,updated=? WHERE task_id=?',
                       (canonical(task), self.clock(), task_id))
            self._record(db, request_id, intent, task)
            return task

    def purge(self):
        """Expire inactive task records and request results after the configured retention."""
        cutoff = self.clock() - self.retention_days * 86400
        with self.transaction() as db:
            count = db.execute('DELETE FROM tasks WHERE updated < ?', (cutoff,)).rowcount
            db.execute('DELETE FROM task_requests WHERE created < ?', (cutoff,))
            return count
