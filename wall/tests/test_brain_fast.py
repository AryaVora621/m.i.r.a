"""brain.fast: mira-brain first, Hermes as the silent fallback. Everything runs the real plugin code against a fake
mira-brain (a threaded http.server speaking the SSE contract) and, for the fallback, a fake or the real Hermes client."""
import json
import select
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import listener_plugins as lp
import mira_listen as ml
from conftest import FakeServer
from listener_plugins import brain_fast as bf
from listener_plugins import brain_hermes as bh
from mirakit.plugin import ConfigError
from mirakit.testkit import FakeCtx, cfg_for

TOKEN = "brain-test-token"


class FakeBrain:
    """A mira-brain stand-in. `script` is a list of ("meta"|"delta"|"done"|"escalate"|"error", data) events or
    ("sleep", seconds) pauses; `hold` keeps the response open after the script until the client hangs up."""

    def __init__(self, script=(), status=200, hold=False):
        self.script, self.status, self.hold = list(script), status, hold
        self.calls = []
        self.disconnected = threading.Event()
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _gone(self, wait):
                """Sleep up to `wait` seconds; True when the client closed its end meanwhile."""
                r, _, _ = select.select([self.connection], [], [], wait)
                if not r:
                    return False
                try:
                    return self.connection.recv(1, socket.MSG_PEEK) == b""
                except OSError:
                    return True

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n) or b"{}")
                outer.calls.append({"path": self.path, "body": body, "auth": self.headers.get("Authorization")})
                if self.headers.get("Authorization") != f"Bearer {TOKEN}":
                    self.send_response(401)
                    self.end_headers()
                    return
                if outer.status != 200:
                    self.send_response(outer.status)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                try:
                    for name, data in outer.script:
                        if name == "sleep":
                            if self._gone(data):
                                outer.disconnected.set()
                                return
                            continue
                        self.wfile.write(f"event: {name}\ndata: {json.dumps(data)}\n\n".encode())
                        self.wfile.flush()
                    while outer.hold:
                        if self._gone(0.05):
                            outer.disconnected.set()
                            return
                except OSError:
                    outer.disconnected.set()

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def stop(self):
        self.hold = False
        self.httpd.shutdown()
        self.httpd.server_close()


class FakeHermes:
    """Records the arguments of the fallback call and speaks through on_text like the real one."""

    def __init__(self, reply="Hermes has it."):
        self.reply, self.calls = reply, []

    def ask(self, text, session_ttl, now, cancel=None, on_text=None):
        self.calls.append({"text": text, "ttl": session_ttl, "now": now, "cancel": cancel, "on_text": on_text})
        if on_text is not None:
            on_text(self.reply)
        return self.reply


@pytest.fixture
def token(tmp_path):
    p = tmp_path / "brain.token"
    p.write_text(TOKEN + "\n")
    return str(p)


@pytest.fixture
def brain():
    servers = []

    def make(*a, **kw):
        s = FakeBrain(*a, **kw)
        servers.append(s)
        return s

    yield make
    for s in servers:
        s.stop()


def fast(url, token, hermes=None, **kw):
    hermes = hermes if hermes is not None else FakeHermes()
    return bf.FastBrain(url, token, lambda: hermes, **kw), hermes


def collect():
    got = []
    return got, got.append


ANSWER = [("meta", {"conversation": "c1"}), ("delta", {"text": "It is "}), ("delta", {"text": "three o'clock."}),
          ("done", {"text": "It is three o'clock.", "ms_first_token": 900, "ms_total": 1200, "actions": []})]


def _closed_port_url():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return f"http://127.0.0.1:{port}"


# ------------------------------------------------------------------------------------------------ the done path

def test_done_streams_every_delta_through_on_text_in_order_and_never_touches_hermes(brain, token, capsys):
    srv = brain(ANSWER)
    fb, hermes = fast(srv.url, token)
    got, on_text = collect()
    assert fb.ask("what time is it", 180, 10.0, on_text=on_text) == "It is three o'clock."
    assert got == ["It is ", "three o'clock."]
    assert hermes.calls == []
    call = srv.calls[0]
    assert call["path"] == "/v1/turn" and call["auth"] == f"Bearer {TOKEN}"
    assert call["body"] == {"text": "what time is it", "conversation": None, "source": "voice"}
    err = capsys.readouterr().err
    assert "brain fast done first=" in err and " total=" in err and "first=-1" not in err


