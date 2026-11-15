"""playback.miraaudio: wav_envelope and the MiraAudio bodies copied from v1, plus the night window (addendum 1)."""
import io
import os
import time
import wave

import numpy as np
import pytest

import test_lp_common as H
from conftest import FakeServer  # noqa: F401
from listener_plugins import playback_miraaudio as pm
from golden.fakes import TTS_WAV

SPEC = pm.SPEC


def _fake_audio(tmp_path, sleep=0.0, code=0):
    """A `mira-audio` stand-in: logs argv, keeps a copy of every WAV it is asked to `say`."""
    log = tmp_path / "audio.log"
    keep = tmp_path / "said"
    keep.mkdir(exist_ok=True)
    script = tmp_path / "mira-audio"
    script.write_text(f"""#!/bin/sh
echo "$@" >> "{log}"
if [ "$1" = say ]; then
  n=$(ls "{keep}" | wc -l | tr -d ' ')
  cp "$2" "{keep}/say_$n.wav"
fi
sleep {sleep}
exit {code}
""")
    script.chmod(0o755)
    return str(script), log, keep


def _wav(peak=20000, seconds=0.5, rate=22050, freq=300.0, width=2):
    t = np.arange(int(seconds * rate)) / rate
    x = (np.sin(2 * np.pi * freq * t) * peak).astype("<i2")
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(width)
        w.setframerate(rate)
        w.writeframes(x.tobytes() if width == 2 else (x >> 8).astype("i1").tobytes())
    return buf.getvalue()


def _peak(wav_bytes):
    with wave.open(io.BytesIO(wav_bytes), "rb") as w:
        return int(np.max(np.abs(np.frombuffer(w.readframes(w.getnframes()), dtype="<i2"))))


def _say(audio, tmp_path, wav, name="reply.wav"):
    p = tmp_path / name
    p.write_bytes(wav)
    levels = []
    audio.say_file(str(p), wav, levels.append)
    return p, levels


# ------------------------------------------------------------------------------ v1 equivalence

def test_wav_envelope_equals_v1():
    for wav in (TTS_WAV, _wav(), H.CALENDAR_WAV.read_bytes(), b"not a wav", b""):
        assert pm.wav_envelope(wav) == H.v1.wav_envelope(wav)
        assert pm.wav_envelope(wav, 0.1, 8.0) == H.v1.wav_envelope(wav, 0.1)
    assert pm.wav_envelope(TTS_WAV, 0.25, 4.0) != pm.wav_envelope(TTS_WAV)


def test_call_return_codes_and_failures_match_v1(tmp_path):
    script, log, _ = _fake_audio(tmp_path)
    audio = pm.MiraAudio(bin=script)
    assert audio.call("duck") == 0 and audio.call("unduck") == 0
    assert log.read_text().split() == ["duck", "unduck"]
    # a missing binary and a timeout are both rc 1, never an exception
    assert pm.MiraAudio(bin=str(tmp_path / "nope")).call("duck") == 1
    (tmp_path / "slow").mkdir()
    slow, _, _ = _fake_audio(tmp_path / "slow", sleep=5)
    t0 = time.monotonic()
    assert pm.MiraAudio(bin=slow, call_timeout_s=0.3).call("say", "x") == 1
    assert time.monotonic() - t0 < 4
    (tmp_path / "f").mkdir()
    failing, _, _ = _fake_audio(tmp_path / "f", code=3)
    assert pm.MiraAudio(bin=failing).call("duck") == 3 == H.v1.Listener._audio(
        type("L", (), {"a": type("A", (), {"mira_audio": failing})()})(), "duck")


def test_say_file_feeds_the_envelope_and_ends_at_zero(tmp_path):
    script, log, keep = _fake_audio(tmp_path, sleep=0.6)
    audio = pm.MiraAudio(bin=script, level_lag=0.0)
    p, levels = _say(audio, tmp_path, TTS_WAV)
    want = H.v1.wav_envelope(TTS_WAV)
    assert [round(v, 6) for v in levels[:len(want)]] == [round(v, 6) for _, v in want]
    assert levels[len(want):] and set(levels[len(want):]) == {0.0}  # the follower's end, then the finally
    assert (keep / "say_0.wav").read_bytes() == TTS_WAV  # window empty: the bytes are untouched
    assert log.read_text().split() == ["say", str(p)]


