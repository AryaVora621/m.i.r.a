"""speaking: the first-chunk rule, the sentence guard, the stream splitter, caption timing and the Speaker pipeline."""
import io
import re
import threading
import time
import wave

import pytest

from listener_plugins import speaking as sp
from listener_plugins.speech_link import SpeechOffline

REPLY = ('Printers are up on the wall (print studio, 5 minutes). I took "duty printers" to mean your 3D printers. '
         'If you meant a different screen, tell me which one.')


def wav(seconds, rate=16000):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"\x00\x00" * int(seconds * rate))
    return buf.getvalue()


def test_first_chunk_is_the_first_sentence():
    chunks = sp.split_for_speech(REPLY, 280, 3, 90)
    assert chunks[0] == "Printers are up on the wall (print studio, 5 minutes)."
    assert " ".join(chunks).startswith(chunks[0])
    assert len(chunks) == 2 and chunks[1].startswith("I took")


def test_first_chunk_off_packs_like_before():
    assert sp.split_for_speech(REPLY, 280, 3, 0) == [REPLY]


def test_a_long_first_sentence_is_cut_at_a_clause():
    text = "The forecast for the rest of the day is cloudy with a few light showers, and then it clears up tonight. Enjoy."
    head, rest = sp.cut_first(text, 90)
    assert head == "The forecast for the rest of the day is cloudy with a few light showers," and rest.startswith("and then")


def test_short_text_is_not_cut():
    assert sp.cut_first("Printers are up.", 90) == (None, "Printers are up.")
    assert sp.split_for_speech("Printers are up.", 280, 3, 90) == ["Printers are up."]


def test_decimals_and_times_are_not_sentence_ends():
    assert sp.split_sentences("It is 3.5 degrees at 5.30 today. Cold.") == ["It is 3.5 degrees at 5.30 today.", "Cold."]


def test_sentence_guard():
    assert sp.limit_sentences(REPLY, 2).endswith("3D printers.")
    assert sp.limit_sentences(REPLY, 0) == REPLY
    assert sp.limit_sentences("One. Two.", 5) == "One. Two."


def test_stream_splitter_speaks_the_first_sentence_before_the_answer_ends():
    s = sp.StreamSplitter(first_chars=90, max_sentences=0)
    out = []
    for piece in ["Printers are", " up on the wall", " (print studio, 5 minutes)."]:
        out += s.feed(piece)
    assert out == []  # a sentence is complete only once the space after its end has arrived
    out += s.feed(" I took")
    assert out == ["Printers are up on the wall (print studio, 5 minutes)."]
    s.feed(' "duty printers" to mean')
    rest = s.finish(REPLY)
    assert rest[0].startswith("I took") and rest[-1].endswith("which one.")


def test_stream_splitter_stops_at_the_sentence_cap_and_keeps_text_whole():
    s = sp.StreamSplitter(first_chars=90, max_sentences=2)
    out = s.feed(REPLY[:120])
    out += s.finish(REPLY)
    assert len(out) == 2 and out[1].endswith("3D printers.")


def test_stream_splitter_cuts_a_long_first_sentence_at_its_clause_while_streaming():
    s = sp.StreamSplitter(first_chars=60, max_sentences=0)
    out = s.feed("The forecast for the rest of the day is cloudy with a few light showers, and then it clears")
    assert out == ["The forecast for the rest of the day is cloudy with a few light showers,"]


def test_stream_finish_prefers_the_completed_text_when_it_extends_the_deltas():
    s = sp.StreamSplitter(first_chars=0)
    s.feed("Hello there. How")
    assert s.finish("Hello there. How are you?") == ["How are you?"]


def test_stream_finish_without_deltas_uses_the_final_text():
    assert sp.StreamSplitter().finish("Just this.") == ["Just this."]


def test_stream_splitter_never_hands_out_more_than_the_tts_limit():
    s = sp.StreamSplitter(first_chars=0, chunk_limit=50, max_chars=140)
    long = "word " * 200
    out = s.feed(long)
    out += s.finish(long)
    assert out and all(len(c) <= 50 for c in out)
    assert sum(len(c) for c in out) <= 140


