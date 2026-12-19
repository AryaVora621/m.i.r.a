"""speaking: how a reply becomes sound, shared by the facade's say() and the streamed Hermes answer.

Helper module, not a plugin (no SPEC). Three parts:
- text rules: where the first spoken chunk ends (short, so the first audio is early), the sentence guard, and the
  splitter that turns Hermes's `assistant.delta` pieces into whole sentences while the answer is still arriving;
- caption groups: the reply cut into three-word groups with the time each one is due inside one audio chunk, so the
  wall's caption can be posted on the playback clock instead of an estimate on the page;
- Speaker: the pipeline (synthesis ahead of playback, the duck started with the first synthesis, and either one
  player opened during the first synthesis that the clips are written into (stream_play), or the next chunk's player
  launched just before the current one ends, never while it is still sounding: see ChunkTiming).
"""

import queue
import re
import threading
import time
import wave
import io

from .common import log
from .speech_link import SpeechOffline
from .tts_remote import clean_for_speech, speech_chunks

LEGACY_CLASSES = ()

# A sentence ends at . ! ? (closing quotes allowed) followed by whitespace, so "3.5" and "5.30" never split.
_SENT_END = re.compile(r"[.!?][\"')\]]*(?=\s)")
_CLAUSE_END = re.compile(r"[,;:](?=\s)")
CLAUSE_MIN_CHARS = 24  # a clause shorter than this is not worth a chunk of its own


def _clause_cut(text, upto, first=False):
    """Index just after a clause break at or before `upto` that leaves a clause worth speaking, else -1: the last such
    break, or the first with `first` (a stream takes the earliest one it has: waiting for a better cut costs time)."""
    best = -1
    for m in _CLAUSE_END.finditer(text[:upto]):
        if m.end() >= CLAUSE_MIN_CHARS:
            best = m.end()
            if first:
                break
    return best


HARD_CUT_MIN_CHARS = 20  # a hard cut never leaves a head shorter than this


def _hard_cut(text, upto, lo=HARD_CUT_MIN_CHARS):
    """Index of the space that ends the last whole word within the first `upto` characters (at least `lo`), else -1."""
    i = text.rfind(" ", 0, upto + 1)
    return i if i >= lo else -1


def cut_first(text, first_chars, hard_cut=0):
    """(head, rest) for the first spoken chunk: the first sentence, or its first clause when the sentence is longer
    than `first_chars` (the last clause that fits, else the earliest one there is), or, with `hard_cut` (characters) and no clause to cut at, the words that fit in that many
    characters (the player joins the chunks without a pause, so the cost is only the voice's phrasing there).
    (None, text) when the rule is off (first_chars 0) or the text is already short."""
    text = text.strip()
    if first_chars <= 0 or len(text) <= first_chars:
        return None, text
    m = _SENT_END.search(text)
    end = m.end() if m else len(text)
    if end <= first_chars:
        return text[:end].strip(), text[end:].strip()
    cut = _clause_cut(text, first_chars)
    if cut <= 0:
        # No clause within the limit: the earliest one in the sentence still beats the whole sentence (a stream takes it too).
        cut = _clause_cut(text, end, first=True)
        if cut >= end:
            cut = -1
    if cut > 0:
        return text[:cut].strip(), text[cut:].strip()
    if hard_cut > 0 and end > hard_cut:
        i = _hard_cut(text, hard_cut)
        if i > 0:
            return text[:i].strip(), text[i:].strip()
    return text[:end].strip(), text[end:].strip()


def split_sentences(text):
    """The sentences of a finished text, in order."""
    out, pos = [], 0
    for m in _SENT_END.finditer(text):
        out.append(text[pos:m.end()].strip())
        pos = m.end()
    tail = text[pos:].strip()
    if tail:
        out.append(tail)
    return [s for s in out if s]


def limit_sentences(text, n):
    """The first `n` sentences (0 keeps all)."""
    if n <= 0:
        return text
    return " ".join(split_sentences(text)[:n])