def test_a_failing_say_still_zeroes_the_level(tmp_path):
    audio = pm.MiraAudio(bin=str(tmp_path / "nope"), level_lag=0.0)
    p, levels = _say(audio, tmp_path, TTS_WAV)
    assert levels[-1] == 0.0


def test_lock_is_a_plain_lock_for_previews():
    audio = pm.MiraAudio()
    assert audio.lock.acquire(False) and not audio.lock.acquire(False)
    audio.lock.release()


# ---------------------------------------------------------------------------------- night window

class Clock:
    def __init__(self, hh, mm=0):
        self.t = hh * 60 + mm

    def __call__(self):
        return self.t


def _night(tmp_path, window="23:00-06:00", gain=0.5, hh=23, mm=30):
    script, log, keep = _fake_audio(tmp_path)
    audio = pm.MiraAudio(bin=script, level_lag=0.0, night_window=window, night_gain=gain)
    audio.minute_of_day = Clock(hh, mm)
    return audio, log, keep


def test_outside_the_window_the_bytes_handed_over_equal_the_input(tmp_path):
    audio, log, keep = _night(tmp_path, hh=12)
    wav = _wav()
    p, _ = _say(audio, tmp_path, wav)
    assert (keep / "say_0.wav").read_bytes() == wav
    assert log.read_text().split() == ["say", str(p)]  # the very same path, no temp copy


def test_inside_the_window_the_peak_is_scaled_and_the_header_stays_valid(tmp_path):
    audio, log, keep = _night(tmp_path, gain=0.5, hh=23, mm=30)
    wav = _wav(peak=20000)
    _say(audio, tmp_path, wav)
    got = (keep / "say_0.wav").read_bytes()
    assert abs(_peak(got) - _peak(wav) * 0.5) <= _peak(wav) * 0.5 * 0.01  # within 1 percent
    with wave.open(io.BytesIO(got), "rb") as a, wave.open(io.BytesIO(wav), "rb") as b:
        assert a.getparams() == b.getparams()
        assert a.getnframes() == b.getnframes()
    assert log.read_text().split()[0] == "say" and log.read_text().split()[1] != str(tmp_path / "reply.wav")
    assert not list(tmp_path.glob("tmp*.wav"))  # the temp copy is removed


@pytest.mark.parametrize("gain", [0.1, 0.3, 0.75, 1.0])
def test_scale_tracks_night_gain(tmp_path, gain):
    audio, _, keep = _night(tmp_path, gain=gain)
    wav = _wav(peak=24000)
    _say(audio, tmp_path, wav)
    want = _peak(wav) * gain
    assert abs(_peak((keep / "say_0.wav").read_bytes()) - want) <= want * 0.01 + 1


@pytest.mark.parametrize("hh,mm,inside", [(23, 0, True), (23, 59, True), (0, 0, True), (3, 15, True), (5, 59, True),
                                          (6, 0, False), (12, 0, False), (22, 59, False)])
def test_a_window_that_wraps_midnight(tmp_path, hh, mm, inside):
    audio, _, keep = _night(tmp_path, window="23:00-06:00", hh=hh, mm=mm)
    wav = _wav(peak=20000)
    _say(audio, tmp_path, wav)
    scaled = abs(_peak((keep / "say_0.wav").read_bytes()) - _peak(wav) / 2) <= 100
    assert scaled is inside


def test_an_empty_window_is_off_no_resampling_no_extra_writes(tmp_path, monkeypatch):
    audio, log, keep = _night(tmp_path, window="", hh=23, mm=30)
    monkeypatch.setattr(pm.tempfile, "mkstemp", lambda *a, **k: pytest.fail("a temp file was written with the window off"))
    monkeypatch.setattr(pm, "scale_wav", lambda *a, **k: pytest.fail("audio was resampled with the window off"))
    wav = _wav()
    p, _ = _say(audio, tmp_path, wav)
    assert (keep / "say_0.wav").read_bytes() == wav and log.read_text().split() == ["say", str(p)]


def test_the_chime_is_scaled_through_a_copy_and_the_asset_is_left_alone(tmp_path):
    audio, log, keep = _night(tmp_path, gain=0.4)
    chime = tmp_path / "offline.wav"
    chime.write_bytes(_wav(peak=30000))
    before = chime.read_bytes()
    assert audio.call("say", str(chime)) == 0
    assert abs(_peak((keep / "say_0.wav").read_bytes()) - _peak(before) * 0.4) <= _peak(before) * 0.4 * 0.01
    assert chime.read_bytes() == before


