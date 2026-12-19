"""Pocket fallback via the existing local whole-WAV speech route.

The route must be explicitly configured with Pocket Marius. A different or
missing provider identity is refused, never relabelled as Pocket. The callback
is injected so this adapter needs no Torch on listener/test imports.
"""
import io
import wave
from .base import MAX_AUDIO_BYTES, pcm_chunks


class PocketProvider:
    identity = "pocket"

    def __init__(self, synth):
        self.synth = synth

    def health(self):
        return {"ready": True, "provider": self.identity}

    def cancel(self, utterance_id):
        # The legacy route has no cancellation API. Its result is discarded.
        pass

    def stream(self, request, cancel_event):
        if cancel_event.is_set():
            return
        wav, provider, voice = self.synth(request.text, request.voice)
        if provider != self.identity or voice != "marius":
            raise RuntimeError("Pocket fallback identity mismatch")
        with wave.open(io.BytesIO(wav), "rb") as source:
            if (source.getnchannels(), source.getsampwidth(), source.getframerate()) != (1, 2, 24000):
                raise ValueError("Pocket PCM format mismatch")
            if source.getnframes() * 2 > MAX_AUDIO_BYTES:
                raise ValueError("Pocket audio too long")
            pcm = source.readframes(source.getnframes())
        for chunk in pcm_chunks(pcm, self.identity, request):
            if cancel_event.is_set():
                return
            yield chunk