def test_done_with_actions_logs_them_and_returns_the_text(brain, token, capsys):
    script = ANSWER[:-1] + [("done", {"text": "Done.", "ms_total": 5, "actions": [{"type": "music", "what": "pause"}]})]
    srv = brain(script)
    fb, _ = fast(srv.url, token)
    assert fb.ask("pause", 180, 1.0) == "Done."
    assert '"pause"' in capsys.readouterr().err


def test_conversation_is_reused_inside_the_ttl_and_dropped_after_it(brain, token):
    srv = brain(ANSWER)
    fb, _ = fast(srv.url, token, conversation_ttl=100.0)
    fb.ask("one", 180, 10.0)
    fb.ask("two", 180, 50.0)       # 40 s later: inside the window
    fb.ask("three", 180, 400.0)    # past it
    assert [c["body"]["conversation"] for c in srv.calls] == [None, "c1", None]


# ------------------------------------------------------------------------------------------------ the fallback

def test_escalate_falls_back_to_hermes_with_the_same_arguments(brain, token, capsys):
    srv = brain([("meta", {"conversation": "c1"}), ("escalate", {"reason": "needs tools"})])
    fb, hermes = fast(srv.url, token)
    got, on_text = collect()
    cancel = threading.Event()
    assert fb.ask("check my printers", 180, 7.0, cancel=cancel, on_text=on_text) == "Hermes has it."
    assert len(hermes.calls) == 1
    c = hermes.calls[0]
    assert (c["text"], c["ttl"], c["now"]) == ("check my printers", 180, 7.0)
    assert c["cancel"] is cancel and c["on_text"] is on_text
    assert got == ["Hermes has it."]          # nothing from the brain was spoken first
    assert "brain fast escalate first=-1" in capsys.readouterr().err


def test_escalate_into_the_real_hermes_client_streams_its_answer(brain, token, hermes, secrets):
    srv = brain([("meta", {"conversation": "c1"}), ("escalate", {"reason": "tools"})])
    real = bh.Hermes(hermes.url, str(secrets / "hermes_key"), "persona")
    fb = bf.FastBrain(srv.url, token, lambda: real)
    got, on_text = collect()
    assert fb.ask("what is on my calendar", 180, 1.0, on_text=on_text) == hermes.reply
    assert got == [hermes.reply[:5]]
    assert [c["path"] for c in hermes.calls] == ["/api/sessions", "/api/sessions/sess_test/chat/stream"]


def test_unreachable_brain_falls_back(token, capsys):
    fb, hermes = fast(_closed_port_url(), token)
    assert fb.ask("hello", 180, 1.0) == "Hermes has it."
    assert len(hermes.calls) == 1
    assert "brain fast unreachable" in capsys.readouterr().err


def test_http_error_falls_back(brain, token, capsys):
    srv = brain(status=500)
    fb, hermes = fast(srv.url, token)
    assert fb.ask("hello", 180, 1.0) == "Hermes has it." and len(hermes.calls) == 1
    assert "brain fast error" in capsys.readouterr().err


def test_a_failed_turn_logs_its_reason(brain, token, capsys):
    fb, _ = fast(brain(status=500).url, token)
    fb.ask("hello", 180, 1.0)
    assert "reason=http 500" in capsys.readouterr().err
    srv = brain([("meta", {"conversation": "c1"}), ("error", {"message": "over\nloaded"})])
    fb, _ = fast(srv.url, token)
    fb.ask("hello", 180, 1.0)
    assert "reason=over loaded" in capsys.readouterr().err


def test_a_wrong_token_falls_back(brain, tmp_path):
    bad = tmp_path / "bad"
    bad.write_text("nope")
    fb, hermes = fast(brain(ANSWER).url, str(bad))
    assert fb.ask("hello", 180, 1.0) == "Hermes has it." and len(hermes.calls) == 1


def test_a_missing_token_file_falls_back_without_calling_the_brain(brain, tmp_path):
    srv = brain(ANSWER)
    fb, hermes = fast(srv.url, str(tmp_path / "absent"))
    assert fb.ask("hello", 180, 1.0) == "Hermes has it." and len(hermes.calls) == 1
    assert srv.calls == []