def test_stream_splitter_total_length_cap():
    s = sp.StreamSplitter(first_chars=0, max_chars=30)
    out = s.feed("Aaaaaaaaaaaaaaaaaaaa. Bbbbbbbbbbbbbbbbbbbb. Cccccccccc. ")
    assert out == ["Aaaaaaaaaaaaaaaaaaaa."]  # the next sentence would pass the cap: dropped whole, not cut mid-word


def test_caption_words_groups_of_two_to_four():
    groups = sp.caption_words("Printers are up on the wall (print studio, 5 minutes).")
    assert all(2 <= len(g.split()) <= 4 for g in groups)
    assert " ".join(groups) == "Printers are up on the wall (print studio, 5 minutes)."
    assert not any(g.split()[-1].lower() in {"the", "a", "of", "on"} for g in groups[:-1])


def test_caption_schedule_spans_the_audio_and_orders_groups():
    sched = sp.caption_schedule(REPLY, 7.8)
    offs = [o for o, _ in sched]
    assert offs[0] == 0.0 and offs == sorted(offs) and offs[-1] < 7.8
    assert all(b - a >= 0.45 for a, b in zip(offs, offs[1:]))  # none flashes past
    assert " ".join(g for _, g in sched) == REPLY


def test_caption_schedule_short_chunk_is_one_group():
    assert sp.caption_schedule("Printers are up.", 1.0) == [(0.0, "Printers are up.")]
    assert sp.caption_schedule("", 1.0) == []


def test_wav_seconds():
    assert sp.wav_seconds(wav(1.5)) == pytest.approx(1.5, abs=0.01)
    assert sp.wav_seconds(b"junk") == 0.0


# -- the pipeline ------------------------------------------------------------------------------------------------

class FakeTurn:
    def __init__(self):
        self.cancel = threading.Event()
        self.lock = threading.Lock()
        self.ducked = False
        self.unducked = False
        self.phase = "thinking"
        self.guarded = False
        self.speaking_since = 0.0

    @property
    def live(self):
        return not self.cancel.is_set()


class FakeLis:
    """Just the parts of the facade a Speaker uses; every call is logged with its time."""

    def __init__(self, synth_s=0.05, play_s=0.3, fail_at=None):
        self.t0 = time.monotonic()
        self.log = []
        self.synth_s, self.play_s, self.fail_at = synth_s, play_s, fail_at
        self._heard = "bring up"
        self.src = self
        self.rep = self
        self.n = 0

    def now(self):
        return round(time.monotonic() - self.t0, 3)

    def clock(self):
        return time.monotonic()

    def _audio(self, *cmd):
        self.log.append((self.now(), "audio", cmd[0]))
        time.sleep(0.15 if cmd[0] == "duck" else 0)

    def _unduck(self, t):
        with t.lock:
            if not t.ducked or t.unducked:
                return
            t.unducked = True
        self.log.append((self.now(), "audio", "unduck"))

    def _guarded(self, text):
        return "mira" in text.lower()

    def _mark(self, kind, detail=""):
        self.log.append((self.now(), "mark", kind))

    def _next_wav(self, q, t):
        while True:
            try:
                return q.get(timeout=0.05)
            except Exception:
                if t.cancel.is_set():
                    return None

    def update(self, state, heard="", reply="", fast=False):
        self.log.append((self.now(), "post", state, reply))

    def set_level(self, level):
        pass

    def _say_file(self, path, wav_bytes, text=None, turn=None):
        self.log.append((self.now(), "play", text))
        time.sleep(self.play_s)

    def make(self, text, pin=False):
        self.n += 1
        if self.fail_at is not None and self.n == self.fail_at:
            raise SpeechOffline("down")
        time.sleep(self.synth_s)
        self.log.append((self.now(), "tts", text))
        return wav(self.play_s)


def _speaker(lis, t, **kw):
    lis.tts = type("T", (), {"tts": staticmethod(lis.make)})()
    return sp.Speaker(lis, t, **kw)


