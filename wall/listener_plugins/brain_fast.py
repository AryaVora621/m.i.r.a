"""brain.fast: try mira-brain (a warm Claude process on the Mac mini, about 1 to 2 s to the first words) before Hermes.

Every turn no local intent handles goes to POST {url}/v1/turn first (the contract in docs/contracts/mira-brain.md in the
build notes: SSE events meta, delta, then one of done, escalate or error). When the brain escalates, errors, cannot be
reached, answers anything but 200, sends no meta within `connect_timeout_s` or nothing to say within `first_wait_s`, the
same turn goes to brain.hermes through its own ask() with the same text, cancel event and on_text callback, so that path
behaves exactly as it does with this plugin off. Once a delta has been handed to on_text she has started speaking, so from
then on there is no fallback: an error ends the answer with `fail_reply`, a blown deadline ends it as Hermes's does.

When the brain escalates it may send `context` (the last exchanges of that conversation, plain text): the turn then goes
to Hermes as "Recent conversation: ... Now Arya says: <text>", since Hermes never saw what the brain and Arya said. The
done event's `actions` may hold `{"type": "screen", "template": "answer"|"list", "data": {...}}`: those go to the wall
through intent.screens (its client, token and limits) on a thread of their own, so a slow Agent OS never holds the voice.

FIXED: the `brain-fast` service is looked up by the turn loop (TurnBrain.ask in mira_listen.py); with the plugin off or
absent the loop calls the `brain` service as before. Closing the HTTP response is the brain's cancel signal.
"""

import http.client
import json
import socket
import threading
import time
from urllib.parse import urlsplit

from mirakit.plugin import ConfigError, Knob, PluginBase, PluginSpec

from .brain_hermes import HermesCancelled, HermesTimeout
from .common import host_is_loopback_or_tailnet, log, read_secret, expand_path

LEGACY_CLASSES = ()

TICK_S = 0.05
READ_SLACK_S = 5.0  # socket read timeout past the deadline: the watchdog in ask() is what ends a stalled turn
SENTENCE_ENDS = (".", "!", "?")
CONTEXT_CHARS = 1500       # the escalate event's context is cut to this here as well
SCREEN_TEMPLATES = ("answer", "list")
MAX_SCREEN_ACTIONS = 1
GUEST_HANDOFF_REPLY = "That needs my full tools, and guest mode is on."


def handoff_text(text, context):
    """What Hermes is asked when the brain escalated: the recent conversation first, then the new words."""
    context = (context or "").strip()
    if not context:
        return text
    return f"Recent conversation:\n{context[-CONTEXT_CHARS:]}\nNow Arya says: {text}"


class _Call:
    """One turn in flight. The request runs on its own thread so ask() can stop waiting at any moment (cancel, the first
    words are late, the deadline); the thread is then abandoned and anything it still reads is dropped."""

    def __init__(self):
        self.lock = threading.Lock()
        self.done = threading.Event()
        self.abandoned = False
        self.sock = None          # kept here: http.client forgets it once a close-delimited response begins
        self.resp = None
        self.conversation = None
        self.meta = False
        self.spoken = ""          # every delta handed to on_text, in order
        self.first_t = None       # monotonic time of the first delta
        self.kind = None          # terminal: done, escalate, error, unreachable
        self.payload = None       # done: the event's data; others: a short reason
        self.actions = []
        self.context = ""         # escalate: what the brain and Arya said before, for Hermes

    def finish(self, kind, payload=None):
        with self.lock:
            if self.kind is None and not self.abandoned:
                self.kind, self.payload = kind, payload
        self.done.set()

    def started_speaking(self):
        with self.lock:
            return self.first_t is not None

    def hang_up(self):
        """Best effort: shut the socket down so a blocked read returns now, then close. A close from another thread
        alone does not wake a recv that is already waiting; shutdown does. Closing the response is the brain's cancel."""
        with self.lock:
            self.abandoned = True
            sock, resp = self.sock, self.resp
        for step in (lambda: sock.shutdown(socket.SHUT_RDWR), lambda: resp.close(), lambda: sock.close()):
            try:
                step()
            except Exception:
                pass


def _error_code(resp):
    """' malformed' from the brain's Error envelope, or '' when the body is not one."""
    try:
        code = json.loads(resp.read(4096) or b"{}").get("error", {}).get("code")
    except (ValueError, AttributeError, OSError):
        return ""
    return f" {code}" if isinstance(code, str) and code.isidentifier() else ""


