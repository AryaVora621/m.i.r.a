"""Synthetic listener integrations. Unit-tested only, never room acceptance."""
import json
import threading
from types import SimpleNamespace
from uuid import uuid4

import pytest

from listener_plugins.brain_fast import FastBrain, _Call
from listener_plugins.reporter_agentos import ResultReporter
from listener_plugins.usefulness_runtime import UsefulnessRuntime
from listener_plugins.usefulness_speech import build_streaming, SpeechStreamProvider
from mirakit.conversation import ConversationContext
from mirakit.timers import TimerStore
from listener_plugins.intent_timers import TimerIntent
from shared.usefulness.v1.contract import load_fixture
from speech.providers.base import AudioChunk, SpeechRequest
from speech_plugins.tts_streaming import StreamingConfig, StreamingRouter, InterruptedSpeech


class Loop:
    conversation = None

    def configure_usefulness(self, enabled=False, **config):
        self.conversation = ConversationContext(**config) if enabled else None

    def begin_turn(self):
        return self.conversation.begin_turn()


class Hooks:
    def __init__(self, guest=False, generation=4):
        self.guest, self.generation, self.calls = guest, generation, []

    def call(self, method, path, body=None):
        self.calls.append((method, path, body))
        if method == "GET":
            return {"mode": {"guest": self.guest, "privacy_generation": self.generation}}
        return {"accepted": True, "state": "off" if path.endswith("off") else "armed"}


def runtime(guest=False):
    hooks = Hooks(guest)
    obj = UsefulnessRuntime({"enabled": True}, Loop(), attention=hooks,
                            results=ResultReporter(hooks), camera=hooks)
    return obj, hooks


def test_remember_typed_result_and_stale_generation():
    obj, hooks = runtime()
    context = obj.begin_turn(threading.Event())
    # Before Agent OS pushes a privacy generation the runtime fails closed (bridge contract v1).
    result = load_fixture("Result.valid-001")
    result.update(request_id=context["request_id"], turn_id=context["turn_id"], generation=context["generation"])
    assert not obj.deliver_event(context, "result", result)
    obj.apply_privacy(False, 4)
    context = obj.begin_turn(threading.Event())
    result = load_fixture("Result.valid-001")
    result.update(request_id=context["request_id"], turn_id=context["turn_id"], generation=context["generation"])
    result["spoken_summary"] = "I will remember that."
    assert obj.deliver_event(context, "result", result)
    method, path, body = hooks.calls[-1]
    assert method == "POST" and path == "/api/mira/results"
    assert set(body) == {"request_id", "result", "privacy", "ttl_s", "generation"}
    assert body["generation"] == 4 and "turn_id" not in body["result"]
    obj.loop.conversation.cancel_generation()
    assert not obj.deliver_event(context, "result", result)


def test_guest_blocks_private_results_and_camera_but_not_the_brain():
    # Guest mode hides what the wall shows; the brain answers freely (owner 2026-12-20).
    obj, hooks = runtime(True)
    context = obj.begin_turn()
    assert obj.guest is True and context["guest"] is False
    assert obj.brain_kwargs()["context"]["guest"] is False
    assert "blocked" in obj.camera_dispatch("on")
    assert not any(path.endswith("/on") for _, path, _ in hooks.calls)
    assert not obj.results.event("result", load_fixture("Result.valid-001"), privacy_generation=4, guest=True)
    assert obj.camera_dispatch("off") == "Camera is off."


def test_unknown_privacy_generation_never_submits_private_result():
    obj, hooks = runtime()
    hooks.generation = None
    context = obj.begin_turn()
    result = dict(load_fixture("Result.valid-001"), turn_id=context["turn_id"], generation=context["generation"])
    assert not obj.deliver_event(context, "result", result)
    assert all(method == "GET" for method, _, _ in hooks.calls)


def test_timer_set_ring_cancel(tmp_path):
    clock = [100.0]
    store = TimerStore(tmp_path / "timers" / "state.sqlite3", monotonic=lambda: clock[0], utc=lambda: clock[0])
    try:
        intent = TimerIntent(store)
        assert intent.handle(intent.match("set a tea timer for two seconds")) == "Timer set."
        clock[0] += 3
        spoken, wall = [], []
        def ring(row):
            spoken.append(row["label"] + " finished.")
            wall.append(row)
        store.tick(ring, can_ring=True)
        assert spoken == ["tea finished."] and len(wall) == 1
        assert intent.handle(intent.match("cancel the tea timer")) == "Timer cancelled."
        store.tick(ring, can_ring=True)
        assert len(spoken) == 1
    finally:
        store.close()


