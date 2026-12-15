"""reporter.level: the level stream (WebSocket client, band analysis, pacing, backoff) and the reporter's voice fields
(wake, source, speak_ms), against Agent OS's documented contract."""
import base64
import hashlib
import json
import socket
import struct
import threading
import time

import numpy as np
import pytest

import test_lp_common as H
from conftest import FakeServer
from listener_plugins import playback_miraaudio as pm
from listener_plugins import reporter_agentos as ra
from listener_plugins import reporter_level as rl
from mirakit.plugin import ConfigError
from mirakit.testkit import FakeCtx, cfg_for

SPEC = rl.SPEC
GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


# ------------------------------------------------------------------------------------------------ a WebSocket server

class WsServer:
    """A stdlib RFC 6455 server on 127.0.0.1. mode: "ok" reads frames; "close:CODE" accepts and closes with CODE at once;
    "stall" accepts and never reads. Records the upgrade headers, every connection's time and every text frame."""

    def __init__(self, mode="ok"):
        self.mode = mode
        self.headers, self.frames, self.connects, self.closes = [], [], [], []
        self.srv = socket.socket()
        self.srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(8)
        self.port = self.srv.getsockname()[1]
        self.url = f"ws://127.0.0.1:{self.port}/api/hooks/voice-level"
        self.alive = True
        self.conns = []
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while self.alive:
            try:
                c, _ = self.srv.accept()
            except OSError:
                return
            self.conns.append(c)
            threading.Thread(target=self._serve, args=(c,), daemon=True).start()

    def _serve(self, c):
        buf = b""
        while b"\r\n\r\n" not in buf:
            d = c.recv(4096)
            if not d:
                return
            buf += d
        head, _, rest = buf.partition(b"\r\n\r\n")
        lines = head.decode().split("\r\n")
        hdr = {k.lower(): v.strip() for k, v in (ln.split(":", 1) for ln in lines[1:])}
        self.headers.append(hdr)
        self.connects.append(time.monotonic())
        acc = base64.b64encode(hashlib.sha1(hdr["sec-websocket-key"].encode() + GUID).digest()).decode()
        c.sendall(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                   f"Sec-WebSocket-Accept: {acc}\r\n\r\n").encode())
        if self.mode.startswith("close:"):
            code = int(self.mode.split(":")[1])
            c.sendall(bytes([0x88, 2]) + struct.pack(">H", code))
            time.sleep(0.05)
            c.close()
            return
        if self.mode == "stall":
            time.sleep(60)
            return
        c.settimeout(0.1)
        while self.alive:
            try:
                d = c.recv(4096)
            except socket.timeout:
                continue
            except OSError:
                return
            if not d:
                self.closes.append(time.monotonic())
                return
            rest += d
            while len(rest) >= 2:
                op, n, off = rest[0] & 0x0F, rest[1] & 0x7F, 2
                assert rest[1] & 0x80, "a client frame must be masked"
                if n == 126:
                    if len(rest) < 4:
                        break
                    n, off = struct.unpack(">H", rest[2:4])[0], 4
                if len(rest) < off + 4 + n:
                    break
                mask = rest[off:off + 4]
                payload = bytes(b ^ mask[i & 3] for i, b in enumerate(rest[off + 4:off + 4 + n]))
                rest = rest[off + 4 + n:]
                if op == 1:
                    self.frames.append((time.monotonic(), payload.decode()))
                elif op == 8:
                    self.closes.append(time.monotonic())

    def stop(self):
        self.alive = False
        for c in self.conns:
            try:
                c.close()
            except OSError:
                pass
        self.srv.close()


@pytest.fixture
def ws():
    s = WsServer()
    yield s
    s.stop()


