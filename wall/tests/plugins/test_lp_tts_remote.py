"""tts.remote: clean_for_speech and speech_chunks copied from v1; the TtsRemote service."""
import json

import pytest

import test_lp_common as H
from listener_plugins import tts_remote as tr
from mirakit.plugin import ConfigError

SPEC = tr.SPEC

TEXTS = [
    "## Today\n- **Physics** at [3pm](http://x.y)\n- `code` done\nSee https://a.b/c",
    "```python\nprint(1)\n```\nHello there. How are you? Fine!",
    " ".join(f"This is sentence number {i} of a very long answer." for i in range(60)),
    "A" * 900,
    "Short.",
    "",
    "One sentence that is quite long " * 12 + ". And another one. And a third. And a fourth. And a fifth.",
]


@pytest.mark.parametrize("text", TEXTS)
def test_clean_and_chunks_equal_v1(text):
    assert tr.clean_for_speech(text) == H.v1.clean_for_speech(text)
    t = H.v1.clean_for_speech(text)
    assert tr.speech_chunks(t) == H.v1.speech_chunks(t)
    assert tr.speech_chunks(t, 120, 5) == H.v1.speech_chunks(t, 120, 5)


class FakeSpeech:
    voice = ""
    reply_voice = ""

    def __init__(self):
        self.calls = []

    def tts(self, text, voice="", speed=0.0, peak=0.0, pin=False):
        self.calls.append(("tts", text, voice, speed, peak, pin))
        return b"WAV"

    def render(self, text, voice="", speed=0.0, peak=0.0):
        self.calls.append(("render", text, voice, speed, peak))
        return b"PREVIEW"


def test_chunks_use_the_configured_limits_and_match_the_v1_loop_input():
    t = tr.TtsRemote(FakeSpeech())
    text = TEXTS[2]
    assert t.chunks(text) == H.v1.speech_chunks(H.v1.clean_for_speech(text))
    t.chunk_limit, t.max_chunks = 100, 2
    assert t.chunks(text) == H.v1.speech_chunks(H.v1.clean_for_speech(text), 100, 2)
    assert len(t.chunks(text)) == 2


def test_first_chunk_rule_makes_the_first_chunk_one_sentence():
    t = tr.TtsRemote(FakeSpeech(), first_chunk_chars=90)
    out = t.chunks("Printers are up on the wall (print studio, 5 minutes). I took duty printers to mean your 3D printers.")
    assert out[0] == "Printers are up on the wall (print studio, 5 minutes)." and len(out) == 2
    t.first_chunk_chars = 0
    assert len(t.chunks("Printers are up. I took duty printers to mean your 3D printers.")) == 1


def test_tts_passes_voice_speed_peak_and_gates_pin():
    fs = FakeSpeech()
    t = tr.TtsRemote(fs, voice="amy#0", speed=1.1, peak=0.8, pin_voice=True)
    t.tts("a")
    t.tts("b", pin=True)
    t.pin_voice = False
    t.tts("c", pin=True)
    assert fs.calls == [("tts", "a", "amy#0", 1.1, 0.8, False), ("tts", "b", "amy#0", 1.1, 0.8, True),
                        ("tts", "c", "amy#0", 1.1, 0.8, False)]


def test_render_preview_is_stateless_and_ignores_the_configured_voice():
    fs = FakeSpeech()
    t = tr.TtsRemote(fs, voice="amy#0", speed=1.0, peak=0.9)
    assert t.render_preview("Hi.", "jenny#0", 1.2, 0.7) == b"PREVIEW"
    assert fs.calls == [("render", "Hi.", "jenny#0", 1.2, 0.7)]


def test_end_to_end_bodies_with_the_real_speech_link(tmp_path):
    srv = H.Srv(lambda m, p, b, h: (200, b"WAVDATA", "audio/wav", {"X-Mira-Voice": "amy#0"}))
    try:
        tok = tmp_path / "t"
        tok.write_text("t")
        _, ctx, _ = H.started("speech.link", url=srv.url, token_file=str(tok))
        plugin, ctx, _ = H.started("tts.remote", ctx=ctx, voice="", speed=0.0, peak=0.0)
        tts = ctx.get("tts")
        chunks = tts.chunks("First sentence. " * 30)
        for i, ch in enumerate(chunks):
            tts.tts(ch, pin=i > 0)
        bodies = [json.loads(c["body"]) for c in srv.calls]
        assert "voice" not in bodies[0] and all(b["voice"] == "amy#0" for b in bodies[1:])
        assert tts.render_preview("Sample.", "kristin#0", 1.0, 0.9) == b"WAVDATA"
        assert json.loads(srv.calls[-1]["body"]) == {"text": "Sample.", "voice": "kristin#0", "speed": 1.0, "peak": 0.9}
    finally:
        srv.stop()


