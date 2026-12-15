"""reporter.level: streams the live voice level and eight frequency bands to Agent OS over a WebSocket, so the wall's
monolith can draw a microphone and a waveform that follow the voice.

The stream is ws://127.0.0.1:3456/api/hooks/voice-level (Agent OS `voice_level.py`). The listener opens it when a turn
begins (any state but idle or error) and closes it at idle; while idle nothing is sent. Frames are JSON text of at most
512 bytes, about 25 a second and never above `max_fps`:

    {"t": unix_ms, "source": "mic" | "tts", "level": 0..1, "bands": [8 floats 0..1]}

* source "mic" (state listening): the owner's voice, from the mic chunks after the AGC. A chunk the AGC calls silence
  (hiss) is analysed as zeros, so the bands fall back instead of showing the room noise the AGC lifted.
* source "tts" (state speaking): Mira's reply audio, from the PCM handed to the player, scheduled for the moment it is
  audible: the player's start (stream playhead, or launch plus `level_lag`) plus `output_latency_s`. Never from the
  synthesis timing.
* level: rms times reporter.agentos.level_scale, capped at 1 (the wall ring's scale), for the same 40 ms window.
* bands: 8 bands log-spaced from `band_lo_hz` to `band_hi_hz` (80 Hz to 8 kHz), the RMS of each from one Hann window
  (`window_ms`) per frame. Scaling: dB = 20 log10(band rms); value = (dB - band_floor_db) / (band_ceil_db - band_floor_db)
  clipped to 0..1, so band_floor_db is where a band reads 0 and band_ceil_db where it reads 1 (tts bands are shifted by
  `tts_offset_db` first, to match the say volume). With the defaults (-60 and -24 dBFS) speech at the AGC target of 0.05
  rms (-26 dBFS overall) puts its strong bands at about 0.5 to 0.9 and its weak ones near 0.2 (measured on the repo's
  calendar fixture scaled to 0.05 rms). Kokoro's output runs about 9 dB hotter (rms about 0.14), so `tts_offset_db`
  defaults to -6 and a reply lands in the same range. Raise band_floor_db to quieten the noise, lower band_ceil_db to
  make everything livelier.
* smoothing: each band is a one-pole filter per frame, attack_ms rising and release_ms falling, as time constants
  (63 percent of a step is reached after that long).

The audio path is never touched: producers only append to bounded queues (O(1), no I/O, no numpy) and one worker thread
analyses, paces and sends. When the socket is slow frames are dropped (frames more than `max_lag_s` late are stale),
when it fails the worker reconnects with exponential backoff, and each kind of failure is logged at most once a minute.
A dead or missing Agent OS only costs the wall its stream.

The WebSocket client is the stdlib one below (RFC 6455: handshake, masked text frames, ping/pong, close) rather than the
`websockets` package: the listener venv on nano is a pinned, offline-built Python 3.10 environment, and the client needs
only about eighty lines for one local text-only connection, so no wheel has to be built and shipped to nano and the
sherpa/numpy pins stay as they are.
"""

import base64
import collections
import hashlib
import heapq
import json
import math
import os
import select
import socket
import struct
import threading
import time
from urllib.parse import urlsplit

import numpy as np

from mirakit.plugin import ConfigError, Knob, PluginBase, PluginSpec

from .common import expand_path, host_is_loopback, log, read_secret

LEGACY_CLASSES = ()

ACTIVE_STATES = ("listening", "thinking", "speaking")
STATE_SOURCE = {"listening": "mic", "speaking": "tts"}
FRAME_MAX_BYTES = 512
BANDS = 8
WS_DEFAULT_PORT = 80
_GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
SERVER_CLOSE_STABLE_S = 2.0  # a connection that lived this long before the server closed it was not refused


# -- a minimal WebSocket client ------------------------------------------------------------------------------------

class WsError(Exception):
    """A connect or handshake failure; `kind` is the key the once-a-minute log is limited by."""

    def __init__(self, kind, detail=""):
        super().__init__(f"{kind} {detail}".strip())
        self.kind = kind


