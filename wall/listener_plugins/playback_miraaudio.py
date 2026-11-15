"""playback.miraaudio: plays and ducks through the `mira-audio` command. wav_envelope is v1's (copied, with `step`
and `scale`); MiraAudio holds the bodies of v1's Listener._audio (as `_run`) and Listener._say_file (as `say_file`)
with their values read from the config.

Night mode (owner decision 2026-11-10): while the local time is inside `night_window`, every sound this plugin plays
for Mira (replies, previews, the offline chime) is scaled by `night_gain` before it reaches `mira-audio`. With the
window empty nothing changes: no file is written and the bytes are exactly what the caller gave.

FIXED: the sub-commands duck, unduck and say FILE, and a blocking `say` while a thread feeds the reply level.
"""

import os
import signal
import tempfile
import threading
import time
import subprocess
import wave

import numpy as np

from mirakit.plugin import Knob, PluginBase, PluginSpec

from .common import RATE, expand_path, in_window, local_minute, log, read_wav_float_bytes
from .speaking import ChunkTiming, wav_seconds

LEGACY_CLASSES = ()

KILL_WAIT_S = 0.5  # how long a terminated `say` gets to exit before its group is killed


def wav_envelope(wav_bytes, step=0.1, scale=8.0):
    """[(start_s, level)] of a WAV's loudness every `step` seconds, scaled like the mic level (rms * 8, capped at 1)
    so the wall's rings read a spoken reply the same way they read a voice. Empty when the WAV is unreadable."""
    try:
        x = read_wav_float_bytes(wav_bytes)
    except (wave.Error, ValueError, EOFError):
        return []
    n = int(step * RATE)
    return [(i / RATE, min(1.0, float(np.sqrt(np.mean(x[i:i + n] ** 2))) * scale)) for i in range(0, len(x), n)]


def scale_wav(wav_bytes, gain):
    """The WAV with every 16-bit sample scaled by `gain` (header kept). None when it is not 16-bit PCM."""
    import io
    try:
        with wave.open(io.BytesIO(wav_bytes), "rb") as w:
            params = w.getparams()
            raw = w.readframes(w.getnframes())
    except (wave.Error, EOFError):
        return None
    if params.sampwidth != 2 or params.comptype != "NONE":
        return None
    x = np.frombuffer(raw, dtype="<i2").astype(np.float64) * gain
    out = np.clip(np.rint(x), -32768, 32767).astype("<i2")
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(params.nchannels)
        w.setsampwidth(2)
        w.setframerate(params.framerate)
        w.writeframes(out.tobytes())
    return buf.getvalue()


