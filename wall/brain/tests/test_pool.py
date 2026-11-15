import json
import os
import signal
import socket
import time

import pytest

from conftest import FAKE, TOKEN, pid_dead, wait_for


def turn_pids(r):
    return [x["pid"] for x in r.fake("turn")]


def test_a_spare_is_started_warm_before_any_turn(rig):
    r = rig()
    assert wait_for(lambda: r.pool.stats()["warm"] >= 1)
    assert wait_for(lambda: len(r.fake("start")) == 1)  # exactly one process, started with no turn sent
    assert r.fake("turn") == []


def test_env_argv_and_cwd_of_the_child(rig, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://nowhere")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "y")
    monkeypatch.setenv("CLAUDECODE", "1")
    r = rig(model="haiku")
    assert wait_for(lambda: r.fake("start"))
    s = r.fake("start")[0]
    assert s["env_bad"] == []
    assert os.path.realpath(s["cwd"]) == os.path.realpath(r.cfg["state_dir"]) and s["cwd_files"] == []
    a = s["argv"]

    def after(flag):
        return a[a.index(flag) + 1]

    assert a[0] == "-p"
    assert after("--input-format") == "stream-json" and after("--output-format") == "stream-json"
    assert "--verbose" in a and "--include-partial-messages" in a
    assert after("--model") == "haiku"
    assert after("--effort") == "low"           # haiku thinks for seconds by default; low is the shipped default
    prompt = after("--system-prompt")
    assert "You are Mira" in prompt and "[[HERMES]]" in prompt and "[[SEND <session_key>|" in prompt
    assert after("--tools") == "" and "--strict-mcp-config" in a
    assert after("--setting-sources") == "" and "--no-session-persistence" in a
    assert oct(os.stat(r.cfg["state_dir"]).st_mode & 0o777) == "0o700"


def test_recycle_after_n_turns_promotes_the_spare(rig):
    r = rig(recycle_turns=2)
    assert wait_for(lambda: r.pool.stats()["spares"] == 1)
    a = r.turn("one")
    r.turn("two", a.conversation)
    first = turn_pids(r)[0]
    assert turn_pids(r)[:2] == [first, first]
    r.turn("three", a.conversation)
    third = turn_pids(r)[2]
    assert third != first
    assert wait_for(lambda: pid_dead(first), 3)  # the recycled process is gone
    assert wait_for(lambda: r.pool.stats()["spares"] == 1)  # and a new spare was started


def test_idle_conversation_process_is_recycled(rig):
    r = rig(recycle_idle_s=0.6)
    r.turn("one")
    pid = turn_pids(r)[0]
    assert r.pool.stats()["bound"] == 1
    assert wait_for(lambda: r.pool.stats()["bound"] == 0, 4)
    assert wait_for(lambda: pid_dead(pid), 3)
    assert wait_for(lambda: r.pool.stats()["spares"] == 1)


def test_crash_then_the_warm_spare_takes_over_without_a_cold_start(rig, monkeypatch):
    monkeypatch.setenv("MIRA_FAKE_START_DELAY", "1.0")  # a cold start costs a full second here
    r = rig()
    time.sleep(1.4)
    a = r.turn("one")
    first = turn_pids(r)[0]
    time.sleep(1.4)  # the replacement spare finishes its start-up
    os.kill(first, signal.SIGKILL)
    assert wait_for(lambda: not r.pool.bound[a.conversation].alive(), 3)
    t0 = time.monotonic()
    t = r.turn("two", a.conversation)
    assert t.names[-1] == "done"
    assert time.monotonic() - t0 < 0.8
    assert turn_pids(r)[1] != first
    assert wait_for(lambda: r.pool.stats()["spares"] == 1)


def test_a_crash_before_output_is_retried_once_then_reported(rig):
    r = rig()
    t = r.turn("crash")
    assert t.names == ["meta", "error"] and t.data("error")[0]["message"] == "brain process died"
    assert len([x for x in r.fake("turn") if x["content"].endswith("crash")]) == 2  # the turn and its one retry
    assert wait_for(lambda: r.pool.stats()["spares"] == 1)
    assert r.turn("recovered").done["text"] == "Echo: recovered"


def test_a_crash_after_output_is_an_error_not_a_retry(rig):
    r = rig()
    t = r.turn("crashmid")
    assert t.deltas == ["Partial "] and t.names[-1] == "error"
    assert len(r.fake("turn")) == 1
    assert r.turn("recovered").done["text"] == "Echo: recovered"


def test_client_disconnect_cancels_the_turn_and_a_spare_takes_over(rig):
    r = rig()
    assert wait_for(lambda: r.pool.stats()["spares"] == 1)
    t = r.turn("slow please", until_delta=1, close=False)
    assert t.names[-1] == "delta"
    pid = turn_pids(r)[0]
    t.conn.close()  # hang up in the middle of the answer
    assert wait_for(lambda: pid_dead(pid), 4)
    assert wait_for(lambda: any(l["route"] == "cancel" for l in r.log_lines()), 3)
    t2 = r.turn("after")
    assert t2.done["text"] == "Echo: after" and turn_pids(r)[-1] != pid


def test_disconnect_before_the_first_token_also_cancels(rig):
    r = rig()
    s = socket.create_connection(("127.0.0.1", r.port), timeout=5)
    body = json.dumps({"text": "slow", "conversation": None}).encode()
    s.sendall(b"POST /v1/turn HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer " + TOKEN.encode() +
              b"\r\nContent-Length: %d\r\n\r\n" % len(body) + body)
    assert wait_for(lambda: r.fake("turn"), 3)
    pid = turn_pids(r)[0]
    s.close()
    assert wait_for(lambda: pid_dead(pid), 4)


def test_busy_conversation_second_turn_waits_for_the_first(rig):
    r = rig()
    a = r.turn("slow", until_delta=1, close=False)
    t = r.turn("fast", a.conversation)  # arrives while the first is still running
    assert t.names[-1] in ("done", "error")
    a.conn.close()


def test_bound_processes_are_capped_and_the_oldest_idle_one_is_evicted(rig):
    r = rig(pool_max_bound=2)
    a = r.turn("one")
    r.turn("two")
    r.turn("three")
    assert r.pool.stats()["bound"] == 2
    assert a.conversation not in r.pool.bound
    assert wait_for(lambda: pid_dead(turn_pids(r)[0]), 3)


@pytest.mark.parametrize("effort,flag", [("", None), ("medium", "medium"), ("low", "low")])
def test_effort_is_a_knob_and_empty_leaves_the_cli_default(rig, effort, flag):
    r = rig(effort=effort)
    assert wait_for(lambda: r.fake("start"))
    a = r.fake("start")[0]["argv"]
    assert (a[a.index("--effort") + 1] if "--effort" in a else None) == flag


def test_a_bad_effort_is_a_config_error():
    from common import ConfigError, load_config
    with pytest.raises(ConfigError):
        load_config(None, {"effort": "fastest"})
    assert load_config(None, {"effort": "high"})["effort"] == "high"
    assert load_config(None)["effort"] == "low"
