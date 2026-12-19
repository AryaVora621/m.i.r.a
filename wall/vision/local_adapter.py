"""Stage 6 interface only. No weights, downloads, resident worker or cloud fallback."""
from typing import Protocol
from threading import Event
from .models import CameraError


class VisionProvider(Protocol):
    def analyze(self, jpeg: bytes, question: str, cancel: Event, timeout_s: float = 15.0) -> dict:
        """Return bounded text/confidence; cancel before dispatch and discard late responses."""
        ...


class LocalVisionUnavailable:
    capabilities = {'ocr': False, 'identification': False, 'watch': False}

    def analyze(self, jpeg, question, cancel, timeout_s=15.0):
        raise CameraError('local_not_installed', 422)