def test_duck_and_unduck_are_never_touched(tmp_path):
    audio, log, _ = _night(tmp_path)
    audio.call("duck")
    audio.call("unduck")
    assert log.read_text().split() == ["duck", "unduck"]


def test_unscalable_audio_plays_unchanged(tmp_path):
    audio, log, keep = _night(tmp_path)
    p = tmp_path / "x.wav"
    p.write_bytes(b"this is not a wav file")
    assert audio.call("say", str(p)) == 0
    assert (keep / "say_0.wav").read_bytes() == b"this is not a wav file"
    audio.call("say", str(tmp_path / "missing.wav"))  # a missing file goes straight to mira-audio, like before
    assert log.read_text().split()[-2:] == ["say", str(tmp_path / "missing.wav")]
    eight = tmp_path / "w8.wav"
    eight.write_bytes(_wav(width=1))
    assert audio.call("say", str(eight)) == 0
    assert (keep / "say_1.wav").read_bytes() == eight.read_bytes()


def test_scale_wav_clips_and_keeps_sample_count():
    wav = _wav(peak=32767)
    out = pm.scale_wav(wav, 1.0)
    assert out == wav or (out is not None and _peak(out) == _peak(wav))
    louder = pm.scale_wav(wav, 2.0)
    assert _peak(louder) == 32767 and len(louder) == len(wav)
    assert pm.scale_wav(b"junk", 0.5) is None


def test_the_window_is_read_at_play_time_so_a_live_change_applies_at_once(tmp_path):
    audio, _, keep = _night(tmp_path, window="", hh=23, mm=30)
    wav = _wav(peak=20000)
    _say(audio, tmp_path, wav)
    audio.night_window = "23:00-06:00"
    _say(audio, tmp_path, wav, "second.wav")
    assert (keep / "say_0.wav").read_bytes() == wav
    assert abs(_peak((keep / "say_1.wav").read_bytes()) - _peak(wav) / 2) <= 100


# --------------------------------------------------------------------------------------- plugin

def test_plugin_provides_playback_with_defaults_equal_to_v1():
    plugin, ctx, cfg = H.started("playback.miraaudio")
    a = ctx.get("playback")
    assert (a.bin, a.call_timeout_s, a.level_lag, a.envelope_step_s, a.follow_join_s, a.level_scale) == (
        "mira-audio", 120.0, 0.15, 0.1, 1.0, 8.0)
    assert a.chime == str(ctx.paths.here / "assets" / "offline.wav")
    assert a.night_window == "" and a.night_gain == 0.5 and a.envelope(TTS_WAV) == H.v1.wav_envelope(TTS_WAV)


def test_level_scale_is_read_from_the_reporter_config():
    ctx = H.make_ctx()
    ctx.cfgs["reporter.agentos"] = ctx.cfgs["reporter.agentos"].replace(level_scale=4.0)
    plugin, ctx, _ = H.started("playback.miraaudio", ctx=ctx)
    a = ctx.get("playback")
    assert a.level_scale == 4.0
    assert a.envelope(TTS_WAV) == pm.wav_envelope(TTS_WAV, 0.1, 4.0)
    ctx.cfgs["reporter.agentos"] = ctx.cfgs["reporter.agentos"].replace(level_scale=16.0)
    plugin.apply({"reporter.agentos.level_scale": 16.0}, plugin.cfg)
    assert a.level_scale == 16.0 and "reporter.agentos.level_scale" in SPEC.reads


def test_live_knobs_apply():
    plugin, ctx, _ = H.started("playback.miraaudio")
    a = ctx.get("playback")
    H.assert_live_knobs(SPEC, plugin, {
        "bin": ("other-audio", lambda p: a.bin), "call_timeout_s": (30.0, lambda p: a.call_timeout_s),
        "level_lag": (0.3, lambda p: a.level_lag), "chime": ("/x/c.wav", lambda p: a.chime),
        "envelope_step_s": (0.2, lambda p: a.envelope_step_s), "follow_join_s": (2.0, lambda p: a.follow_join_s),
        "night_window": ("22:00-07:00", lambda p: a.night_window), "night_gain": (0.25, lambda p: a.night_gain),
        "caption_shift_s": (0.4, lambda p: a.caption_shift_s), "gapless_chunks": (False, lambda p: a.gapless_chunks),
        "chunk_prestart_s": (0.1, lambda p: a.chunk_prestart_s),
        "output_latency_s": (0.5, lambda p: a.output_latency_s), "chunk_margin_s": (0.2, lambda p: a.chunk_timing.margin_s),
        "chunk_first_serial": (False, lambda p: a.chunk_first_serial),
        "stream_play": (False, lambda p: a.stream_play), "stream_rate": (22050, lambda p: a.stream_rate),
        "stream_lag_s": (0.2, lambda p: a.stream_lag_s), "duck_wait_s": (1.0, lambda p: a.duck_wait_s),
        "stream_drain_s": (9.0, lambda p: a.stream_drain_s)})
    assert not [k for k in SPEC.knobs if k.applies != "live"]