def test_a_slow_first_event_falls_back_after_first_wait(brain, token, capsys):
    srv = brain([("meta", {"conversation": "c1"}), ("sleep", 3.0), ("delta", {"text": "late"}), ("done", {"text": "late"})])
    fb, hermes = fast(srv.url, token, first_wait_s=0.4)
    t0 = time.monotonic()
    assert fb.ask("hello", 180, 1.0) == "Hermes has it."
    assert 0.35 < time.monotonic() - t0 < 2.0
    assert len(hermes.calls) == 1
    assert "brain fast timeout" in capsys.readouterr().err
    # the abandoned response was closed: the brain sees the hang up
    assert srv.disconnected.wait(2.0)


def test_no_meta_within_connect_timeout_falls_back(brain, token):
    srv = brain([("sleep", 3.0), ("meta", {"conversation": "c1"})])
    fb, hermes = fast(srv.url, token, connect_timeout_s=0.3, first_wait_s=6.0)
    t0 = time.monotonic()
    assert fb.ask("hello", 180, 1.0) == "Hermes has it."
    assert time.monotonic() - t0 < 2.0 and len(hermes.calls) == 1


def test_a_stream_that_ends_without_a_terminal_event_falls_back(brain, token):
    fb, hermes = fast(brain([("meta", {"conversation": "c1"})]).url, token)
    assert fb.ask("hello", 180, 1.0) == "Hermes has it." and len(hermes.calls) == 1


def test_an_error_event_before_any_delta_falls_back(brain, token, capsys):
    srv = brain([("meta", {"conversation": "c1"}), ("error", {"message": "overloaded"})])
    fb, hermes = fast(srv.url, token)
    assert fb.ask("hello", 180, 1.0) == "Hermes has it." and len(hermes.calls) == 1
    assert "brain fast error" in capsys.readouterr().err


# ------------------------------------------------------------------------------------------------ after she spoke

def test_error_after_a_spoken_delta_does_not_fall_back_and_ends_with_fail_reply(brain, token, capsys):
    srv = brain([("meta", {"conversation": "c1"}), ("delta", {"text": "Sure, one moment."}),
                 ("error", {"message": "died"})])
    fb, hermes = fast(srv.url, token, fail_reply="I lost my train of thought.")
    got, on_text = collect()
    assert fb.ask("hello", 180, 1.0, on_text=on_text) == "Sure, one moment. I lost my train of thought."
    assert hermes.calls == [] and got == ["Sure, one moment."]
    assert "brain fast error first=" in capsys.readouterr().err


def test_a_half_sentence_gets_an_ellipsis_before_the_fail_reply(brain, token):
    srv = brain([("meta", {"conversation": "c1"}), ("delta", {"text": "Sure, the"}), ("error", {"message": "died"})])
    fb, hermes = fast(srv.url, token)
    assert fb.ask("hello", 180, 1.0) == "Sure, the... I lost my train of thought."
    assert hermes.calls == []


def test_the_spoken_text_before_the_fail_reply_keeps_the_order_of_the_deltas(brain, token):
    srv = brain([("meta", {"conversation": "c1"}), ("delta", {"text": "First. "}), ("delta", {"text": "Second."}),
                 ("error", {"message": "died"})])
    fb, _ = fast(srv.url, token, fail_reply="Lost it.")
    assert fb.ask("hello", 180, 1.0) == "First. Second. Lost it."


def test_a_dropped_stream_after_a_delta_is_the_same_as_an_error(brain, token):
    srv = brain([("meta", {"conversation": "c1"}), ("delta", {"text": "Okay."})])
    fb, hermes = fast(srv.url, token, fail_reply="Lost it.")
    assert fb.ask("hello", 180, 1.0) == "Okay. Lost it." and hermes.calls == []


def test_escalate_after_a_delta_breaks_the_contract_and_is_treated_as_an_error(brain, token):
    srv = brain([("meta", {"conversation": "c1"}), ("delta", {"text": "Okay."}), ("escalate", {"reason": "x"})])
    fb, hermes = fast(srv.url, token, fail_reply="Lost it.")
    assert fb.ask("hello", 180, 1.0) == "Okay. Lost it." and hermes.calls == []