class FastBrain:
    """The `brain-fast` service: ask() has the same signature as Hermes.ask and falls back to the `brain` service."""

    def __init__(self, url, token_file, fallback, connect_timeout_s=1.5, first_wait_s=6.0, deadline_s=20.0,
                 fail_reply="I lost my train of thought.", conversation_ttl=180.0, screens=None, screens_on=True):
        self.url, self.token_file, self.fallback = url.rstrip("/"), token_file, fallback
        self.screens, self.screens_on = screens, screens_on  # screens(template, data) puts a screen on the wall
        self.connect_timeout_s, self.first_wait_s, self.deadline_s = connect_timeout_s, first_wait_s, deadline_s
        self.fail_reply, self.conversation_ttl = fail_reply, conversation_ttl
        self.conversation = None
        self.last_used = 0.0
        self.last_route = ""

    # -- the turn
    def ask(self, text, session_ttl, now, cancel=None, on_text=None, *, context=None, source="voice", on_event=None):
        """The answer text. Raises HermesCancelled when `cancel` is set (the response is closed: the brain stops) and
        HermesTimeout past `deadline_s` once she has started speaking; anything that goes wrong before that is handed to
        the fallback brain with the same arguments."""
        t0 = time.monotonic()
        conv = self.conversation if self.conversation and now - self.last_used <= self.conversation_ttl else None
        call = _Call()
        call.turn_context, call.source, call.on_typed_event = context, source, on_event
        if context is not None:
            conv = context["conversation_id"]
        threading.Thread(target=self._run, args=(call, text, conv, on_text), daemon=True).start()
        route = self._wait(call, cancel, t0)
        if call.conversation:
            self.conversation, self.last_used = call.conversation, now
        spoken = call.started_speaking()
        self._log(route, call, t0)
        if route == "cancelled":
            raise HermesCancelled()
        if route == "done":
            if context is None:
                self._note_actions(call)
            reply = str(call.payload.get("text") or "").strip()
            return reply or call.spoken.strip()
        if context is not None:
            # Never repeat a possibly submitted mutation through a context-unaware brain. Escalate is the brain's own
            # handoff, sent before it acts, and unreachable never reached it, so Hermes may take those two. Until
            # 2026-12-20 they ended in fail_reply too, so every question that needed tools was answered "I lost my
            # train of thought". Only a turn known to be private goes to Hermes: it has the owner's tools and memory.
            if not spoken and route in ("escalate", "unreachable"):
                if context.get("guest") is not False:
                    return GUEST_HANDOFF_REPLY
                if route == "escalate":
                    text = handoff_text(text, call.context)
                return self.fallback().ask(text, session_ttl, now, cancel=cancel, on_text=on_text)
            return self._apology(call.spoken) if spoken else self.fail_reply
        if not spoken:
            fallback = self.fallback()
            if route == "escalate":
                text = handoff_text(text, call.context)
            return fallback.ask(text, session_ttl, now, cancel=cancel, on_text=on_text)
        if route == "timeout":
            raise HermesTimeout()
        return self._apology(call.spoken)

    def _wait(self, call, cancel, t0):
        """The route the turn took: done, escalate, error, unreachable, timeout or cancelled."""
        while not call.done.wait(TICK_S):
            if cancel is not None and cancel.is_set():
                call.hang_up()
                return "cancelled"
            elapsed = time.monotonic() - t0
            late = False
            with call.lock:
                if call.first_t is None:
                    late = elapsed >= self.first_wait_s or (not call.meta and elapsed >= self.connect_timeout_s)
                elif self.deadline_s > 0 and elapsed >= self.deadline_s:
                    late = True
                if late:
                    call.abandoned = True  # decided under the lock: a delta can no longer slip in after this
            if late:
                call.hang_up()
                return "timeout"
        if cancel is not None and cancel.is_set():
            return "cancelled"
        return {"done": "done", "escalate": "escalate", "unreachable": "unreachable"}.get(call.kind, "error")

    def _apology(self, spoken):
        spoken = spoken.rstrip()
        joiner = " " if spoken.endswith(SENTENCE_ENDS) else "... "
        return f"{spoken}{joiner}{self.fail_reply}"

    def _log(self, route, call, t0):
        total = int((time.monotonic() - t0) * 1000)
        first = int((call.first_t - t0) * 1000) if call.first_t is not None else -1
        self.last_route = route
        reason = call.payload if route in ("error", "unreachable", "escalate") and isinstance(call.payload, str) else ""
        # The reason (an HTTP status, an exception class, the brain's short error message) is what makes a failing
        # turn diagnosable from the journal; on 2026-12-19 a bare "error" hid a 400 that refused every voice turn.
        reason = " ".join(reason.split())[:80]
        log(f"brain fast {route} first={first} total={total}" + (f" reason={reason}" if reason else ""))

    def _note_actions(self, call):
        actions = call.payload.get("actions")
        if not isinstance(actions, list) or not actions:
            return
        log(f"brain fast actions {json.dumps(actions, ensure_ascii=True)[:300]}")
        screens = [a for a in actions if isinstance(a, dict) and a.get("type") == "screen"
                   and a.get("template") in SCREEN_TEMPLATES and isinstance(a.get("data"), dict)]
        if screens and self.screens_on and self.screens is not None:
            threading.Thread(target=self._push_screens, args=(screens[:MAX_SCREEN_ACTIONS],), daemon=True,
                             name="brain-screen").start()

    def _push_screens(self, screens):
        for a in screens:
            try:
                self.screens(a["template"], a["data"])
                log(f"brain fast screen {a['template']} up")
            except Exception as e:  # the voice already said it: a screen that fails is only journalled
                log(f"brain fast screen {a['template']} failed: {type(e).__name__}")

    # -- the request, on its own thread
    def _run(self, call, text, conv, on_text):
        try:
            token = read_secret(self.token_file)
            if not token:
                return call.finish("error", "no token")
            parts = urlsplit(self.url)
            cls = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
            conn = cls(parts.hostname, parts.port, timeout=self.connect_timeout_s)
            try:
                conn.connect()
            except OSError as e:
                return call.finish("unreachable", type(e).__name__)
            with call.lock:
                if call.abandoned:
                    return conn.close()
                call.sock = conn.sock
            payload = {"text": text, "conversation": conv, "source": "voice"}
            if getattr(call, "turn_context", None) is not None:
                payload.update(context=call.turn_context, source=call.source)
            body = json.dumps(payload).encode()
            conn.request("POST", f"{parts.path.rstrip('/')}/v1/turn", body, {
                "Authorization": f"Bearer {token}", "Content-Type": "application/json", "Accept": "text/event-stream"})
            resp = conn.getresponse()
            call.resp = resp
            if resp.status != 200:
                return call.finish("error", f"http {resp.status}{_error_code(resp)}")
            call.sock.settimeout(max(self.deadline_s, self.first_wait_s) + READ_SLACK_S)
            self._read_events(call, resp, on_text)
        except BaseException as e:  # handed to the waiting ask() as an error; a thread must not die with it unseen
            call.finish("error", type(e).__name__)
        finally:
            call.hang_up()

    def _read_events(self, call, resp, on_text):
        event = None
        for raw in resp:
            line = raw.decode("utf-8", "replace").rstrip("\r\n")
            if line.startswith("event:"):
                event = line.partition(":")[2].strip()
            elif line.startswith("data:"):
                try:
                    data = json.loads(line.partition(":")[2].strip())
                except ValueError:
                    continue
                if not isinstance(data, dict):
                    continue
                if self._on_event(call, event, data, on_text):
                    return
            elif not line:
                event = None
        call.finish("error", "stream ended")

    def _on_event(self, call, event, data, on_text):
        """True when the stream is over."""
        context = getattr(call, "turn_context", None)
        if context is not None:
            if call.abandoned:
                return True
            if data.get("turn_id") != context["turn_id"] or data.get("generation") != context["generation"]:
                return False
            if event in ("result", "receipt", "task_status", "context_delta"):
                callback = getattr(call, "on_typed_event", None)
                if callback is not None:
                    try:
                        callback(event, data)
                    except Exception as exc:
                        log(f"typed event delivery failed: {type(exc).__name__}")
                return False
        if event == "meta":
            call.conversation = str(data.get("conversation") or "") or None
            call.meta = True
        elif event == "delta":
            piece = str(data.get("text") or "")
            if not piece:
                return False
            with call.lock:
                if call.abandoned:
                    return True
                if call.first_t is None:
                    call.first_t = time.monotonic()
                call.spoken += piece
            if on_text is not None:
                try:
                    on_text(piece)
                except Exception as e:  # speaking is never worth losing the answer for
                    log(f"stream callback failed: {type(e).__name__}")
        elif event == "done":
            call.finish("done", data)
            return True
        elif event == "escalate":
            call.context = str(data.get("context") or "")[-CONTEXT_CHARS:]
            call.finish("escalate", str(data.get("reason") or "")[:80])
            return True
        elif event == "error":
            call.finish("error", str(data.get("message") or "")[:80])
            return True
        return False