def test_night_knob_definitions_follow_the_addendum():
    k = {x.name: x for x in SPEC.knobs}
    assert (k["night_window"].type, k["night_window"].default, k["night_window"].applies, k["night_window"].agent) == (
        "time_window", "", "live", "deny")
    g = k["night_gain"]
    assert (g.type, g.default, g.min, g.max, g.applies, g.agent) == ("float", 0.5, 0.1, 1.0, "live", "deny")
    assert g.description == "How loud she is inside the night window, as a share of normal."
    assert "owner" not in g.description.lower()


def test_status_reports_night_without_text(tmp_path):
    plugin, ctx, _ = H.started("playback.miraaudio", night_window="23:00-06:00")
    a = ctx.get("playback")
    a.minute_of_day = Clock(1)
    assert plugin.status() == {"night": True}
    a.minute_of_day = Clock(12)
    assert plugin.status() == {"night": False}


# ------------------------------------------------------------------------- stop() for barge-in (2026-11-11)

def _slow_say_bin(tmp_path):
    """A mira-audio whose `say` starts a long-running child of its own, like the real helper's pw-play, and records the
    child's pid; duck and unduck return at once."""
    import stat
    log, pidfile = tmp_path / "log", tmp_path / "child.pid"
    b = tmp_path / "mira-audio"
    b.write_text(f"""#!/bin/sh
echo "$1" >> "{log}"
if [ "$1" = say ]; then
  sleep 30 &
  echo $! > "{pidfile}"
  wait
fi
exit 0
""")
    b.chmod(b.stat().st_mode | stat.S_IEXEC)
    return b, log, pidfile


def _alive(pid):
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def test_stop_ends_a_running_say_and_its_player_child_at_once(tmp_path):
    import threading
    import time
    b, log, pidfile = _slow_say_bin(tmp_path)
    a = pm.MiraAudio(bin=str(b))
    rc = []
    th = threading.Thread(target=lambda: rc.append(a.call("say", "x.wav")))
    th.start()
    for _ in range(100):
        if pidfile.exists() and pidfile.read_text().strip():
            break
        time.sleep(0.05)
    child = int(pidfile.read_text())
    assert _alive(child)
    t0 = time.monotonic()
    assert a.stop() == 1
    th.join(5)
    assert not th.is_alive() and time.monotonic() - t0 < 1.5
    time.sleep(0.2)
    assert not _alive(child), "the player child kept playing after stop()"
    assert rc and rc[0] != 0


def test_stop_never_touches_duck_or_unduck_and_is_a_noop_when_idle(tmp_path):
    import threading
    import time
    b, log, pidfile = _slow_say_bin(tmp_path)
    a = pm.MiraAudio(bin=str(b))
    assert a.stop() == 0
    assert a.call("duck") == 0 and a.call("unduck") == 0
    assert a._say_procs == set()
    # a duck running while a say is stopped is left alone
    th = threading.Thread(target=lambda: a.call("say", "x.wav"))
    th.start()
    for _ in range(100):
        if pidfile.exists() and pidfile.read_text().strip():
            break
        time.sleep(0.05)
    a.stop()
    th.join(5)
    assert a.call("unduck") == 0 and log.read_text().split() == ["duck", "unduck", "say", "unduck"]


def test_a_say_that_outlives_call_timeout_is_killed_with_its_child(tmp_path):
    import time
    b, log, pidfile = _slow_say_bin(tmp_path)
    a = pm.MiraAudio(bin=str(b), call_timeout_s=0.6)
    assert a.call("say", "x.wav") == 1
    time.sleep(0.2)
    assert not _alive(int(pidfile.read_text()))


# ------------------------------------------------------------------ captions follow the sound, not the launch (2026-11-15)

