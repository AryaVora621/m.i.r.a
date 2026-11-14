import json
import os

import pytest

import relay
from conftest import FAKE
from outfilter import OutputFilter


def run(chunks):
    f = OutputFilter()
    out = []
    for c in chunks:
        out.extend(f.feed(c))
    out.extend(f.finish())
    return f, "".join(out)


def test_plain_text_passes_through_and_is_trimmed():
    f, s = run(["  Hello", " there."])
    assert s == "Hello there." and not f.escalate and f.sends == []


@pytest.mark.parametrize("chunks", [["[[HERMES]]"], ["[[", "HERMES", "]]"], ["[[HER", "MES]]"], [" [[HERMES]] extra"],
                                    ["[", "[HERMES]]", " trailing"]])
def test_hermes_marker_escalates_and_speaks_nothing(chunks):
    f, s = run(chunks)
    assert f.escalate and s == ""


def test_text_that_only_looks_like_the_marker_is_released():
    f, s = run(["[[HERMES"])  # never closed: dropped, never spoken
    assert s == "" and not f.escalate
    f, s = run(["[x", "yz"])
    assert s == "[xyz" and not f.escalate


def test_send_marker_is_removed_and_recorded_even_split_anywhere():
    text = "Telling the build one to run the tests. Say send to confirm.\n[[SEND s2|run the tests, then stop]]"
    for cut in range(1, len(text)):
        f, s = run([text[:cut], text[cut:]])
        assert s.strip() == "Telling the build one to run the tests. Say send to confirm.", cut
        assert f.sends == [("s2", "run the tests, then stop")], cut


def test_unterminated_send_is_dropped_not_spoken():
    f, s = run(["Okay. Say send to confirm.\n[[SEND s1|do the th"])
    assert s.strip() == "Okay. Say send to confirm." and f.sends == []


def test_stray_markers_and_dashes_and_markdown_are_removed():
    f, s = run(["wait — what [[note]] is ", "**this** – ok `x`"])
    assert "[[" not in s and "—" not in s and "–" not in s and "*" not in s and "`" not in s
    assert s.startswith("wait, what")


def test_runaway_open_marker_is_flushed():
    f, s = run(["start [[" + "a" * 700, " tail"])
    assert s.startswith("start") and "[[" not in s


def make_registry(tmp_path):
    d = tmp_path / "sessions"
    d.mkdir()
    (d / "111.json").write_text(json.dumps({"name": "other-session", "bridgeSessionId": "session_other", "pid": 111}))
    (d / "222.json").write_text(json.dumps({"name": "relay-local-name", "bridgeSessionId": "session_RELAY", "pid": 222}))
    (d / "222.f00dfeed.key").write_text("SECRET-DO-NOT-READ")
    (d / "333.json").write_text("{not json")
    return str(d)


def test_relay_name_resolved_by_bridge_id_from_json_files_only(tmp_path):
    d = make_registry(tmp_path)
    assert relay.resolve_relay_name("session_RELAY", d) == "relay-local-name"
    assert relay.resolve_relay_name("session_missing", d) is None


def test_default_relay_command_carries_the_local_name_and_allowed_tools(tmp_path, monkeypatch):
    log = tmp_path / "f.jsonl"
    monkeypatch.setenv("MIRA_FAKE_LOG", str(log))
    d = make_registry(tmp_path)
    target = {"bridge_session_id": "session_B", "session_id": "sid", "host": "mini", "title": "Build"}
    ok = relay.relay(target, "hello there", claude_bin=FAKE, bridge_session_id="session_RELAY", sessions_dir=d)
    assert ok is True
    rec = [json.loads(l) for l in open(log)][0]
    argv = rec["argv"]
    assert "--tools=SendMessage" in argv and "--allowedTools=SendMessage" in argv
    assert "--no-session-persistence" in argv and argv[argv.index("--model") + 1] == "haiku"
    prompt = argv[-1]
    assert '"relay-local-name"' in prompt and "SendMessage exactly once" in prompt
    line = prompt.split("RELAY ", 1)[1]
    assert json.loads(line) == {"bridge_session_id": "session_B", "session_id": "sid", "host": "mini", "title": "Build",
                                "text": "Arya (voice, confirmed): hello there"}


def test_relay_fails_when_the_relay_session_is_not_registered(tmp_path):
    d = make_registry(tmp_path)
    assert relay.relay({"title": "x"}, "hi", claude_bin=FAKE, bridge_session_id="session_gone", sessions_dir=d) is False


def test_relay_reports_an_error_reply_as_failure(tmp_path, monkeypatch):
    monkeypatch.setenv("MIRA_FAKE_LOG", str(tmp_path / "f.jsonl"))
    d = make_registry(tmp_path)
    assert relay.relay({"title": "x"}, "FAILRELAY", claude_bin=FAKE, bridge_session_id="session_RELAY",
                       sessions_dir=d) is False


def test_custom_relay_cmd_gets_the_json_on_stdin(tmp_path):
    script = tmp_path / "r.py"
    out = tmp_path / "in.json"
    script.write_text("import sys\nopen(%r,'w').write(sys.stdin.read())\nprint('fine')\n" % str(out))
    import sys
    ok = relay.relay({"bridge_session_id": "b", "session_id": "s", "host": "h", "title": "t"}, "go",
                     relay_cmd=[sys.executable, str(script)])
    assert ok is True and json.load(open(out))["text"] == "Arya (voice, confirmed): go"


def test_relay_times_out_and_never_raises(tmp_path):
    import sys
    script = tmp_path / "slow.py"
    script.write_text("import time\ntime.sleep(30)\n")
    assert relay.relay({"title": "t"}, "go", relay_cmd=[sys.executable, str(script)], timeout=0.5) is False
    assert relay.relay({"title": "t"}, "go", relay_cmd=["/nonexistent/cmd"]) is False