def split_for_speech(text, limit=280, max_chunks=3, first_chars=0, hard_cut=0):
    """The spoken chunks of a whole reply: a short first chunk, then v1's sentence packing for the rest."""
    text = clean_for_speech(text)
    head, rest = cut_first(text, first_chars, hard_cut)
    if head is None or max_chunks <= 1:
        return speech_chunks(text, limit, max_chunks)
    return [head] + speech_chunks(rest, limit, max_chunks - 1)


class StreamSplitter:
    """Whole sentences out of Hermes's assistant.delta pieces. feed() returns the chunks that became complete;
    finish(final) the ones left once the answer is complete (`final` is assistant.completed's content, which wins when
    it extends what the deltas spelled). The first chunk is cut early (see cut_first) so speech can start sooner.
    `max_sentences` caps how many chunks are produced (0 is no cap), `max_chars` the total spoken length."""

    def __init__(self, first_chars=90, max_sentences=0, max_chars=840, chunk_limit=280, hard_cut=0):
        self.first_chars, self.max_sentences, self.max_chars = first_chars, max_sentences, max_chars
        self.hard_cut = hard_cut  # see cut_first: a first chunk of this many characters when no clause break comes first
        self.chunk_limit = chunk_limit  # one TTS request never carries more than this, however long the sentence
        self.raw = ""
        self.pos = 0       # raw[:pos] has been handed out
        self.count = 0
        self.chars = 0

    @property
    def done(self):
        return (self.max_sentences > 0 and self.count >= self.max_sentences) or self.chars >= self.max_chars

    def _clip(self, chunk):
        """The chunk cut to the TTS limit at a word boundary; once something has been handed out, a chunk that no longer
        fits under the total length cap is dropped whole rather than cut in the middle of a word."""
        if len(chunk) > self.chunk_limit:
            head = chunk[:self.chunk_limit]
            chunk = head.rsplit(" ", 1)[0] if " " in head else head
        if self.chars and self.chars + len(chunk) > self.max_chars:
            return ""
        return chunk[:self.max_chars]

    def _take(self, end, out):
        chunk = self._clip(self.raw[self.pos:end].strip())
        self.pos = end
        if chunk:
            self.count += 1
            self.chars += len(chunk)
            out.append(chunk)

    def feed(self, delta):
        self.raw += delta
        out = []
        while not self.done:
            pending = self.raw[self.pos:]
            m = _SENT_END.search(pending)
            if m:
                end = m.end()
                if self.count == 0 and self.first_chars > 0 and end > self.first_chars:
                    cut = _clause_cut(pending, end, first=True)
                    if cut > 0:
                        end = cut
                self._take(self.pos + end, out)
            elif self.count == 0 and self.first_chars > 0 and len(pending) > self.first_chars and \
                    _clause_cut(pending, len(pending), first=True) > 0:
                self._take(self.pos + _clause_cut(pending, len(pending), first=True), out)
            elif self.count == 0 and self.hard_cut > 0 and len(pending) > self.hard_cut and \
                    _hard_cut(pending, self.hard_cut) > 0:
                self._take(self.pos + _hard_cut(pending, self.hard_cut), out)
            elif len(pending) > self.chunk_limit and " " in pending[:self.chunk_limit]:
                # A sentence with no end in sight: speak what fits instead of buffering it whole.
                self._take(self.pos + (len(pending[:self.chunk_limit].rsplit(" ", 1)[0]) or self.chunk_limit), out)
            else:
                break
        return out

    def finish(self, final=None):
        out = []
        if final and final.startswith(self.raw[:self.pos]) and len(final) >= len(self.raw[:self.pos]):
            self.raw = final
        elif not self.raw.strip() and final:
            self.raw = final
        for s in split_sentences(self.raw[self.pos:]):
            s = self._clip(s)
            if self.done or not s:
                break
            self.count += 1
            self.chars += len(s)
            out.append(s)
        self.pos = len(self.raw)
        return out


