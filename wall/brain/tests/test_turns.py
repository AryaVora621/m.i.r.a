import json
import os
import signal
import time

import pytest

from conftest import FAKE, TOKEN, brief, payload, pid_dead, wait_for


def test_sse_order_meta_deltas_done(rig):
    r = rig()
    t = r.turn("what time is it")
    assert t.status == 200
    assert t.names[0] == "meta"
    assert t.names[-1] == "done"
    assert t.names.count("done") == 1 and "escalate" not in t.names and "error" not in t.names
    assert "delta" in t.names and all(n in ("meta", "delta", "done") for n in t.names)
    assert t.names.index("meta") < t.names.index("delta") < t.names.index("done")
    assert t.done["text"] == "".join(t.deltas).strip() == "Echo: what time is it"
    assert isinstance(t.done["ms_total"], int) and isinstance(t.done["ms_first_token"], int)
    assert t.done["ms_first_token"] <= t.done["ms_total"] and t.done["actions"] == []
    assert len(t.conversation) > 4


def test_user_message_is_wrapped_with_context(rig):
    r = rig()
    r.turn("what time is it")
    content = r.fake("turn")[-1]["content"]
    assert content.startswith("CONTEXT (local time ")
    weekday = time.strftime("%A")
    assert content.split("\n")[0].startswith("CONTEXT (local time %s, " % weekday)
    assert content.endswith("\nARYA SAID: what time is it")
    assert "SESSIONS" not in content


def test_conversation_id_is_reused_and_binds_one_process(rig):
    r = rig()
    a = r.turn("one")
    b = r.turn("two", a.conversation)
    c = r.turn("three")  # a new conversation
    assert b.conversation == a.conversation != c.conversation
    pids = [x["pid"] for x in r.fake("turn")]
    assert pids[0] == pids[1] != pids[2]


def test_escalate_arrives_before_any_delta_and_keeps_process_warm(rig):
    r = rig()
    t = r.turn("hermes check my mail")
    assert t.names == ["meta", "escalate"]
    assert "reason" in t.data("escalate")[0]
    t2 = r.turn("next question", t.conversation)
    assert t2.names[-1] == "done"
    pids = [x["pid"] for x in r.fake("turn")]
    assert pids[0] == pids[1]  # the escalated process finished its few tokens and was reused


def test_send_line_is_stripped_and_confirm_runs_the_relay(rig):
    r = rig()
    r.briefs.payload = payload(brief(sid="s-a", title="Build the thing"))
    t = r.turn("tell the build session to run the tests")
    assert t.names[-1] == "done"
    spoken = "".join(t.deltas)
    assert "[[" not in spoken and "SEND" not in spoken and "run the tests" not in spoken
    assert t.done["text"] == "I will send that to the build session. Say send to confirm."
    assert not os.path.exists(r.relay_in)  # nothing is sent before the confirm

    t2 = r.turn("Send it.", t.conversation)
    assert t2.names == ["meta", "delta", "done"]
    assert t2.done["text"] == "Sent to Build the thing."
    assert t2.done["actions"] == [{"type": "send", "title": "Build the thing", "ok": True}]
    sent = json.load(open(r.relay_in))
    assert sent == {"bridge_session_id": "session_bridge_s-a", "session_id": "s-a", "host": "mini",
                    "title": "Build the thing", "text": "Arya (voice, confirmed): run the tests"}
    assert len(r.fake("turn")) == 1  # the confirm step made no model call


@pytest.mark.parametrize("word", ["send", "Send it!", "yes, send", "Yes send it.", "confirm"])
def test_every_confirm_phrase(rig, word):
    r = rig()
    t = r.turn("tell the build session something")
    t2 = r.turn(word, t.conversation)
    assert t2.done["text"] == "Sent to Build the thing."


def test_relay_failure_is_spoken(rig, monkeypatch):
    r = rig()
    t = r.turn("tell the build session something")
    monkeypatch.setenv("MIRA_TEST_RELAY_FAIL", "1")
    t2 = r.turn("send", t.conversation)
    assert t2.done["text"] == "I could not send that."
    assert t2.done["actions"] == [{"type": "send", "title": "Build the thing", "ok": False}]


@pytest.mark.parametrize("word", ["cancel", "No.", "don't send", "Never mind"])
def test_cancel_phrases_send_nothing(rig, word):
    r = rig()
    t = r.turn("tell the build session something")
    t2 = r.turn(word, t.conversation)
    assert t2.done["text"] == "Not sent."
    assert not os.path.exists(r.relay_in) and len(r.fake("turn")) == 1


def test_other_text_drops_the_pending_send(rig):
    r = rig()
    t = r.turn("tell the build session something")
    t2 = r.turn("what is the weather", t.conversation)  # goes to the model
    assert t2.done["text"] == "Echo: what is the weather"
    t3 = r.turn("send it", t.conversation)  # nothing pending any more: a normal model turn
    assert t3.done["text"] == "Echo: send it"
    assert not os.path.exists(r.relay_in)


def test_pending_send_expires(rig):
    r = rig(pending_send_ttl_s=0.3)
    t = r.turn("tell the build session something")
    time.sleep(0.5)
    t2 = r.turn("send it", t.conversation)
    assert t2.done["text"] == "Echo: send it" and not os.path.exists(r.relay_in)


def test_pending_send_belongs_to_its_conversation(rig):
    r = rig()
    t = r.turn("tell the build session something")
    other = r.turn("send it")  # a different conversation id
    assert other.done["text"] == "Echo: send it" and not os.path.exists(r.relay_in)
    assert r.turn("send it", t.conversation).done["text"] == "Sent to Build the thing."


def test_dashes_markdown_and_stray_markers_never_reach_the_listener(rig):
    r = rig()
    t = r.turn("dash")
    spoken = "".join(t.deltas)
    assert "—" not in spoken and "–" not in spoken and "*" not in spoken and "[[" not in spoken
    assert t.names[-1] == "done" and "escalate" not in t.names
    assert "wait" in spoken and "what" in spoken


def test_unknown_session_key_in_send_creates_no_pending(rig):
    r = rig(agentos_url="")  # no sessions source, so s1 resolves to nothing
    t = r.turn("tell the build session something")
    t2 = r.turn("send it", t.conversation)
    assert t2.done["text"] == "Echo: send it" and not os.path.exists(r.relay_in)


def test_fallback_to_whole_message_when_no_partials(rig):
    r = rig()
    t = r.turn("nostream")
    assert t.done["text"] == "Whole message." and t.deltas == ["Whole message."]


def test_model_error_becomes_error_event_and_replaces_the_process(rig):
    r = rig()
    t = r.turn("apierror")
    assert t.names == ["meta", "error"] and "boom" in t.data("error")[0]["message"]
    assert r.turn("fine").names[-1] == "done"


def test_turn_timeout(rig):
    r = rig(turn_timeout_s=1.0)
    t = r.turn("noresult")
    assert t.names[-1] == "error" and t.data("error")[0]["message"] == "timeout"
    assert r.turn("ok now").names[-1] == "done"


def test_log_has_route_and_timings_and_no_secrets(rig):
    r = rig()
    long_text = "word " * 40
    r.turn(long_text)
    r.turn("hermes mail")
    lines = r.log_lines()
    turns = [l for l in lines if "ms_total" in l]
    assert [l["route"] for l in turns] == ["model", "escalate"]
    assert turns[0]["text"] == long_text[:60] and turns[0]["ms_first_token"] is not None
    assert turns[1]["ms_first_token"] is None
    raw = open(r.cfg["log_file"]).read()
    assert TOKEN not in raw and "briefs-token-xyz" not in raw
