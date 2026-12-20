"""reporter.agentos: posts the voice state, level and text to Agent OS's /api/hooks/voice. The class is v1's
VoiceReporter (copied) with the five knob-fed constructor parameters of spec 4.4.

FIXED: the post body {state, level, heard, reply, at, mic}, LEVEL_STATES = ("listening", "speaking"), the queue and
coalescing rules, and the error hold that delays the next state post.
FIXED: typed task snapshots retain at most 20 records independently of voice close timing.

Voice fields (knob `voice_fields`, off by default so the posts stay exactly v1's; on in nano's mira.json): the three optional extras
Agent OS reads for the wall's monolith. `wake: true` rides on the first post after the wake word (one shot, never on a
level-only repeat), `source` ("mic" while listening, "tts" while speaking) goes on every listening and speaking post
because Agent OS drops it when the state changes unless it is resent, and `speak_ms` (the reply audio's length) goes on
the speaking posts once the speaker knows it. Older posts without them keep working on the server.
"""

import json
import threading
import time

from mirakit.plugin import ConfigError, Knob, PluginBase, PluginSpec

from .common import http, host_is_loopback, log, read_secret

LEGACY_CLASSES = ("VoiceReporter",)


class VoiceReporter:
    """Posts {state, level, heard, reply, at} on transitions and text changes (state posts at most 2 per
    second), plus level-only posts (same state, new `level`) at up to 5 per second while the last posted state
    is `listening` or `speaking`, so the wall's rings can follow the voice.

    Every state change is kept in order (a quick listening -> thinking must not collapse); a text-only
    change replaces a still-queued item with the same state. A hold keeps `error` on the wall for a while
    before the follow-up idle goes out. A level-only post is only ever made when no state item is queued and
    does not count toward the state gap, so it can neither delay nor reorder a state change.
    """

    MIN_GAP = 0.5
    LEVEL_GAP = 0.2  # 5 level posts per second
    LEVEL_STATES = ("listening", "speaking")
    LEVEL_STEP = 0.03  # smaller moves than this are not worth a post

    SOURCES = {"listening": "mic", "speaking": "tts"}

    def __init__(self, url, token_file, error_hold=4.0, min_gap=0.5, level_gap=0.2, level_step=0.03,
                 post_timeout_s=3.0, close_wait_s=20.0, voice_fields=False):
        self.url, self.token_file, self.error_hold = url, token_file, error_hold
        # Instance attributes shadow the class constants, which stay as the v1 defaults.
        self.MIN_GAP, self.LEVEL_GAP, self.LEVEL_STEP = min_gap, level_gap, level_step
        self.post_timeout_s, self.close_wait_s = post_timeout_s, close_wait_s
        self.voice_fields = voice_fields
        # True while guest mode is on (set by usefulness.runtime): the wall then shows the state but no words, since
        # guest mode hides only what the wall shows and Mira still speaks freely (owner 2026-12-20).
        self.hide_text = lambda: False
        self.speak_ms = None  # the reply audio's best known length while the state is `speaking`
        self._wake_next = False  # mark_wake(): the next post is the first after the wake word
        self.on_state = []  # observers called with (state, wake) on every update, outside the lock (reporter.level)
        self.q = []
        self.cv = threading.Condition()
        self.last = None  # (state, heard, reply) of the last item enqueued
        self.mic = None  # "muted" / "live" once the mute detector knows; every post carries it from then on
        self.level = 0.0
        self.closed = False
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def set_level(self, v):
        self.level = float(v)

    def _notify_state(self, state, wake):
        for fn in list(self.on_state):
            try:
                fn(state, wake)
            except Exception as e:  # an observer must never break the voice path
                log(f"state observer failed: {type(e).__name__}")

    def _fields(self, item, state):
        """The voice fields for a post of `state` (see the module note); nothing when the feature is off."""
        if not self.voice_fields:
            return
        src = self.SOURCES.get(state)
        if src:
            item["source"] = src
        if state == "speaking" and self.speak_ms:
            item["speak_ms"] = self.speak_ms

    def set_speak_ms(self, ms):
        """Record the reply audio's best known length. It rides on the next speaking post, and when the state is
        already speaking and the length changed it is posted at once as a post of its own (the server keeps the last
        value until the state changes)."""
        ms = int(ms) if ms and ms > 0 else None
        with self.cv:
            changed = ms != self.speak_ms
            self.speak_ms = ms
            if not (self.voice_fields and changed and ms and self.last and self.last[0] == "speaking"):
                return
            state, heard, reply = self.last
            item = {"state": state, "level": round(self.level, 3), "heard": heard, "reply": reply}
            if self.mic:
                item["mic"] = self.mic
            self._fields(item, state)
            self.q.append(item)
            self.cv.notify()

    def mark_wake(self):
        """The wake word was just accepted: the next update() carries `wake`, whatever its state or text."""
        with self.cv:
            self._wake_next = True

    def update(self, state, heard="", reply="", fast=False, wake=False):
        """`fast` skips the state gap before this post: a caption that follows the voice is due now, and the page's
        own cue limit (five a second) already protects Agent OS. `wake` marks the first post after the wake word."""
        if self._hidden():
            heard, reply = "", ""
        key = (state, heard, reply)
        with self.cv:
            wake, self._wake_next = wake or self._wake_next, False
        self._notify_state(state, wake)
        with self.cv:
            if state != "speaking":
                self.speak_ms = None
            if key == self.last and not wake:
                return
            item = {"state": state, "level": round(self.level, 3), "heard": heard, "reply": reply}
            if fast:
                item["fast"] = True
            if self.mic:
                item["mic"] = self.mic
            self._fields(item, state)
            if wake and self.voice_fields:
                item["wake"] = True
            if self.q and self.q[-1]["state"] == state and self.last and self.last[0] == state:
                self.q[-1].update(item)  # text change on a queued item: coalesce
            else:
                self.q.append(item)
            self.last = key
            self.cv.notify()

    def set_mic(self, mic):
        """Record the mic state and post the current voice state with it (also the minute repeat while muted)."""
        with self.cv:
            self.mic = mic
            state, heard, reply = self.last or ("idle", "", "")
            # Always its own queue item: a coalesced text change must not swallow the mic report.
            self.q.append({"state": state, "level": round(self.level, 3), "heard": heard, "reply": reply, "mic": mic})
            self.cv.notify()

    def _next(self, posted, last_level_at):
        """Block until there is something to post: a queued state item first, else a due level-only item."""
        with self.cv:
            while True:
                if self.q:
                    return self.q.pop(0), False
                if self.closed:
                    return None, False
                if posted is None or posted["state"] not in self.LEVEL_STATES:
                    self.cv.wait()
                    continue
                due = last_level_at + self.LEVEL_GAP - time.monotonic()
                lvl = round(self.level, 3)
                if due <= 0 and abs(lvl - posted["level"]) >= self.LEVEL_STEP:
                    repeat = dict(posted, level=lvl)
                    repeat.pop("wake", None)  # a one-shot: a level repeat must not announce the wake again
                    return repeat, True
                self.cv.wait(timeout=max(due, 0.05))

    def _hidden(self):
        try:
            return bool(self.hide_text())
        except Exception:  # an unknown privacy state is guest: hide rather than show
            return True

    def _run(self):
        last_sent = 0.0  # last STATE post: the 2 per second limit and the error hold are about states
        last_level_at = 0.0
        hold_until = 0.0
        posted = None
        while True:
            item, level_only = self._next(posted, last_level_at)
            if item is None:
                return
            fast = bool(item.pop("fast", False))  # a hint for this loop only, never part of the post body
            if not level_only:
                wait = max(last_sent + self.MIN_GAP, hold_until) - time.monotonic()
                if wait > 0 and not (fast and hold_until <= time.monotonic()):
                    time.sleep(wait)
            item["at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
            if self._hidden():  # checked again at send time: guest mode may have started after this was queued
                item["heard"] = item["reply"] = ""
            self._post(item)
            now = time.monotonic()
            last_level_at = now
            posted = item
            if not level_only:
                last_sent = now
                hold_until = last_sent + self.error_hold if item["state"] == "error" else 0.0

    def _post(self, item):
        token = read_secret(self.token_file)
        if not self.url:
            return
        try:
            http("POST", self.url, json.dumps(item).encode(),
                 {"Content-Type": "application/json", "Authorization": f"Bearer {token}"}, timeout=self.post_timeout_s)
        except Exception as e:  # the wall display is never worth stopping the assistant for
            log(f"voice hook failed: {type(e).__name__}")

    def close(self, wait=True):
        with self.cv:
            self.closed = True
            self.cv.notify()
        if wait:
            self.thread.join(timeout=self.close_wait_s)


class ResultReporter:
    """Typed results are stored, not claimed visible, by the wall submission route."""
    def __init__(self, transport):
        from collections import deque
        self.transport = transport
        self.receipts, self.tasks = deque(maxlen=32), deque(maxlen=20)

    def clear(self):
        self.receipts.clear()
        self.tasks.clear()

    def event(self, kind, data, *, privacy_generation, guest):
        from shared.usefulness.v1.contract import validate
        from uuid import uuid4
        if guest or type(privacy_generation) is not int or not 0 <= privacy_generation <= 2147483647:
            return False
        payload = {k: v for k, v in data.items() if k not in ("turn_id", "generation")}
        if kind in ("receipt", "result"):
            if validate(kind.title(), payload):
                return False
        if kind == "receipt":
            self.receipts.append(payload)
        elif kind == "task_status":
            if not isinstance(payload.get("task"), dict):
                return False
            self.tasks.append(payload["task"])
        elif kind == "result":
            self.transport.call("POST", "/api/mira/results", {
                "request_id": str(uuid4()), "result": payload, "privacy": "private",
                "ttl_s": 600, "generation": privacy_generation})
        else:
            return False
        return True


class ReporterAgentos(PluginBase):
    def start(self):
        c = self.cfg
        self.rep = VoiceReporter(c.url, c.token_file, error_hold=c.error_hold, min_gap=c.min_gap,
                                 level_gap=c.level_gap, level_step=c.level_step, post_timeout_s=c.post_timeout_s,
                                 close_wait_s=c.close_wait_s, voice_fields=c.voice_fields)
        # close() is safe to call twice: the loop's own finally normally closes it first.
        self.rep.level_scale = c.level_scale  # read by agc.mic and playback.miraaudio through their `reads`
        self.ctx.effect(lambda: self.rep.close(wait=True), "voice reporter")
        self.ctx.provide("reporter", self.rep)

    def apply(self, changed, cfg):
        self.cfg = cfg
        r = self.rep
        r.url, r.token_file, r.error_hold = cfg.url, cfg.token_file, cfg.error_hold
        r.MIN_GAP, r.LEVEL_GAP, r.LEVEL_STEP = cfg.min_gap, cfg.level_gap, cfg.level_step
        r.post_timeout_s, r.level_scale, r.voice_fields = cfg.post_timeout_s, cfg.level_scale, cfg.voice_fields
        # close_wait_s is a restart knob in the table but only read at close(), so keeping it current is harmless.

    def status(self):
        return {"queued": len(self.rep.q), "mic": self.rep.mic}


def validate(values):
    url = values["url"]
    if url and not host_is_loopback(url):
        raise ConfigError("url must point at this machine (127.0.0.1 or localhost), or be empty to stop posting", "url")


SPEC = PluginSpec(
    name="reporter.agentos", kind="reporter", version="1", machine="listener", provides=("reporter",),
    summary="Posts the voice state to Agent OS so the wall can draw it.",
    create=lambda ctx, cfg: ReporterAgentos(ctx, cfg), order=10, validate=validate,
    knobs=(
        Knob("url", "url", "http://127.0.0.1:3456/api/hooks/voice", "Agent OS voice hook; empty stops the posts.",
             arg="voice_url", env="MIRA_VOICE_URL"),
        Knob("token_file", "path", "", "Bearer token file, read on every post.", secret=True,
             arg="voice_token_file", env="MIRA_VOICE_TOKEN_FILE"),
        Knob("error_hold", "float", 4.0, "How long the error state stays on the wall.", unit="s", min=0, max=30,
             arg="error_hold"),
        Knob("min_gap", "float", 0.5, "Spacing between state posts.", unit="s", min=0.1, max=5),
        Knob("level_gap", "float", 0.2, "Spacing between level posts.", unit="s", min=0.05, max=2),
        Knob("level_step", "float", 0.03, "Smallest level move worth a post.", unit="level", min=0.005, max=0.5),
        Knob("post_timeout_s", "float", 3.0, "Seconds one hook post may take.", unit="s", min=0.5, max=30),
        Knob("close_wait_s", "float", 20.0, "Seconds close() waits for the queue to drain.", unit="s", min=1,
             max=120, applies="restart"),
        Knob("voice_fields", "bool", False, "Add wake, source and speak_ms to the posts (the wall's monolith reads them)."),
        Knob("level_scale", "float", 8.0, "Ring level is rms times this, capped at 1; the one copy.", unit="x",
             min=1, max=32, arg="level_scale"),
    ),
    tests=("wall/tests/plugins/test_lp_reporter_agentos.py",),
)
