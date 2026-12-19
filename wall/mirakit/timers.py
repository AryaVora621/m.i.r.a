"""Persistent single-owner timer scheduler, polled at listener safe boundaries.

Relative timers use monotonic deadlines while running. Absolute alarms track UTC.
A restart reconstructs deadlines from UTC; dispatch claims survive crashes and are
never replayed automatically. Ring callbacks must enqueue, not block on playback.
"""
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import sqlite3
import threading
import time
from uuid import UUID, uuid4

from .conversation import utc_stamp


class TimerConflict(ValueError):
    pass


def _seconds(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not 1 <= value <= 604800:
        raise ValueError("duration must be 1 second to 7 days")
    return float(value)


def _request(value):
    UUID(value)
    return value


class TimerStore:
    def __init__(self, path, *, monotonic=time.monotonic, utc=time.time, clock_jump_s=2):
        self._mono, self._utc = monotonic, utc
        self._lock = threading.RLock()
        self.clock_jump_s = float(clock_jump_s)
        if not math.isfinite(self.clock_jump_s) or self.clock_jump_s <= 0:
            raise ValueError("clock_jump_s")
        path = Path(path).expanduser()
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if path.is_symlink() or path.parent.is_symlink():
            raise ValueError("timer path must not be a symlink")
        # Require a dedicated private directory rather than chmod an unrelated parent.
        if path.parent.stat().st_mode & 0o077:
            raise ValueError("timer directory must have mode 0700")
        fd = os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
        os.fchmod(fd, 0o600)
        os.close(fd)
        self._db = sqlite3.connect(str(path), timeout=2, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=FULL")
        version = self._db.execute("PRAGMA user_version").fetchone()[0]
        if version not in (0, 1):
            self._db.close()
            raise ValueError("unsupported timer schema version")
        self._db.executescript("""
            CREATE TABLE IF NOT EXISTS timers (
                timer_id TEXT PRIMARY KEY, label TEXT NOT NULL, due_epoch REAL NOT NULL,
                status TEXT NOT NULL, request_id TEXT NOT NULL, revision INTEGER NOT NULL,
                kind TEXT NOT NULL, alarm_policy TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS requests (
                request_id TEXT PRIMARY KEY, body TEXT NOT NULL, response TEXT NOT NULL,
                created_at REAL NOT NULL);
            PRAGMA user_version=1;
        """)
        self._deadlines = {}
        self._last_utc, self._last_mono = self._utc(), self._mono()
        self.last_clock_jump_s = 0.0
        with self._db:
            self._db.execute("UPDATE timers SET status='uncertain', revision=revision+1 WHERE status IN ('dispatching','ringing')")
            for row in self._db.execute("SELECT * FROM timers WHERE status='scheduled'").fetchall():
                remaining = row["due_epoch"] - self._last_utc
                if remaining < -300:
                    self._db.execute("UPDATE timers SET status='missed', revision=revision+1 WHERE timer_id=?", (row["timer_id"],))
                else:
                    self._deadlines[row["timer_id"]] = self._last_mono + min(604800, max(0, remaining))
        for suffix in ("-wal", "-shm"):
            sidecar = Path(str(path) + suffix)
            if sidecar.exists():
                sidecar.chmod(0o600)

    def close(self):
        with self._lock:
            self._db.close()

    def _public(self, row, *, guest=False):
        return {"timer_id": row["timer_id"], "label": "Timer" if guest else row["label"],
                "due_at": utc_stamp(row["due_epoch"]), "status": row["status"],
                "request_id": row["request_id"], "alarm_policy": row["alarm_policy"],
                "revision": row["revision"], "kind": row["kind"]}

    def list_timers(self, *, active_only=True, guest=False):
        with self._lock:
            sql = "SELECT * FROM timers"
            if active_only:
                sql += " WHERE status IN ('scheduled','dispatching','ringing','uncertain')"
            return [self._public(r, guest=guest) for r in self._db.execute(sql + " ORDER BY due_epoch,timer_id")]

    def _cached(self, request_id, body):
        row = self._db.execute("SELECT * FROM requests WHERE request_id=?", (request_id,)).fetchone()
        if row:
            if row["body"] != body:
                raise TimerConflict("request ID reused with a different operation")
            return json.loads(row["response"])

    def _save(self, request_id, body, result):
        self._db.execute("INSERT INTO requests VALUES (?,?,?,?)",
                         (request_id, body, json.dumps(result, sort_keys=True), self._utc()))
        return result

    def create_timer(self, duration_s, label="Timer", *, request_id):
        return self._create(_seconds(duration_s), label, request_id, "timer")

    def create_alarm(self, due_at, label="Alarm", *, request_id):
        """Require an aware datetime/RFC3339 instant; callers resolve DST explicitly."""
        dt = datetime.fromisoformat(due_at.replace("Z", "+00:00")) if isinstance(due_at, str) else due_at
        if not isinstance(dt, datetime) or dt.tzinfo is None or dt.utcoffset() is None:
            raise ValueError("alarm requires timezone-aware datetime")
        roundtrip = datetime.fromtimestamp(dt.timestamp(), dt.tzinfo)
        if roundtrip.replace(tzinfo=None) != dt.replace(tzinfo=None):
            raise ValueError("alarm falls in a nonexistent local time")
        return self._create(dt.timestamp(), label, request_id, "alarm")

    def _create(self, value, label, request_id, kind):
        _request(request_id)
        if not isinstance(label, str) or not label.strip() or len(label) > 80 or any(ord(c) < 32 for c in label):
            raise ValueError("label must contain 1 to 80 printable characters")
        label = label.strip()
        body = json.dumps(["create", kind, value, label])
        with self._lock:
            self._clock()
        with self._lock, self._db:
            cached = self._cached(request_id, body)
            if cached:
                return cached
            active = self._db.execute("SELECT count(*) FROM timers WHERE status IN ('scheduled','dispatching','ringing','uncertain')").fetchone()[0]
            if active >= 20:
                raise ValueError("at most 20 active timers")
            now = self._utc()
            duration = value if kind == "timer" else _seconds(value - now)
            due = now + duration if kind == "timer" else value
            tid = str(uuid4())
            self._db.execute("INSERT INTO timers VALUES (?,?,?,?,?,?,?,?)",
                             (tid, label, due, "scheduled", request_id, 1, kind, "audible_if_unmuted"))
            result = self._public(self._db.execute("SELECT * FROM timers WHERE timer_id=?", (tid,)).fetchone())
            self._save(request_id, body, result)
            self._deadlines[tid] = self._mono() + duration
        return result

    def cancel_timer(self, timer_id, *, request_id, expected_revision):
        return self._control(timer_id, "cancel", None, request_id, expected_revision)

    def stop_timer(self, timer_id, *, request_id, expected_revision):
        return self._control(timer_id, "stop", None, request_id, expected_revision)

    def snooze_timer(self, timer_id, seconds=600, *, request_id, expected_revision):
        return self._control(timer_id, "snooze", _seconds(seconds), request_id, expected_revision)

    def _control(self, tid, op, seconds, request_id, expected_revision):
        _request(request_id)
        body = json.dumps([op, tid, seconds, expected_revision])
        with self._lock:
            self._clock()
        with self._lock, self._db:
            cached = self._cached(request_id, body)
            if cached:
                return cached
            row = self._db.execute("SELECT * FROM timers WHERE timer_id=?", (tid,)).fetchone()
            if row is None:
                raise KeyError(tid)
            if row["revision"] != expected_revision:
                raise TimerConflict("stale timer revision")
            if row["status"] not in ("scheduled", "dispatching", "ringing", "uncertain"):
                raise TimerConflict("timer is no longer active")
            status = "scheduled" if op == "snooze" else ("stopped" if op == "stop" else "cancelled")
            due = self._utc() + seconds if seconds else row["due_epoch"]
            self._db.execute("UPDATE timers SET status=?,due_epoch=?,revision=revision+1,kind=? WHERE timer_id=?",
                             (status, due, "timer" if seconds else row["kind"], tid))
            result = self._public(self._db.execute("SELECT * FROM timers WHERE timer_id=?", (tid,)).fetchone())
            self._save(request_id, body, result)
            if seconds:
                self._deadlines[tid] = self._mono() + seconds
            else:
                self._deadlines.pop(tid, None)
        return result

    def _clock(self):
        now, mono = self._utc(), self._mono()
        jump = (now - self._last_utc) - (mono - self._last_mono)
        if abs(jump) >= self.clock_jump_s:
            self.last_clock_jump_s = jump
            # Preserve relative elapsed time, but follow UTC for wall-clock alarms.
            with self._db:
                for row in self._db.execute("SELECT * FROM timers WHERE status='scheduled'").fetchall():
                    tid = row["timer_id"]
                    if row["kind"] == "alarm":
                        self._deadlines[tid] = mono + min(604800, max(0, row["due_epoch"] - now))
                    else:
                        remaining = self._deadlines[tid] - mono
                        self._db.execute("UPDATE timers SET due_epoch=? WHERE timer_id=?", (now + remaining, tid))
        self._last_utc, self._last_mono = now, mono
        return now, mono

    def due_timers(self, *, guest=False):
        """Read due cards without claiming speech or requiring an idle boundary."""
        with self._lock:
            _, mono = self._clock()
            rows = self._db.execute("SELECT * FROM timers WHERE status='scheduled' ORDER BY due_epoch,timer_id").fetchall()
            return [self._public(r, guest=guest) for r in rows if self._deadlines[r["timer_id"]] <= mono]

    def tick(self, ring, *, can_ring=False, guest=False):
        """Claim at most one alarm at an idle, unmuted boundary; return due cards.

        ring(timer) must synchronously enqueue audio with the timer ID/revision.
        W0 rechecks that identity at playback, and cancels queued/playing audio on
        stop/snooze. A callback error is uncertain, never an automatic retry.
        """
        with self._lock:
            due = self.due_timers(guest=guest)
            if not can_ring or not due:
                return due
            timer = due[0]
            tid = timer["timer_id"]
            with self._db:
                self._db.execute("UPDATE timers SET status='dispatching',revision=revision+1 WHERE timer_id=? AND status='scheduled'", (tid,))
            timer["status"] = "dispatching"
            timer["revision"] += 1
            try:
                ring(dict(timer))
            except Exception:
                with self._db:
                    self._db.execute("UPDATE timers SET status='uncertain',revision=revision+1 WHERE timer_id=? AND status='dispatching'", (tid,))
                raise
            with self._db:
                self._db.execute("UPDATE timers SET status='ringing' WHERE timer_id=? AND status='dispatching'", (tid,))
            self._deadlines.pop(tid, None)
            return due

    def dispatch_if_current(self, timer_id, revision, callback, *args, **kwargs):
        """Final short audio submission fenced against stop/snooze/cancel."""
        with self._lock:
            row = self._db.execute("SELECT * FROM timers WHERE timer_id=?", (timer_id,)).fetchone()
            if row is None or row["revision"] != revision or row["status"] not in ("dispatching", "ringing"):
                return False
            callback(*args, **kwargs)
            return True
