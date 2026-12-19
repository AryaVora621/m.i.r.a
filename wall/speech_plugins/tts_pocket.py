"""Opt-in Pocket TTS service using the benchmarked 4.0.1 streaming API.

No torch or pocket_tts import until start/load. One resident model, one warmup,
one synthesis at a time. Cancellation is cooperative between native chunks;
it cannot interrupt a native torch call already running.
"""
from __future__ import annotations

import threading

import numpy as np

from mirakit.plugin import ConfigError, Knob, PluginBase, PluginSpec
from .tts_engine import BusyError, WARM_TEXT, write_wav

ENGINE = "pocket"
MODEL = "pocket-tts-4.0.1"
VOICE = "marius"
MAX_CHARS = 600
MAX_AUDIO_S = 30


class PocketEngine:
    name = "tts.pocket"
    priority = 0
    voice_id = VOICE
    model_dir = MODEL

    def __init__(self, device="cuda", threads=2):
        if device not in ("cuda", "cpu"):
            raise ValueError("Pocket device must be cuda or cpu")
        self.device = device
        self.threads = threads
        self._model = None
        self._state = None
        self.rate = 0
        self.lock = threading.Lock()

    def load(self):
        with self.lock:
            if self._model is not None:
                return
            import torch
            from pocket_tts import TTSModel

            torch.set_num_threads(self.threads)
            model = TTSModel.load_model()
            if self.device == "cuda":
                model = model.to("cuda")
            state = model.get_state_for_audio_prompt(VOICE)
            rate = int(model.sample_rate)
            if rate <= 0:
                raise RuntimeError("invalid Pocket sample rate")
            audio = model.generate_audio_stream(state, WARM_TEXT)
            try:
                total = 0
                for chunk in audio:
                    total += chunk.detach().cpu().numpy().size
                    if total > rate * MAX_AUDIO_S:
                        raise RuntimeError("Pocket warmup duration exceeded")
                if not total:
                    raise RuntimeError("Pocket warmup produced no audio")
            finally:
                close = getattr(audio, "close", None)
                if close:
                    close()
            self._model, self._state, self.rate = model, state, rate

    def identity(self, voice=""):
        return {"provider": ENGINE, "model": MODEL, "voice": VOICE}

    def validate(self, text, voice="", speed=0.0, peak=0.0):
        if not isinstance(text, str) or not text.strip() or len(text) > MAX_CHARS:
            raise ConfigError(f"text must be 1..{MAX_CHARS} chars", "text")
        if voice not in ("", VOICE):
            raise ConfigError("Pocket supports only marius", "voice", code="unknown_voice")
        if speed not in (0.0, 1.0) or peak != 0.0:
            raise ConfigError("Pocket does not support speed or peak overrides", "speed")

    def _samples(self, text, cancel):
        if not self.lock.acquire(blocking=False):
            raise BusyError("Pocket synthesis is busy")
        audio = None
        try:
            if cancel.is_set():
                return
            if self._model is None:
                raise RuntimeError("Pocket engine is not running")
            audio = self._model.generate_audio_stream(self._state, text)
            total = 0
            while not cancel.is_set():
                try:
                    tensor = next(audio)
                except StopIteration:
                    break
                if cancel.is_set():
                    return
                samples = np.asarray(tensor.detach().cpu().numpy(), dtype=np.float32).reshape(-1)
                total += samples.size
                if total > self.rate * MAX_AUDIO_S or not np.isfinite(samples).all():
                    raise RuntimeError("invalid or oversized Pocket audio")
                if samples.size:
                    yield samples
            if not total and not cancel.is_set():
                raise RuntimeError("Pocket produced no audio")
        finally:
            try:
                close = getattr(audio, "close", None)
                if close:
                    close()
            finally:
                self.lock.release()

    def synth(self, text, voice="", speed=0.0, peak=0.0):
        self.validate(text, voice, speed, peak)
        samples = list(self._samples(text, threading.Event()))
        return write_wav(np.concatenate(samples), self.rate), VOICE

    def stream(self, request, cancel_event):
        from speech.providers.base import AudioChunk, FRAME_BYTES, RATE

        self.validate(request.text, request.voice)
        if self.rate != RATE or request.sample_rate != self.rate:
            raise ValueError("Pocket sample rate does not match MPCM v1")
        source = self._samples(request.text, cancel_event)
        try:
            for samples in source:
                pcm = (np.clip(samples, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()
                for offset in range(0, len(pcm), FRAME_BYTES):
                    if cancel_event.is_set():
                        return
                    yield AudioChunk(pcm[offset:offset + FRAME_BYTES], ENGINE, VOICE,
                                     self.rate, request.sentence_index, MODEL)
        finally:
            source.close()

    def clear(self):
        with self.lock:
            self._model = self._state = None
            self.rate = 0


class PocketPlugin(PluginBase):
    def __init__(self, ctx, cfg):
        super().__init__(ctx, cfg)
        self.engine = PocketEngine(cfg.device, cfg.threads)

    def start(self):
        self.engine.load()
        self.ctx.provide("tts", self.engine)

    def stop(self):
        self.engine.clear()

    def status(self):
        return {"provider": ENGINE, "voice": VOICE, "sample_rate": self.engine.rate,
                "ready": self.engine._model is not None, "device": self.engine.device}


SPEC = PluginSpec(
    name="tts.pocket", kind="tts", version="1", machine="speech",
    summary="Opt-in local Pocket TTS with the built-in marius voice",
    provides=("tts",), create=lambda ctx, cfg: PocketPlugin(ctx, cfg),
    default_enabled=False, required=False,
    knobs=(
        Knob("device", "enum", "cuda", "Pocket inference device; CPU is an explicit fallback.",
             choices=("cuda", "cpu"), applies="restart", topic="voice"),
        Knob("threads", "int", 2, "Torch CPU threads used by Pocket.", unit="threads",
             min=1, max=8, applies="restart", topic="voice"),
    ),
    tests=("wall/tests/speech/test_sp_pocket.py",),
)
