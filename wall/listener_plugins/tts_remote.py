"""tts.remote: text-to-speech through the speech.link object. clean_for_speech and speech_chunks are v1's (copied);
TtsRemote adds the per-request voice, speed and peak, the chunk limits as knobs and the pinned voice of one reply.

FIXED: markdown is stripped by clean_for_speech and replies are split on sentence ends.
"""

import collections
import re
import threading
import time

from mirakit.plugin import ConfigError, Knob, PluginBase, PluginSpec

from .common import log

LEGACY_CLASSES = ()


def clean_for_speech(text):
    t = re.sub(r"```.*?```", " ", text, flags=re.S)
    t = re.sub(r"`([^`]*)`", r"\1", t)
    t = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", t)
    t = re.sub(r"https?://\S+", "", t)
    t = re.sub(r"(?m)^\s{0,3}(#{1,6}|[-*+>]|\d+[.)])\s+", "", t)
    t = re.sub(r"[*_~#|]+", "", t)
    return " ".join(t.split())


def speech_chunks(text, limit=280, max_chunks=3):
    """Whole sentences up to ~280 chars each, at most three: long replies are cut, not read for a minute."""
    sentences = re.split(r"(?<=[.!?])\s+", text)
    chunks, cur = [], ""
    for s in sentences:
        if len(s) > limit:
            s = s[:limit].rsplit(" ", 1)[0]
        if cur and len(cur) + 1 + len(s) > limit:
            chunks.append(cur)
            cur = s
        else:
            cur = f"{cur} {s}".strip()
    if cur:
        chunks.append(cur)
    return chunks[:max_chunks]


# Fixed lines she says again and again (the intents' confirmations, the brain's send results). Synthesised in the
# background so the first of them in a day costs no server round trip either.
DEFAULT_WARM_LINES = ["Playing.", "Paused.", "Next song.", "Done.", "Cleared.", "Sending.", "Not sent.",
                      "I could not send that.", "I could not do that.", "It is on the screen.", "Printers are up.",
                      "School is up.", "Week is up.", "Homelab is up.", "Brief is up.", "Recap is up.",
                      "Exams are up.", "Board is up."]
WARM_START_S = 30.0     # the first warm request waits this long after the plugin starts (boot is busy enough)
WARM_GAP_S = 0.6        # between two warm requests: the speech server is shared with real replies
CACHE_MAX_BYTES = 12 << 20


class WavCache:
    """Short synthesised lines, so a line said before costs no round trip. Keyed by what changes the sound (voice sent,
    speed, peak, whether the voice is pinned, the text); an entry keeps the voice id the server answered with, which a
    hit hands back as the reply voice so later chunks of the reply stay pinned to it. Entries expire (the server's
    voice may have changed); an unpinned answer that names another voice than the cached ones drops them all."""

    def __init__(self, items=48, ttl_s=900.0, max_chars=90, clock=time.monotonic):
        self.items, self.ttl_s, self.max_chars, self.clock = items, ttl_s, max_chars, clock
        self.d = collections.OrderedDict()
        self.bytes = 0
        self.voice = ""       # the voice id the cached unpinned answers came with
        self.hits = self.misses = 0
        self.lock = threading.Lock()

    @property
    def on(self):
        return self.items > 0 and self.ttl_s > 0

    @staticmethod
    def norm(text):
        return " ".join(text.split())

    def key(self, text, voice, speed, peak, pin, provider="", version="", sample_format=""):
        # Streaming never caches private answers; these fields support approved fixed phrases.
        t = self.norm(text)
        if not self.on or not t or len(t) > self.max_chars:
            return None
        legacy = (voice or "", float(speed or 0.0), float(peak or 0.0), bool(pin), t)
        return (provider, version, sample_format) + legacy if provider else legacy

    def get(self, key):
        with self.lock:
            e = self.d.get(key)
            if e is not None and self.clock() - e[0] > self.ttl_s:
                self.bytes -= len(e[1])
                del self.d[key]
                e = None
            if e is None:
                self.misses += 1
                return None
            self.d.move_to_end(key)
            self.hits += 1
            return e[1], e[2]

    def put(self, key, wav, voice):
        if not wav:
            return
        with self.lock:
            old = self.d.pop(key, None)
            if old is not None:
                self.bytes -= len(old[1])
            self.d[key] = (self.clock(), wav, voice)
            self.bytes += len(wav)
            while self.d and (len(self.d) > self.items or self.bytes > CACHE_MAX_BYTES):
                _, e = self.d.popitem(last=False)
                self.bytes -= len(e[1])

    def note_voice(self, voice):
        """The voice an unpinned answer came with: another one than the cache holds means the server's voice changed."""
        if not voice:
            return
        with self.lock:
            if self.voice and voice != self.voice:
                self.d.clear()
                self.bytes = 0
            self.voice = voice

    def clear(self):
        with self.lock:
            self.d.clear()
            self.bytes = 0


