"""Model-independent, bounded PCM contract. No model imports at module import time."""
from dataclasses import dataclass
from typing import Protocol, Iterator
import threading
import uuid

RATE = 24000
FRAME_BYTES = 4800  # 100 ms, mono signed little-endian PCM16
MAX_AUDIO_BYTES = RATE * 2 * 30


@dataclass(frozen=True)
class SpeechRequest:
    request_id: str
    text: str
    voice: str = "marius"
    sample_rate: int = RATE
    sentence_index: int = 0

    def __post_init__(self):
        if str(uuid.UUID(self.request_id)) != self.request_id:
            raise ValueError("invalid request id")
        if not isinstance(self.text, str) or not self.text.strip() or len(self.text) > 600:
            raise ValueError("invalid text length")
        if self.voice != "marius" or self.sample_rate != RATE:
            raise ValueError("unsupported voice or sample rate")
        if type(self.sentence_index) is not int or not 0 <= self.sentence_index < 1000:
            raise ValueError("invalid sentence index")


@dataclass(frozen=True)
class AudioChunk:
    pcm: bytes
    provider: str
    voice: str = "marius"
    sample_rate: int = RATE
    sentence_index: int = 0
    version: str = "1"

    def __post_init__(self):
        if not self.pcm or len(self.pcm) > FRAME_BYTES or len(self.pcm) % 2:
            raise ValueError("invalid PCM frame")
        if self.sample_rate != RATE:
            raise ValueError("unsupported PCM format")


class Provider(Protocol):
    identity: str
    def health(self) -> dict: ...
    def stream(self, request: SpeechRequest, cancel_event: threading.Event) -> Iterator[AudioChunk]: ...
    def cancel(self, utterance_id: str) -> None: ...


def request_payload(request):
    """The sole builder for the binary service's v1 JSON request."""
    return {"request_id": request.request_id, "text": request.text, "voice": request.voice,
            "format": "pcm_s16le", "sample_rate": request.sample_rate,
            "sentence_index": request.sentence_index}


def parse_request(body):
    if not isinstance(body, dict) or set(body) - {
        "request_id", "text", "voice", "format", "sample_rate", "sentence_index"
    } or body.get("format") != "pcm_s16le":
        raise ValueError("invalid request")
    return SpeechRequest(body["request_id"], body["text"], body["voice"],
                         body["sample_rate"], body.get("sentence_index", 0))


def pcm_chunks(pcm, provider, request):
    if len(pcm) > MAX_AUDIO_BYTES or len(pcm) % 2:
        raise ValueError("audio duration or alignment")
    for offset in range(0, len(pcm), FRAME_BYTES):
        yield AudioChunk(pcm[offset:offset + FRAME_BYTES], provider, request.voice,
                         request.sample_rate, request.sentence_index)