def _until(fn, timeout=3.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if fn():
            return True
        time.sleep(0.01)
    return fn()


def _tone(seconds, freq=1000.0, amp=0.1, rate=16000):
    t = np.arange(int(seconds * rate)) / rate
    return (amp * np.sin(2 * np.pi * freq * t)).astype(np.float32)


def _pcm(x):
    return (np.clip(x, -1, 1) * 32767).astype("<i2").tobytes()


def _stream(url, **kw):
    kw.setdefault("backoff_s", 0.2)
    kw.setdefault("backoff_max_s", 1.0)
    return rl.LevelStream(url, **kw)


# ------------------------------------------------------------------------------------------------ analysis

def test_a_frame_has_eight_bands_in_range_and_a_tone_lands_in_its_band():
    an = rl.BandAnalyzer(fps=25, window_ms=64)
    frames = an.push(_tone(1.0, freq=1000.0, amp=0.1), 16000)
    assert len(frames) == 25
    off, level, bands = frames[-1]
    assert len(bands) == 8 and all(0.0 <= b <= 1.0 for b in bands) and 0.0 <= level <= 1.0
    # 1 kHz is inside 800..1424 Hz, the fifth band; its level is rms 0.0707 * 8 as the wall ring reads it
    assert int(np.argmax(bands)) == 4 and bands[4] > 0.5
    assert level == pytest.approx(0.1 / np.sqrt(2) * 8, abs=0.02)
    assert frames[0][0] == pytest.approx(0.04, abs=1e-6) and off == pytest.approx(1.0, abs=1e-6)


def test_bands_are_log_spaced_from_80_hz_to_8_khz():
    an = rl.BandAnalyzer()
    an.push(np.zeros(2000, dtype=np.float32), 16000)
    edges = [(m.nonzero()[0][0], m.nonzero()[0][-1]) for m in an.masks]
    freqs = np.fft.rfftfreq(an.win, 1 / 16000)
    assert freqs[edges[0][0]] >= 80 and freqs[edges[-1][1]] <= 8000
    widths = [freqs[b] / max(freqs[a], 1) for a, b in edges[2:]]
    assert max(widths) / min(widths) < 1.6  # roughly equal ratios, not equal widths


def test_the_scaling_knobs_move_the_bands():
    x = _tone(0.5, amp=0.05)
    base = rl.BandAnalyzer().push(x, 16000)[-1][2][4]
    quiet = rl.BandAnalyzer(floor_db=-40.0).push(x, 16000)[-1][2][4]
    lively = rl.BandAnalyzer(ceil_db=-36.0).push(x, 16000)[-1][2][4]
    assert quiet < base < lively
    boosted = rl.BandAnalyzer().push(x, 16000, offset_db=6.0)[-1][2][4]
    assert boosted > base


def test_a_step_input_rises_within_about_60_ms_and_falls_within_about_150_ms():
    # a hop of 10 ms and a 10 ms window, so the raw step itself is sharp and the filter alone is measured
    an = rl.BandAnalyzer(fps=100, window_ms=10, attack_ms=60, release_ms=150)
    loud = an.push(_tone(1.0, amp=0.5), 16000)
    top = loud[-1][2][4]
    assert top > 0.9
    an.reset(smoothing=True)
    up = an.push(_tone(0.3, amp=0.5), 16000)
    # time constants: 63 percent of the step after attack_ms, and nearly all of it a little later
    at60 = next(b[4] for off, _, b in up if off >= 0.06)
    assert 0.55 * top <= at60 <= 0.75 * top
    assert up[-1][2][4] > 0.97 * top
    down = an.push(np.zeros(4000, dtype=np.float32), 16000)
    at150 = next(b[4] for off, _, b in down if off >= 0.15)
    assert 0.25 * top <= at150 <= 0.45 * top
    assert 0.1 * top <= down[-1][2][4] <= 0.3 * top   # 250 ms of silence: e^(-250/150) of the step is left
    # and the rise is faster than the fall
    assert next(b[4] for off, _, b in down if off >= 0.06) > 0.55 * top


def test_a_silent_chunk_reads_zero_and_falls_back_slowly():
    an = rl.BandAnalyzer(release_ms=150)
    an.push(_tone(0.5, amp=0.3), 16000)
    frames = an.push(_tone(0.2, amp=0.3), 16000, active=False)
    assert all(level == 0.0 for _, level, _ in frames)
    assert frames[0][2][4] > frames[-1][2][4] > 0.0  # released, not cut


def test_a_stereo_or_24k_reply_is_analysed_in_its_own_rate():
    an = rl.BandAnalyzer()
    x = _tone(0.5, freq=1000.0, amp=0.2, rate=24000)
    frames = an.push(x, 24000, flush=True, fresh=True)
    assert len(frames) == 13 and int(np.argmax(frames[-1][2])) == 4


# ------------------------------------------------------------------------------------------------ client and stream

def test_the_client_handshakes_with_the_bearer_token_and_no_proxy_headers_and_masks_frames(ws, tmp_path):
    tok = tmp_path / "tok"
    tok.write_text("voice-token\n")
    s = _stream(ws.url, token_file=str(tok))
    try:
        s.on_state("listening")
        assert _until(lambda: ws.headers)
        h = ws.headers[0]
        assert h["authorization"] == "Bearer voice-token" and h["host"].startswith("127.0.0.1:")
        for bad in ("x-forwarded-for", "cf-connecting-ip", "x-real-ip", "forwarded", "via", "x-forwarded-host", "origin"):
            assert bad not in h
        s.feed_mic(_tone(0.1, amp=0.1), True)
        assert _until(lambda: ws.frames)  # the server asserts the mask bit on every frame
    finally:
        s.close()


def test_frames_are_small_json_in_the_documented_shape(ws):
    s = _stream(ws.url)
    try:
        s.on_state("listening")
        _until(lambda: ws.connects)
        for _ in range(8):
            s.feed_mic(_tone(0.1, amp=0.1), True)
            time.sleep(0.1)
        assert _until(lambda: len(ws.frames) >= 10)
        for _, text in ws.frames:
            f = json.loads(text)
            assert set(f) == {"t", "source", "level", "bands"} and f["source"] == "mic"
            assert isinstance(f["t"], int) and abs(f["t"] - time.time() * 1000) < 5000
            assert 0.0 <= f["level"] <= 1.0 and len(f["bands"]) == 8 and all(0.0 <= b <= 1.0 for b in f["bands"])
            assert len(text.encode()) <= 512
        assert max(len(t.encode()) for _, t in ws.frames) < 200
    finally:
        s.close()


def test_the_frame_rate_is_about_25_a_second_and_never_above_the_cap(ws):
    s = _stream(ws.url, max_fps=30.0)
    try:
        s.on_state("listening")
        _until(lambda: ws.connects)
        t0 = time.monotonic()
        while time.monotonic() - t0 < 2.6:
            s.feed_mic(_tone(0.1, amp=0.1), True)
            time.sleep(0.1)
        time.sleep(0.2)
        times = [t for t, _ in ws.frames]
        per_sec = [sum(1 for t in times if a <= t < a + 1.0) for a in np.arange(times[0], times[0] + 2.0, 0.25)]
        assert 20 <= min(per_sec) and max(per_sec) <= 30
        # the hard server cap (40 in any second) holds even with the knobs at their top
    finally:
        s.close()
    s2 = _stream(ws.url, fps=40.0, max_fps=40.0)
    try:
        s2.on_state("listening")
        _until(lambda: len(ws.connects) >= 2)
        base = len(ws.frames)
        t0 = time.monotonic()
        while time.monotonic() - t0 < 1.5:
            s2.feed_mic(_tone(0.1, amp=0.1), True)
            time.sleep(0.1)
        times = [t for t, _ in ws.frames[base:]]
        assert max(sum(1 for t in times if a <= t < a + 1.0) for a in times) <= 40
    finally:
        s2.close()


def test_the_stream_opens_at_a_turn_and_closes_at_idle_and_sends_nothing_while_idle(ws):
    s = _stream(ws.url)
    try:
        s.feed_mic(_tone(0.1), True)
        time.sleep(0.3)
        assert not ws.connects and not ws.frames          # idle: no socket, no frames
        s.on_state("listening")
        assert _until(lambda: len(ws.connects) == 1)
        s.on_state("thinking")
        time.sleep(0.3)
        assert len(ws.connects) == 1 and not ws.closes    # the turn keeps one socket
        s.on_state("idle")
        assert _until(lambda: ws.closes)
        n = len(ws.frames)
        s.feed_mic(_tone(0.1), True)
        s.schedule_tts(_pcm(_tone(0.2, rate=24000)), 24000, 1, time.monotonic())
        time.sleep(0.4)
        assert len(ws.frames) == n and len(ws.connects) == 1
    finally:
        s.close()


def test_reply_audio_is_framed_when_it_is_audible_not_when_it_was_handed_over(ws):
    s = _stream(ws.url)
    try:
        s.on_state("speaking")
        _until(lambda: ws.connects)
        t0 = time.monotonic()
        s.schedule_tts(_pcm(_tone(0.6, amp=0.3, rate=24000)), 24000, 1, t0 + 0.5)
        assert _until(lambda: ws.frames, 3.0)
        first = ws.frames[0][0] - t0
        assert 0.5 <= first <= 0.75                       # the first hop (40 ms) of audio that starts at t0 + 0.5
        assert _until(lambda: len(ws.frames) >= 14, 3.0)
        f = json.loads(ws.frames[0][1])
        assert f["source"] == "tts" and f["level"] > 0.5
        span = ws.frames[-1][0] - ws.frames[0][0]
        assert 0.4 <= span <= 0.75                        # about 0.6 s of audio at 25 frames a second
    finally:
        s.close()


def test_barge_in_drops_scheduled_reply_frames(ws):
    s = _stream(ws.url)
    try:
        s.on_state("speaking")
        _until(lambda: ws.connects)
        s.schedule_tts(_pcm(_tone(2.0, amp=0.3, rate=24000)), 24000, 1, time.monotonic() + 0.3)
        time.sleep(0.15)
        s.clear_tts()
        s.on_state("listening")
        time.sleep(0.8)
        assert not [f for _, f in ws.frames if '"tts"' in f]
    finally:
        s.close()


def test_a_slow_consumer_never_blocks_the_producers():
    gate = threading.Event()

    class Stuck:
        def connect(self):
            pass

        def poll(self):
            pass

        closed, close_code = False, None

        def send_text(self, text):
            gate.wait(10)

        def close(self):
            pass

    s = rl.LevelStream("ws://127.0.0.1:1/x", ws_factory=lambda u, t: Stuck())
    try:
        s.on_state("listening")
        _until(lambda: s.ws is not None)
        worst = 0.0
        t0 = time.monotonic()
        for i in range(2000):
            a = time.perf_counter()
            s.feed_mic(_tone(0.1), True)
            s.schedule_tts(b"\0\0" * 2400, 24000, 1, time.monotonic())
            worst = max(worst, time.perf_counter() - a)
        assert time.monotonic() - t0 < 1.0 and worst < 0.01   # bounded queues: producers just append (or drop)
        assert len(s.mic_q) <= rl.LevelStream.MIC_Q and len(s.tts_q) <= rl.LevelStream.TTS_Q
    finally:
        gate.set()
        s.close()


def test_a_dead_agent_os_costs_the_callers_nothing_and_is_logged_once(monkeypatch):
    lines = []
    monkeypatch.setattr(rl, "log", lambda m: lines.append(m))
    s = rl.LevelStream("ws://127.0.0.1:1/x", backoff_s=0.2, backoff_max_s=0.4, connect_timeout_s=0.3)
    try:
        s.on_state("listening")
        worst = 0.0
        t0 = time.monotonic()
        while time.monotonic() - t0 < 1.5:
            a = time.perf_counter()
            s.feed_mic(_tone(0.1), True)
            worst = max(worst, time.perf_counter() - a)
            time.sleep(0.05)
        assert worst < 0.01
        assert s.stats["failures"] >= 3 and s.stats["sent"] == 0
        assert len([m for m in lines if "connect" in m]) == 1   # one line per kind per minute
    finally:
        s.close()


@pytest.mark.parametrize("code", [4401, 4503])
def test_a_refused_token_backs_off_and_is_logged_once(code, monkeypatch):
    lines = []
    monkeypatch.setattr(rl, "log", lambda m: lines.append(m))
    srv = WsServer(f"close:{code}")
    s = _stream(srv.url)
    try:
        s.on_state("listening")
        time.sleep(2.3)
        gaps = np.diff(srv.connects)
        assert 3 <= len(srv.connects) <= 5, srv.connects          # 0.2, 0.4, 0.8, 1.0 s waits, not a tight loop
        assert gaps[-1] > gaps[0] * 1.5                          # each wait is longer than the one before
        assert len([m for m in lines if f"close_{code}" in m]) == 1
        assert s.stats["sent"] == 0
    finally:
        s.close()
        srv.stop()


def test_a_connection_that_ran_for_a_while_reconnects_at_the_base_delay(ws):
    s = _stream(ws.url, backoff_s=0.2)
    try:
        s.on_state("listening")
        _until(lambda: ws.connects)
        time.sleep(0.1)
        for c in ws.conns:
            c.close()                                  # the server vanishes mid-turn
        s.connected_at -= 5.0                          # it had been up for a while
        assert _until(lambda: len(ws.connects) >= 2, 3.0)
    finally:
        s.close()


# ------------------------------------------------------------------------------------------------ plugin

def test_the_plugin_provides_the_stream_follows_the_reporter_and_cleans_up(ws):
    ctx = H.make_ctx()
    rep = ra.VoiceReporter("", "")
    ctx.provide("reporter", rep)
    spec = H.spec_named("reporter.level")
    cfg = cfg_for(spec, url=ws.url)
    ctx.cfgs[spec.name] = cfg
    p = spec.create(ctx, cfg)
    p.start()
    try:
        svc = ctx.get("levelstream")
        assert svc is p.svc and p.svc.on_state in rep.on_state
        rep.update("listening")
        assert _until(lambda: ws.connects)
        rep.update("idle")
        assert _until(lambda: ws.closes)
        assert p.status()["connected"] is False
    finally:
        for fn, _ in reversed(ctx._effects):
            fn()
        rep.close()
    assert p.svc.on_state not in rep.on_state


def test_the_defaults_and_the_validation():
    assert SPEC.default_enabled is False and not SPEC.required
    c = {k.name: k.default for k in SPEC.knobs}
    assert c["url"] == "ws://127.0.0.1:3456/api/hooks/voice-level" and c["fps"] == 25.0
    assert (c["band_lo_hz"], c["band_hi_hz"], c["attack_ms"], c["release_ms"]) == (80.0, 8000.0, 60.0, 150.0)
    rl.validate(c)
    for key, val in (("url", "http://127.0.0.1:3456/x"), ("url", "ws://example.com/x"), ("url", ""),
                     ("band_floor_db", -10.0), ("band_lo_hz", 9000.0), ("fps", 40.0)):
        bad = dict(c, **{key: val}, **({"max_fps": 30.0} if key == "fps" else {}))
        if key == "fps":
            bad["max_fps"] = 30.0
        with pytest.raises(ConfigError):
            rl.validate(bad)


def test_live_knobs_reach_the_analysers():
    plugin, ctx, cfg = H.started("reporter.level")
    try:
        H.assert_live_knobs(SPEC, plugin, {
            "url": ("ws://127.0.0.1:9/x", lambda p: p.svc.url),
            "fps": (20.0, lambda p: p.svc.mic_an.fps),
            "max_fps": (35.0, lambda p: p.svc.max_fps),
            "window_ms": (80.0, lambda p: p.svc.tts_an.window_ms),
            "band_lo_hz": (100.0, lambda p: p.svc.mic_an.lo_hz),
            "band_hi_hz": (6000.0, lambda p: p.svc.mic_an.hi_hz),
            "band_floor_db": (-50.0, lambda p: p.svc.mic_an.floor_db),
            "band_ceil_db": (-30.0, lambda p: p.svc.mic_an.ceil_db),
            "tts_offset_db": (-3.0, lambda p: p.svc.tts_offset_db),
            "attack_ms": (40.0, lambda p: p.svc.mic_an.attack_ms),
            "release_ms": (200.0, lambda p: p.svc.tts_an.release_ms),
            "max_lag_s": (0.5, lambda p: p.svc.max_lag_s),
            "backoff_s": (2.0, lambda p: p.svc.backoff_s),
            "backoff_max_s": (60.0, lambda p: p.svc.backoff_max_s),
            "connect_timeout_s": (3.0, lambda p: p.svc.connect_timeout_s),
            "send_timeout_s": (2.0, lambda p: p.svc.send_timeout_s),
        })
    finally:
        for fn, _ in reversed(ctx._effects):
            fn()


# ------------------------------------------------------------------------------------------------ the reporter's fields

@pytest.fixture
def hook():
    s = FakeServer()
    s.routes[("POST", "/h")] = lambda b, h: (200, b"{}", "application/json")
    yield s
    s.stop()


@pytest.fixture
def token(tmp_path):
    p = tmp_path / "tok"
    p.write_text("voice-token\n")
    return str(p)


def _posts(server):
    out = []
    for c in server.calls:
        d = json.loads(c["body"])
        d.pop("at")
        out.append(d)
    return out


def _wait_posts(server, n):
    assert _until(lambda: len(server.calls) >= n, 8.0)


def test_wake_source_and_speak_ms_are_in_the_right_posts_and_only_there(hook, token):
    r = ra.VoiceReporter(hook.url + "/h", token, min_gap=0.1, level_gap=0.05, voice_fields=True)
    try:
        def step(n):
            _wait_posts(hook, n)

        r.update("idle")
        step(1)
        r.mark_wake()
        r.update("listening")
        step(2)
        r.update("thinking", "what time is it")
        step(3)
        r.set_speak_ms(1800)                 # known before the speaking post: it rides on that post
        r.update("speaking", "what time is it", "", fast=True)
        step(4)
        r.set_speak_ms(1800)                 # unchanged: no post of its own
        r.set_speak_ms(4200)                 # the total grew: one more speaking post carrying it
        step(5)
        r.update("speaking", "what time is it", "It is three.", fast=True)
        step(6)
        r.update("idle", "what time is it", "It is three.")
        r.close()
        posts = _posts(hook)
        by = [(p["state"], p.get("wake"), p.get("source"), p.get("speak_ms")) for p in posts]
        assert by[0] == ("idle", None, None, None)
        assert by[1] == ("listening", True, "mic", None)
        assert by[2] == ("thinking", None, None, None)
        speaking = [b for b in by if b[0] == "speaking"]
        assert speaking[0] == ("speaking", None, "tts", 1800) and speaking[-1][3] == 4200
        assert all(b[1] is None and b[2] == "tts" for b in speaking)
        assert by[-1] == ("idle", None, None, None)
        assert sum(1 for b in by if b[1]) == 1                 # the wake is a one-shot
    finally:
        r.close()


def test_a_level_repeat_does_not_repeat_the_wake_but_keeps_the_source(hook, token):
    r = ra.VoiceReporter(hook.url + "/h", token, min_gap=0.1, level_gap=0.05, voice_fields=True)
    try:
        r.mark_wake()
        r.update("listening")
        _wait_posts(hook, 1)
        for lvl in (0.3, 0.6, 0.9):
            r.set_level(lvl)
            time.sleep(0.12)
        assert _until(lambda: len(hook.calls) >= 3, 5.0)
        posts = _posts(hook)
        assert posts[0].get("wake") is True
        assert all("wake" not in p and p["source"] == "mic" and p["state"] == "listening" for p in posts[1:])
    finally:
        r.close()


def test_without_the_voice_fields_the_posts_are_exactly_the_old_ones(hook, token):
    r = ra.VoiceReporter(hook.url + "/h", token, min_gap=0.1)
    try:
        r.mark_wake()
        r.update("listening")
        r.set_speak_ms(2000)
        r.update("speaking", "x", "y")
        r.update("idle")
        r.close()
        for p in _posts(hook):
            assert not ({"wake", "source", "speak_ms"} & set(p))
    finally:
        r.close()


def test_a_listening_post_that_repeats_the_last_state_still_carries_a_wake(hook, token):
    r = ra.VoiceReporter(hook.url + "/h", token, min_gap=0.1, voice_fields=True)
    try:
        r.update("listening")
        _wait_posts(hook, 1)
        r.mark_wake()
        r.update("listening")          # same key as the last post, but the wake word was just heard
        r.close()
        assert [p.get("wake") for p in _posts(hook)] == [None, True]
    finally:
        r.close()


def test_state_observers_are_told_and_a_broken_one_cannot_hurt_the_reporter(token):
    seen = []
    r = ra.VoiceReporter("", token, voice_fields=True)
    try:
        r.on_state.append(lambda state, wake: (_ for _ in ()).throw(RuntimeError("boom")))
        r.on_state.append(lambda state, wake: seen.append((state, wake)))
        r.mark_wake()
        r.update("listening")
        r.update("thinking")
        assert seen == [("listening", True), ("thinking", False)]
    finally:
        r.close()


def test_the_voice_fields_are_off_by_default_and_follow_the_knob():
    plugin, ctx, cfg = H.started("reporter.agentos", url="")
    try:
        assert plugin.rep.voice_fields is False
        plugin.apply({"voice_fields": True}, cfg.replace(voice_fields=True))
        assert plugin.rep.voice_fields is True
    finally:
        plugin.rep.close()


# ------------------------------------------------------------------------------------------------ playback and speaker hooks

def test_the_player_hands_each_clip_to_the_stream_for_the_moment_it_is_audible(tmp_path):
    got = []

    class Lv:
        def schedule_tts(self, pcm, rate, channels, audible_at):
            got.append((len(pcm), rate, channels, audible_at))

    script = tmp_path / "mira-audio"
    script.write_text("#!/bin/sh\ncat > /dev/null\n")
    script.chmod(0o755)
    a = pm.MiraAudio(bin=str(script), stream_play=True, stream_lag_s=0.1, output_latency_s=0.3)
    a.levels = lambda: Lv()
    st = a.open_stream()
    wav = H.wav_bytes_16((_tone(0.2, rate=24000) * 32767), rate=24000)
    t0 = time.monotonic()
    st.play("c", wav, st.pcm_of(wav), lambda v: None)
    st.finish()
    assert len(got) == 1 and got[0][1:3] == (24000, 1) and got[0][0] == 4800 * 2
    assert got[0][3] == pytest.approx(t0 + 0.1 + 0.3, abs=0.06)   # start of the playhead plus the speaker's delay
    # a failing stream never reaches the voice
    a.levels = lambda: (_ for _ in ()).throw(RuntimeError("x"))
    a.note_levels(b"\0\0", 24000, 1, 0.0)
