"""nano's speech server (2026-12-14): the journal names the device that loaded each model, and the nano config file
is valid against the plugin specs and binds loopback only."""
import importlib.util
import io
import json
import logging

import pytest

import sp_fakes as fk
from sp_fakes import real_config_dir_untouched  # noqa: F401  (autouse guard)
import speech_plugins

SERVER = fk.WALL / "speech" / "server.py"
NANO_CFG = fk.WALL / "deploy" / "nano" / "speech.nano.json"


def load_server(monkeypatch, **env):
    monkeypatch.delenv("MIRA_SPEECH_LOG_LEVEL", raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    spec = importlib.util.spec_from_file_location("sp_server_logging", SERVER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def clean_mira_logger():
    root = logging.getLogger("mira")
    saved = (list(root.handlers), root.level,
             {n: logging.getLogger(n).level for n in ("mira.stt.faster_whisper", "mira.tts.kokoro")})
    # a server run in an earlier test may have installed its handler already; each test here starts without one
    root.handlers[:] = [h for h in root.handlers if not getattr(h, "mira_speech", False)]
    yield
    root.handlers[:] = saved[0]
    root.setLevel(saved[1])
    for n, level in saved[2].items():
        logging.getLogger(n).setLevel(level)


def test_model_loads_reach_the_journal_and_request_lines_do_not(monkeypatch, clean_mira_logger):
    server = load_server(monkeypatch)
    buf = io.StringIO()
    handler = server.setup_logging(buf)
    try:
        logging.getLogger("mira.stt.faster_whisper").info("faster-whisper base.en loaded on cuda (compute float16)")
        logging.getLogger("mira.tts.kokoro").info("kokoro kokoro-multi-lang-v1_0 loaded on cuda")
        logging.getLogger("mira.server.http").info("127.0.0.1 POST /stt HTTP/1.1 200")
        logging.getLogger("mira.server.http").warning("request from 127.0.0.1 failed: ValueError")
    finally:
        logging.getLogger("mira").removeHandler(handler)
    text = buf.getvalue()
    assert "loaded on cuda (compute float16)" in text and "kokoro-multi-lang-v1_0 loaded on cuda" in text
    assert "POST /stt" not in text
    assert "request from 127.0.0.1 failed" in text


def test_the_log_level_knob_can_open_everything(monkeypatch, clean_mira_logger):
    server = load_server(monkeypatch, MIRA_SPEECH_LOG_LEVEL="info")
    buf = io.StringIO()
    handler = server.setup_logging(buf)
    try:
        logging.getLogger("mira.server.http").info("127.0.0.1 POST /stt HTTP/1.1 200")
    finally:
        logging.getLogger("mira").removeHandler(handler)
    assert "POST /stt" in buf.getvalue()


def test_the_nano_config_is_valid_and_loopback_only():
    data = json.loads(NANO_CFG.read_text())
    assert data["format"] == 1 and data["machine"] == "speech" and data["core"]["engine"] == "plugins"
    by_name = {s.name: s for s in speech_plugins.specs()}
    assert set(data["plugins"]) == set(by_name)
    for name, entry in data["plugins"].items():
        knobs = {k.name: k for k in by_name[name].knobs}
        for key, value in entry["config"].items():
            assert key in knobs, (name, key)
            k = knobs[key]
            if k.type in ("int", "float"):
                assert k.min <= value <= k.max, (name, key)
            if k.type == "enum":
                assert value in k.choices, (name, key)
        if by_name[name].validate:
            full = {k.name: k.default for k in by_name[name].knobs}
            full.update(entry["config"])
            by_name[name].validate(full)
    cfg = data["plugins"]
    assert cfg["server.http"]["config"]["bind"] == ["127.0.0.1"]
    assert cfg["stt.faster_whisper"]["config"]["device"] == "cuda"
    assert cfg["tts.kokoro"]["config"]["provider"] == "cuda"
    # a GPU voice must be the fp32 model: the int8 one keeps its quantised operators on the CPU
    assert cfg["tts.engine"]["config"]["voice"] == "kokoro-multi-lang-v1_0#am_eric"
    assert (fk.WALL / "speech_plugins" / "voices" / "kokoro-multi-lang-v1_0.json").exists()