def test_speaker_ducks_with_the_first_synthesis_and_plays_in_order():
    lis, t = FakeLis(), FakeTurn()
    s = _speaker(lis, t, gapless=False)
    s.feed("First one.")
    s.feed("Second one.")
    s.end()
    s.wait()
    kinds = [(e[1], e[2]) for e in lis.log]
    assert kinds.index(("audio", "duck")) < kinds.index(("play", "First one."))
    assert [e[2] for e in lis.log if e[1] == "play"] == ["First one.", "Second one."]
    assert ("audio", "unduck") in kinds and t.phase == "speaking" and s.spoken == ["First one.", "Second one."]
    # the speaking state is posted once the first audio is ready, with no caption yet (the playback posts those)
    post = next(e for e in lis.log if e[1] == "post")
    assert post[2:] == ("speaking", "")


def test_speaker_synthesises_the_next_chunk_while_the_current_one_plays():
    lis, t = FakeLis(synth_s=0.05, play_s=0.4), FakeTurn()
    s = _speaker(lis, t, gapless=False)
    for c in ("One.", "Two.", "Three."):
        s.feed(c)
    s.end()
    s.wait()
    tts_at = {e[2]: e[0] for e in lis.log if e[1] == "tts"}
    play_at = {e[2]: e[0] for e in lis.log if e[1] == "play"}
    assert tts_at["Three."] < play_at["Two."] + 0.4   # made before chunk two finished playing
    assert play_at["Two."] - play_at["One."] >= 0.38  # played one after the other


def test_speaker_gapless_launches_the_next_player_one_clip_length_after_the_last():
    lis, t = FakeLis(play_s=0.5), FakeTurn()
    s = _speaker(lis, t, gapless=True, prestart_s=0.0)
    s.feed("One.")
    s.feed("Two.")
    s.end()
    s.wait()
    play_at = {e[2]: e[0] for e in lis.log if e[1] == "play"}
    assert 0.45 <= play_at["Two."] - play_at["One."] <= 0.58  # the clip length, not the clip length plus a start-up


def test_speaker_with_no_audio_raises_offline_and_unducks():
    lis, t = FakeLis(fail_at=1), FakeTurn()
    s = _speaker(lis, t)
    s.feed("Hello.")
    s.end()
    with pytest.raises(SpeechOffline):
        s.wait()
    assert ("audio", "unduck") in [(e[1], e[2]) for e in lis.log]


def test_speaker_keeps_what_it_already_said_when_a_later_chunk_fails():
    lis, t = FakeLis(fail_at=2), FakeTurn()
    s = _speaker(lis, t)
    s.feed("One.")
    s.feed("Two.")
    s.end()
    s.wait()  # no raise: the first chunk was spoken
    assert s.spoken == ["One."]


def test_speaker_cancel_stops_everything():
    lis, t = FakeLis(play_s=1.0), FakeTurn()
    s = _speaker(lis, t, gapless=False)
    s.feed("One.")
    s.feed("Two.")
    s.feed("Three.")
    time.sleep(0.3)
    t.cancel.set()
    start = time.monotonic()
    s.wait()
    assert time.monotonic() - start < 1.2
    assert [e[2] for e in lis.log if e[1] == "play"] == ["One."]


def test_speaker_journals_time_to_first_audio(capsys):
    lis, t = FakeLis(synth_s=0.1), FakeTurn()
    s = _speaker(lis, t)
    s.feed("Hello there.")
    s.end()
    s.wait()
    out = capsys.readouterr()
    assert re.search(r"first_audio \d+ ms after the text", out.err + out.out)


def test_speaker_guarded_chunk_sets_the_turn_flag():
    lis, t = FakeLis(), FakeTurn()
    s = _speaker(lis, t)
    s.feed("Ask Mira anything.")
    s.end()
    s.wait()
    assert t.guarded


# -- two clips never play at once (2026-11-15: she spoke over herself on the Bluetooth speaker) -------------------------