def _caption_times(audio, tmp_path, wav, captions, name="c.wav"):
    """say_file one clip and return [(seconds after the call began, caption text)] as they were posted."""
    p = tmp_path / name
    p.write_bytes(wav)
    posted, t0 = [], time.monotonic()
    audio.say_file(str(p), wav, lambda v: None, captions=captions,
                   on_caption=lambda text: posted.append((round(time.monotonic() - t0, 3), text)))
    return posted


def test_a_caption_waits_for_the_speakers_output_latency(tmp_path):
    # On the Bluetooth speaker the sound comes about a quarter of a second after the player produces it; a caption posted
    # on the launch clock showed its words that long before the voice.
    script, _, _ = _fake_audio(tmp_path, sleep=1.0)
    audio = pm.MiraAudio(bin=script, level_lag=0.1, caption_shift_s=0.0, output_latency_s=0.4)
    posted = _caption_times(audio, tmp_path, _wav(seconds=0.8), [(0.0, "first words"), (0.4, "next words")])
    assert [t for _, t in posted] == ["first words", "next words"]
    assert posted[0][0] >= 0.48 and posted[1][0] >= posted[0][0] + 0.35   # 0.1 start-up + 0.4 latency, then the offsets


def test_zero_output_latency_is_the_old_launch_clock(tmp_path):
    script, _, _ = _fake_audio(tmp_path, sleep=0.6)
    audio = pm.MiraAudio(bin=script, level_lag=0.1, caption_shift_s=0.15, output_latency_s=0.0)
    posted = _caption_times(audio, tmp_path, _wav(seconds=0.5), [(0.0, "words")])
    assert 0.2 <= posted[0][0] <= 0.4


def test_a_caption_never_shows_before_the_clip_ahead_has_ended(tmp_path):
    # Two players launched close together (chunk_prestart_s, or a slow first player): the second clip's words must not be
    # posted while the first one is still being heard.
    import threading
    script, _, _ = _fake_audio(tmp_path, sleep=0.9)
    audio = pm.MiraAudio(bin=script, level_lag=0.0, caption_shift_s=0.0, output_latency_s=0.2)
    out = {}

    def say(name, delay):
        time.sleep(delay)
        out[name] = _caption_times(audio, tmp_path, _wav(seconds=0.8), [(0.0, name)], name=name + ".wav")

    a = threading.Thread(target=say, args=("a", 0.0))
    b = threading.Thread(target=say, args=("b", 0.3))
    a.start(); b.start(); a.join(); b.join()
    # a's words are due at 0.2 and last 0.8 s, so b's (launched at 0.3, due 0.5 by its own clock) wait until 1.0
    b_posted_at = 0.3 + out["b"][0][0]
    assert b_posted_at >= 0.95


def test_stop_reaches_a_say_that_was_still_starting(tmp_path):
    # stop() can run between the decision to play and the player existing (it only sees registered players): that player
    # must not sound after a barge-in.
    b, log, pidfile = _slow_say_bin(tmp_path)
    a = pm.MiraAudio(bin=str(b))
    real = pm.subprocess.Popen

    def popen_then_stop(*args, **kw):
        proc = real(*args, **kw)
        a.stop()
        return proc

    pm.subprocess.Popen = popen_then_stop
    try:
        t0 = time.monotonic()
        a.call("say", "x.wav")
    finally:
        pm.subprocess.Popen = real
    assert time.monotonic() - t0 < 2.0
    time.sleep(0.2)
    if pidfile.exists() and pidfile.read_text().strip():
        assert not _alive(int(pidfile.read_text()))


def test_the_new_playback_knobs_have_bluetooth_sane_defaults():
    k = {x.name: x for x in SPEC.knobs}
    assert (k["output_latency_s"].default, k["chunk_margin_s"].default, k["chunk_first_serial"].default) == (0.3, 0.1, True)
    assert all(k[n].applies == "live" for n in ("output_latency_s", "chunk_margin_s", "chunk_first_serial"))


# -- the reply's player (say-stream) -----------------------------------------------------------------------------------

def _fake_stream_audio(tmp_path, mode="keep", sleep=0.0, code=0):
    """A `mira-audio` whose say-stream copies its stdin to a file (`keep`), or exits at once with `code` (`die`)."""
    out = tmp_path / "stream.pcm"
    log = tmp_path / "stream.log"
    script = tmp_path / "mira-audio"
    if mode == "keep":
        body = f'echo "$@" >> "{log}"\ncat > "{out}"\nsleep {sleep}\nexit 0'
    elif mode == "hang":
        body = f'echo "$@" >> "{log}"\nexec sleep 30'
    else:
        body = f'echo "$@" >> "{log}"\nexit {code}'
    script.write_text("#!/bin/sh\n" + body + "\n")
    script.chmod(0o755)
    return str(script), out, log