class BrainFast(PluginBase):
    def start(self):
        c = self.cfg
        # The Hermes object is looked up on every turn, so a rebuilt brain.hermes is never left behind.
        self.brain = FastBrain(c.url, expand_path(c.token_file, self.ctx.paths), lambda: self.ctx.get("brain"),
                               connect_timeout_s=c.connect_timeout_s, first_wait_s=c.first_wait_s, deadline_s=c.deadline_s,
                               fail_reply=c.fail_reply, conversation_ttl=c.conversation_ttl, screens=self._push_screen,
                               screens_on=c.screens)
        self.ctx.provide("brain-fast", self.brain)

    def _push_screen(self, template, data):
        """The wall screen hook belongs to intent.screens (its client, token and limits): this only finds it."""
        for intent in self.ctx.all("intent"):
            show = getattr(intent, "show_data", None)
            if show is not None:
                return show(template, data)
        raise RuntimeError("intent.screens is off")

    def apply(self, changed, cfg):
        self.cfg = cfg
        b = self.brain
        b.url, b.token_file = cfg.url.rstrip("/"), expand_path(cfg.token_file, self.ctx.paths)
        b.connect_timeout_s, b.first_wait_s, b.deadline_s = cfg.connect_timeout_s, cfg.first_wait_s, cfg.deadline_s
        b.fail_reply, b.conversation_ttl = cfg.fail_reply, cfg.conversation_ttl
        b.screens_on = cfg.screens

    def status(self):
        return {"conversation": self.brain.conversation is not None, "last_route": self.brain.last_route}