class LagLis(FakeLis):
    """A player whose sound starts `starts[i]` seconds after it is launched (the first one is slow: the Bluetooth sink
    wakes up, later ones find it awake) and then lasts the clip's length. Records when each clip was audible."""

    def __init__(self, starts, play_s=0.4, **kw):
        super().__init__(play_s=play_s, **kw)
        self.starts, self.spans, self.k = list(starts), [], 0
        self._klock = threading.Lock()
        self.alive, self.peak_alive = 0, 0

    def _say_file(self, path, wav_bytes, text=None, turn=None):
        with self._klock:
            i, self.k = self.k, self.k + 1
            self.alive += 1
            self.peak_alive = max(self.peak_alive, self.alive)
        self.log.append((self.now(), "play", text))
        time.sleep(self.starts[min(i, len(self.starts) - 1)])
        a = time.monotonic()
        time.sleep(self.play_s)
        self.spans.append((text, a, time.monotonic()))
        with self._klock:
            self.alive -= 1


def _overlaps(spans):
    spans = sorted(spans, key=lambda s: s[1])
    return [round(prev[2] - nxt[1], 3) for prev, nxt in zip(spans, spans[1:])]


def test_gapless_never_plays_two_clips_at_once_when_the_first_player_starts_late():
    # The old hand-off launched clip two one clip length after clip one was launched, assuming both start alike. The first
    # one wakes the speaker (0.6 s here), the second finds it awake (0.1 s), so the second began 0.5 s before the first ended.
    lis, t = LagLis(starts=[0.6, 0.1, 0.1]), FakeTurn()
    s = _speaker(lis, t, gapless=True, prestart_s=0.0)
    for c in ("One.", "Two.", "Three."):
        s.feed(c)
    s.end()
    s.wait()
    assert [x[0] for x in sorted(lis.spans, key=lambda x: x[1])] == ["One.", "Two.", "Three."]
    gaps = [-o for o in _overlaps(lis.spans)]
    assert all(g >= -0.03 for g in gaps), gaps          # no clip starts before the one ahead of it has ended
    assert all(g <= 0.35 for g in gaps), gaps           # and the pauses stay short


def test_gapless_keeps_a_later_boundary_short_when_the_players_start_alike():
    lis, t = LagLis(starts=[0.1], play_s=0.5), FakeTurn()
    s = _speaker(lis, t, gapless=True, prestart_s=0.0)
    for c in ("One.", "Two.", "Three."):
        s.feed(c)
    s.end()
    s.wait()
    gaps = [-o for o in _overlaps(lis.spans)]
    assert all(-0.03 <= g <= 0.3 for g in gaps), gaps


def test_never_more_than_two_players_alive_at_once():
    lis, t = LagLis(starts=[0.5, 0.05, 0.05, 0.05], play_s=0.1), FakeTurn()
    s = _speaker(lis, t, gapless=True, prestart_s=0.0)
    for c in ("One.", "Two.", "Three.", "Four."):
        s.feed(c)
    s.end()
    s.wait()
    assert lis.peak_alive <= 2


def test_an_overlap_that_does_happen_widens_the_next_replys_margin():
    timing = sp.ChunkTiming(margin_s=0.0)
    lis, t = LagLis(starts=[0.1, 0.45, 0.1], play_s=0.3), FakeTurn()   # the second player is late: the timed hand-off to the third overlaps it
    s = _speaker(lis, t, gapless=True, prestart_s=0.0, timing=timing)
    for c in ("One.", "Two.", "Three."):
        s.feed(c)
    s.end()
    s.wait()
    assert timing.extra_s > 0.0 and timing.margin() > 0.0


def test_a_clip_of_unknown_length_waits_for_the_players_real_end():
    lis, t = LagLis(starts=[0.1, 0.4, 0.1], play_s=0.3), FakeTurn()
    lis.make = lambda text, pin=False: b"not a wav"          # wav_seconds says 0: the hand-off cannot be timed
    s = _speaker(lis, t, gapless=True, prestart_s=0.0)
    for c in ("One.", "Two.", "Three."):
        s.feed(c)
    s.end()
    s.wait()
    assert all(o <= 0.03 for o in _overlaps(lis.spans)), _overlaps(lis.spans)