def _pcm_wav(seconds=0.2, rate=24000, freq=300.0, peak=20000, channels=1):
    return _wav(peak=peak, seconds=seconds, rate=rate, freq=freq)


def _stream_audio(tmp_path, **kw):
    mode = kw.pop("mode", "keep")
    script, out, log = _fake_stream_audio(tmp_path, mode, kw.pop("sleep", 0.0), kw.pop("code", 0))
    a = pm.MiraAudio(bin=script, stream_play=True, **kw)
    return a, out, log


def test_a_stream_is_started_with_the_rate_and_takes_the_clips_back_to_back(tmp_path):
    a, out, log = _stream_audio(tmp_path)
    st = a.open_stream()
    assert st is not None and st.alive() in (True, False)
    w1, w2 = _pcm_wav(0.2, freq=200), _pcm_wav(0.3, freq=400)
    levels = []
    for i, w in enumerate((w1, w2)):
        pcm = st.pcm_of(w)
        assert pcm is not None
        st.play(f"c{i}", w, pcm, levels.append)
    lost = st.finish(set_level=levels.append)
    assert lost == []
    assert log.read_text().split() == ["say-stream", "24000", "1"]
    assert out.read_bytes() == pm.wav_pcm(w1)[0] + pm.wav_pcm(w2)[0]
    assert levels[-1] == 0.0 and st.written == 2 and not a._say_procs


def test_the_playhead_joins_clips_and_starts_an_idle_player_after_the_lag(tmp_path):
    a, out, log = _stream_audio(tmp_path, stream_lag_s=0.1)
    st = a.open_stream()
    t0 = time.monotonic()
    st.play("a", _pcm_wav(0.4), st.pcm_of(_pcm_wav(0.4)), lambda v: None)
    first_end = st.head_end
    assert first_end == pytest.approx(t0 + 0.1 + 0.4, abs=0.08)
    st.play("b", _pcm_wav(0.2), st.pcm_of(_pcm_wav(0.2)), lambda v: None)
    assert st.head_end == pytest.approx(first_end + 0.2, abs=0.005)    # no gap, no overlap
    st.finish()
    time.sleep(0.05)
    # the player went quiet: the next clip is not queued behind a past playhead
    st2 = a.open_stream()
    time.sleep(0.5)
    n = time.monotonic()
    st2.play("c", _pcm_wav(0.2), st2.pcm_of(_pcm_wav(0.2)), lambda v: None)
    assert st2.head_end == pytest.approx(n + 0.1 + 0.2, abs=0.08)
    st2.finish()


def test_captions_follow_the_playhead_and_the_speaker_delay(tmp_path):
    a, out, log = _stream_audio(tmp_path, stream_lag_s=0.05, output_latency_s=0.2, caption_shift_s=0.0)
    st = a.open_stream()
    posted = []
    t0 = time.monotonic()
    w = _pcm_wav(0.3)
    st.play("c", w, st.pcm_of(w), lambda v: None, captions=[(0.0, "first words"), (0.15, "more")],
            on_caption=lambda txt: posted.append((txt, time.monotonic() - t0)))
    st.finish(lambda: True)
    assert [t for t, _ in posted] == ["first words", "more"]
    assert posted[0][1] == pytest.approx(0.05 + 0.2, abs=0.1) and posted[1][1] - posted[0][1] == pytest.approx(0.15, abs=0.08)


def test_a_clip_at_another_rate_or_width_is_not_taken_as_it_is(tmp_path):
    a, out, log = _stream_audio(tmp_path)
    st = a.open_stream()
    assert st.pcm_of(_pcm_wav(0.2, rate=22050)) is None
    assert st.pcm_of(b"not a wav") is None
    st.finish()