def test_the_deadline_after_a_spoken_delta_times_out_without_a_fallback(brain, token, capsys):
    srv = brain([("meta", {"conversation": "c1"}), ("delta", {"text": "Well."})], hold=True)
    fb, hermes = fast(srv.url, token, deadline_s=0.5, first_wait_s=0.3)
    t0 = time.monotonic()
    with pytest.raises(bh.HermesTimeout):
        fb.ask("hello", 180, 1.0)
    assert 0.45 < time.monotonic() - t0 < 2.0 and hermes.calls == []
    assert "brain fast timeout" in capsys.readouterr().err
    assert srv.disconnected.wait(2.0)


# ------------------------------------------------------------------------------------------------ cancel

def test_cancel_closes_the_connection_and_raises_cancelled(brain, token, capsys):
    srv = brain([("meta", {"conversation": "c1"}), ("delta", {"text": "Let me think."})], hold=True)
    fb, hermes = fast(srv.url, token)
    cancel = threading.Event()
    got, on_text = collect()
    threading.Timer(0.3, cancel.set).start()
    t0 = time.monotonic()
    with pytest.raises(bh.HermesCancelled):
        fb.ask("hello", 180, 1.0, cancel=cancel, on_text=on_text)
    assert time.monotonic() - t0 < 1.5
    assert srv.disconnected.wait(2.0), "the brain never saw the client hang up"
    assert hermes.calls == [] and got == ["Let me think."]
    assert "brain fast cancelled" in capsys.readouterr().err


def test_cancel_while_waiting_for_the_first_event_also_hangs_up(brain, token):
    srv = brain([("meta", {"conversation": "c1"})], hold=True)
    fb, hermes = fast(srv.url, token)
    cancel = threading.Event()
    threading.Timer(0.3, cancel.set).start()
    with pytest.raises(bh.HermesCancelled):
        fb.ask("hello", 180, 1.0, cancel=cancel)
    assert srv.disconnected.wait(2.0) and hermes.calls == []


def test_cancel_set_before_the_ask_never_reaches_hermes(brain, token):
    srv = brain([("meta", {"conversation": "c1"})], hold=True)
    fb, hermes = fast(srv.url, token)
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(bh.HermesCancelled):
        fb.ask("hello", 180, 1.0, cancel=cancel)
    assert hermes.calls == []


# ------------------------------------------------------------------------------------------------ url rule

def _values(**over):
    v = {k.name: k.default for k in bf.SPEC.knobs}
    v.update(over)
    return v


@pytest.mark.parametrize("url", ["http://192.168.1.174:8771", "http://example.com:8771", "http://10.0.0.5:8771",
                                 "http://0.0.0.0:8771", "http://100.128.0.1:8771"])
def test_url_validation_refuses_lan_and_public_hosts(url):
    with pytest.raises(ConfigError) as e:
        bf.SPEC.validate(_values(url=url))
    assert e.value.field == "url"


@pytest.mark.parametrize("url", ["http://127.0.0.1:8771", "http://localhost:8771", "http://100.77.98.89:8771",
                                 "http://100.64.0.1:8771"])
def test_url_validation_accepts_loopback_and_tailscale(url):
    bf.SPEC.validate(_values(url=url))


def test_first_wait_must_be_shorter_than_the_deadline():
    with pytest.raises(ConfigError):
        bf.SPEC.validate(_values(first_wait_s=20.0, deadline_s=20.0))


def test_the_default_url_is_the_mini_on_tailscale_and_the_spec_is_off_by_default():
    assert cfg_for(bf.SPEC).url == "http://100.77.98.89:8771"
    assert bf.SPEC.default_enabled is False and bf.SPEC.required is False
    assert cfg_for(bf.SPEC).token_file == "/home/mira/.config/mira/brain.token"


# ------------------------------------------------------------------------------------------------ the plugin

def _started(brain_service, token, **over):
    specs = lp.specs()
    ctx = FakeCtx.with_specs(*specs)
    ctx.provide("brain", brain_service)
    spec = bf.SPEC
    cfg = cfg_for(spec, token_file=token, **over)
    ctx.cfgs[spec.name] = cfg
    plugin = spec.create(ctx, cfg)
    plugin.start()
    return plugin, ctx