class Provider:
    def __init__(self, identity, fail=False, partial=False):
        self.identity, self.fail, self.partial, self.calls = identity, fail, partial, 0

    def stream(self, request, cancel):
        self.calls += 1
        if not self.fail or self.partial:
            yield AudioChunk(b"\0\0" * 100, self.identity)
        if self.fail:
            raise RuntimeError("synthetic outage")

    def cancel(self, request_id):
        pass


def test_remote_outage_before_audio_falls_back_without_partial_replay():
    remote, pocket = Provider("remote", True), Provider("pocket")
    router = StreamingRouter(remote, pocket, StreamingConfig(enabled=True))
    request = SpeechRequest(str(uuid4()), "A synthetic answer.")
    assert [x.provider for x in router.stream(request, threading.Event())] == ["pocket"]
    remote.partial = True
    frames = router.stream(request, threading.Event())
    assert next(frames).provider == "remote"
    with pytest.raises(InterruptedSpeech):
        list(frames)
    assert pocket.calls == 1


def test_versioned_error_never_downgrades_to_hermes(monkeypatch):
    fallback = []
    brain = FastBrain("http://127.0.0.1:1", "unused", lambda: fallback.append(True))
    monkeypatch.setattr(brain, "_run", lambda call, *args: call.finish("error"))
    context = ConversationContext().begin_turn()
    assert brain.ask("remember this", 180, 0, context=context) == brain.fail_reply
    assert fallback == []


def test_typed_sse_only_delivers_matching_turn():
    brain = FastBrain("http://127.0.0.1:1", "unused", lambda: None)
    call, events = _Call(), []
    call.turn_context = ConversationContext().begin_turn()
    call.on_typed_event = lambda kind, data: events.append(kind)
    data = dict(turn_id=call.turn_context["turn_id"], generation=call.turn_context["generation"])
    brain._on_event(call, "receipt", dict(data, generation=-1), None)
    assert events == []
    for kind in ("receipt", "task_status", "result"):
        brain._on_event(call, kind, data, None)
    assert events == ["receipt", "task_status", "result"]


def test_all_switches_off_and_system_source_explicit():
    loop = Loop()
    obj = UsefulnessRuntime({"enabled": False}, loop)
    assert obj.begin_turn() is None and obj.brain_kwargs() == {}
    assert loop.conversation is None and build_streaming({"enabled": False}) is None
    obj, _ = runtime()
    obj.begin_turn(source="nudge")
    assert obj.brain_kwargs()["source"] == "nudge"
    obj.begin_turn(source="proactive")
    assert obj.brain_kwargs()["source"] == "proactive"
    with pytest.raises(ValueError):
        obj.begin_turn(source="model")


def test_forget_reaches_memory_dispatch_but_cancel_stays_immediate():
    from mira_listen import Listener
    listener = object.__new__(Listener)
    loop = SimpleNamespace(cancel_words=["cancel", "forget that"], cancel_after_barge=["stop"])
    listener.core = SimpleNamespace(service=lambda *args: loop)
    listener.gate = SimpleNamespace(normalize=lambda text: text.lower())
    assert not listener._cancel_word("forget that", True)
    assert not listener._cancel_word("forget that please", False)
    assert listener._cancel_word("cancel", False)
    assert listener._cancel_word("stop", True)