class MiraAudio:
    """The `playback` service (spec 2.2)."""

    def __init__(self, bin="mira-audio", call_timeout_s=120.0, level_lag=0.15, chime="", envelope_step_s=0.1,
                 follow_join_s=1.0, level_scale=8.0, night_window="", night_gain=0.5, caption_shift_s=0.15,
                 gapless_chunks=True, chunk_prestart_s=0.0, output_latency_s=0.3, chunk_margin_s=0.1,
                 chunk_first_serial=True):
        self.bin, self.call_timeout_s, self.level_lag, self.chime = bin, call_timeout_s, level_lag, chime
        self.envelope_step_s, self.follow_join_s, self.level_scale = envelope_step_s, follow_join_s, level_scale
        self.night_window, self.night_gain = night_window, night_gain
        self.caption_shift_s, self.gapless_chunks, self.chunk_prestart_s = caption_shift_s, gapless_chunks, chunk_prestart_s
        self.output_latency_s, self.chunk_first_serial = output_latency_s, chunk_first_serial
        self.chunk_timing = ChunkTiming(chunk_margin_s)  # shared by every reply's speaker: it learns from overlaps
        self._audible_until = 0.0  # monotonic time the clip ahead should stop being heard (caption clock, see say_file)
        self._stop_gen = 0         # bumped by stop(): a `say` that was starting when it ran is ended as soon as it exists
        self.minute_of_day = local_minute  # injectable so a test can pick the hour
        self.lock = threading.Lock()  # held by previews only (spec 2.6)
        self._say_procs = set()
        self._say_lock = threading.Lock()
        self.stopped = 0  # says cut short by stop(), for status and tests

    def _run(self, *cmd):
        # Own process group: `mira-audio say` starts the player as a child, and ending only the wrapper would leave
        # the sound playing. Only `say` is ever registered for stop(); duck and unduck are never killed.
        gen = self._stop_gen
        try:
            proc = subprocess.Popen([self.bin, *cmd], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    start_new_session=True)
        except OSError as e:
            log(f"mira-audio {cmd[0]} failed: {type(e).__name__}")
            return 1
        is_say = cmd[0] == "say"
        if is_say:
            with self._say_lock:
                self._say_procs.add(proc)
                stopped_meanwhile = self._stop_gen != gen
            if stopped_meanwhile:
                # stop() ran between the caller's decision to play and the player existing: it could not see this one.
                self._kill(proc)
        try:
            proc.communicate(timeout=self.call_timeout_s)
            return proc.returncode
        except subprocess.TimeoutExpired:
            self._kill(proc)
            proc.communicate()
            log(f"mira-audio {cmd[0]} failed: TimeoutExpired")
            return 1
        finally:
            if is_say:
                with self._say_lock:
                    self._say_procs.discard(proc)

    @staticmethod
    def _kill(proc):
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except (OSError, ProcessLookupError):
            pass
        try:
            proc.wait(timeout=KILL_WAIT_S)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (OSError, ProcessLookupError):
                pass

    def stop(self):
        """End every running `say` at once (barge-in), player child included. Returns how many were running."""
        with self._say_lock:
            self._stop_gen += 1
            self._audible_until = 0.0
            procs = list(self._say_procs)
        for proc in procs:
            if proc.poll() is None:
                self._kill(proc)
        self.stopped += len(procs)
        return len(procs)

    def call(self, *cmd):
        if self.night_window and len(cmd) > 1 and cmd[0] == "say" and in_window(self.night_window, self.minute_of_day()):
            return self._night_say(cmd)
        return self._run(*cmd)

    def _night_say(self, cmd):
        """`say FILE` with FILE's samples scaled by night_gain, through a temp copy (the chime is a shared asset)."""
        try:
            with open(cmd[1], "rb") as f:
                scaled = scale_wav(f.read(), self.night_gain)
        except OSError:
            scaled = None
        if scaled is None:
            return self._run(*cmd)
        fd, tmp = tempfile.mkstemp(suffix=".wav")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(scaled)
            return self._run("say", tmp, *cmd[2:])
        finally:
            try:
                os.unlink(tmp)
            except OSError:
                pass

    def say_file(self, path, wav, set_level, captions=None, on_caption=None):
        """mira-audio say FILE (blocking) while a thread feeds the reporter the reply's loudness in step with playback.
        `captions` is [(offset_s, text)] and `on_caption(text)` posts one.

        Two clocks. The ring level follows the launch plus `level_lag` (the player's own start-up). The captions follow
        the sound the listener can hear: launch, `level_lag`, then `output_latency_s` (the speaker's own delay, a
        Bluetooth one is a quarter of a second or more) and never earlier than the end of the clip ahead of this one, so
        a caption is not posted before its words are audible. Each caption is then posted `caption_shift_s` later still,
        which covers the post's trip to the page."""
        done = threading.Event()
        called = time.monotonic()
        dur = wav_seconds(wav)
        t0 = called + self.level_lag  # pw-play needs a moment to start
        with self._say_lock:
            cap_t0 = max(t0 + self.output_latency_s, self._audible_until)
            self._audible_until = cap_t0 + dur

        def follow():
            # The loudness is worked out here, while the player starts: on the Pi it costs a tenth of a second or more,
            # which used to be spent before the sound could begin.
            events = [(t0 + at, 0, lvl) for at, lvl in self.envelope(wav)]
            if captions and on_caption is not None:
                events += [(cap_t0 + max(0.0, off + self.caption_shift_s), 1, text) for off, text in captions]
            events.sort(key=lambda e: (e[0], e[1]))
            for at, kind, val in events:
                wait = at - time.monotonic()
                if wait > 0 and done.wait(wait):
                    return
                if kind == 0:
                    set_level(val)
                else:
                    try:
                        on_caption(val)
                    except Exception as e:  # a caption is never worth stopping the voice for
                        log(f"caption post failed: {type(e).__name__}")
            set_level(0.0)

        th = threading.Thread(target=follow, daemon=True)
        th.start()
        rc = None
        stop_gen = self._stop_gen
        try:
            rc = self.call("say", path)
        finally:
            done.set()
            th.join(timeout=self.follow_join_s)
            set_level(0.0)
        if rc == 0 and dur > 0 and stop_gen == self._stop_gen:
            # The player returns when the clip has drained, so what it took beyond the clip is its start-up: the
            # number to raise output_latency_s or the chunk margin by when words show early or clips run together.
            log(f"say start-up {int((time.monotonic() - called - dur) * 1000)} ms (clip {dur:.1f} s)")

    def envelope(self, wav):
        return wav_envelope(wav, self.envelope_step_s, self.level_scale)