class WsClient:
    """One client connection: text frames out, close and ping frames in. Not thread safe (one worker owns it)."""

    def __init__(self, url, token="", connect_timeout_s=1.5, send_timeout_s=1.0):
        u = urlsplit(url)
        if u.scheme != "ws" or not u.hostname:
            raise WsError("bad_url", url)
        self.host, self.port = u.hostname, u.port or WS_DEFAULT_PORT
        self.path = (u.path or "/") + (f"?{u.query}" if u.query else "")
        self.token, self.connect_timeout_s, self.send_timeout_s = token, connect_timeout_s, send_timeout_s
        self.sock = None
        self.close_code = None   # the code of a close frame the server sent
        self.closed = False      # the server closed or the connection broke
        self._rx = b""

    def connect(self):
        try:
            s = socket.create_connection((self.host, self.port), timeout=self.connect_timeout_s)
        except OSError as e:
            raise WsError("connect", type(e).__name__) from None
        try:
            s.settimeout(self.connect_timeout_s)
            s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            key = base64.b64encode(os.urandom(16)).decode()
            # No Origin and no proxy header of any kind: Agent OS refuses a caller that looks proxied.
            lines = [f"GET {self.path} HTTP/1.1", f"Host: {self.host}:{self.port}", "Upgrade: websocket",
                     "Connection: Upgrade", f"Sec-WebSocket-Key: {key}", "Sec-WebSocket-Version: 13"]
            if self.token:
                lines.append(f"Authorization: Bearer {self.token}")
            s.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
            buf = b""
            while b"\r\n\r\n" not in buf:
                chunk = s.recv(2048)
                if not chunk:
                    raise WsError("handshake", "closed")
                buf += chunk
                if len(buf) > 8192:
                    raise WsError("handshake", "too long")
            head, _, rest = buf.partition(b"\r\n\r\n")
            status = head.split(b"\r\n", 1)[0].split()
            code = status[1].decode("ascii", "replace") if len(status) > 1 else "?"
            if code != "101":
                raise WsError(f"http_{code}")
            want = base64.b64encode(hashlib.sha1(key.encode() + _GUID).digest())
            got = [ln.split(b":", 1)[1].strip() for ln in head.split(b"\r\n")[1:] if ln.lower().startswith(b"sec-websocket-accept:")]
            if got != [want]:
                raise WsError("handshake", "bad accept")
            self._rx = rest
            s.settimeout(self.send_timeout_s)
            self.sock = s
        except WsError:
            s.close()
            raise
        except OSError as e:
            s.close()
            raise WsError("handshake", type(e).__name__) from None

    def _frame(self, opcode, payload):
        n = len(payload)
        head = bytes([0x80 | opcode])
        head += bytes([0x80 | n]) if n < 126 else bytes([0x80 | 126]) + struct.pack(">H", n)
        mask = os.urandom(4)
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        return head + mask + masked

    def send_text(self, text):
        """Send one text frame; raises OSError when the socket is slow or gone."""
        self.sock.sendall(self._frame(0x1, text.encode("utf-8")))

    def poll(self):
        """Read what the server sent without blocking: answers pings, notes a close frame or a dropped connection.
        The server never sends data frames, so anything else is ignored."""
        if self.sock is None or self.closed:
            return
        try:
            if self._rx:
                self._parse()  # a frame that arrived in the same read as the handshake reply (a refusal does)
                if self.closed:
                    return
            while select.select([self.sock], [], [], 0)[0]:
                data = self.sock.recv(4096)
                if not data:
                    self.closed = True
                    return
                self._rx += data
                self._parse()
                if self.closed:
                    return
        except (OSError, ValueError):
            self.closed = True

    def _parse(self):
        while len(self._rx) >= 2:
            b0, b1 = self._rx[0], self._rx[1]
            n, off = b1 & 0x7F, 2
            if n == 126:
                if len(self._rx) < 4:
                    return
                n, off = struct.unpack(">H", self._rx[2:4])[0], 4
            elif n == 127:
                if len(self._rx) < 10:
                    return
                n, off = struct.unpack(">Q", self._rx[2:10])[0], 10
            if b1 & 0x80:
                off += 4  # a server frame is never masked; tolerate it
            if len(self._rx) < off + n:
                return
            payload, self._rx = self._rx[off:off + n], self._rx[off + n:]
            op = b0 & 0x0F
            if op == 0x8:
                self.close_code = struct.unpack(">H", payload[:2])[0] if len(payload) >= 2 else None
                self.closed = True
                return
            if op == 0x9:
                try:
                    self.sock.sendall(self._frame(0xA, payload[:125]))
                except OSError:
                    self.closed = True
                    return

    def close(self):
        s, self.sock = self.sock, None
        if s is None:
            return
        try:
            if not self.closed:
                s.settimeout(0.2)
                s.sendall(self._frame(0x8, struct.pack(">H", 1000)))
        except OSError:
            pass
        try:
            s.close()
        except OSError:
            pass