def test_live_knobs_apply_and_mirror_voice_to_speech():
    ctx = H.make_ctx()
    _, ctx, _ = H.started("speech.link", ctx=ctx)
    plugin, ctx, _ = H.started("tts.remote", ctx=ctx)
    t, speech = ctx.get("tts"), ctx.get("speech")
    H.assert_live_knobs(SPEC, plugin, {
        "voice": ("kristin#0", lambda p: t.voice), "speed": (1.2, lambda p: t.speed), "peak": (0.7, lambda p: t.peak),
        "chunk_limit": (200, lambda p: t.chunk_limit), "max_chunks": (5, lambda p: t.max_chunks),
        "pin_voice": (False, lambda p: t.pin_voice), "first_chunk_chars": (50, lambda p: t.first_chunk_chars),
        "first_chunk_hard_cut": (45, lambda p: t.first_chunk_hard_cut), "cache_items": (7, lambda p: t.cache.items), "cache_ttl_s": (60.0, lambda p: t.cache.ttl_s),
        "cache_max_chars": (40, lambda p: t.cache.max_chars),
        "warm_lines": (["Hello."], lambda p: p.cfg.warm_lines)})
    plugin.apply({"voice": "x"}, plugin.cfg.replace(voice="x"))
    assert speech.voice == "x"


def test_validate_speed_and_peak_are_zero_or_in_range():
    values = {k.name: k.default for k in SPEC.knobs}
    SPEC.validate(values)
    SPEC.validate(dict(values, speed=0.5, peak=0.3))
    for bad in ({"speed": 0.3}, {"peak": 0.1}):
        with pytest.raises(ConfigError):
            SPEC.validate(dict(values, **bad))


def test_needs_speech():
    assert SPEC.needs == ("speech",) and tr.LEGACY_CLASSES == ()


# -- the line cache --------------------------------------------------------------------------------------------------

class VoiceSpeech(FakeSpeech):
    """A speech link that behaves like the real one about the reply voice: an unpinned answer records it."""

    def __init__(self, voice="am_eric"):
        super().__init__()
        self.server_voice = voice
        self.fail = False

    def tts(self, text, voice="", speed=0.0, peak=0.0, pin=False):
        self.calls.append(("tts", text, voice, speed, peak, pin))
        if self.fail:
            raise OSError("down")
        if pin and self.reply_voice:
            voice = self.reply_voice
        got = voice or self.server_voice
        if not pin:
            self.reply_voice = got
        return b"WAV:" + text.encode() + b":" + got.encode()

    def tts_voice(self, text, voice="", speed=0.0, peak=0.0):
        self.calls.append(("tts_voice", text, voice, speed, peak))
        if self.fail:
            raise OSError("down")
        got = voice or self.server_voice
        return b"WAV:" + text.encode() + b":" + got.encode(), got


def _n(speech, kind="tts"):
    return len([c for c in speech.calls if c[0] == kind])


def test_a_short_line_said_twice_is_synthesised_once():
    sp = VoiceSpeech()
    t = tr.TtsRemote(sp, cache_items=10)
    a = t.tts("Sending.")
    b = t.tts("Sending.")
    assert a == b and _n(sp) == 1 and t.cache.hits == 1


def test_whitespace_is_normalised_in_the_key():
    sp = VoiceSpeech()
    t = tr.TtsRemote(sp, cache_items=10)
    t.tts("Not   sent.")
    t.tts(" Not sent.\n")
    assert _n(sp) == 1


def test_the_cache_is_off_by_default_in_the_constructor_and_with_zero_items():
    sp = VoiceSpeech()
    t = tr.TtsRemote(sp)
    t.tts("Done.")
    t.tts("Done.")
    assert _n(sp) == 2
    t2 = tr.TtsRemote(sp, cache_items=0)
    t2.tts("Done.")
    t2.tts("Done.")
    assert _n(sp) == 4


def test_a_long_line_is_never_cached():
    sp = VoiceSpeech()
    t = tr.TtsRemote(sp, cache_items=10, cache_max_chars=20)
    t.tts("This one is far longer than twenty characters.")
    t.tts("This one is far longer than twenty characters.")
    assert _n(sp) == 2


def test_voice_speed_and_peak_are_part_of_the_key():
    sp = VoiceSpeech()
    t = tr.TtsRemote(sp, voice="a", cache_items=10)
    t.tts("Done.")
    t.speed = 1.2
    t.tts("Done.")
    t.speed, t.peak = 0.0, 0.5
    t.tts("Done.")
    t.peak, t.voice = 0.0, "b"
    t.tts("Done.")
    assert _n(sp) == 4


def test_a_hit_on_chunk_one_keeps_the_pinned_voice_of_the_reply():
    sp = VoiceSpeech("am_eric")
    t = tr.TtsRemote(sp, cache_items=10)
    t.tts("Done.")                  # a miss: records am_eric
    sp.reply_voice = "other"        # something else changed it since
    t.tts("Done.")                  # a hit: must hand back the voice the clip was made in
    assert sp.reply_voice == "am_eric" and _n(sp) == 1
    wav = t.tts("And more.", pin=True)   # chunk 2 of the reply is made in that voice
    assert wav.endswith(b":am_eric") and sp.calls[-1][5] is True


