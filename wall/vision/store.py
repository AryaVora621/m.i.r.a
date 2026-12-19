"""Metadata-only quotas and seven-day mutation receipts; never image or question data."""
import json
import os
import sqlite3
from threading import RLock
from pathlib import Path
from .models import CameraError


class MetadataStore:
    def __init__(self, path, clock):
        self.clock, self.lock = clock, RLock()
        if path != ':memory:':
            p = Path(path)
            p.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            os.chmod(p.parent, 0o700)
            fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
            os.close(fd)
            os.chmod(path, 0o600)
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.executescript('''
            CREATE TABLE IF NOT EXISTS quota (at REAL NOT NULL, requested INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS requests (id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL,
                at REAL NOT NULL, status INTEGER NOT NULL, result TEXT);
        ''')
        self.db.commit()

    def reserve(self, requested, cap):
        with self.lock, self.db:
            now = self.clock()
            # Future timestamps imply rollback. Refuse rather than reset the budget.
            if self.db.execute('SELECT 1 FROM quota WHERE at > ? LIMIT 1', (now + 120,)).fetchone():
                raise CameraError('clock_unhealthy', 503)
            self.db.execute('DELETE FROM quota WHERE at < ?', (now - 3600,))
            period, limit = (60, 2) if requested else (3600, cap)
            count = self.db.execute('SELECT count(*) FROM quota WHERE requested=? AND at>?', (int(requested), now - period)).fetchone()[0]
            if count >= limit:
                raise CameraError('upload_quota', 429)
            self.db.execute('INSERT INTO quota VALUES (?,?)', (now, int(requested)))

    def begin(self, request_id, fingerprint):
        with self.lock, self.db:
            self.db.execute('DELETE FROM requests WHERE at < ?', (self.clock() - 7 * 86400,))
            row = self.db.execute('SELECT fingerprint,status,result FROM requests WHERE id=?', (request_id,)).fetchone()
            if row:
                if row[0] != fingerprint:
                    raise CameraError('request_conflict', 409)
                if row[2] is None:
                    raise CameraError('outcome_unknown', 409)
                return row[1], json.loads(row[2])
            self.db.execute('INSERT INTO requests VALUES (?,?,?,0,NULL)', (request_id, fingerprint, self.clock()))
            return None

    def finish(self, request_id, status, result):
        with self.lock, self.db:
            self.db.execute('UPDATE requests SET status=?,result=? WHERE id=?', (status, json.dumps(result), request_id))

    def close(self):
        self.db.close()