class PlaybackMiraaudio(PluginBase):
    def _level_scale(self):
        try:
            return float(self.ctx.cfg_of("reporter.agentos").level_scale)
        except KeyError:
            return 8.0

    def _sync(self, cfg):
        p = self.audio
        p.bin, p.call_timeout_s, p.level_lag = cfg.bin, cfg.call_timeout_s, cfg.level_lag
        p.chime = expand_path(cfg.chime, self.ctx.paths)
        p.envelope_step_s, p.follow_join_s, p.level_scale = cfg.envelope_step_s, cfg.follow_join_s, self._level_scale()
        p.night_window, p.night_gain = cfg.night_window, cfg.night_gain
        p.caption_shift_s, p.gapless_chunks, p.chunk_prestart_s = cfg.caption_shift_s, cfg.gapless_chunks, cfg.chunk_prestart_s
        p.output_latency_s, p.chunk_first_serial = cfg.output_latency_s, cfg.chunk_first_serial
        p.chunk_timing.margin_s = cfg.chunk_margin_s

    def start(self):
        self.audio = MiraAudio()
        self._sync(self.cfg)
        self.ctx.provide("playback", self.audio)

    def apply(self, changed, cfg):
        self.cfg = cfg
        self._sync(cfg)

    def status(self):
        a = self.audio
        return {"night": bool(a.night_window and in_window(a.night_window, a.minute_of_day()))}


SPEC = PluginSpec(
    name="playback.miraaudio", kind="playback", version="1", machine="listener", provides=("playback",),
    summary="Plays replies through mira-audio, ducking the music, quieter inside the night window.",
    create=lambda ctx, cfg: PlaybackMiraaudio(ctx, cfg), order=130, reads=("reporter.agentos.level_scale",),
    knobs=(
        Knob("bin", "str", "mira-audio", "Playback and duck command.", unit="chars", min=1, max=200, arg="mira_audio",
             env="MIRA_AUDIO_BIN"),
        Knob("call_timeout_s", "float", 120.0, "Seconds one mira-audio call may take.", unit="s", min=5, max=600),
        Knob("level_lag", "float", 0.15, "Delay from say start to sound, for the ring.", unit="s", min=0, max=1,
             arg="level_lag", env="MIRA_LEVEL_LAG"),
        Knob("chime", "path", "${HERE}/assets/offline.wav", "Sound played when speech is offline.", arg="chime",
             env="MIRA_CHIME"),
        Knob("envelope_step_s", "float", 0.1, "Step of the reply level.", unit="s", min=0.05, max=0.5),
        Knob("follow_join_s", "float", 1.0, "Seconds to wait for the level thread after a say.", unit="s", min=0.1,
             max=5),
        Knob("caption_shift_s", "float", 0.15, "How much later than the audible start a caption group is posted, to cover "
             "the post's trip to the wall; raise it if words show before the voice.", unit="s",
             min=-0.5, max=1.5),
        Knob("output_latency_s", "float", 0.3, "Speaker delay after the player makes sound (Bluetooth 0.2 to 0.5 s); "
             "captions wait this long so words do not show before the voice.", unit="s", min=0, max=1.5),
        Knob("gapless_chunks", "bool", True, "Start the next spoken chunk's player as the current one's clip length has passed, "
             "so the sound carries on instead of pausing about 0.3 s between chunks."),
        Knob("chunk_prestart_s", "float", 0.0, "Launch the next chunk's player this much earlier (a gap is negative), on top "
             "of gapless_chunks; both players start up alike, so 0 is meant to be seamless.", unit="s", min=-0.3, max=0.3),
        Knob("chunk_margin_s", "float", 0.1, "Safety margin on each timed hand-off to the next chunk's player; she "
             "adds more after a measured overlap.", unit="s", min=0, max=0.5),
        Knob("chunk_first_serial", "bool", True, "Start the second chunk's player only once the first has ended: the "
             "first wakes the speaker and starts late."),
        Knob("night_window", "time_window", "", "Local time window (HH:MM-HH:MM) in which she plays more quietly; empty is off."),
        Knob("night_gain", "float", 0.5, "How loud she is inside the night window, as a share of normal.",
             unit="share", min=0.1, max=1.0),
    ),
    tests=("wall/tests/plugins/test_lp_playback_miraaudio.py",),
)