def validate(values):
    if not host_is_loopback_or_tailnet(values["url"]):
        raise ConfigError("url must be this machine or a Tailscale address (127.0.0.1 or 100.64.0.0/10)", "url")
    if values["first_wait_s"] >= values["deadline_s"]:
        raise ConfigError("first_wait_s must be shorter than deadline_s", "first_wait_s")


SPEC = PluginSpec(
    name="brain.fast", kind="brain", version="1", machine="listener", provides=("brain-fast",), needs=("brain",),
    summary="Answers first from mira-brain on the mini; Hermes takes over when it cannot.",
    create=lambda ctx, cfg: BrainFast(ctx, cfg), order=125, validate=validate, required=False, default_enabled=False,
    toggle="live",
    knobs=(
        Knob("url", "url", "http://100.77.98.89:8771", "mira-brain address; this machine or a Tailscale address only."),
        Knob("token_file", "path", "/home/mira/.config/mira/brain.token", "Bearer token file, read per turn.",
             secret=True),
        Knob("connect_timeout_s", "float", 1.5, "Seconds to connect and to receive the brain's first event before "
             "Hermes takes the turn.", unit="s", min=0.2, max=10),
        Knob("first_wait_s", "float", 6.0, "Seconds to wait for the first words before Hermes takes the turn.", unit="s",
             min=1, max=30),
        Knob("deadline_s", "float", 20.0, "Longest one fast answer may take in all once she is speaking; past it she "
             "stops waiting.", unit="s", min=5, max=120),
        Knob("fail_reply", "str", "I lost my train of thought.", "Spoken after the brain fails mid answer.",
             unit="chars", min=1, max=200),
        Knob("conversation_ttl", "float", 180.0, "Idle time before the brain starts a fresh conversation.", unit="s",
             min=30, max=1800),
        Knob("screens", "bool", True, "Let mira-brain put a short answer or list on the wall itself (through "
             "intent.screens, which must be on) instead of handing the request to Hermes."),
    ),
    tests=("wall/tests/test_brain_fast.py",),
)
