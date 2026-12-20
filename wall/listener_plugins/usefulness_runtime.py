"""Restart-scoped listener integration. Unknown wall privacy always means guest."""
import json
from pathlib import Path
from uuid import uuid4

from mirakit.plugin import Knob, PluginBase, PluginSpec
from mirakit.timers import TimerStore
from .reporter_agentos import ResultReporter
from .usefulness_transport import LocalJSON

LEGACY_CLASSES = ()


class UsefulnessRuntime:
    def __init__(self, config, loop, *, attention=None, results=None, camera=None):
        self.config, self.loop = config, loop
        self.enabled = config.get("enabled", False) is True
        self.attention, self.results, self.camera = attention, results, camera
        self.guest, self.privacy_generation = True, None
        # Highest generation Agent OS ever pushed; a lower or repeated-after-failure push can never roll consent back.
        self._max_generation = -1
        self._pushed_guest = None
        self.context, self.cancel, self.source = None, None, "voice"
        self.indicator_ready = lambda state, generation: None
        self.readback = lambda selected: False
        self.cancel_active = lambda: None
        self.timers = None
        if self.enabled:
            conversation = config.get("conversation", {})
            loop.configure_usefulness(enabled=True, **conversation)
            if config.get("timers", {}).get("enabled", False):
                self.timers = TimerStore(Path(config["timers"]["path"]).expanduser())

    def refresh_privacy(self):
        # Only an authenticated push grants a generation. The poll below may only REVOKE: wall in guest mode, or
        # Agent OS unreachable, means no private authority for this check.
        if self.privacy_generation is None or self.guest:
            return False
        quick = getattr(self, 'privacy_probe', None)
        if quick is None:
            return True
        try:
            mode = quick.call("GET", "/api/attention/inbox").get("mode", {})
        except Exception:
            return False
        if mode.get("guest") is not False:
            self.apply_privacy(True, max(self.privacy_generation, mode.get("privacy_generation") or 0))
            return False
        return True

    def apply_privacy(self, guest, generation):
        if type(guest) is not bool or type(generation) is not int:
            raise ValueError("invalid privacy push")
        if guest:
            # Moving toward more privacy is always applied, whatever its generation; it can never be stale.
            generation = max(generation, self._max_generation)
        elif generation < self._max_generation or (generation == self._max_generation and self._pushed_guest is True):
            # Only lowering privacy is fenced: it needs a strictly newer generation than the last guest push.
            raise ValueError("stale privacy generation")
        if generation == self.privacy_generation and guest == self.guest:
            # Agent OS repeats this push every 30 s. A restarted camera broker forgets the generation and refuses
            # every look until it is told again, so a repeat is the moment to resync it (owner 2026-12-20).
            self._resync_camera(guest, generation)
            return
        self._max_generation, self._pushed_guest = generation, guest
        self.guest, self.privacy_generation = guest, generation
        self.context = None
        if self.loop.conversation:
            self.loop.conversation.clear()
        if self.results:
            self.results.clear()
        if self.cancel:
            self.cancel.set()
        self.cancel_active()
        bridge = getattr(self, 'bridge', None)
        if bridge:
            bridge.cancel_all()
        if self.camera and self.config.get('camera', {}).get('enabled') is True:
            self._push_camera(guest, generation)

    def _push_camera(self, guest, generation):
        try:
            self.camera.call('POST', '/v1/camera/guest',
                {'request_id': str(uuid4()), 'enabled': guest, 'privacy_generation': generation})
        except Exception:
            # Broker delivery failure must never grant local camera/memory authority; the high-water mark stays.
            self.guest, self.privacy_generation = True, None
            raise

    def _resync_camera(self, guest, generation):
        if not self.camera or self.config.get('camera', {}).get('enabled') is not True:
            return
        try:
            known = self.camera.call('GET', '/v1/camera/state').get('privacy_generation')
        except Exception:
            # A broker that is down cannot capture anyway; the next repeat push checks again.
            return
        if known != generation:
            self._push_camera(guest, generation)

    def begin_turn(self, cancel=None, source="voice"):
        if not self.enabled:
            return None
        if source not in ("voice", "nudge", "proactive"):
            raise ValueError("unknown turn source")
        self.refresh_privacy()
        self.cancel, self.source = cancel, source
        # The brain always gets guest=False: the owner wants guest mode to hide only what the wall shows, and Mira to
        # answer freely by voice either way (2026-12-20). self.guest still gates results, the camera and the screen.
        self.context = dict(self.loop.begin_turn(), guest=False, privacy_generation=self.privacy_generation)
        return dict(self.context)

    def brain_kwargs(self):
        if not self.enabled or self.context is None:
            return {}
        context = dict(self.context)
        return {"context": context, "source": self.source, "on_event": self.bind_event(context)}

    def bind_event(self, context):
        return lambda kind, data: self.deliver_event(context, kind, data)

    def deliver_event(self, context, kind, data):
        conversation = self.loop.conversation
        if (not conversation or not conversation.is_current(context["turn_id"], context["generation"])
                or data.get("turn_id") != context["turn_id"] or data.get("generation") != context["generation"]
                or (self.cancel is not None and self.cancel.is_set())):
            return False
        if kind == "context_delta":
            return conversation.apply_route_result(context["turn_id"], context["generation"],
                data.get("revision"), data.get("patch", {}), readback=self.readback)
        if self.results:
            return self.results.event(kind, data, privacy_generation=self.privacy_generation, guest=self.guest)
        return False

    def attention_control(self, body):
        if body.get("op") == "set_guest":
            if body.get("enabled") is not True:
                raise ValueError("voice cannot lower privacy")
            return self.attention.call("POST", "/api/attention/guest",
                {"request_id": body["request_id"], "guest": True})
        return self.attention.call("POST", "/api/hooks/attention/control", body)

    def camera_dispatch(self, op):
        if not self.camera:
            return "Camera controls are not connected."
        if op == "off":
            result = self.camera.call("POST", "/v1/camera/off", {"request_id": str(uuid4()), "reason": "voice"})
            return "Camera is off." if result.get("state") == "off" else "Camera off was not confirmed."
        self.refresh_privacy()
        if self.guest:
            return "Camera is blocked in guest mode."
        if op == "on":
            result = self.camera.call("POST", "/v1/camera/on", {"request_id": str(uuid4())})
            return "Camera is armed." if result.get("state") == "armed" else "Camera on was not confirmed."
        # Observation requests normally go through the brain's versioned dispatcher.
        return "Ask what you would like me to look at."

    def close(self):
        if getattr(self, 'bridge', None):
            self.bridge.close()
        if self.timers:
            self.timers.close()
        if self.enabled:
            self.loop.configure_usefulness(enabled=False)