def test_pocket_transport_uses_speech_server_route_and_identity(monkeypatch):
    from listener_plugins import usefulness_speech as module
    from speech.providers.framing import encode_frame
    request = SpeechRequest(str(uuid4()), "Synthetic Pocket stream.")
    calls = []
    class Socket:
        def settimeout(self, value): pass
        def shutdown(self, value): pass
    class Response:
        status = 200
        def __init__(self):
            self.parts = iter([encode_frame(request.request_id, 0, 0, b"\0\0" * 10),
                               encode_frame(request.request_id, 0, 1, end=True)])
        def getheader(self, key):
            return {"X-Audio-Format": "pcm_s16le", "X-Sample-Rate": "24000", "X-Channels": "1",
                    "X-Mira-Provider": "pocket", "X-Mira-Voice": "marius", "X-Stream-Version": "1"}.get(key)
        def read1(self, size): return next(self.parts, b"")
    class Connection:
        def __init__(self, *args, **kwargs): self.sock = Socket()
        def connect(self): pass
        def close(self): pass
        def request(self, method, path, body, headers): calls.append((method, path, json.loads(body), headers))
        def getresponse(self): return Response()
    monkeypatch.setattr(module.http.client, "HTTPConnection", Connection)
    monkeypatch.setattr(module, "read_secret", lambda path: "synthetic-token")
    provider = SpeechStreamProvider("http://127.0.0.1:8765", "unused", identity="pocket", path="/tts/stream")
    assert list(provider.stream(request, threading.Event()))[0].provider == "pocket"
    assert calls[0][1] == "/tts/stream"
    assert calls[0][2]["request_id"] == request.request_id
    assert calls[0][3]["Authorization"] == "Bearer synthetic-token"


def test_holding_observation_requires_indicator_before_fake_broker_capture():
    from brain.vision_client import VisionClient
    order = []
    lease = str(uuid4())
    turn_id = str(uuid4())
    class Broker:
        def call(self, method, path, body=None):
            if path.endswith("/state"):
                return {"privacy_generation": 7}
            if path.endswith("/indicator/request"):
                order.append(body["state"])
                return {"indicator_lease_id": lease}
            if "/indicator/status/" in path:
                return {"acknowledged": True, "privacy_generation": 7, "state": order[-1]}
            if path.endswith("/capture"):
                assert order == ["capturing"]
                assert body["indicator_lease_id"] == lease
                order.append("capture")
                return {"frame_ref": "synthetic", "privacy_generation": 7}
            if path.endswith("/select"):
                return {"selection_id": str(uuid4())}
            if path.endswith("/analyze"):
                assert order[-1] == "uploading"
                return {"analysis_id": str(uuid4())}
            if "/analyses/" in path:
                return {"state": "complete", "observation": {
                    "generation": 2, "privacy_generation": 7, "text": "A synthetic board."}}
            return {"state": "off"}
    def indicator(state, generation):
        assert generation == 7
        order.append(state)
        return lease
    client = VisionClient(Broker(), indicator)
    result = client.observe("What am I holding?", turn_id=turn_id, generation=2, privacy_generation=7)
    assert result["text"] == "A synthetic board."
    assert order == ["capturing", "capture", "uploading"]


def test_installed_bundle_shared_import_without_pythonpath(tmp_path):
    import os
    import shutil
    import subprocess
    from pathlib import Path
    root = Path(__file__).resolve().parents[3]
    bundle = tmp_path / "release"
    shutil.copytree(root / "wall/mirakit", bundle / "wall/mirakit", ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copytree(root / "shared/usefulness", bundle / "shared/usefulness", ignore=shutil.ignore_patterns("__pycache__"))
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    result = subprocess.run(["python3", "-B", "-c",
        "import mirakit; from shared.usefulness.v1.contract import validate; assert callable(validate)"],
        cwd=bundle / "wall", env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_escalate_and_unreachable_hand_the_turn_to_hermes_even_in_guest_mode(monkeypatch):
    # These two routes mean the fast brain never acted, so Hermes may answer; before 2026-12-20 they spoke fail_reply.
    # Guest mode only hides what the wall shows (owner 2026-12-20), so it does not stop the handoff.
    class Hermes:
        def __init__(self):
            self.texts = []

        def ask(self, text, *args, **kwargs):
            self.texts.append(text)
            return "Hermes has it."

    for route in ("escalate", "unreachable"):
        for guest in (False, True, None):
            hermes = Hermes()
            brain = FastBrain("http://127.0.0.1:1", "unused", lambda: hermes)
            monkeypatch.setattr(brain, "_run", lambda call, *args, r=route: call.finish(r, ""))
            ctx = dict(ConversationContext().begin_turn(), guest=guest)
            if guest is None:
                ctx.pop("guest")
            assert brain.ask("check the printer", 180, 0, context=ctx) == "Hermes has it."
            assert hermes.texts and hermes.texts[0].endswith("check the printer")
