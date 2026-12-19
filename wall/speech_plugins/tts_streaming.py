"""Opt-in remote-primary routing. Configuration is installed by the listener owner.

A yielded frame is conservatively considered committed to playback. Never replay
it on failure. The caller shows full text on InterruptedSpeech instead.
"""
from dataclasses import dataclass
import queue
import threading
import time


class InterruptedSpeech(RuntimeError):
    pass


@dataclass(frozen=True)
class StreamingConfig:
    enabled: bool = False
    connect_timeout_s: float = .5
    first_audio_timeout_s: float = 1.5
    stall_timeout_s: float = 2
    buffer_ms: int = 250
    max_buffer_ms: int = 1000
    max_audio_s: int = 30
    breaker_failures: int = 3
    breaker_s: float = 30

    def __post_init__(self):
        if (not 0 <= self.buffer_ms <= self.max_buffer_ms <= 1000
                or self.max_buffer_ms < 600 or self.buffer_ms > 300 or not 0 < self.max_audio_s <= 30
                or min(self.connect_timeout_s, self.first_audio_timeout_s,
                       self.stall_timeout_s, self.breaker_s) <= 0
                or self.breaker_failures < 1):
            raise ValueError("invalid streaming bounds")


class CircuitBreaker:
    def __init__(self, failures=3, seconds=30, clock=time.monotonic):
        self.limit, self.seconds, self.clock = failures, seconds, clock
        self.failures = 0
        self.until = 0
        self.probing = False
        self.lock = threading.Lock()

    @property
    def state(self):
        if self.probing or (self.until and self.clock() >= self.until):
            return "half_open"
        return "open" if self.until else "closed"

    def acquire(self):
        with self.lock:
            if self.probing or self.clock() < self.until:
                return False
            if self.until:
                self.probing = True
            return True

    def success(self):
        with self.lock:
            self.failures, self.until, self.probing = 0, 0, False

    def failure(self):
        with self.lock:
            self.failures += 1
            if self.probing or self.failures >= self.limit:
                self.until = self.clock() + self.seconds
            self.probing = False

    def release(self):
        with self.lock:
            self.probing = False


class StreamingRouter:
    def __init__(self, remote, fallback, config=None, clock=time.monotonic):
        self.remote, self.fallback = remote, fallback
        self.config = config or StreamingConfig()
        self.breaker = CircuitBreaker(self.config.breaker_failures, self.config.breaker_s, clock)
        # Do not accumulate detached timed-out model calls on repeated turns.
        self._slots = {id(remote): threading.Lock(), id(fallback): threading.Lock()}

    def _bounded(self, provider, request, cancel):
        cfg = self.config
        # One 100 ms queue slot; caller reserves remaining budget for staging/playback.
        output = queue.Queue(maxsize=1)
        stop = threading.Event()
        slot = self._slots[id(provider)]
        if not slot.acquire(False):
            raise RuntimeError("provider still cancelling")
        def put(item):
            while not stop.is_set() and not cancel.is_set():
                try:
                    output.put(item, timeout=.01)
                    return
                except queue.Full:
                    pass
        def produce():
            try:
                for chunk in provider.stream(request, stop):
                    if stop.is_set() or cancel.is_set():
                        break
                    put(chunk)
            except Exception:
                put(RuntimeError("provider unavailable"))
            finally:
                slot.release()
                put(None)
        worker = threading.Thread(target=produce, daemon=True, name="tts-provider")
        worker.start()
        deadline = time.monotonic() + cfg.first_audio_timeout_s
        total = 0
        try:
            while not cancel.is_set():
                if time.monotonic() >= deadline:
                    raise TimeoutError("audio deadline")
                try:
                    item = output.get(timeout=min(.01, max(.001, deadline - time.monotonic())))
                except queue.Empty:
                    continue
                if item is None:
                    if not total:
                        raise RuntimeError("empty audio")
                    return
                if isinstance(item, Exception):
                    raise item
                total += len(item.pcm)
                if total > cfg.max_audio_s * 48000:
                    raise ValueError("audio duration exceeded")
                yield item
                deadline = time.monotonic() + cfg.stall_timeout_s
        finally:
            stop.set()
            provider.cancel(request.request_id)

    def stream(self, request, cancel, pinned=None):
        if not self.config.enabled:
            raise RuntimeError("streaming disabled")
        use_remote = pinned != self.fallback.identity and self.breaker.acquire()
        if pinned == self.remote.identity and not use_remote:
            raise InterruptedSpeech("pinned provider unavailable")
        emitted = False
        if use_remote:
            try:
                for chunk in self._bounded(self.remote, request, cancel):
                    emitted = True
                    yield chunk
                if cancel.is_set():
                    self.breaker.release()
                else:
                    self.breaker.success()
                return
            except Exception:
                self.breaker.failure()
                if emitted or pinned:
                    raise InterruptedSpeech("speech interrupted; show full text") from None
        if not cancel.is_set():
            yield from self._bounded(self.fallback, request, cancel)