def test_start_provides_brain_fast_and_asks_the_brain_service_present_at_ask_time(brain, token):
    srv = brain([("meta", {"conversation": "c1"}), ("escalate", {"reason": "x"})])
    first, second = FakeHermes("first"), FakeHermes("second")
    plugin, ctx = _started(first, token, url=srv.url)
    assert ctx.get("brain-fast") is plugin.brain
    assert plugin.brain.ask("hi", 180, 1.0) == "first"
    ctx._services["brain"] = second      # brain.hermes was rebuilt
    assert plugin.brain.ask("hi", 180, 2.0) == "second"


def test_apply_updates_the_live_values(brain, token):
    plugin, _ = _started(FakeHermes(), token, url="http://127.0.0.1:9")
    cfg = plugin.cfg.replace(first_wait_s=2.5, deadline_s=9.0, fail_reply="Oops.", conversation_ttl=60.0,
                             connect_timeout_s=0.9, url="http://127.0.0.1:10")
    plugin.apply({}, cfg)
    b = plugin.brain
    assert (b.first_wait_s, b.deadline_s, b.fail_reply, b.conversation_ttl, b.connect_timeout_s, b.url) == \
        (2.5, 9.0, "Oops.", 60.0, 0.9, "http://127.0.0.1:10")


# ------------------------------------------------------------------------------------------------ the loop wiring

class _Core:
    def __init__(self, services):
        self.services, self.begun, self.ended = services, 0, 0

    def service(self, name, default=None):
        if name in self.services:
            return self.services[name]
        if default is None and name not in ("brain-fast",):
            raise KeyError(name)
        return default

    def cfg(self, name):
        class C:
            reread = "start"
        return C()

    def turn_begin(self):
        self.begun += 1

    def turn_end(self):
        self.ended += 1


def test_the_turn_brain_tries_brain_fast_first_when_it_is_enabled():
    hermes, fastsvc = FakeHermes("hermes"), FakeHermes("fast")
    core = _Core({"brain": hermes, "brain-fast": fastsvc})
    cancel, on_text = threading.Event(), lambda p: None
    assert ml.TurnBrain(core).ask("hi", 180, 3.0, cancel=cancel, on_text=on_text) == "fast"
    assert hermes.calls == [] and fastsvc.calls[0]["cancel"] is cancel and fastsvc.calls[0]["on_text"] is on_text
    assert (core.begun, core.ended) == (1, 1)


def test_the_turn_brain_is_unchanged_when_brain_fast_is_disabled():
    hermes = FakeHermes("hermes")
    core = _Core({"brain": hermes})
    assert ml.TurnBrain(core).ask("hi", 180, 3.0) == "hermes" and len(hermes.calls) == 1
    assert (core.begun, core.ended) == (1, 1)


def test_the_example_config_carries_brain_fast_disabled_with_the_spec_defaults():
    from pathlib import Path
    ex = json.loads((Path(__file__).resolve().parent.parent / "deploy" / "mira.example.json").read_text())
    row = ex["plugins"]["brain.fast"]
    assert row["enabled"] is False
    defaults = {k.name: k.default for k in bf.SPEC.knobs}
    assert row["config"] == defaults
    assert "$comment" in row


# ------------------------------------------------------------------------------------------------ the context handoff (2026-11-15)

CONTEXT = "Arya: how is elo calculated\nMira: Your rating moves with the gap."


def test_escalate_with_context_hands_hermes_the_recent_conversation_first(brain, token):
    srv = brain([("meta", {"conversation": "c1"}), ("escalate", {"reason": "tools", "context": CONTEXT})])
    fb, hermes = fast(srv.url, token)
    cancel = threading.Event()
    assert fb.ask("put the equation on the screen", 180, 7.0, cancel=cancel) == "Hermes has it."
    c = hermes.calls[0]
    assert c["text"] == f"Recent conversation:\n{CONTEXT}\nNow Arya says: put the equation on the screen"
    assert (c["ttl"], c["now"]) == (180, 7.0) and c["cancel"] is cancel


def test_escalate_without_context_hands_hermes_the_text_unchanged(brain, token):
    srv = brain([("meta", {"conversation": "c1"}), ("escalate", {"reason": "tools"})])
    fb, hermes = fast(srv.url, token)
    fb.ask("check my printers", 180, 1.0)
    assert hermes.calls[0]["text"] == "check my printers"
    srv2 = brain([("meta", {"conversation": "c1"}), ("escalate", {"reason": "tools", "context": "  "})])
    fb2, hermes2 = fast(srv2.url, token)
    fb2.ask("check my printers", 180, 1.0)
    assert hermes2.calls[0]["text"] == "check my printers"