def test_chunk_timing_learns_from_an_overlap_and_forgets_it_after_clean_boundaries():
    tm = sp.ChunkTiming(margin_s=0.1)
    assert tm.margin() == pytest.approx(0.1)
    tm.note(0.3)
    assert tm.margin() == pytest.approx(0.4)
    tm.note(-0.1)                               # a clean boundary gives a quarter back
    assert tm.margin() == pytest.approx(0.1 + 0.3 * 0.75)
    for _ in range(40):
        tm.note(-0.1)
    assert tm.margin() == pytest.approx(0.1) and tm.extra_s == 0.0
    tm.note(5.0)
    assert tm.extra_s == sp.MAX_EXTRA_S          # capped


def test_first_serial_off_restores_the_timed_first_boundary():
    lis, t = LagLis(starts=[0.1], play_s=0.5), FakeTurn()
    s = _speaker(lis, t, gapless=True, prestart_s=0.0, first_serial=False)
    s.feed("One.")
    s.feed("Two.")
    s.end()
    s.wait()
    play_at = {e[2]: e[0] for e in lis.log if e[1] == "play"}
    assert 0.45 <= play_at["Two."] - play_at["One."] <= 0.7    # one clip length plus the margin, not after the player's end (0.6)


# -- one player opened during synthesis, the clips written into it (stream_play) -----------------------------------------

class FakeStream:
    """Stands in for playback_miraaudio.PcmStream: records when it was opened, what it was handed and when it was finished."""

    def __init__(self, lis, rate=16000, dies_after=None, lost_on_finish=()):
        self.lis, self.rate = lis, rate
        self.opened = time.monotonic()
        self.chunks = 0
        self.dies_after = dies_after
        self.lost = list(lost_on_finish)
        self.finished = None

    def alive(self):
        return self.dies_after is None or self.chunks < self.dies_after

    def pcm_of(self, wav_bytes):
        import wave as _w
        with _w.open(io.BytesIO(wav_bytes), "rb") as w:
            return w.readframes(w.getnframes()) if w.getframerate() == self.rate else None

    def play(self, text, wav_bytes, pcm, set_level, captions=None, on_caption=None):
        self.chunks += 1
        self.lis.log.append((self.lis.now(), "stream", text, bool(captions)))

    def finish(self, live=lambda: True, set_level=None):
        self.finished = (self.lis.now(), live())
        self.lis.log.append((self.lis.now(), "finish", None))
        return list(self.lost)


class StreamLis(FakeLis):
    def __init__(self, stream_kw=None, duck_wait_s=0.3, stream_play=True, **kw):
        super().__init__(**kw)
        self.stream_kw = stream_kw or {}
        self.stream = None
        lis = self

        class PB:
            pass

        pb = PB()
        pb.stream_play, pb.duck_wait_s = stream_play, duck_wait_s
        pb.open_stream = lambda: lis._open()
        self.playback = pb
        self.opens = 0

    def _open(self):
        self.opens += 1
        self.log.append((self.now(), "open", None))
        self.stream = FakeStream(self, **self.stream_kw)
        return self.stream


def test_the_player_is_opened_before_the_first_clip_is_ready_and_clips_go_into_it():
    lis, t = StreamLis(synth_s=0.2), FakeTurn()
    s = _speaker(lis, t, gapless=True)
    s.feed("First one.")
    s.feed("Second one.")
    s.end()
    s.wait()
    kinds = [(e[1], e[2]) for e in lis.log]
    assert kinds.index(("open", None)) < kinds.index(("tts", "First one."))   # opened while the first clip was being made
    assert [e[2] for e in lis.log if e[1] == "stream"] == ["First one.", "Second one."]
    assert not [e for e in lis.log if e[1] == "play"]                          # no per-clip player was launched
    assert lis.stream.finished is not None and lis.stream.finished[1] is True
    assert s.spoken == ["First one.", "Second one."] and ("audio", "unduck") in kinds
    assert lis.log.index(next(e for e in lis.log if e[1] == "finish")) < lis.log.index(next(e for e in lis.log if e[2] == "unduck"))


