import time

import pytest

import sessions as S
from conftest import brief, payload


def last_content(r):
    return r.fake("turn")[-1]["content"]


def test_sessions_block_rendered_for_a_session_question(rig):
    r = rig()
    r.briefs.payload = payload(
        brief(sid="a", title="Roblox video edit", project="aether", status="waiting",
              pq={"header": "Pick", "question": "Use the red intro or the blue one?", "options": ["red", "blue"]}),
        brief(sid="b", title="Printer calibration", project="pi", status="working"),
        brief(sid="c", title="Old cleanup", project="misc", status="done"))
    t = r.turn("what's going on with my sessions")
    assert t.names[-1] == "done"
    c = last_content(r)
    assert "SESSIONS (3 total: 1 need him, 0 blocked or errored, 1 working, 1 finished)" in c
    lines = [l for l in c.split("\n") if l.startswith("s")]
    assert lines[0].startswith("s1 | NEEDS HIM | title \"Roblox video edit\"")
    assert 'asks "Use the red intro or the blue one?" options: red / blue' in lines[0]
    assert "WORKING" in lines[1] and "FINISHED" in lines[2]
    assert "last activity 5 minutes ago" in lines[1]
    assert c.rstrip().endswith("\nARYA SAID: what's going on with my sessions")
    assert r.briefs.auth[-1] == "Bearer briefs-token-xyz"


def test_sessions_are_cached_for_ten_seconds(rig):
    r = rig()
    r.turn("anything need me")
    r.turn("any sessions waiting on me")
    assert r.briefs.hits == 1


def test_unrelated_question_gets_no_block_and_no_wait(rig):
    r = rig()
    r.turn("what time is it")
    assert "SESSIONS" not in last_content(r)


@pytest.mark.parametrize("status", [404, 500])
def test_unavailable_when_the_route_fails(rig, status):
    r = rig()
    r.briefs.status = status
    t = r.turn("what's going on with my sessions")
    assert t.names[-1] == "done"  # the turn does not fail
    assert "SESSIONS: sessions unavailable (HTTP %d)" % status in last_content(r)


def test_unavailable_when_agent_os_is_down(rig):
    r = rig(agentos_url="http://127.0.0.1:1")
    t0 = time.monotonic()
    t = r.turn("status of the claude sessions")
    assert t.names[-1] == "done" and time.monotonic() - t0 < 3
    assert "sessions unavailable" in last_content(r)


def test_unavailable_without_a_briefs_token(rig, tmp_path):
    r = rig(briefs_token_file=str(tmp_path / "missing"))
    r.turn("any sessions")
    assert "sessions unavailable (no briefs token)" in last_content(r)
    assert r.briefs.hits == 0


def test_slow_agent_os_times_out_at_the_configured_limit(rig):
    import socket
    import threading
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(5)  # accepts the connection and never answers
    r = rig(agentos_url="http://127.0.0.1:%d" % srv.getsockname()[1], briefs_timeout_s=0.5)
    t0 = time.monotonic()
    t = r.turn("any sessions")
    assert t.names[-1] == "done" and time.monotonic() - t0 < 2.5
    assert "sessions unavailable" in last_content(r)
    srv.close()


def test_a_title_word_alone_pulls_in_the_block_once_titles_are_known(rig):
    r = rig()
    r.briefs.payload = payload(brief(sid="z", title="Zebra dashboard", project="stripes"))
    r.turn("any sessions")  # primes the title cache
    r.turn("how is the zebra thing going")
    c = last_content(r)
    assert "SESSIONS (" in c and "Zebra dashboard" in c


def test_keys_are_stable_across_turns_of_one_conversation(rig):
    r = rig()
    r.briefs.payload = payload(brief(sid="one", title="First"), brief(sid="two", title="Second", status="waiting"))
    a = r.turn("any sessions")
    first = last_content(r)
    r.briefs.payload = payload(brief(sid="new", title="Third"), brief(sid="one", title="First"),
                               brief(sid="two", title="Second", status="waiting"))
    time.sleep(0.01)
    r.engine.sessions.last = None  # drop the cache
    r.turn("any sessions", a.conversation)
    second = last_content(r)
    def key_of(c, title):
        return [l.split(" | ")[0] for l in c.split("\n") if 'title "%s"' % title in l][0]
    assert key_of(first, "First") == key_of(second, "First")
    assert key_of(first, "Second") == key_of(second, "Second")
    assert key_of(second, "Third") not in (key_of(second, "First"), key_of(second, "Second"))


def test_render_caps_lines_and_pins_named_sessions():
    sess = []
    for i in range(20):
        b = brief(sid="x%d" % i, title="Task number %d" % i, project="p%d" % i, status="working")
        b["_host"], b["_label"], b["_stale"] = "mini", "Mac mini", False
        sess.append(b)
    sess[19]["title"] = "Quokka migration"
    res = S.BriefsResult(True, sess, [])
    text = S.render_block(res, S.KeyMap(), "what's going on with the quokka thing")
    lines = [l for l in text.split("\n") if l.startswith("s")]
    assert len(lines) == S.MAX_LINES and any("Quokka migration" in l for l in lines)
    assert "(8 more sessions not listed)" in text


def test_stale_host_is_called_out():
    res = S.BriefsResult(True, *S.flatten(payload(brief(), stale=True)))
    assert "stale" in S.render_block(res, S.KeyMap())


def test_classification_and_relevance_regex():
    assert S.classify({"pending_question": {"question": "x"}}) == "needs"
    assert S.classify({"status": "errored"}) == "blocked"
    assert S.classify({"status": "running"}) == "working"
    assert S.classify({"status": "idle"}) == "finished"
    for t in ("any sessions", "Claude status", "what's going on with the video", "does anything need me",
              "tell the roblox one to continue", "ask the printer agent", "what are you working on"):
        assert S.looks_session_related(t), t
    for t in ("what time is it", "tell me a joke", "thanks"):
        assert not S.looks_session_related(t), t
