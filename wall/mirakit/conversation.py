"""Listener-owned bounded context and generation fence. No I/O or background threads.

Call dispatch_if_current at the final playback boundary, not only when queuing audio.
The callback must be a short, nonblocking sink submission. Cancellation of audio
already submitted remains the playback owner's responsibility.
"""
from copy import deepcopy
from datetime import datetime, timezone
import math
import threading
import time
from uuid import UUID, uuid4


def utc_stamp(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat().replace("+00:00", "Z")


def _uuid(value):
    UUID(value)
    return value


def _positive(value, name):
    if isinstance(value, bool) or not math.isfinite(value) or value <= 0:
        raise ValueError(name)
    return float(value)


class ConversationContext:
    """All snapshots are detached copies; only matching turn/revision deltas merge."""

    def __init__(self, context_ttl_s=180, followup_s=8, followup_after_nudge=False,
                 *, monotonic=time.monotonic, utc=time.time):
        self.context_ttl_s = _positive(context_ttl_s, "context_ttl_s")
        self.followup_s = float(followup_s)
        if not math.isfinite(self.followup_s) or self.followup_s < 0:
            raise ValueError("followup_s")
        self.followup_after_nudge = bool(followup_after_nudge)
        self._mono, self._utc = monotonic, utc
        self._lock = threading.RLock()
        self._generation = 0
        self._active = False
        self._follow_until = 0.0
        self._confirmation_until = 0.0
        self._deadline = self._mono() + self.context_ttl_s
        self._data = dict(schema=1, request_id=str(uuid4()), conversation_id=str(uuid4()),
                          turn_id=str(uuid4()), generation=0, context_revision=1,
                          topic=None, selected=None, task_id=None, facts=[],
                          pending_confirmation=None,
                          expires_at=utc_stamp(self._utc() + self.context_ttl_s))

    def _expire(self):
        now = self._mono()
        if now >= self._deadline:
            self._data.update(topic=None, selected=None, task_id=None, facts=[], pending_confirmation=None)
            self._data["context_revision"] += 1
            self._generation += 1
            self._data["generation"] = self._generation
            self._active = False
            self._follow_until = 0.0
            self._deadline = now + self.context_ttl_s
            self._data["expires_at"] = utc_stamp(self._utc() + self.context_ttl_s)
        elif self._data["pending_confirmation"] and now >= self._confirmation_until:
            self._data["pending_confirmation"] = None
            self._data["context_revision"] += 1

    def snapshot(self):
        with self._lock:
            self._expire()
            return deepcopy(self._data)

    def begin_turn(self, request_id=None):
        """Accepted wake/owner follow-up starts a new generation and refreshes TTL."""
        request_id = _uuid(request_id or str(uuid4()))
        with self._lock:
            self._expire()
            self._generation += 1
            self._active = True
            self._follow_until = 0.0
            self._deadline = self._mono() + self.context_ttl_s
            self._data.update(request_id=request_id, turn_id=str(uuid4()), generation=self._generation,
                              expires_at=utc_stamp(self._utc() + self.context_ttl_s))
            self._data["context_revision"] += 1
            return deepcopy(self._data)

    def is_current(self, turn_id, generation):
        with self._lock:
            self._expire()
            return self._active and (turn_id, generation) == (self._data["turn_id"], self._generation)

    def dispatch_if_current(self, turn_id, generation, callback, *args, **kwargs):
        """Serialize the final sink submission against cancel_generation."""
        with self._lock:
            if not self.is_current(turn_id, generation):
                return False
            callback(*args, **kwargs)
            return True

    def cancel_generation(self):
        """Fence late model/PCM results; W0 must also stop the current playback sink."""
        with self._lock:
            self._generation += 1
            self._data["generation"] = self._generation
            self._active = False
            self._follow_until = 0.0
            self.invalidate_confirmation()
            return self._generation

    def invalidate_confirmation(self):
        with self._lock:
            self._data["pending_confirmation"] = None
            self._confirmation_until = 0.0
            self._data["context_revision"] += 1

    def close_followup(self, *, invalidate=False):
        with self._lock:
            self._follow_until = 0.0
            if invalidate:
                self.invalidate_confirmation()

    def clear(self):
        """Guest entry/reconnect: fence audio and forget private transient context."""
        with self._lock:
            self.cancel_generation()
            self._data.update(topic=None, selected=None, task_id=None, facts=[])
            self._data["conversation_id"] = str(uuid4())

    def playback_finished(self, turn_id, generation, *, unsolicited=False):
        """Only call after the final audible sample, never on network EOF."""
        with self._lock:
            if not self.is_current(turn_id, generation):
                return None
            if unsolicited and not self.followup_after_nudge:
                self._follow_until = 0.0
                return None
            self._follow_until = min(self._deadline, self._mono() + self.followup_s)
            if self.followup_s == 0:
                return None
            return {"generation": generation,
                    "until": utc_stamp(self._utc() + self._follow_until - self._mono())}

    def followup_open(self):
        with self._lock:
            self._expire()
            return self._active and self._mono() < self._follow_until

    def select_item(self, selected, *, readback):
        """Readback must confirm the exact kind, ID and revision before selection."""
        selected = deepcopy(selected)
        with self._lock:
            self._expire()
            before = self._data["context_revision"]
        if selected is not None and not readback(deepcopy(selected)):
            return False
        with self._lock:
            self._expire()
            if before != self._data["context_revision"]:
                return False
            self._merge({"selected": selected})
            self.close_followup(invalidate=True)
            return True

    def apply_route_result(self, turn_id, generation, expected_revision, patch, *, readback=None):
        """Merge a structured delta, returning False for stale or unverified targets.

        Allowed keys are topic, selected, task_id, facts and pending_confirmation.
        Transport metadata and identity cannot be overwritten by a route.
        """
        patch = deepcopy(patch)
        with self._lock:
            if not self.is_current(turn_id, generation) or expected_revision != self._data["context_revision"]:
                return False
        if patch.get("selected") is not None:
            if readback is None or not readback(deepcopy(patch["selected"])):
                return False
        with self._lock:
            if not self.is_current(turn_id, generation) or expected_revision != self._data["context_revision"]:
                return False
            self._merge(patch)
            return True

    def _merge(self, patch):
        allowed = {"topic", "selected", "task_id", "facts", "pending_confirmation"}
        if not isinstance(patch, dict) or set(patch) - allowed:
            raise ValueError("unsupported context delta")
        candidate = deepcopy(self._data)
        candidate.update(patch)
        changed_target = candidate["selected"] != self._data["selected"] or candidate["task_id"] != self._data["task_id"]
        if changed_target:
            candidate["pending_confirmation"] = None
        # Validate against the frozen contract without a second, drifting schema.
        from shared.usefulness.v1.contract import validate
        errors = validate("Context", candidate)
        if errors:
            raise ValueError("; ".join(errors))
        confirmation = candidate["pending_confirmation"]
        confirmation_until = self._confirmation_until
        if confirmation and confirmation != self._data["pending_confirmation"]:
            remaining = datetime.fromisoformat(confirmation["expires_at"].replace("Z", "+00:00")).timestamp() - self._utc()
            if remaining <= 0 or remaining > 60:
                raise ValueError("confirmation expiry must be within 60 seconds")
            confirmation_until = min(self._deadline, self._mono() + remaining)
        candidate["context_revision"] += 1
        self._data = candidate
        self._confirmation_until = confirmation_until
        if changed_target:
            self._follow_until = 0.0
