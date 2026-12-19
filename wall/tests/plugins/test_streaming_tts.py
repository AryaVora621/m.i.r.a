"""Synthetic PCM only. These tests do not establish runtime/audio acceptance."""
import io
import json
import socket
import threading
import time
import uuid
from contextlib import contextmanager
from urllib.request import Request, urlopen
from urllib.error import HTTPError

import pytest

from speech.providers.base import SpeechRequest, request_payload
from speech.providers.fake import FakeProvider
from speech.providers.framing import FrameParser, encode_frame
from speech.providers.remote_stream import RemoteProvider
from speech.remote_server import SpeechService, Server, make_handler
from speech_plugins.tts_streaming import StreamingRouter, StreamingConfig, CircuitBreaker, InterruptedSpeech


def request(text="Hello."):
    return SpeechRequest(str(uuid.uuid4()), text)


@contextmanager
def server(provider=None, peers=("127.0.0.1",), admission=lambda: True):
    service = SpeechService(provider or FakeProvider(), "synthetic-test-bearer-not-a-secret", peers, admission)
    srv = Server(("127.0.0.1", 0), make_handler(service))
    thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": .01}, daemon=True)
    thread.start()
    try:
        yield service, "http://127.0.0.1:" + str(srv.server_port)
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(1)


def post(url, req, token="synthetic-test-bearer-not-a-secret"):
    return urlopen(Request(url + "/v1/tts", data=json.dumps(request_payload(req)).encode(),
                           headers={"Authorization": "Bearer " + token,
                                    "Content-Type": "application/json"}), timeout=2)


def test_frames_roundtrip_partial():
    req = request()
    data = encode_frame(req.request_id, 0, 0, b"\0\0" * 30) + encode_frame(req.request_id, 0, 1, end=True)
    parser = FrameParser(req)
    got = []
    for byte in data:
        got.extend(parser.feed(bytes([byte])))
    parser.finish()
    assert got == [b"\0\0" * 30]


def test_frames_reject_truncated_wrong_id_sequence_and_alignment():
    req = request()
    with pytest.raises(ValueError):
        FrameParser(req).finish()
    for wire in (encode_frame(str(uuid.uuid4()), 0, 0, b"\0\0"),
                 encode_frame(req.request_id, 0, 2, b"\0\0")):
        with pytest.raises(ValueError):
            FrameParser(req).feed(wire)
    with pytest.raises(ValueError):
        encode_frame(req.request_id, 0, 0, b"x")


class Slow(FakeProvider):
    identity = "slow"
    def __init__(self, first=False):
        super().__init__()
        self.first = first
        self.closed = threading.Event()
    def stream(self, req, cancel):
        try:
            if self.first:
                yield next(super().stream(req, cancel))
            cancel.wait(1)
        finally:
            self.closed.set()


def router(remote, fallback=None):
    return StreamingRouter(remote, fallback or FakeProvider(), StreamingConfig(
        enabled=True, first_audio_timeout_s=.04, stall_timeout_s=.04))


def test_first_audio_timeout_falls_back():
    remote = Slow()
    chunks = list(router(remote).stream(request(), threading.Event()))
    assert chunks and {x.provider for x in chunks} == {"fake"}
    assert remote.closed.wait(.1)


def test_midstream_stall_does_not_replay():
    remote = Slow(first=True)
    chunks = []
    with pytest.raises(InterruptedSpeech):
        for chunk in router(remote).stream(request(), threading.Event()):
            chunks.append(chunk)
    assert len(chunks) == 1 and chunks[0].provider == "slow"
    assert remote.closed.wait(.1)


def test_breaker_three_failures_and_half_open():
    now = [100.0]
    breaker = CircuitBreaker(clock=lambda: now[0])
    for _ in range(3):
        assert breaker.acquire()
        breaker.failure()
    assert breaker.state == "open" and not breaker.acquire()
    now[0] += 29.99
    assert not breaker.acquire()
    now[0] += .01
    assert breaker.state == "half_open" and breaker.acquire()
    assert not breaker.acquire()
    breaker.success()
    assert breaker.state == "closed" and breaker.acquire()


def test_cancel_closes_within_100ms():
    remote = Slow()
    cancel = threading.Event()
    r = router(remote)
    thread = threading.Thread(target=lambda: list(r.stream(request(), cancel)))
    thread.start()
    time.sleep(.01)
    started = time.monotonic()
    cancel.set()
    thread.join(.09)
    assert not thread.is_alive()
    assert remote.closed.wait(.01)
    assert time.monotonic() - started < .1


@pytest.mark.parametrize("status", [429, 503])
def test_busy_unavailable_falls_back(status):
    class Busy(FakeProvider):
        def stream(self, req, cancel):
            raise HTTPError("http://localhost/v1/tts", status, "busy", {}, None)
            yield
    assert {c.provider for c in router(Busy()).stream(request(), threading.Event())} == {"fake"}