class TtsRemote:
    """The `tts` service (spec 2.2). Chunking reads its limits per call, so a live knob needs no rebuild."""

    def __init__(self, speech, voice="", speed=0.0, peak=0.0, chunk_limit=280, max_chunks=3, pin_voice=True,
                 first_chunk_chars=0, cache_items=0, cache_ttl_s=900.0, cache_max_chars=90, first_chunk_hard_cut=0):
        self.speech, self.voice, self.speed, self.peak = speech, voice, speed, peak
        self.chunk_limit, self.max_chunks, self.pin_voice = chunk_limit, max_chunks, pin_voice
        self.first_chunk_chars, self.first_chunk_hard_cut = first_chunk_chars, first_chunk_hard_cut
        self.cache = WavCache(cache_items, cache_ttl_s, cache_max_chars)

    @property
    def streaming_enabled(self):
        router = getattr(self, "streaming_router", None)
        return router is not None and router.config.enabled is True

    def configure_streaming(self, router):
        """W0 installs an explicitly configured router; absent means legacy behavior."""
        self.streaming_router = router

    def stream(self, text, cancel_event, request_id=None, sentence_index=0, pinned=None):
        import uuid
        from speech.providers.base import SpeechRequest
        request = SpeechRequest(request_id or str(uuid.uuid4()), text, "marius", 24000, sentence_index)
        yield from self.streaming_router.stream(request, cancel_event, pinned=pinned)

    def chunks(self, text):
        from .speaking import split_for_speech  # speaking imports this module's helpers: the import waits for first use
        return split_for_speech(text, self.chunk_limit, self.max_chunks, self.first_chunk_chars, self.first_chunk_hard_cut)

    def tts(self, text, pin=False):
        """Chunk 1 of a reply goes out unpinned and records the voice the server chose; later chunks (pin=True)
        carry that voice, so one reply never changes voice half way. A short line said before comes from the cache."""
        pin = bool(pin and self.pin_voice)
        sent = (getattr(self.speech, "reply_voice", "") or self.voice) if pin else self.voice
        key = self.cache.key(text, sent, self.speed, self.peak, pin)
        if key is not None:
            hit = self.cache.get(key)
            if hit is not None:
                if not pin:
                    self.speech.reply_voice = hit[1]  # what the server's answer would have recorded
                return hit[0]
        wav = self.speech.tts(text, voice=self.voice, speed=self.speed, peak=self.peak, pin=pin)
        if key is not None:
            voice = getattr(self.speech, "reply_voice", "") or ""
            if not pin:
                self.cache.note_voice(voice)
            self.cache.put(key, wav, sent if pin else voice)
        return wav

    def warm(self, lines, stop=None, gap_s=WARM_GAP_S):
        """Synthesise `lines` into the cache (unpinned, as chunk 1 of a reply). Never touches the pinned voice. Stops at
        the first failure: the server is down and the lines are not worth hammering it for."""
        n = 0
        for line in lines:
            if stop is not None and stop.is_set():
                break
            key = self.cache.key(line, self.voice, self.speed, self.peak, False)
            if key is None or self.cache.get(key) is not None:
                continue
            try:
                wav, voice = self.speech.tts_voice(line, voice=self.voice, speed=self.speed, peak=self.peak)
            except Exception:
                break
            self.cache.note_voice(voice)
            self.cache.put(key, wav, voice)
            n += 1
            if stop is not None:
                if stop.wait(gap_s):
                    break
            else:
                time.sleep(gap_s)
        return n

    def render_preview(self, text, voice, speed, peak):
        """One sample for a preview: no pin and no reply_voice."""
        return self.speech.render(text, voice=voice, speed=speed, peak=peak)