def test_pinned_and_unpinned_lines_are_cached_apart():
    sp = VoiceSpeech()
    t = tr.TtsRemote(sp, cache_items=10)
    t.tts("Done.")
    t.tts("Done.", pin=True)
    t.tts("Done.", pin=True)
    assert _n(sp) == 2


def test_pin_voice_off_treats_every_chunk_as_unpinned():
    sp = VoiceSpeech()
    t = tr.TtsRemote(sp, cache_items=10, pin_voice=False)
    t.tts("Done.")
    t.tts("Done.", pin=True)
    assert _n(sp) == 1


def test_entries_expire():
    sp = VoiceSpeech()
    now = [100.0]
    t = tr.TtsRemote(sp, cache_items=10, cache_ttl_s=60.0)
    t.cache.clock = lambda: now[0]
    t.tts("Done.")
    now[0] += 30
    t.tts("Done.")
    assert _n(sp) == 1
    now[0] += 40
    t.tts("Done.")
    assert _n(sp) == 2


def test_a_changed_server_voice_drops_the_cached_lines():
    sp = VoiceSpeech("am_eric")
    t = tr.TtsRemote(sp, cache_items=10)
    t.tts("Done.")
    t.tts("Paused.")
    sp.server_voice = "af_heart"
    t.tts("A brand new line.")      # a miss that comes back in another voice
    assert len(t.cache.d) == 1
    t.tts("Done.")
    assert _n(sp) == 4              # made again in the new voice


def test_the_cache_keeps_the_newest_lines_only():
    sp = VoiceSpeech()
    t = tr.TtsRemote(sp, cache_items=2)
    for line in ("One.", "Two.", "Three."):
        t.tts(line)
    t.tts("Three.")
    t.tts("Two.")
    assert _n(sp) == 3
    t.tts("One.")
    assert _n(sp) == 4


def test_a_failed_synthesis_is_not_cached():
    sp = VoiceSpeech()
    t = tr.TtsRemote(sp, cache_items=10)
    sp.fail = True
    with pytest.raises(OSError):
        t.tts("Done.")
    sp.fail = False
    t.tts("Done.")
    assert _n(sp) == 2 and len(t.cache.d) == 1


def test_warm_fills_the_cache_without_touching_the_reply_voice():
    sp = VoiceSpeech("am_eric")
    sp.reply_voice = "pinned-by-a-reply-in-flight"
    t = tr.TtsRemote(sp, cache_items=10)
    assert t.warm(["Playing.", "Paused.", "Playing."], gap_s=0) == 2
    assert sp.reply_voice == "pinned-by-a-reply-in-flight" and _n(sp, "tts_voice") == 2
    t.tts("Playing.")
    assert _n(sp) == 0 and sp.reply_voice == "am_eric"   # the first reply to use it takes the warmed voice


def test_warm_stops_at_the_first_failure_and_on_the_stop_event():
    import threading
    sp = VoiceSpeech()
    t = tr.TtsRemote(sp, cache_items=10)
    sp.fail = True
    assert t.warm(["A.", "B.", "C."], gap_s=0) == 0 and _n(sp, "tts_voice") == 1
    sp.fail = False
    stop = threading.Event()
    stop.set()
    assert t.warm(["A.", "B."], stop=stop, gap_s=0) == 0


def test_the_plugin_warms_the_default_lines_in_the_background():
    ctx = H.make_ctx()
    _, ctx, _ = H.started("speech.link", ctx=ctx)
    sp = ctx.get("speech")
    got = []
    sp.tts_voice = lambda text, voice="", speed=0.0, peak=0.0: (got.append(text), (b"W" + text.encode(), "am_eric"))[1]
    tr.TtsRemotePlugin.warm_start_s = 0.0
    try:
        p, ctx, _ = H.started("tts.remote", ctx=ctx, warm_lines=["Hi there.", "Ok."])
        import time
        for _ in range(100):
            if len(got) >= 2:
                break
            time.sleep(0.05)
        p.stop()
    finally:
        tr.TtsRemotePlugin.warm_start_s = tr.WARM_START_S
    assert got[:2] == ["Hi there.", "Ok."]
    assert ctx.get("tts").cache.hits == 0 and len(ctx.get("tts").cache.d) == 2


def test_cache_and_first_chunk_defaults():
    k = {x.name: x for x in SPEC.knobs}
    assert k["first_chunk_chars"].default == 60 and k["cache_items"].default == 48
    assert k["warm_lines"].default == tr.DEFAULT_WARM_LINES and all(len(x) <= 90 for x in tr.DEFAULT_WARM_LINES)


def test_hard_cut_knob_reaches_the_chunker_and_is_off_by_default():
    k = {x.name: x for x in SPEC.knobs}
    assert k["first_chunk_hard_cut"].default == 0
    t = tr.TtsRemote(FakeSpeech(), first_chunk_chars=60)
    text = "Each game, your rating moves toward what the result should have been based on the rating gap. Then more."
    assert t.chunks(text)[0].endswith("rating gap.")
    t.first_chunk_hard_cut = 45
    assert t.chunks(text)[0] == "Each game, your rating moves toward what the"