def test_the_context_is_capped_and_keeps_its_most_recent_end(brain, token):
    long = "Arya: " + "old " * 600 + "\nMira: the newest words"
    srv = brain([("meta", {"conversation": "c1"}), ("escalate", {"reason": "tools", "context": long})])
    fb, hermes = fast(srv.url, token)
    fb.ask("now", 180, 1.0)
    sent = hermes.calls[0]["text"]
    assert len(sent) < 1500 + 80 and "the newest words" in sent and sent.endswith("Now Arya says: now")


def test_an_error_or_a_timeout_never_adds_context(brain, token):
    srv = brain([("meta", {"conversation": "c1"}), ("error", {"message": "boom", "context": CONTEXT})])
    fb, hermes = fast(srv.url, token)
    fb.ask("check my printers", 180, 1.0)
    assert hermes.calls[0]["text"] == "check my printers"


def test_screen_actions_are_handed_to_the_screens_hook_on_their_own_thread(brain, token):
    pushed, gate = [], threading.Event()

    def screens(template, data):
        gate.wait(2)          # a slow Agent OS must not hold the answer
        pushed.append((template, data))

    action = {"type": "screen", "template": "list", "data": {"title": "T", "items": [{"text": "a"}]}}
    other = {"type": "send", "title": "x", "ok": True}
    junk = {"type": "screen", "template": "freeform", "data": {"html": "x"}}
    script = ANSWER[:-1] + [("done", {"text": "It is three o'clock.", "ms_total": 5, "actions": [other, junk, action]})]
    srv = brain(script)
    fb, _ = fast(srv.url, token, screens=screens)
    t0 = time.monotonic()
    assert fb.ask("what time is it", 180, 1.0) == "It is three o'clock."
    assert time.monotonic() - t0 < 1.5 and pushed == []
    gate.set()
    for _ in range(100):
        if pushed:
            break
        time.sleep(0.02)
    assert pushed == [("list", action["data"])]       # only the allowed template, once


def test_a_failing_screens_hook_costs_a_log_line_not_the_answer(brain, token, capsys):
    def screens(template, data):
        raise RuntimeError("intent.screens is off")

    action = {"type": "screen", "template": "answer", "data": {"question": "q", "answer": "a"}}
    srv = brain(ANSWER[:-1] + [("done", {"text": "Done.", "ms_total": 5, "actions": [action]})])
    fb, _ = fast(srv.url, token, screens=screens)
    assert fb.ask("show it", 180, 1.0) == "Done."
    for _ in range(100):
        if "screen answer failed" in capsys.readouterr().err:
            break
        time.sleep(0.02)
    else:
        raise AssertionError("no failure line")


# ------------------------------------------------------------------------------------------------ first audio follows the first sentence

def test_the_first_sentence_reaches_the_speaker_while_the_brain_is_still_writing(brain, token):
    """brain.fast feeds each delta to on_text as it arrives and the loop's splitter hands the speaker whole sentences, so
    synthesis can begin at the first sentence, not after the whole reply (measured on the Pi: first audio came 1.5 to 2.2 s
    after the text, almost all of it the speech server's synthesis, not waiting for the end of the answer)."""
    from listener_plugins.speaking import StreamSplitter

    fed = []

    class Speaker:
        def feed(self, chunk):
            fed.append((time.monotonic(), chunk))

        def end(self):
            pass

    streamed = ml._Streamed(Speaker(), StreamSplitter(first_chars=90, max_sentences=2))
    script = [("meta", {"conversation": "c1"}), ("delta", {"text": "Your rating shifts by "}),
              ("delta", {"text": "a fixed factor. "}), ("delta", {"text": "Then it"}), ("sleep", 0.6),
              ("delta", {"text": " settles."}),
              ("done", {"text": "Your rating shifts by a fixed factor. Then it settles.", "ms_total": 700, "actions": []})]
    srv = brain(script)
    fb, _ = fast(srv.url, token)
    t0 = time.monotonic()
    fb.ask("how is elo calculated", 180, 1.0, on_text=streamed.on_text)
    total = time.monotonic() - t0
    assert fed and fed[0][1] == "Your rating shifts by a fixed factor."
    assert fed[0][0] - t0 < 0.4 and total > 0.55    # spoken a good half second before the answer was complete
