"""Bounded in-memory whole-turn latency samples. No transcript by default."""
from collections import OrderedDict, deque
import math
import threading
import time
from uuid import UUID

STAGES = frozenset(("speech_end", "stt_done", "route_selected", "model_first_token",
                    "synth_request", "first_pcm", "first_audible", "audio_end", "tool_verified"))


class TurnMetrics:
    def __init__(self, max_turns=1000, *, log_text=False, monotonic=time.monotonic):
        if isinstance(max_turns, bool) or not isinstance(max_turns, int) or not 1 <= max_turns <= 10000:
            raise ValueError("max_turns must be 1 to 10000")
        self.max_turns, self.log_text, self._clock = max_turns, bool(log_text), monotonic
        self._pending = OrderedDict()
        self._samples = deque(maxlen=max_turns)
        self._lock = threading.RLock()

    def begin(self, turn_id, *, request_id=None, cold=False, path="local", text=None):
        UUID(turn_id)
        UUID(request_id or turn_id)
        if path not in ("local", "fast", "remote", "fallback"):
            raise ValueError("unknown path")
        with self._lock:
            if turn_id in self._pending:
                raise ValueError("turn already begun")
            row = dict(turn_id=turn_id, request_id=request_id or turn_id, cold=bool(cold), path=path, stamps={})
            if self.log_text and text is not None:
                row["text"] = str(text)[:6000]
            self._pending[turn_id] = row
            while len(self._pending) > self.max_turns:
                self._pending.popitem(last=False)

    def mark(self, turn_id, stage, *, at=None):
        if stage not in STAGES:
            raise ValueError("unknown metric stage")
        value = self._clock() if at is None else float(at)
        if not math.isfinite(value):
            raise ValueError("timestamp must be finite")
        with self._lock:
            row = self._pending.get(turn_id)
            if row is None:
                return False
            if stage in row["stamps"]:
                return False
            row["stamps"][stage] = value
            return True

    def finish(self, turn_id, *, cancelled=False, speaker_latency_ms=None):
        """Emit durations, not clock timestamps. Cancelled/incomplete turns are excluded."""
        if speaker_latency_ms is not None and (not math.isfinite(speaker_latency_ms) or speaker_latency_ms < 0):
            raise ValueError("speaker_latency_ms")
        with self._lock:
            row = self._pending.pop(turn_id, None)
            if row is None or cancelled:
                return None
            stamps = row.pop("stamps")
            start, audible = stamps.get("speech_end"), stamps.get("first_audible")
            if start is None or audible is None or audible < start:
                return None
            row["durations_ms"] = {k: (v - start) * 1000 for k, v in stamps.items() if v >= start}
            row["latency_ms"] = (audible - start) * 1000
            if speaker_latency_ms is not None:
                row["speaker_latency_ms"] = speaker_latency_ms
            self._samples.append(row)
            from copy import deepcopy
            return deepcopy(row)

    def summary(self, *, cold=None, path=None):
        """Nearest-rank p50/p95 over whole end-of-speech to audible durations."""
        with self._lock:
            values = sorted(r["latency_ms"] for r in self._samples
                            if (cold is None or r["cold"] == cold) and (path is None or r["path"] == path))
        def percentile(p):
            return values[max(0, math.ceil(len(values) * p) - 1)] if values else None
        return {"count": len(values), "p50_ms": percentile(.5), "p95_ms": percentile(.95)}