# -- the analysis --------------------------------------------------------------------------------------------------

class BandAnalyzer:
    """Frames of (level, eight smoothed band values) from a stream of samples, one frame per hop of 1/fps seconds.

    Each frame reads the last `window_ms` of audio through a Hann window. Band power comes straight from the FFT by
    Parseval's relation, so a band's RMS is in the same units as the wall level (a full-scale sine reads 0.707)."""

    def __init__(self, fps=25.0, window_ms=64.0, lo_hz=80.0, hi_hz=8000.0, floor_db=-60.0, ceil_db=-24.0,
                 attack_ms=60.0, release_ms=150.0, level_scale=8.0):
        self.fps, self.window_ms, self.lo_hz, self.hi_hz = fps, window_ms, lo_hz, hi_hz
        self.floor_db, self.ceil_db, self.attack_ms, self.release_ms = floor_db, ceil_db, attack_ms, release_ms
        self.level_scale = level_scale
        self.smooth = np.zeros(BANDS)
        self.rate = None
        self.reset()

    def reset(self, smoothing=False):
        self.rem = np.zeros(0, dtype=np.float32)    # samples not yet part of a hop
        self.tail = np.zeros(0, dtype=np.float32)   # the samples before them, the window's older part
        self._plan = None
        if smoothing:
            self.smooth = np.zeros(BANDS)

    def _setup(self, rate):
        self.rate = rate
        self.hop = max(1, int(round(rate / self.fps)))
        self.win = max(self.hop, int(round(self.window_ms / 1000.0 * rate)))
        w = np.hanning(self.win).astype(np.float32)
        self.w, self.w_energy = w, float(np.sum(w * w))
        edges = np.geomspace(self.lo_hz, min(self.hi_hz, rate / 2.0 * 0.99), BANDS + 1)
        freqs = np.fft.rfftfreq(self.win, 1.0 / rate)
        self.masks = [(freqs >= edges[i]) & (freqs < edges[i + 1] if i < BANDS - 1 else freqs <= edges[i + 1])
                      for i in range(BANDS)]
        self._plan = rate

    def _frame(self, seg, active):
        if not active:
            return 0.0, np.zeros(BANDS)
        rms = float(np.sqrt(np.mean(seg[-self.hop:] ** 2)))
        level = min(1.0, rms * self.level_scale)
        spec = np.abs(np.fft.rfft(seg * self.w)) ** 2 * (2.0 / (self.win * self.w_energy))
        raw = np.array([math.sqrt(float(spec[m].sum())) for m in self.masks])
        return level, raw

    def normalise(self, rms, offset_db=0.0):
        db = 20.0 * np.log10(np.maximum(rms, 1e-9)) + offset_db
        return np.clip((db - self.floor_db) / max(1e-6, self.ceil_db - self.floor_db), 0.0, 1.0)

    def push(self, x, rate, active=True, offset_db=0.0, flush=False, fresh=False):
        """[(end_offset_s, level, bands)] for the hops completed by `x` (float32 mono at `rate`). `end_offset_s` is
        the time of the hop's last sample from the start of `x`. `fresh` starts a new run of samples (smoothing
        stays), `flush` pads the last partial hop with zeros and emits it."""
        if self.rate != rate or self._plan is None:
            self._setup(rate)
            self.reset()
            self._plan = rate
        if fresh:
            self.rem = np.zeros(0, dtype=np.float32)
            self.tail = np.zeros(0, dtype=np.float32)
        carried = len(self.rem)
        x = np.concatenate([self.rem, x.astype(np.float32, copy=False)])
        if flush and len(x) % self.hop:
            x = np.concatenate([x, np.zeros(self.hop - len(x) % self.hop, dtype=np.float32)])
        out = []
        n_hops = len(x) // self.hop
        for i in range(n_hops):
            blk = x[i * self.hop:(i + 1) * self.hop]
            seg = np.concatenate([self.tail, blk])[-self.win:]
            if len(seg) < self.win:
                seg = np.concatenate([np.zeros(self.win - len(seg), dtype=np.float32), seg])
            self.tail = seg
            level, raw = self._frame(seg, active)
            target = self.normalise(raw, offset_db) if active else np.zeros(BANDS)
            dt = self.hop / float(rate)
            tau = np.where(target > self.smooth, self.attack_ms, self.release_ms) / 1000.0
            self.smooth = self.smooth + (1.0 - np.exp(-dt / tau)) * (target - self.smooth)
            end = ((i + 1) * self.hop - carried) / float(rate)
            out.append((end, level, np.clip(self.smooth, 0.0, 1.0)))
        self.rem = x[n_hops * self.hop:]
        return out


