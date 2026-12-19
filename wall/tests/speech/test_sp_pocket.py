"""Pocket plugin and HTTP contract with synthetic tensors, never native models."""
import http.client
import io
import json
import socket
import sys
import threading
import types
import uuid
import wave
from contextlib import contextmanager

import numpy as np
import pytest

import sp_fakes as fk
from mirakit.plugin import ConfigError
from mirakit.testkit import FakeCtx, cfg_for, run_plugin_contract
from speech.providers.base import SpeechRequest, request_payload
from speech.providers.framing import FrameParser
from speech_plugins import specs, server_http, tts_pocket
from speech_plugins.tts_engine import BusyError


@pytest.fixture
def native(monkeypatch):
    class Tensor:
        def detach(self): return self
        def cpu(self): return self
        def numpy(self): return np.full(3000, .25, dtype=np.float32)

    class Model:
        sample_rate = 24000
        loads = 0
        calls = []
        devices = []
        closes = 0

        @classmethod
        def load_model(cls):
            cls.loads += 1
            return cls()

        def to(self, device):
            self.devices.append(device)
            return self

        def get_state_for_audio_prompt(self, voice):
            assert voice == "marius"
            return object()

        def generate_audio_stream(self, state, text):
            self.calls.append(text)
            try:
                yield Tensor()
                yield Tensor()
            finally:
                type(self).closes += 1

    monkeypatch.setitem(sys.modules, "torch", types.SimpleNamespace(set_num_threads=lambda n: None))
    monkeypatch.setitem(sys.modules, "pocket_tts", types.SimpleNamespace(TTSModel=Model))
    return Model


@pytest.fixture
def engine(native):
    e = tts_pocket.PocketEngine()
    e.load()
    yield e
    e.clear()


def request(text="hello"):
    return SpeechRequest(str(uuid.uuid4()), text)


@contextmanager
def serving(engine):
    ctx = FakeCtx("speech")
    ctx.provide("tts", engine)
    plugin = server_http.SPEC.create(ctx, cfg_for(server_http.SPEC))
    plugin.token = b"synthetic-test-token"
    srv = server_http._Server(("127.0.0.1", 0), server_http.make_handler(plugin))
    srv.daemon_threads = True
    worker = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": .01}, daemon=True)
    worker.start()
    try:
        yield srv.server_address
    finally:
        plugin._stop_evt.set()
        srv.shutdown()
        srv.server_close()
        worker.join(1)
        ctx.cleanup()


def call(addr, path, body, auth=True):
    conn = http.client.HTTPConnection(*addr, timeout=3)
    headers = {"Content-Type": "application/json"}
    if auth:
        headers["Authorization"] = "Bearer synthetic-test-token"
    conn.request("POST", path, json.dumps(body), headers)
    response = conn.getresponse()
    data = response.read()
    result = response.status, dict(response.getheaders()), data
    conn.close()
    return result


def test_plugin_contract_and_opt_in_registry(native):
    run_plugin_contract(tts_pocket.SPEC, make_ctx=lambda: FakeCtx("speech"))
    assert "tts.pocket" not in {s.name for s in specs()}
    assert tts_pocket.SPEC in specs(include_pocket=True)
    assert not tts_pocket.SPEC.default_enabled


def test_load_warm_once_and_model_rate(engine, native):
    engine.load()
    assert native.loads == 1 and native.calls == ["Ready."]
    assert native.devices == ["cuda"]
    wav, voice = engine.synth("hello")
    with wave.open(io.BytesIO(wav), "rb") as reader:
        assert reader.getframerate() == native.sample_rate
        assert reader.getnframes() == 6000 and reader.getsampwidth() == 2
    assert voice == "marius"
    assert native.loads == 1


def test_cpu_and_native_sample_rate(native):
    native.sample_rate = 22050
    engine = tts_pocket.PocketEngine("cpu")
    engine.load()
    assert native.devices == []
    wav, _ = engine.synth("hello")
    with wave.open(io.BytesIO(wav), "rb") as reader:
        assert reader.getframerate() == 22050
    with pytest.raises(ValueError):
        next(engine.stream(request(), threading.Event()))
    engine.clear()


def test_invalid_requests_and_single_synthesis(engine):
    for text, voice in [("", ""), ("x" * 601, ""), ("hello", "other")]:
        with pytest.raises(ConfigError):
            engine.synth(text, voice)
    stream = engine.stream(request(), threading.Event())
    next(stream)
    with pytest.raises(BusyError):
        engine.synth("overlap")
    stream.close()
    assert engine.synth("next")[0]


def test_cancel_closes_native_iterator_and_releases_lock(engine, native):
    cancel = threading.Event()
    stream = engine.stream(request(), cancel)
    next(stream)
    closed = native.closes
    cancel.set()
    assert list(stream) == []
    assert native.closes == closed + 1
    assert engine.synth("after cancel")[0]