class RuntimePlugin(PluginBase):
    def start(self):
        self.runtime = None
        if self.cfg.config_file:
            path = Path(self.cfg.config_file).expanduser()
            config = json.loads(path.read_text())
        else:
            config = {"enabled": False}
        if config.get("enabled") is True:
            loop = self.ctx.get("loop")
            def transport(section):
                values = config[section]
                return LocalJSON(values["origin"], str(Path(values["token_file"]).expanduser()))
            self.runtime = UsefulnessRuntime(config, loop, attention=transport("attention"),
                results=ResultReporter(transport("results")), camera=transport("camera"))
            # Short-timeout probe used only to revoke consent before a turn; it never grants it.
            self.runtime.privacy_probe = LocalJSON(config["attention"]["origin"],
                str(Path(config["attention"]["token_file"]).expanduser()), timeout=0.3)
            from .attention_bridge import AttentionBridge, BridgeStore
            self.runtime.bridge = AttentionBridge(self.runtime, BridgeStore(config['attention'].get(
                'outbox_path', '~/.local/state/mira-attention/outbox.sqlite3')))
            self.runtime.bridge.start_outbox(self.runtime.attention.post_status)
            self.ctx.effect(self.runtime.close, "usefulness runtime")
            reporter = self.ctx.get("reporter", None)
            if reporter is not None and hasattr(reporter, "hide_text"):
                reporter.hide_text = lambda: self.runtime.guest
            for intent in self.ctx.all("intent"):
                name = getattr(intent, "name", "")
                if name == "intent.timers":
                    intent.store = self.runtime.timers
                    intent.guest = lambda: self.runtime.guest
                elif name == "intent.camera" and config.get("camera", {}).get("enabled") is True:
                    intent.dispatch = self.runtime.camera_dispatch
                    original_match = intent.match
                    # Let brain observe with the current context; off/on remain immediate local controls.
                    intent.match = lambda text, match=original_match: (op if (op := match(text)) in ("on", "off") else None)
                elif name == "intent.attention" and config.get("attention", {}).get("enabled") is True:
                    intent.inbox = lambda: self.runtime.attention.call("GET", "/api/attention/inbox")
                    intent.control = self.runtime.attention_control
            from .usefulness_speech import build_streaming
            router = build_streaming(config.get("streaming", {}))
            if router:
                tts = self.ctx.get("tts")
                tts.configure_streaming(router)
                self.ctx.effect(lambda: tts.configure_streaming(None), "streaming router")
        self.ctx.provide("usefulness", self.runtime)

    def status(self):
        return {"enabled": self.runtime is not None}


SPEC = PluginSpec(name="usefulness.runtime", kind="usefulness", version="1", machine="listener",
    summary="Restart-scoped context, privacy, timers and speech integration.",
    create=lambda ctx, cfg: RuntimePlugin(ctx, cfg), provides=("usefulness",), needs=("loop",),
    order=900, required=False, default_enabled=False, toggle="restart",
    knobs=(Knob("config_file", "path", "", "Usefulness JSON file; activation requires listener restart.", applies="restart"),),
    tests=("wall/tests/usefulness/test_scenarios.py",))