# -- caption groups ------------------------------------------------------------------------------------------------

_FUNCTION = {"a", "an", "the", "to", "of", "in", "on", "at", "and", "or", "my", "your", "is", "it"}
_SENT_WORD = re.compile(r"[.!?…:;][\"')\]]*$")
_COMMA_WORD = re.compile(r",[\"')\]]*$")
SENTENCE_PAUSE_S, COMMA_PAUSE_S = 0.35, 0.15


def _bare(w):
    return re.sub(r"^[^a-z0-9']+|[^a-z0-9']+$", "", w.lower())


def caption_words(text, target=3, lo=2, hi=4):
    """The text as groups of two to four words (about three), breaking at sentence ends and commas and never leaving a
    function word dangling; the same idea as the page's captionChunks, kept here so the listener can time them."""
    words = [w for w in re.sub(r"[*_`#>~|]+", " ", text or "").split() if w]
    out, i = [], 0
    while i < len(words):
        left = len(words) - i
        if left <= hi and not any(_SENT_WORD.search(w) for w in words[i:i + left - 1]):
            if left >= lo or not out:
                out.append(" ".join(words[i:]))
                break
        n = min(target, left)
        for k in range(lo, min(hi, left) + 1):
            w = words[i + k - 1]
            if _SENT_WORD.search(w) or _COMMA_WORD.search(w):
                n = k
                break
        while n < min(hi, left) and _bare(words[i + n - 1]) in _FUNCTION and not (_SENT_WORD.search(words[i + n - 1]) or _COMMA_WORD.search(words[i + n - 1])):
            n += 1
        if left - n == 1 and n < hi and not _SENT_WORD.search(words[i + n - 1]):
            n += 1
        out.append(" ".join(words[i:i + n]))
        i += n
    return out


def caption_schedule(text, audio_s, min_group_s=0.5):
    """[(offset_s, group_text)]: when each caption group is due inside one audio chunk of `audio_s` seconds. The time is
    shared by characters (a sentence end and a comma weigh a little more, since the voice pauses there) and a group
    that would show for less than `min_group_s` rides with its neighbour."""
    groups = caption_words(text)
    if not groups:
        return []
    weights = []
    for g in groups:
        pause = SENTENCE_PAUSE_S if _SENT_WORD.search(g) else COMMA_PAUSE_S if _COMMA_WORD.search(g) else 0.0
        weights.append(len(g) + pause * 15)  # a pause counts as about fifteen characters of speech
    total = sum(weights) or 1.0
    out, at = [], 0.0
    for g, w in zip(groups, weights):
        out.append([at, g, audio_s * w / total])
        at += audio_s * w / total
    merged = []
    for off, g, dur in out:
        if merged and merged[-1][2] < min_group_s:
            merged[-1][1] += " " + g
            merged[-1][2] += dur
        else:
            merged.append([off, g, dur])
    if len(merged) > 1 and merged[-1][2] < min_group_s:
        last = merged.pop()
        merged[-1][1] += " " + last[1]
    return [(o, g) for o, g, _ in merged]


def wav_seconds(wav):
    try:
        with wave.open(io.BytesIO(wav), "rb") as w:
            return w.getnframes() / float(w.getframerate())
    except (wave.Error, EOFError, ZeroDivisionError):
        return 0.0


# -- the pipeline --------------------------------------------------------------------------------------------------

OVERLAP_LOG_S = 0.05   # two clips that sounded together for longer than this are journalled
MAX_EXTRA_S = 0.8      # the most the learned margin may add