def test_wav_identity_and_stream_parser_round_trip(engine):
    with serving(engine) as addr:
        status, headers, wav = call(addr, "/tts", {"text": "hello"})
        assert status == 200 and wav.startswith(b"RIFF")
        assert headers["X-TTS-Provider"] == headers["X-Mira-Provider"] == "pocket"
        assert headers["X-TTS-Voice"] == headers["X-Mira-Voice"] == "marius"
        assert headers["X-TTS-Model"] == "pocket-tts-4.0.1"
        req = request()
        status, headers, data = call(addr, "/tts/stream", request_payload(req))
        assert status == 200 and headers["X-Sample-Rate"] == "24000"
        parser = FrameParser(req)
        chunks = []
        for pos in range(0, len(data), 17):
            chunks.extend(parser.feed(data[pos:pos + 17]))
        parser.finish()
        assert sum(map(len, chunks)) == 12000


@pytest.mark.parametrize("path", ["/tts", "/tts/stream"])
def test_auth_and_body_limits(engine, path):
    with serving(engine) as addr:
        assert call(addr, path, {"text": "hello"}, auth=False)[0] == 401
        assert call(addr, path, {"text": "x" * 5000})[0] == 413


def test_http_busy_does_not_overlap_native_synthesis(engine):
    held = engine.stream(request(), threading.Event())
    next(held)
    try:
        with serving(engine) as addr:
            assert call(addr, "/tts", {"text": "overlap"})[0] == 429
            assert call(addr, "/tts/stream", request_payload(request()))[0] == 429
    finally:
        held.close()
    with serving(engine) as addr:
        assert call(addr, "/tts/stream", request_payload(request()))[0] == 200


def test_stream_text_limit_and_bad_request(engine):
    with serving(engine) as addr:
        body = request_payload(request())
        body["text"] = "x" * 601
        assert call(addr, "/tts/stream", body)[0] == 413
        assert call(addr, "/tts/stream", {"text": "hello"})[0] == 400
        # Legacy text validation remains unchanged.
        assert call(addr, "/tts", {"text": "x" * 601})[0] == 400


def test_disconnect_cancels_before_first_audio_and_releases_slot(engine):
    entered, cancelled, closed = threading.Event(), threading.Event(), threading.Event()
    original = engine.stream

    def blocked(req, cancel):
        entered.set()
        try:
            if cancel.wait(2):
                cancelled.set()
            return
            yield
        finally:
            closed.set()

    engine.stream = blocked
    with serving(engine) as addr:
        conn = http.client.HTTPConnection(*addr, timeout=3)
        conn.request("POST", "/tts/stream", json.dumps(request_payload(request())),
                     {"Authorization": "Bearer synthetic-test-token"})
        assert entered.wait(1)
        conn.sock.shutdown(socket.SHUT_RDWR)
        conn.close()
        assert cancelled.wait(1) and closed.wait(1)
        engine.stream = original


def test_disconnect_after_first_frame_cancels(engine):
    entered, cancelled = threading.Event(), threading.Event()
    from speech.providers.base import AudioChunk

    def blocked(req, cancel):
        yield AudioChunk(b"\x00\x00" * 2400, "pocket")
        entered.set()
        if cancel.wait(2):
            cancelled.set()

    engine.stream = blocked
    with serving(engine) as addr:
        conn = http.client.HTTPConnection(*addr, timeout=3)
        conn.request("POST", "/tts/stream", json.dumps(request_payload(request())),
                     {"Authorization": "Bearer synthetic-test-token"})
        response = conn.getresponse()
        assert response.status == 200 and response.read(1)
        assert entered.wait(1)
        # A close-delimited HTTPResponse owns the socket after getresponse().
        response.close()
        conn.close()
        assert cancelled.wait(1)


def test_config_selects_pocket_without_changing_default_registry(tmp_path):
    import importlib.util
    spec = importlib.util.spec_from_file_location("pocket_server_test", fk.WALL / "speech/server.py")
    server = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(server)
    config = tmp_path / "speech.json"
    config.write_text(json.dumps({"core": {"engine": "plugins"}, "plugins": {
        "tts.engine": {"enabled": False},
        "tts.pocket": {"enabled": True, "config": {"device": "cuda", "threads": 2}},
    }}))
    assert server._uses_pocket(config)
    assert server.choose_engine(config)[0] == "plugins"
    from mirakit.core import Core
    core = Core.from_file(str(config), argv=[], machine="speech", specs=specs(include_pocket=True))
    assert core.store.enabled("tts.pocket") and not core.store.enabled("tts.engine")
    assert core.registry.enabled_providers("tts") == ["tts.pocket"]


def test_existing_engine_identity_for_kokoro_preview(tmp_path):
    ctx, plugin, cat, backend = fk.build_tts_stack(tmp_path, tts_cfg={"warm": False})
    try:
        with serving(plugin.engine) as addr:
            status, headers, _ = call(addr, "/tts", {"text": "hello"})
            assert status == 200 and headers["X-TTS-Provider"] == "piper"
            entry = next(e for e in cat.list() if e["engine"] == "kokoro" and e["usable"])
            status, headers, _ = call(addr, "/tts", {"text": "hello", "voice": entry["id"]})
            assert status == 200 and headers["X-TTS-Provider"] == "kokoro"
            assert headers["X-TTS-Model"] == entry["model_dir"]
    finally:
        plugin.stop()
        ctx.cleanup()