def test_night_gain_scales_the_pcm_of_a_stream(tmp_path):
    a, out, log = _stream_audio(tmp_path, night_window="00:00-23:59", night_gain=0.5)
    st = a.open_stream()
    w = _pcm_wav(0.2, peak=20000)
    st.play("c", w, st.pcm_of(w), lambda v: None)
    st.finish()
    got = np.frombuffer(out.read_bytes(), dtype="<i2")
    assert int(np.max(np.abs(got))) == pytest.approx(10000, abs=2)
    other = tmp_path / "day"
    other.mkdir()
    a2, out2, _ = _stream_audio(other, night_window="")
    st2 = a2.open_stream()
    st2.play("c", w, st2.pcm_of(w), lambda v: None)
    st2.finish()
    assert int(np.max(np.abs(np.frombuffer(out2.read_bytes(), dtype="<i2")))) == 20000


def test_a_player_that_dies_gives_the_unplayed_clips_back_and_is_not_tried_again(tmp_path):
    a, out, log = _stream_audio(tmp_path, mode="die", code=2, stream_retry_s=60.0)
    st = a.open_stream()
    time.sleep(0.2)                                   # the old mira-audio has printed its usage and gone
    w = _pcm_wav(0.2)
    st.play("one", w, st.pcm_of(w), lambda v: None)
    st.play("two", w, st.pcm_of(w), lambda v: None)
    lost = st.finish()
    assert [t for t, _ in lost] == ["one", "two"]
    assert a.open_stream() is None and a._stream_off_until > time.monotonic() + 30
    a._stream_off_until = 0.0
    assert a.open_stream() is not None                # a changed setting (or the time) lets it try again


def test_stream_play_off_and_a_missing_binary_give_no_stream(tmp_path):
    assert pm.MiraAudio(bin="mira-audio").open_stream() is None
    a = pm.MiraAudio(bin=str(tmp_path / "nope"), stream_play=True)
    assert a.open_stream() is None and a._stream_off_until > time.monotonic()


def test_stop_ends_a_stream_at_once_and_a_dead_turn_loses_nothing_to_replay(tmp_path):
    a, out, log = _stream_audio(tmp_path, mode="hang")
    st = a.open_stream()
    w = _pcm_wav(0.2)
    st.play("c", w, st.pcm_of(w), lambda v: None)
    time.sleep(0.15)
    t0 = time.monotonic()
    assert a.stop() == 1
    lost = st.finish(lambda: False)
    assert time.monotonic() - t0 < 2.0 and lost == [] and st.proc.poll() is not None


def test_a_stream_opened_while_stop_ran_is_ended_as_it_starts(tmp_path, monkeypatch):
    a, out, log = _stream_audio(tmp_path, mode="hang")
    real = pm.subprocess.Popen

    def popen_then_stop(*args, **kw):
        proc = real(*args, **kw)
        a._stop_gen += 1               # stop() ran between the decision to play and the player existing (see _run)
        return proc

    monkeypatch.setattr(pm.subprocess, "Popen", popen_then_stop)
    st = a.open_stream()
    assert st is not None
    st.proc.wait(timeout=3)            # it was ended, not left sounding over the next turn
    assert st.proc.returncode is not None
    st.finish(lambda: False)


def test_the_stream_keeps_a_say_file_unchanged(tmp_path):
    script, log, keep = _fake_audio(tmp_path)
    a = pm.MiraAudio(bin=script, stream_play=True)
    p, levels = _say(a, tmp_path, _wav(seconds=0.3))
    assert log.read_text().split()[:1] == ["say"] and levels[-1] == 0.0


def test_a_stream_without_captions_does_not_wait_for_the_speaker_delay_after_the_player_is_done(tmp_path):
    a, out, log = _stream_audio(tmp_path, stream_lag_s=0.05, output_latency_s=0.5, caption_shift_s=0.3)
    st = a.open_stream()
    w = _pcm_wav(0.2)
    t0 = time.monotonic()
    st.play("c", w, st.pcm_of(w), lambda v: None)
    st.finish(set_level=lambda v: None)
    assert time.monotonic() - t0 < 0.6      # the clip ends at 0.25 s; the 0.8 s of caption delay only applies to captions
    other = tmp_path / "cap"
    other.mkdir()
    a2, out2, _ = _stream_audio(other, stream_lag_s=0.05, output_latency_s=0.5, caption_shift_s=0.3)
    st2 = a2.open_stream()
    t1 = time.monotonic()
    st2.play("c", w, st2.pcm_of(w), lambda v: None, captions=[(0.0, "words")], on_caption=lambda t: None)
    st2.finish(set_level=lambda v: None)
    assert time.monotonic() - t1 >= 0.75    # the caption is due at 0.05 + 0.5 + 0.3