class ChunkTiming:
    """The hand-off margin between two chunk players, shared by every Speaker of the listener.

    A timed hand-off (launch the next player one clip length after this one was launched) is only seamless when both
    players take the same time to start. They do not always: the Bluetooth sink wakes up for the first clip of a reply
    and is awake for the rest, so a late first player used to be overtaken by the second. `margin_s` is the safety
    margin on every timed hand-off; when a finished reply shows two clips that did sound together, the overlap is added
    to `extra_s` (up to MAX_EXTRA_S) so the next reply leaves that much more room, and each clean boundary gives a
    quarter of it back."""

    def __init__(self, margin_s=0.1):
        self.margin_s = margin_s
        self.extra_s = 0.0
        self.lock = threading.Lock()

    def margin(self):
        with self.lock:
            return max(0.0, self.margin_s + self.extra_s)

    def note(self, overlap_s):
        """One timed boundary's measured overlap in seconds (negative is the pause between the clips)."""
        with self.lock:
            if overlap_s > 0.02:
                self.extra_s = min(MAX_EXTRA_S, self.extra_s + overlap_s)
            else:
                self.extra_s = self.extra_s * 0.75 if self.extra_s > 0.01 else 0.0


class _Player:
    """One chunk's player: its clip length, when it was launched and (once the player returned) when it ended."""

    __slots__ = ("text", "dur", "launched", "ended", "thread")

    def __init__(self, text, dur):
        self.text, self.dur = text, dur
        self.launched = self.ended = self.thread = None