class TtsRemotePlugin(PluginBase):
    def start(self):
        c = self.cfg
        speech = self.ctx.get("speech")
        self.tts = TtsRemote(speech, c.voice, c.speed, c.peak, c.chunk_limit, c.max_chunks, c.pin_voice,
                              c.first_chunk_chars, c.cache_items, c.cache_ttl_s, c.cache_max_chars, c.first_chunk_hard_cut)
        speech.voice = c.voice  # v1 kept the configured voice on the Speech object; the tts calls pass it too
        self.ctx.provide("tts", self.tts)
        self._stop = threading.Event()
        self._warmer = None
        self._start_warmer()

    def stop(self):
        stop = getattr(self, "_stop", None)
        if stop is not None:
            stop.set()

    def _start_warmer(self):
        """Keep the fixed lines fresh: one pass shortly after start, then again before they expire."""
        c = self.cfg
        if self.tts.cache.on and c.warm_lines and (self._warmer is None or not self._warmer.is_alive()):
            self._warmer = threading.Thread(target=self._warm_main, daemon=True, name="mira-tts-warm")
            self._warmer.start()

    def _warm_main(self):
        stop = self._stop
        if stop.wait(self.warm_start_s):
            return
        while not stop.is_set():
            c, t = self.cfg, self.tts
            if not (t.cache.on and c.warm_lines):
                return
            try:
                n = t.warm(list(c.warm_lines), stop)
                if n:
                    log(f"tts cache warmed {n} lines")
            except Exception as e:  # a warm pass never matters more than the reply it is warming for
                log(f"tts cache warm failed: {type(e).__name__}")
            if stop.wait(max(30.0, c.cache_ttl_s * 0.8)):
                return

    warm_start_s = WARM_START_S

    def apply(self, changed, cfg):
        self.cfg = cfg
        t = self.tts
        sound = (t.voice, t.speed, t.peak)
        t.voice, t.speed, t.peak = cfg.voice, cfg.speed, cfg.peak
        t.chunk_limit, t.max_chunks, t.pin_voice = cfg.chunk_limit, cfg.max_chunks, cfg.pin_voice
        t.first_chunk_chars, t.first_chunk_hard_cut = cfg.first_chunk_chars, cfg.first_chunk_hard_cut
        t.cache.items, t.cache.ttl_s, t.cache.max_chars = cfg.cache_items, cfg.cache_ttl_s, cfg.cache_max_chars
        if sound != (cfg.voice, cfg.speed, cfg.peak) or not t.cache.on:
            t.cache.clear()  # keys carry voice, speed and peak, but a freshly chosen voice should not wait for the sweep
        t.speech.voice = cfg.voice
        self._start_warmer()

    def status(self):
        c = self.tts.cache
        return {"pinned_voice": self.tts.speech.reply_voice, "cache": {"lines": len(c.d), "hits": c.hits, "misses": c.misses}}


def validate(values):
    if values["speed"] and values["speed"] < 0.5:
        raise ConfigError("speed is 0 (the server setting) or 0.5 to 1.6", "speed")
    if values["peak"] and values["peak"] < 0.3:
        raise ConfigError("peak is 0 (the server setting) or 0.3 to 0.98", "peak")


SPEC = PluginSpec(
    name="tts.remote", kind="tts", version="1", machine="listener", provides=("tts",), needs=("speech",),
    summary="Text-to-speech through the speech server, with chunking and a pinned voice per reply.",
    create=lambda ctx, cfg: TtsRemotePlugin(ctx, cfg), order=85, validate=validate,
    knobs=(
        Knob("voice", "str", "", "Voice sent per request; empty uses the mini's current voice.", unit="chars", min=0,
             max=200, arg="voice", env="MIRA_VOICE"),
        Knob("speed", "float", 0.0, "Per-request speed override, 0 for the server setting.", unit="x", min=0,
             max=1.6),
        Knob("peak", "float", 0.0, "Per-request loudness override, 0 for the server setting.", unit="peak", min=0,
             max=0.98),
        Knob("chunk_limit", "int", 280, "Longest spoken chunk.", unit="chars", min=80, max=600),
        Knob("max_chunks", "int", 3, "Chunks spoken per reply; the rest is dropped.", unit="chunks", min=1, max=10),
        Knob("pin_voice", "bool", True, "Later chunks of one reply use the voice id the first chunk got."),
        Knob("first_chunk_chars", "int", 60, "The first spoken chunk is one sentence, or its first clause when longer than "
             "this, so the voice starts sooner; 0 packs it like the rest.",
             unit="chars", min=0, max=300),
        Knob("first_chunk_hard_cut", "int", 0, "With no comma to cut the first sentence at, speak its first words up to this many "
             "characters first (about 40 characters synthesise in half a second); 0 is off.",
             unit="chars", min=0, max=120),
        Knob("cache_items", "int", 48, "Short spoken lines kept so a line said before needs no synthesis; 0 turns the cache "
             "off.", unit="lines", min=0, max=500),
        Knob("cache_ttl_s", "float", 900.0, "Seconds a cached line is used before it is made again (the server's voice "
             "may have changed).", unit="s", min=30, max=86400),
        Knob("cache_max_chars", "int", 90, "Only lines up to this long are cached.", unit="chars", min=10, max=280),
        Knob("warm_lines", "list[str]", list(DEFAULT_WARM_LINES), "Fixed lines made into the cache in the background "
             "after start and again before they expire; empty makes none.", unit="lines", min=0, max=60),
    ),
    tests=("wall/tests/plugins/test_lp_tts_remote.py",),
)