def test_streamed_chunks_carry_captions_only_when_caption_sync_is_on():
    lis, t = StreamLis(), FakeTurn()
    s = _speaker(lis, t, caption_sync=True)
    s.feed("Printers are up on the wall.")
    s.end()
    s.wait()
    assert [e[3] for e in lis.log if e[1] == "stream"] == [True]
    lis2, t2 = StreamLis(), FakeTurn()
    s2 = _speaker(lis2, t2, caption_sync=False, full_text="Printers are up on the wall.")
    s2.feed("Printers are up on the wall.")
    s2.end()
    s2.wait()
    assert [e[3] for e in lis2.log if e[1] == "stream"] == [False]


def test_stream_off_or_unsupported_plays_clip_by_clip_as_before():
    lis, t = StreamLis(stream_play=False), FakeTurn()
    s = _speaker(lis, t, gapless=False)
    s.feed("One.")
    s.end()
    s.wait()
    assert lis.opens == 0 and [e[2] for e in lis.log if e[1] == "play"] == ["One."]
    # a stand-in playback that is not a real one never switches streaming on by accident
    lis2, t2 = FakeLis(), FakeTurn()
    lis2.playback = type("Mock", (), {"__getattr__": lambda self, n: object()})()
    s2 = _speaker(lis2, t2)
    assert s2.stream is False and s2.duck_wait_s == 5.0


def test_the_first_sound_waits_for_the_duck_only_up_to_duck_wait_and_unduck_waits_for_the_duck():
    lis, t = StreamLis(synth_s=0.02, duck_wait_s=0.05), FakeTurn()
    lis_audio = lis._audio

    def slow_duck(*cmd):
        if cmd[0] == "duck":
            lis.log.append((lis.now(), "audio", "duck"))
            time.sleep(0.5)
            lis.log.append((lis.now(), "audio", "duck-done"))
        else:
            lis_audio(*cmd)

    lis._audio = slow_duck
    s = _speaker(lis, t)
    s.feed("Done.")
    s.end()
    s.wait()
    first = next(e for e in lis.log if e[1] == "stream")[0]
    done = next(e for e in lis.log if e[2] == "duck-done")[0]
    unduck = next(e for e in lis.log if e[2] == "unduck")[0]
    assert first < 0.3 and done >= 0.5 and unduck >= done      # sound did not wait for the whole duck; the unduck did


def test_a_clip_at_another_rate_finishes_the_stream_and_plays_the_rest_clip_by_clip():
    lis, t = StreamLis(stream_kw={"rate": 24000}), FakeTurn()   # the stream wants 24 kHz, the clips are 16 kHz
    s = _speaker(lis, t, gapless=False)
    s.feed("One.")
    s.feed("Two.")
    s.end()
    s.wait()
    assert [e[2] for e in lis.log if e[1] == "play"] == ["One.", "Two."]
    assert lis.stream.finished is not None and not [e for e in lis.log if e[1] == "stream"]


def test_what_a_dead_player_never_played_is_said_clip_by_clip_in_order():
    lis, t = StreamLis(stream_kw={"dies_after": 1, "lost_on_finish": [("One.", wav(0.1))]}), FakeTurn()
    s = _speaker(lis, t, gapless=False)
    for c in ("One.", "Two.", "Three."):
        s.feed(c)
    s.end()
    s.wait()
    order = [(e[1], e[2]) for e in lis.log if e[1] in ("stream", "play")]
    assert order == [("stream", "One."), ("play", "One."), ("play", "Two."), ("play", "Three.")]
    assert s.spoken == ["One.", "Two.", "Three."]


def test_a_cancelled_turn_ends_the_stream_and_speaks_nothing_more():
    lis, t = StreamLis(synth_s=0.05), FakeTurn()
    s = _speaker(lis, t)
    s.feed("One.")
    time.sleep(0.2)
    t.cancel.set()
    s.feed("Two.")
    s.end()
    s.wait()
    assert lis.stream.finished is not None and lis.stream.finished[1] is False
    assert [e[2] for e in lis.log if e[1] == "stream"] == ["One."]


def test_no_audio_at_all_still_raises_offline_and_closes_the_stream():
    lis, t = StreamLis(fail_at=1), FakeTurn()
    s = _speaker(lis, t)
    s.feed("Hello.")
    s.end()
    with pytest.raises(SpeechOffline):
        s.wait()
    assert lis.stream.finished is not None and ("audio", "unduck") in [(e[1], e[2]) for e in lis.log]