# -- the stream ----------------------------------------------------------------------------------------------------

class LevelStream:
    """The `levelstream` service: feed_mic / schedule_tts from the audio paths, on_state from the reporter. Every
    public method returns at once; the worker thread does everything else."""

    MIC_Q, TTS_Q = 6, 8

    def __init__(self, url, token_file="", fps=25.0, max_fps=30.0, window_ms=64.0, lo_hz=80.0, hi_hz=8000.0,
                 floor_db=-60.0, ceil_db=-24.0, tts_offset_db=-6.0, attack_ms=60.0, release_ms=150.0,
                 level_scale=8.0, max_lag_s=0.3, backoff_s=1.0, backoff_max_s=30.0, connect_timeout_s=1.5,
                 send_timeout_s=1.0, log_every_s=60.0, clock=time.monotonic, ws_factory=None):
        self.url, self.token_file = url, token_file
        self.fps, self.max_fps, self.tts_offset_db, self.max_lag_s = fps, max_fps, tts_offset_db, max_lag_s
        self.backoff_s, self.backoff_max_s = backoff_s, backoff_max_s
        self.connect_timeout_s, self.send_timeout_s, self.log_every_s = connect_timeout_s, send_timeout_s, log_every_s
        self.clock = clock
        self.ws_factory = ws_factory or (lambda u, tok: WsClient(u, tok, self.connect_timeout_s, self.send_timeout_s))
        kw = dict(fps=fps, window_ms=window_ms, lo_hz=lo_hz, hi_hz=hi_hz, floor_db=floor_db, ceil_db=ceil_db,
                  attack_ms=attack_ms, release_ms=release_ms, level_scale=level_scale)
        self.mic_an, self.tts_an = BandAnalyzer(**kw), BandAnalyzer(**kw)
        self.cv = threading.Condition()
        self.mic_q = collections.deque(maxlen=self.MIC_Q)
        self.tts_q = collections.deque(maxlen=self.TTS_Q)
        self.state, self.active = "idle", False
        self._clear_tts = False
        self._reset_mic = False
        self.closed = False
        self.heap, self._seq = [], 0
        self.ws = None
        self.fails, self.next_try, self.connected_at = 0, 0.0, 0.0
        self._last_log = {}
        self._last_send = 0.0
        self.stats = {"sent": 0, "dropped": 0, "stale": 0, "connects": 0, "failures": 0}
        self.sent_log = None  # tests and the live harness may set a list to receive (t, source, size)
        self.thread = threading.Thread(target=self._run, daemon=True, name="mira-level")
        self.thread.start()

    # -- producers (audio and loop threads): O(1), no I/O, no analysis
    def on_state(self, state, wake=False):
        with self.cv:
            self.state = state
            if state != "speaking":
                self._clear_tts = True
            if state != "listening":
                self._reset_mic = True
            self.active = state in ACTIVE_STATES
            self.cv.notify()

    def feed_mic(self, chunk, speech=True):
        if not self.active or self.state != "listening":
            return
        with self.cv:
            if len(self.mic_q) == self.mic_q.maxlen:
                self.stats["dropped"] += 1
            self.mic_q.append((self.clock(), chunk, speech))
            self.cv.notify()

    def schedule_tts(self, pcm, rate, channels, audible_at):
        """Reply audio (raw 16-bit little endian PCM) that becomes audible at monotonic time `audible_at`."""
        if not self.active:
            return
        with self.cv:
            if len(self.tts_q) == self.tts_q.maxlen:
                self.stats["dropped"] += 1
            self.tts_q.append((audible_at, pcm, rate, channels))
            self.cv.notify()

    def clear_tts(self):
        with self.cv:
            self._clear_tts = True
            self.cv.notify()

    def close(self):
        with self.cv:
            self.closed = True
            self.cv.notify()
        self.thread.join(timeout=2.0)

    # -- the worker
    def _log_once(self, kind, msg):
        now = self.clock()
        if now - self._last_log.get(kind, -1e9) >= self.log_every_s:
            self._last_log[kind] = now
            log(f"voice level stream: {msg}")

    def _fail(self, kind, lived=None):
        """A connect failure, a refusal or a drop: close, back off, log once per kind per minute."""
        self.stats["failures"] += 1
        if self.ws is not None:
            self.ws.close()
            self.ws = None
        if lived is not None and lived >= SERVER_CLOSE_STABLE_S:
            self.fails = 0  # it ran fine for a while: this is one drop, not a refusal loop
        self.fails += 1
        delay = min(self.backoff_max_s, self.backoff_s * (2 ** (self.fails - 1)))
        self.next_try = self.clock() + delay
        self._log_once(kind, f"{kind}, retrying in {delay:.0f} s")

    def _connect(self):
        token = read_secret(self.token_file)
        ws = self.ws_factory(self.url, token)
        try:
            ws.connect()
        except WsError as e:
            self._fail(e.kind)
            return
        except Exception as e:  # nothing here may end the worker
            self._fail(f"connect_{type(e).__name__}")
            return
        self.ws, self.connected_at = ws, self.clock()
        self.stats["connects"] += 1

    def _drain(self, now):
        """Analyse what the producers queued and put the frames on the heap with their due times."""
        with self.cv:
            if self._clear_tts:
                self.tts_q.clear()
                self._clear_tts = False
                self.heap = [f for f in self.heap if f[2] != "tts"]
                heapq.heapify(self.heap)
                self.tts_an.reset(smoothing=True)
            if self._reset_mic:
                self.mic_q.clear()
                self._reset_mic = False
                self.heap = [f for f in self.heap if f[2] != "mic"]
                heapq.heapify(self.heap)
                self.mic_an.reset(smoothing=True)
            mic, tts = list(self.mic_q), list(self.tts_q)
            self.mic_q.clear()
            self.tts_q.clear()
        for arrival, chunk, speech in mic:
            for off, level, bands in self.mic_an.push(chunk, 16000, active=bool(speech)):
                self._push(arrival + off, "mic", level, bands)
        for audible_at, pcm, rate, channels in tts:
            x = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0
            if channels > 1:
                x = x[:len(x) // channels * channels].reshape(-1, channels).mean(axis=1)
            for off, level, bands in self.tts_an.push(x, rate, offset_db=self.tts_offset_db, flush=True, fresh=True):
                self._push(audible_at + off, "tts", level, bands)

    def _push(self, due, source, level, bands):
        self._seq += 1
        heapq.heappush(self.heap, (due, self._seq, source, level, bands))

    def _emit(self, now):
        """Send the frames that are due, in order, at most one per 1/max_fps; a frame far past its time is stale."""
        gap = 1.0 / max(1.0, min(40.0, self.max_fps))
        while self.heap and self.heap[0][0] <= now and now - self._last_send >= gap:
            due, _, source, level, bands = heapq.heappop(self.heap)
            if now - due > self.max_lag_s:
                self.stats["stale"] += 1
                continue
            if STATE_SOURCE.get(self.state) != source:
                continue  # that voice is not the one on the wall now
            frame = json.dumps({"t": int(time.time() * 1000), "source": source, "level": round(float(level), 3),
                                "bands": [round(float(b), 3) for b in bands]}, separators=(",", ":"))
            if len(frame.encode()) > FRAME_MAX_BYTES:
                continue
            try:
                self.ws.send_text(frame)
            except OSError as e:
                self._fail(f"send_{type(e).__name__}")
                return
            self._last_send = now
            self.stats["sent"] += 1
            if self.sent_log is not None:
                self.sent_log.append((time.time(), source, len(frame)))
            now = self.clock()

    def _run(self):
        while True:
            with self.cv:
                if self.closed:
                    break
                idle = not self.active
                if idle and not (self.ws or self.heap):
                    self.cv.wait(timeout=1.0)
                    continue
            try:
                self._tick(idle)
            except Exception as e:  # a bug here costs the wall its stream, never the listener
                self._log_once("worker", f"worker error {type(e).__name__}")
                if self.ws is not None:
                    self.ws.close()
                    self.ws = None
                self.next_try = self.clock() + self.backoff_s
                time.sleep(0.2)
        if self.ws is not None:
            self.ws.close()

    def _tick(self, idle):
        now = self.clock()
        if idle:
            # Back to idle: nothing is sent any more; close the socket and drop what was scheduled.
            if self.ws is not None:
                self.ws.close()
                self.ws = None
            self.heap = []
            with self.cv:
                self.mic_q.clear()
                self.tts_q.clear()
                self.cv.wait(timeout=0.2)
            return
        if self.ws is None:
            with self.cv:
                self.mic_q.clear()   # nothing to send to: do not analyse for a socket that is not there
                self.tts_q.clear()
            if now >= self.next_try:
                self._connect()
            else:
                with self.cv:
                    self.cv.wait(timeout=min(0.25, self.next_try - now))
            return
        self.ws.poll()
        if self.ws.closed:
            code = self.ws.close_code
            self._fail(f"close_{code}" if code else "dropped", lived=now - self.connected_at)
            return
        self._drain(now)
        self._emit(self.clock())
        if self.ws is None:
            return
        now = self.clock()
        wait = 0.1
        if self.heap:
            wait = max(0.002, min(wait, self.heap[0][0] - now, self._last_send + 1.0 / self.max_fps - now + 0.001))
        with self.cv:
            if not (self.mic_q or self.tts_q or self.closed):
                self.cv.wait(timeout=wait)

    def status(self):
        return dict(self.stats, state=self.state, connected=self.ws is not None, fails=self.fails)


class ReporterLevel(PluginBase):
    def _level_scale(self):
        try:
            return float(self.ctx.cfg_of("reporter.agentos").level_scale)
        except KeyError:
            return 8.0

    def _token_file(self):
        try:
            return expand_path(self.ctx.cfg_of("reporter.agentos").token_file, self.ctx.paths)
        except KeyError:
            return ""

    def start(self):
        c = self.cfg
        self.svc = LevelStream(
            c.url, self._token_file(), fps=c.fps, max_fps=c.max_fps, window_ms=c.window_ms, lo_hz=c.band_lo_hz,
            hi_hz=c.band_hi_hz, floor_db=c.band_floor_db, ceil_db=c.band_ceil_db, tts_offset_db=c.tts_offset_db,
            attack_ms=c.attack_ms, release_ms=c.release_ms, level_scale=self._level_scale(), max_lag_s=c.max_lag_s,
            backoff_s=c.backoff_s, backoff_max_s=c.backoff_max_s, connect_timeout_s=c.connect_timeout_s,
            send_timeout_s=c.send_timeout_s)
        rep = self.ctx.get("reporter", None)
        if rep is not None and hasattr(rep, "on_state"):
            rep.on_state.append(self.svc.on_state)
            self.ctx.effect(lambda: rep.on_state.remove(self.svc.on_state) if self.svc.on_state in rep.on_state else None,
                            "level state observer")
        self.ctx.effect(self.svc.close, "voice level stream")
        self.ctx.provide("levelstream", self.svc)

    def apply(self, changed, cfg):
        self.cfg = cfg
        s = self.svc
        s.url, s.token_file = cfg.url, self._token_file()
        s.fps, s.max_fps, s.tts_offset_db, s.max_lag_s = cfg.fps, cfg.max_fps, cfg.tts_offset_db, cfg.max_lag_s
        s.backoff_s, s.backoff_max_s = cfg.backoff_s, cfg.backoff_max_s
        s.connect_timeout_s, s.send_timeout_s = cfg.connect_timeout_s, cfg.send_timeout_s
        for an in (s.mic_an, s.tts_an):
            an.fps, an.window_ms, an.lo_hz, an.hi_hz = cfg.fps, cfg.window_ms, cfg.band_lo_hz, cfg.band_hi_hz
            an.floor_db, an.ceil_db, an.attack_ms, an.release_ms = cfg.band_floor_db, cfg.band_ceil_db, cfg.attack_ms, cfg.release_ms
            an.level_scale = self._level_scale()
            an._plan = None  # the hop, window and band masks are rebuilt on the next push

    def status(self):
        return self.svc.status()


def validate(values):
    url = values["url"]
    u = urlsplit(url)
    if u.scheme != "ws" or not u.hostname or not host_is_loopback("http://" + u.netloc):
        raise ConfigError("url must be a ws:// address on this machine (127.0.0.1 or localhost)", "url")
    if values["band_lo_hz"] >= values["band_hi_hz"]:
        raise ConfigError("band_lo_hz must be below band_hi_hz", "band_lo_hz")
    if values["band_floor_db"] >= values["band_ceil_db"]:
        raise ConfigError("band_floor_db must be below band_ceil_db", "band_floor_db")
    if values["fps"] > values["max_fps"]:
        raise ConfigError("fps must not exceed max_fps", "fps")


SPEC = PluginSpec(
    name="reporter.level", kind="reporter", version="1", machine="listener", provides=("levelstream",),
    summary="Streams the live voice level and eight bands to Agent OS for the wall.",
    create=lambda ctx, cfg: ReporterLevel(ctx, cfg), order=11, validate=validate, required=False,
    wants=("reporter",), reads=("reporter.agentos.level_scale", "reporter.agentos.token_file"),
    default_enabled=False,
    knobs=(
        Knob("url", "str", "ws://127.0.0.1:3456/api/hooks/voice-level",
             "Agent OS level stream (ws:// on this machine; the literal 127.0.0.1, the server binds IPv4 only).",
             min=1, max=200, unit="chars", applies="live"),
        Knob("fps", "float", 25.0, "Frames a second while a turn is running.", unit="fps", min=5, max=40),
        Knob("max_fps", "float", 30.0, "Most frames a second ever sent (Agent OS refuses above 40).", unit="fps", min=10,
             max=40),
        Knob("window_ms", "float", 64.0, "Length of the window each frame's bands are measured over.", unit="ms",
             min=20, max=200),
        Knob("band_lo_hz", "float", 80.0, "Low edge of the lowest band.", unit="Hz", min=20, max=400),
        Knob("band_hi_hz", "float", 8000.0, "High edge of the highest band (kept below the Nyquist rate).", unit="Hz",
             min=1000, max=12000),
        Knob("band_floor_db", "float", -60.0, "Band RMS that reads 0 (dBFS); raise it to quieten the noise.",
             unit="dBFS", min=-100, max=-10),
        Knob("band_ceil_db", "float", -24.0, "Band RMS that reads 1 (dBFS); lower it for livelier bands.",
             unit="dBFS", min=-60, max=0),
        Knob("tts_offset_db", "float", -6.0, "Added to the reply's band levels before scaling (Kokoro runs about 9 dB hotter than the AGC target).",
             unit="dB", min=-30, max=30),
        Knob("attack_ms", "float", 60.0, "Time constant of a band rising (63 percent of a step).", unit="ms", min=5,
             max=1000),
        Knob("release_ms", "float", 150.0, "Time constant of a band falling (63 percent of a step).", unit="ms", min=5,
             max=2000),
        Knob("max_lag_s", "float", 0.3, "A frame later than this is stale and dropped, not sent.", unit="s", min=0.05,
             max=2),
        Knob("backoff_s", "float", 1.0, "First wait before reconnecting; doubles on each failure.", unit="s", min=0.1,
             max=30),
        Knob("backoff_max_s", "float", 30.0, "Longest wait before reconnecting.", unit="s", min=1, max=600),
        Knob("connect_timeout_s", "float", 1.5, "Seconds a connect and handshake may take.", unit="s", min=0.2, max=10),
        Knob("send_timeout_s", "float", 1.0, "Seconds a send may block before the connection is dropped.", unit="s",
             min=0.1, max=10),
    ),
    tests=("wall/tests/plugins/test_lp_reporter_level.py",),
)
