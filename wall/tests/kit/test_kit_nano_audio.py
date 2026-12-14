"""nano's audio helpers (wall/deploy/nano): mira-record, the listener's mic, must wait for a missing microphone without
ending its stream (the listener restarts when the stream ends, and a restart loop trips the crash guard), and
mira-audio keeps the Pi's commands on PulseAudio."""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

WALL = Path(__file__).resolve().parent.parent.parent
NANO = WALL / "deploy" / "nano"


def load(name: str):
    loader = importlib.machinery.SourceFileLoader(name.replace("-", "_"), str(NANO / name))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    saved, sys.dont_write_bytecode = sys.dont_write_bytecode, True     # no __pycache__ beside the deploy scripts
    try:
        loader.exec_module(mod)
    finally:
        sys.dont_write_bytecode = saved
    return mod


@pytest.fixture
def rec(monkeypatch):
    monkeypatch.delenv("MIRA_MIC_MATCH", raising=False)
    return load("mira-record")


@pytest.fixture
def audio(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    return load("mira-audio")


# ---------------------------------------------------------------- mira-record
def test_record_takes_pw_record_arguments_and_refuses_bad_ones(rec):
    assert rec.parse(["--rate", "16000", "--channels", "1", "--format", "s16", "-"]) == (16000, 1, "s16le")
    assert rec.parse(["--rate=48000", "--channels=2", "--format=s16le"]) == (48000, 2, "s16le")
    for bad in (["--format", "f32"], ["--rate", "4000"], ["--channels", "3"]):
        with pytest.raises(ValueError):
            rec.parse(bad)


def test_record_picks_the_first_usb_input_and_never_a_monitor(rec):
    listing = ("1\talsa_input.platform-sound.stereo-fallback\tmodule-alsa-card.c\ts16le 2ch 44100Hz\tSUSPENDED\n"
               "2\talsa_output.usb-JOUNIVO_JV603-00.analog-stereo.monitor\tmodule-alsa-card.c\ts16le\tIDLE\n"
               "3\talsa_input.usb-JOUNIVO_JV603-00.mono-fallback\tmodule-alsa-card.c\ts16le 1ch 48000Hz\tIDLE\n")
    assert rec.find_mic(lambda: listing) == "alsa_input.usb-JOUNIVO_JV603-00.mono-fallback"
    assert rec.find_mic(lambda: listing.split("3\t")[0]) is None          # no USB input yet: wait


def test_record_treats_an_unreachable_sound_server_as_no_mic(rec):
    def down():
        raise OSError("connection refused")
    assert rec.find_mic(down) is None


def test_record_relays_whole_frames_only(rec):
    r, w = os.pipe()
    for chunk in (b"\x01\x02\x03", b"\x04\x05", b"\x06\x07"):       # 7 bytes: 3 whole 16-bit frames and 1 byte
        os.write(w, chunk)
    os.close(w)
    out = []
    dropped = rec.relay(r, out.append, 2)
    os.close(r)
    data = b"".join(out)
    assert data == b"\x01\x02\x03\x04\x05\x06" and dropped == 1
    assert all(len(c) % 2 == 0 for c in out)


def test_record_waits_for_a_missing_mic_without_writing_or_ending(tmp_path):
    """No USB source: it must keep running and keep stdout open with nothing written."""
    stub = tmp_path / "pactl"
    stub.write_text("#!/bin/sh\nprintf '1\\talsa_input.platform-sound.stereo-fallback\\tm\\ts16le\\tIDLE\\n'\n")
    stub.chmod(0o755)
    env = dict(os.environ, PATH=f"{tmp_path}:{os.environ.get('PATH', '/usr/bin:/bin')}", MIRA_MIC_POLL_S="0.2",
               XDG_RUNTIME_DIR=str(tmp_path))
    proc = subprocess.Popen([sys.executable, str(NANO / "mira-record"), "--rate", "16000", "--channels", "1",
                             "--format", "s16", "-"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
    try:
        time.sleep(1.5)
        assert proc.poll() is None, proc.stderr.read()
    finally:
        proc.terminate()
        out, err = proc.communicate(timeout=10)
    assert out == b""
    assert b"waiting for a microphone" in err and err.count(b"waiting for a microphone") == 1


# ---------------------------------------------------------------- mira-audio
def test_say_volume_is_the_cube_root_of_the_linear_factor(audio, tmp_path, monkeypatch):
    vol = tmp_path / "say-volume"
    vol.write_text("12\n")
    monkeypatch.setattr(audio, "SAY_VOLUME_FILE", str(vol))
    assert audio.say_factor() == pytest.approx(0.12)
    assert audio.say_volume() == round(65536 * 0.12 ** (1 / 3))
    vol.write_text("garbage")
    assert audio.say_volume() == 65536
    vol.write_text("1")                                               # clamped to 3 percent
    assert audio.say_factor() == pytest.approx(0.03)


def test_music_streams_are_found_by_name_and_mira_say_never_ducks(audio):
    inputs = [
        {"index": 4, "properties": {"application.name": "mpv"}, "volume": {"front-left": {"value": 65536}}},
        {"index": 5, "properties": {"application.name": "mira-say"}, "volume": {"mono": {"value": 30000}}},
        {"index": 6, "properties": {"application.process.binary": "snapclient"}, "volume": {"mono": {"value": 32768}}},
        {"index": 7, "properties": {"application.name": "Chromium"}, "volume": {"front-left": {"value": 65536}}},
    ]
    assert audio.music_streams(inputs) == {4: 1.0, 6: 0.5}


def test_say_stream_refuses_bad_arguments_and_a_missing_output(audio, monkeypatch, capsys):
    assert audio.cmd_say_stream("100", "1") == 2
    monkeypatch.setattr(audio, "default_sink", lambda: None)
    assert audio.cmd_say_stream("24000", "1") == 3
    assert "no audio output" in capsys.readouterr().err


def test_status_names_the_speaker_by_its_pinned_address(audio, monkeypatch, capsys, tmp_path):
    env = tmp_path / "speaker.env"
    env.write_text("SPEAKER_MAC=F4:4E:FC:F1:40:36\n")
    monkeypatch.setattr(audio, "SPEAKER_ENV", str(env))
    sink = "bluez_sink.F4_4E_FC_F1_40_36.a2dp_sink"
    monkeypatch.setattr(audio, "default_sink", lambda: sink)
    monkeypatch.setattr(audio, "sink_names", lambda: [sink, "alsa_output.platform-3510000.hda.hdmi-stereo"])
    replies = {"get-sink-volume": (0, "Volume: front-left: 32768 /  50% / -18.06 dB"), "get-sink-mute": (0, "Mute: no")}
    monkeypatch.setattr(audio, "run", lambda *cmd, timeout=10: replies.get(cmd[1], (1, "")))
    assert audio.cmd_status() == 0
    st = json.loads(capsys.readouterr().out)
    assert st == {"sink": sink, "is_speaker": True, "speaker_pinned": True, "connected": True, "volume": 0.5,
                  "muted": False, "ducked": False}


def test_both_scripts_default_to_the_shared_socket(audio, rec):
    for name in ("mira-audio", "mira-record"):
        text = (NANO / name).read_text(encoding="utf-8")
        assert "unix:/run/mira-pulse/native" in text
        assert chr(0x2013) not in text and chr(0x2014) not in text