def test_the_first_audio_journal_line_and_stream_lead_are_logged(capsys):
    lis, t = StreamLis(synth_s=0.1), FakeTurn()
    s = _speaker(lis, t)
    s.feed("Hello there.")
    s.end()
    s.wait()
    out = capsys.readouterr()
    text = out.err + out.out
    assert re.search(r"first_audio \d+ ms after the text", text) and re.search(r"stream ready \d+ ms before the first clip", text)


# -- the hard cut of a first chunk with no clause break ------------------------------------------------------------------

LONG = "Each game, your rating moves toward what the result should have been based on the rating gap. Beating a stronger player gains more points."


def test_hard_cut_is_off_by_default_and_the_whole_first_sentence_is_spoken():
    head, rest = sp.cut_first(LONG, 60)
    assert head.endswith("the rating gap.") and rest.startswith("Beating")


def test_hard_cut_takes_whole_words_up_to_the_limit_when_there_is_no_clause_to_cut_at():
    head, rest = sp.cut_first(LONG, 60, hard_cut=45)
    assert head == "Each game, your rating moves toward what the" and len(head) <= 45
    assert (head + " " + rest) == LONG


def test_a_clause_break_still_wins_over_the_hard_cut():
    text = "The forecast for the rest of the day is cloudy with a few light showers, and then it clears up tonight. Enjoy."
    head, _ = sp.cut_first(text, 90, hard_cut=45)
    assert head.endswith("showers,")


def test_hard_cut_leaves_short_sentences_alone():
    assert sp.cut_first("Printers are up on the wall now.", 20, hard_cut=45)[0] == "Printers are up on the wall now."
    assert sp.split_for_speech(LONG, 280, 3, 60, 45)[0] == "Each game, your rating moves toward what the"


def test_stream_splitter_hard_cuts_the_first_chunk_while_the_answer_is_arriving():
    s = sp.StreamSplitter(first_chars=60, hard_cut=45)
    out = s.feed("Each game, your rating moves toward")
    assert out == []                                  # not past the limit yet
    out += s.feed(" what the result should have been based")
    assert out == ["Each game, your rating moves toward what the"]
    out += s.feed(" on the rating gap. Beating a stronger player gains more points.")
    assert out[1] == "result should have been based on the rating gap."
    assert " ".join(out + s.finish(None)).replace("  ", " ") == LONG.replace("been based", "been based")


def test_stream_splitter_without_hard_cut_waits_for_the_sentence():
    s = sp.StreamSplitter(first_chars=60)
    assert s.feed("Each game, your rating moves toward what the result should have been based") == []


def test_a_sentence_with_its_first_comma_past_the_limit_is_cut_at_that_comma_not_spoken_whole():
    text = "Each game, your rating moves toward what the result should have been, based on the rating gap. Beating a stronger player gains more points."
    head, rest = sp.cut_first(text, 60)
    assert head == "Each game, your rating moves toward what the result should have been," and rest.startswith("based on")


def test_speaker_tells_the_reporter_the_reply_length_before_the_speaking_post_and_only_raises_it():
    class Lis(FakeLis):
        def set_speak_ms(self, ms):
            self.log.append((self.now(), "len", ms))

    lis, t = Lis(synth_s=0.02, play_s=0.3), FakeTurn()
    s = _speaker(lis, t, gapless=False)
    for c in ("First one here.", "Second one.", "Third."):
        s.feed(c)
    s.end()
    s.wait()
    lens = [e for e in lis.log if e[1] == "len"]
    posts = [e for e in lis.log if e[1] == "post"]
    assert lens and lens[0][0] <= posts[0][0]                     # before the speaking post, so it rides on it
    values = [e[2] for e in lens]
    assert values == sorted(set(values))                          # only ever raised
    assert values[-1] == pytest.approx(900, abs=40)               # three clips of 0.3 s, the last one measured
    assert values[0] > 300                                        # the first estimate already counts the chunks fed
