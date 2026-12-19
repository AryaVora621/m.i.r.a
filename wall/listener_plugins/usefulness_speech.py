"""Assemble existing bounded PCM routing without duplicating its framing parser."""
import http.client
import io
import json
import wave
from dataclasses import fields
from urllib.parse import urlsplit
from urllib.request import Request, build_opener, ProxyHandler

from .common import read_secret
from .usefulness_transport import LocalJSON, _NoRedirect
from speech.providers.base import AudioChunk, FRAME_BYTES
from speech.providers.remote_stream import RemoteProvider
from speech_plugins.tts_streaming import StreamingConfig, StreamingRouter


class _RouteConnection:
    def __init__(self, connection, path):
        self.connection, self.path = connection, path

    def __getattr__(self, name):
        return getattr(self.connection, name)

    def request(self, method, path, body, headers):
        return self.connection.request(method, self.path, body, headers)


class SpeechStreamProvider(RemoteProvider):
    def __init__(self, origin, token_file, *, identity, path, **deadline_kwargs):
        if path not in ("/tts/stream", "/v1/tts"):
            raise ValueError("unsupported streaming route")
        parsed = urlsplit(origin)
        cls = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
        super().__init__(origin, "", connection_factory=lambda *a, **kw: _RouteConnection(cls(*a, **kw), path),
                         **deadline_kwargs)
        self.identity, self.token_file = identity, token_file

    def stream(self, request, cancel_event):
        self.token = read_secret(self.token_file)
        if not self.token:
            raise RuntimeError("speech credential unavailable")
        yield from super().stream(request, cancel_event)


class KokoroWav:
    identity = "kokoro"

    def __init__(self, origin, token_file):
        self.transport = LocalJSON(origin, token_file)

    def cancel(self, utterance_id):
        pass  # Whole-WAV HTTP is bounded by a two-second timeout, not preemptible inference.

    def stream(self, request, cancel_event):
        if cancel_event.is_set():
            return
        token = read_secret(self.transport.token_file)
        if not token:
            raise RuntimeError("speech credential unavailable")
        req = Request(self.transport.origin + "/tts", data=json.dumps({"text": request.text}).encode(),
                      headers={"Content-Type": "application/json", "Authorization": "Bearer " + token})
        with build_opener(ProxyHandler({}), _NoRedirect()).open(req, timeout=2) as response:
            if response.getheader("X-Mira-Provider") != self.identity:
                raise ValueError("Kokoro identity mismatch")
            data = response.read(1444097)
        if len(data) > 1444096:
            raise ValueError("WAV too large")
        with wave.open(io.BytesIO(data)) as wav:
            if (wav.getframerate(), wav.getnchannels(), wav.getsampwidth()) != (24000, 1, 2):
                raise ValueError("WAV format mismatch")
            pcm = wav.readframes(wav.getnframes())
        for start in range(0, len(pcm), FRAME_BYTES):
            if cancel_event.is_set():
                return
            yield AudioChunk(pcm[start:start + FRAME_BYTES], self.identity, request.voice,
                             request.sample_rate, request.sentence_index)


class _PocketFallback:
    identity = "pocket"

    def __init__(self, pocket, kokoro, config):
        self.pocket, self.kokoro = pocket, kokoro
        self.router = StreamingRouter(pocket, kokoro, config)

    def stream(self, request, cancel_event):
        yield from self.router.stream(request, cancel_event)

    def cancel(self, utterance_id):
        self.pocket.cancel(utterance_id)
        self.kokoro.cancel(utterance_id)


def build_streaming(config):
    if config.get("enabled") is not True:
        return None
    names = {field.name for field in fields(StreamingConfig)}
    settings = StreamingConfig(**{key: value for key, value in config.items() if key in names})
    deadlines = {key: getattr(settings, key) for key in
                 ("connect_timeout_s", "first_audio_timeout_s", "stall_timeout_s")}
    remote = SpeechStreamProvider(config["remote_url"], config["remote_token_file"],
        identity="chatterbox-nano-fp32", path="/v1/tts", **deadlines)
    pocket = SpeechStreamProvider(config["pocket_url"], config["pocket_token_file"],
        identity="pocket", path="/tts/stream", **deadlines)
    fallback = pocket
    if config.get("kokoro_enabled") is True:
        fallback = _PocketFallback(pocket, KokoroWav(config["kokoro_url"], config["kokoro_token_file"]), settings)
    return StreamingRouter(remote, fallback, settings)