def test_flag_off_legacy_unchanged_and_cache_identity():
    from listener_plugins.tts_remote import TtsRemote, WavCache
    class Legacy:
        reply_voice = "old"
        def tts(self, text, **kwargs):
            return b"original-wav"
    old = TtsRemote(Legacy())
    assert old.streaming_enabled is False
    old.configure_streaming(StreamingRouter(FakeProvider(), FakeProvider()))
    assert old.streaming_enabled is False
    assert old.tts("hello") == b"original-wav"
    cache = WavCache()
    assert cache.key("hello", "marius", 0, 0, False, "pocket") != cache.key("hello", "marius", 0, 0, False, "nano")


def test_server_auth_peer_size_and_no_token_logs(capsys):
    with server() as (_, url):
        for token in ("", "wrong"):
            with pytest.raises(HTTPError) as error:
                post(url, request(), token)
            assert error.value.code == 401
        req = request()
        body = request_payload(req)
        body["text"] = "a" * 601
        with pytest.raises(HTTPError) as error:
            urlopen(Request(url + "/v1/tts", data=json.dumps(body).encode(), headers={
                "Authorization": "Bearer synthetic-test-bearer-not-a-secret", "Content-Type": "application/json"}))
        assert error.value.code == 413
    with server(peers=("127.0.0.2",)) as (_, url):
        with pytest.raises(HTTPError) as error:
            post(url, request())
        assert error.value.code == 403
    captured = capsys.readouterr()
    assert "synthetic-test-bearer" not in captured.out + captured.err
    assert "wrong" not in captured.out + captured.err


def test_queue_one_rejects_third_request():
    class Blocking(FakeProvider):
        def __init__(self):
            super().__init__()
            self.release = threading.Event()
        def stream(self, req, cancel):
            self.release.wait(1)
            yield from super().stream(req, cancel)
    provider = Blocking()
    responses = []
    def call(url):
        with post(url, request()) as response:
            responses.append(response.read())
    with server(provider) as (service, url):
        threads = [threading.Thread(target=call, args=(url,)) for _ in range(2)]
        for thread in threads:
            thread.start()
        deadline = time.monotonic() + .5
        while len(service.active) < 2 and time.monotonic() < deadline:
            time.sleep(.005)
        assert len(service.active) == 2
        with pytest.raises(HTTPError) as error:
            post(url, request())
        assert error.value.code == 429
        provider.release.set()
        for thread in threads:
            thread.join(1)
        assert len(responses) == 2


def test_http_frames_and_remote_transport():
    provider = FakeProvider()
    provider.identity = "chatterbox-nano-fp32"
    with server(provider) as (_, url):
        remote = RemoteProvider(url, "synthetic-test-bearer-not-a-secret")
        chunks = list(remote.stream(request(), threading.Event()))
        assert b"".join(c.pcm for c in chunks) == provider.pcm


def test_http_503_routes_to_fallback():
    with server(admission=lambda: False) as (_, url):
        remote = RemoteProvider(url, "synthetic-test-bearer-not-a-secret")
        assert {c.provider for c in router(remote).stream(request(), threading.Event())} == {"fake"}


def test_remote_socket_cancel_before_audio():
    provider = Slow()
    provider.identity = "chatterbox-nano-fp32"
    with server(provider) as (_, url):
        remote = RemoteProvider(url, "synthetic-test-bearer-not-a-secret")
        cancel = threading.Event()
        stopped = threading.Event()
        def consume():
            try:
                list(remote.stream(request(), cancel))
            except (OSError, ValueError, RuntimeError):
                pass
            finally:
                stopped.set()
        thread = threading.Thread(target=consume)
        thread.start()
        time.sleep(.02)
        start = time.monotonic()
        cancel.set()
        assert stopped.wait(.09)
        assert time.monotonic() - start < .1
        thread.join(.1)
        assert provider.closed.wait(.1)


def test_pocket_identity_and_format():
    import wave
    from speech.providers.pocket_local import PocketProvider
    data = io.BytesIO()
    with wave.open(data, "wb") as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(24000)
        output.writeframes(b"\0\0" * 2400)
    pocket = PocketProvider(lambda text, voice: (data.getvalue(), "pocket", "marius"))
    assert len(list(pocket.stream(request(), threading.Event()))) == 1
    wrong = PocketProvider(lambda text, voice: (data.getvalue(), "kokoro", "marius"))
    with pytest.raises(RuntimeError):
        list(wrong.stream(request(), threading.Event()))


def test_plain_lan_http_rejected():
    with pytest.raises(ValueError):
        RemoteProvider("http://192.168.1.2:8772", "synthetic")