class Speaker:
    """Speaks chunks as they are fed. `lis` is the facade (tts, playback, rep, src, _audio, _unduck, _guarded, _mark,
    _heard), `t` the turn. feed() is thread-safe and never blocks on speech; end() says nothing more is coming;
    wait() blocks until it has all been played or the turn was cancelled, and raises SpeechOffline when nothing at all
    could be spoken.

    Threads: synthesis (one chunk ahead of playback, so chunk N+1 is made while N plays), the duck (started with the
    first synthesis so it is done by the time the first audio is, not a serial step after it), and playback."""

    def __init__(self, lis, t, caption_sync=True, gapless=False, prestart_s=0.0, full_text=None, timing=None,
                 first_serial=True, stream=None, duck_wait_s=None):
        self.lis, self.t, self.caption_sync = lis, t, caption_sync
        pb = getattr(lis, "playback", None)
        # Streaming playback and the duck wait come from the playback service unless given. `is True` and a number check
        # keep a stand-in playback (a mock) from switching them on by accident.
        self.stream = (getattr(pb, "stream_play", False) is True and callable(getattr(pb, "open_stream", None))) \
            if stream is None else bool(stream)
        wait = getattr(pb, "duck_wait_s", 5.0) if duck_wait_s is None else duck_wait_s
        self.duck_wait_s = float(wait) if isinstance(wait, (int, float)) and not isinstance(wait, bool) else 5.0
        self.gapless, self.prestart_s = gapless, prestart_s
        self.timing = timing if timing is not None else ChunkTiming()
        self.first_serial = first_serial  # the hand-off after the first clip waits for that player to really end
        self.full_text = full_text  # with caption_sync off: the caption is this, posted once when the voice starts
        self.inq, self.outq = queue.Queue(), queue.Queue()
        self.err = None
        self.started = False        # the first audio has begun
        self.fed = 0
        self.first_fed_at = None
        self.first_audio_at = None
        self.spoken = []            # the chunk texts that were played
        self.fed_chars = 0          # characters handed to synthesis, for the length estimate below
        self.heard_chars = 0        # characters of the clips already made
        self.heard_s = 0.0          # their total length
        self.speak_ms = 0           # the best known total length sent to the reporter, only ever raised
        self._duck = None
        self._synth = None
        self._play = None
        self._lock = threading.Lock()

    # -- input
    def feed(self, text):
        text = clean_for_speech(text)
        if not text:
            return
        with self._lock:
            if self.first_fed_at is None:
                self.first_fed_at = time.monotonic()
                self._begin()
            self.fed += 1
            self.fed_chars += len(text)
        self.inq.put(text)

    def end(self):
        self.inq.put(None)

    def _begin(self):
        attention = getattr(self.t, 'attention_delivery', None)
        with self.t.lock:
            self.t.ducked = not attention
        # AttentionQueue owns the conditional duck and its restoration.
        target = (lambda: None) if attention else lambda: self.lis._audio('duck')
        self._duck = threading.Thread(target=target, daemon=True, name="mira-duck")
        self._duck.start()
        if getattr(self.lis.tts, "streaming_enabled", False) is True:
            self._play = threading.Thread(target=self._pcm_main, daemon=True, name="mira-pcm")
            self._play.start()
            return
        self._synth = threading.Thread(target=self._synth_main, daemon=True, name="mira-synth")
        self._play = threading.Thread(target=self._play_main, daemon=True, name="mira-play")
        self._synth.start()
        self._play.start()

    def _pcm_main(self):
        """Opt-in path: one pinned provider, bounded PCM, no mid-sentence replay."""
        lis, turn = self.lis, self.t
        cfg = lis.tts.streaming_router.config
        stream = None
        pinned = None
        failed = False
        text = ""
        try:
            stream = lis.playback.open_stream(rate=24000, channels=1)
            if stream is None:
                raise SpeechOffline("streaming playback unavailable")
            while turn.live:
                try:
                    text = self.inq.get(timeout=.02)
                except queue.Empty:
                    continue
                if text is None:
                    break
                if self._duck is not None:
                    self._duck.join(timeout=self.duck_wait_s)
                buffered = []
                size = 0
                def play(chunk):
                    allowed = getattr(lis, "_usefulness_playback_allowed", lambda t: t.live)
                    if not allowed(turn):
                        raise SpeechOffline("stale playback")
                    # Reserve 300 ms staging plus 200 ms producer/queue PCM.
                    playback_budget = max(100, cfg.max_buffer_ms - 500)
                    if not stream.play_pcm(chunk.pcm, turn.cancel, lis.rep.set_level, playback_budget):
                        raise SpeechOffline("PCM playback stopped")
                    if not self.started:
                        self.started = True
                        self.first_audio_at = time.monotonic()
                        turn.speaking_since = lis.src.clock()
                        turn.phase = "speaking"
                    # Sentence captions accompany scheduled PCM, never token arrival.
                    # Sink-latency alignment remains a real-room integration gate.
                    lis.rep.update("speaking", lis._heard, self.full_text or text, fast=True)
                frames = lis.tts.stream(text, turn.cancel, pinned=pinned)
                try:
                    for chunk in frames:
                        if not turn.live:
                            break
                        pinned = chunk.provider
                        buffered.append(chunk)
                        size += len(chunk.pcm)
                        if size >= cfg.buffer_ms * 48:
                            for pending in buffered:
                                play(pending)
                            buffered.clear()
                            size = 0
                    for pending in buffered:
                        if turn.live:
                            play(pending)
                finally:
                    frames.close()
                if turn.live:
                    self.spoken.append(text)
                    if lis._guarded(text):
                        turn.guarded = True
        except Exception:
            failed = True
            self.err = SpeechOffline("stream interrupted; full text retained")
            if turn.live:
                lis.rep.update("speaking", lis._heard, self.full_text or text or "", fast=True)
        finally:
            if stream is not None:
                if failed or not turn.live:
                    stream.done.set()
                    stream.close(kill=True)
                else:
                    # Never replay pending frames from a partly audible utterance.
                    stream.finish(lambda: turn.live, lis.rep.set_level)
            lis._unduck(turn)

    # -- synthesis
    def _synth_main(self):
        i = 0
        try:
            while True:
                try:
                    ch = self.inq.get(timeout=0.1)
                except queue.Empty:
                    if self.t.cancel.is_set():
                        break
                    continue
                if ch is None or self.t.cancel.is_set():
                    break
                self.outq.put((ch, self.lis.tts.tts(ch, pin=i > 0)))
                i += 1
        except SpeechOffline as e:
            self.err = e
        except Exception as e:  # a failed synthesis ends the speech, never the listener
            log(f"synthesis failed: {type(e).__name__}")
            self.err = SpeechOffline(str(e))
        self.outq.put(None)

    # -- playback
    def _open_stream(self):
        """This reply's player, started now so that it is ready when the first clip is, or None (streaming off, or the
        playback cannot start one)."""
        if not self.stream:
            return None
        try:
            return self.lis.playback.open_stream()
        except Exception as e:  # a player that will not start is the old way of playing, never a lost reply
            log(f"stream open failed: {type(e).__name__}")
            return None

    def _note_length(self, ch, wav):
        """Tell the reporter how long the reply is, as far as known: the clips made so far plus the chunks fed but not
        yet made, at the speech rate measured on the clips so far. Chunks stream in, so it is only ever raised."""
        self.heard_chars += len(ch)
        self.heard_s += wav_seconds(wav)
        est = self.heard_s
        if self.heard_chars and self.heard_s > 0:
            est += max(0, self.fed_chars - self.heard_chars) * self.heard_s / self.heard_chars
        ms = int(est * 1000)
        set_ms = getattr(self.lis.rep, "set_speak_ms", None)
        if set_ms is not None and ms > self.speak_ms:
            self.speak_ms = ms
            set_ms(ms)

    def _stream_chunk(self, stream, ch, wav, pcm):
        """Hand one chunk to the stream with its level and caption events (what `_say_file` does for a clip)."""
        lis, t = self.lis, self.t
        allowed = getattr(lis, "_usefulness_playback_allowed", lambda turn: turn.live)
        if not allowed(t):
            raise SpeechOffline("stale playback")
        captions = on_caption = None
        if self.caption_sync:
            heard = lis._heard

            def on_caption(group):
                if t.live:
                    lis.rep.update("speaking", heard, group, fast=True)

            captions = caption_schedule(ch, wav_seconds(wav))
        stream.play(ch, wav, pcm, lis.rep.set_level, captions, on_caption)

    def _play_main(self):
        lis, t = self.lis, self.t
        players = []
        stream = self._open_stream()
        try:
            while True:
                item = lis._next_wav(self.outq, t)
                if item is None or not t.live:
                    break
                ch, wav = item
                self._note_length(ch, wav)  # before the speaking post, so the first one already carries it
                if not self.started:
                    if self._duck is not None:
                        self._duck.join(timeout=self.duck_wait_s)
                    if not t.live:
                        break
                    self.started = True
                    self.first_audio_at = time.monotonic()
                    t.speaking_since = lis.src.clock()
                    t.phase = "speaking"
                    lis.rep.update("speaking", lis._heard, "" if self.caption_sync else (self.full_text or ch), fast=True)
                    if self.first_fed_at is not None:
                        # A journal line, not a loop mark: marks are the turn's event trail and carry their own contract.
                        log(f"first_audio {int((self.first_audio_at - self.first_fed_at) * 1000)} ms after the text")
                elif not self.caption_sync and not self.full_text:
                    lis.rep.update("speaking", lis._heard, ch, fast=True)  # a streamed answer has no whole text yet
                if lis._guarded(ch):
                    t.guarded = True
                if stream is not None:
                    pcm = stream.pcm_of(wav) if stream.alive() else None
                    if pcm is not None:
                        if stream.chunks == 0:
                            log(f"stream ready {int((time.monotonic() - stream.opened) * 1000)} ms before the first clip")
                        self.spoken.append(ch)
                        self._stream_chunk(stream, ch, wav, pcm)
                        continue
                    # A clip the player cannot take as it is (another rate) or a player that died: let it finish what it
                    # has, say what it never played, and play the rest clip by clip.
                    lost = self._finish_stream(stream)
                    stream = None
                    self._replay(lost)
                    if not t.live:
                        break
                if len(players) >= 2:
                    # At most two players exist at once: the one two back has really ended before another is launched.
                    self._wait_ended(players[-2])
                    if not t.live:
                        break
                self.spoken.append(ch)
                p = _Player(ch, wav_seconds(wav))
                p.thread = threading.Thread(target=self._play_one, args=(ch, wav, p), daemon=True, name="mira-say")
                p.launched = time.monotonic()
                p.thread.start()
                players.append(p)
                self._hand_off(players)
        finally:
            if stream is not None:
                self._replay(self._finish_stream(stream))
            for p in players:
                p.thread.join(timeout=60)
            self._learn(players)
            if self._duck is not None:
                self._duck.join(timeout=5)  # the music must be down before it is raised again
            lis._unduck(t)

    def _finish_stream(self, stream):
        """Let the stream drain (or end it when the turn is over); the chunks it never played, or none."""
        try:
            return stream.finish(lambda: self.t.live, self.lis.rep.set_level)
        except Exception as e:  # the unduck after this must always happen
            log(f"stream finish failed: {type(e).__name__}")
            return []

    def _replay(self, lost):
        """Say, one clip after the other, the chunks a dead player was handed and never played."""
        for ch, wav in lost:
            if not self.t.live:
                return
            self._play_one(ch, wav)

    def _wait_ended(self, p):
        while p.thread.is_alive() and self.t.live:
            p.thread.join(0.02)

    def _hand_off(self, players):
        """Block until the next chunk's player may be launched.

        The next clip must never start sounding while this one still does. The only certain signal is the player's own
        end, so that is what is waited for when it matters: after the first clip (the speaker may need to wake up, so its
        player starts slower than later ones), and for a clip whose length is unknown. For the others gapless mode
        launches one clip length after this player was launched, plus a safety margin (ChunkTiming), or as soon as the
        player has ended if that comes first; both players then pay the same start-up, so the second one's sound begins
        as the first one's ends."""
        p, t = players[-1], self.t
        timed = self.gapless and p.dur > 0 and not (self.first_serial and len(players) == 1)
        deadline = p.launched + max(0.0, p.dur - self.prestart_s) + self.timing.margin() if timed else None
        while p.thread.is_alive() and t.live and (deadline is None or time.monotonic() < deadline):
            p.thread.join(0.02)

    def _learn(self, players):
        """Journal and learn from the clips that sounded together: a clip's sound began as its player ended minus its
        length, so it began before the clip ahead of it ended when `prev.ended` is later than that."""
        if not self.t.live:
            return
        for i, (prev, nxt) in enumerate(zip(players, players[1:]), start=1):
            if prev.ended is None or nxt.ended is None or nxt.dur <= 0:
                continue
            overlap = prev.ended - (nxt.ended - nxt.dur)
            if overlap > OVERLAP_LOG_S:
                log(f"chunk overlap {int(overlap * 1000)} ms at boundary {i}")
            if i >= 2:  # the first boundary waits for the real end, so it says nothing about the timed hand-off
                self.timing.note(overlap)

    def _play_one(self, ch, wav, rec=None):
        import os
        import tempfile
        lis = self.lis
        allowed = getattr(lis, "_usefulness_playback_allowed", lambda t: t.live)
        if not self.t.live or not allowed(self.t):
            return  # cancelled between the launch decision and here: no sound after a barge-in
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as f:
            f.write(wav)
        try:
            lis._say_file(f.name, wav, ch if self.caption_sync else None, self.t)
        finally:
            if rec is not None:
                rec.ended = time.monotonic()
            try:
                os.unlink(f.name)
            except OSError:
                pass

    def wait(self):
        """Block until everything fed has been played (or the turn was cancelled)."""
        if self._play is None:
            return
        self._play.join()
        if self._synth is not None:
            self._synth.join(timeout=1)
        if not self.started and not self.t.cancel.is_set():
            raise self.err or SpeechOffline("no audio")
        if self.err is not None:
            log(f"speech ended early: {self.err}")
