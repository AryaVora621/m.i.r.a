"""Synthetic provider, never opens audio hardware."""
from .base import pcm_chunks


class FakeProvider:
    identity = "fake"

    def __init__(self, pcm=b"\x00\x00" * 12000):
        self.pcm = pcm
        self.cancelled = []

    def health(self):
        return {"ready": True, "provider": self.identity}

    def stream(self, request, cancel_event):
        for chunk in pcm_chunks(self.pcm, self.identity, request):
            if cancel_event.is_set():
                return
            yield chunk

    def cancel(self, utterance_id):
        self.cancelled.append(utterance_id)
