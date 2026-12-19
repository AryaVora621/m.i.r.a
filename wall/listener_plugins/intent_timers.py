"""Deterministic timer intents. W0 supplies one shared TimerStore as `timers`."""
import re
from uuid import uuid4

from mirakit.plugin import Knob, PluginBase, PluginSpec
from mirakit.timers import TimerConflict

LEGACY_CLASSES = ()
_NUMBERS = {word: i for i, word in enumerate(("zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven", "twelve", "thirteen", "fourteen", "fifteen", "sixteen", "seventeen", "eighteen", "nineteen", "twenty"))}
_NUMBERS.update(thirty=30, forty=40, fifty=50, sixty=60, a=1, an=1)


def _duration(text):
    match = re.fullmatch(r"([\w .-]+) (seconds?|minutes?|hours?|days?)", text)
    if not match:
        return None
    number, unit = match.groups()
    try:
        value = float(number)
    except ValueError:
        words = number.replace("-", " ").split()
        if number in _NUMBERS:
            value = _NUMBERS[number]
        elif len(words) == 2 and words[0] in ("twenty", "thirty", "forty", "fifty", "sixty") and words[1] in _NUMBERS and 1 <= _NUMBERS[words[1]] <= 9:
            value = _NUMBERS[words[0]] + _NUMBERS[words[1]]
        else:
            return None
    seconds = value * {"second": 1, "minute": 60, "hour": 3600, "day": 86400}[unit.rstrip("s")]
    return seconds if 1 <= seconds <= 604800 else None


def timer_intent(text):
    t = " ".join(text.lower().strip().rstrip(".?!").split())
    t = re.sub(r"^please | please$", "", t)
    if re.fullmatch(r"(what timers( are running)?|list( my)? timers|what are my timers)", t):
        return {"op": "list"}
    match = re.fullmatch(r"(?:set|start) (?:a |an |the )?(?:(.+?) )?timer for (.+?)(?: (?:called|named) (.+))?", t)
    if match:
        before, duration, after = match.groups()
        seconds = _duration(duration)
        if seconds is not None and not (before and after):
            return {"op": "create", "seconds": seconds, "label": before or after or "Timer"}
        return {"op": "invalid"}
    match = re.fullmatch(r"(cancel|stop) (?:the |my )?(?:(.+?) )?(timer|alarm)", t)
    if match:
        return {"op": match[1], "label": match[2]}
    match = re.fullmatch(r"snooze(?: (?:the |my )?(?:(.+?) )?(timer|alarm))?(?: for (.+))?", t)
    if match:
        seconds = _duration(match[3]) if match[3] else 600
        return {"op": "snooze", "label": match[1], "seconds": seconds} if seconds else {"op": "invalid"}
    return None


class TimerIntent:
    name, mark, log_name = "intent.timers", "timer", "timers"
    done_reply = "Timer updated."
    fail_reply = "I could not update the timer."

    def __init__(self, store, priority=120, *, enabled=True, on_control=None, guest=lambda: False):
        self.store, self.priority, self.enabled = store, priority, enabled
        self.on_control, self.guest = on_control, guest

    def match(self, text):
        return timer_intent(text) if self.enabled else None

    def handle(self, intent, *, request_id=None):
        if not self.enabled or self.store is None:
            return "Timers are unavailable."
        request_id = request_id or str(uuid4())
        op = intent["op"]
        if op == "invalid":
            return "Use a timer duration from one second to seven days."
        if op == "create":
            try:
                self.store.create_timer(intent["seconds"], intent["label"], request_id=request_id)
            except (ValueError, TimerConflict):
                return "I could not set that timer. Use a short name and a duration up to seven days."
            return "Timer set."
        rows = self.store.list_timers()
        if op == "list":
            if self.guest():
                return f"There are {len(rows)} active timers."
            return "; ".join(f"{r['label']}: {r['status']}" for r in rows) + "." if rows else "There are no active timers."
        label = intent.get("label")
        candidates = [r for r in rows if r["label"].casefold() == label.casefold()] if label else rows
        if not label and op in ("stop", "snooze"):
            ringing = [r for r in candidates if r["status"] in ("ringing", "dispatching", "uncertain")]
            candidates = ringing or candidates
        if not candidates:
            return "There is no matching active timer."
        if len(candidates) != 1:
            return "More than one timer matches. Please select a timer on the wall."
        row = candidates[0]
        method = {"cancel": self.store.cancel_timer, "stop": self.store.stop_timer, "snooze": self.store.snooze_timer}[op]
        kwargs = {"request_id": request_id, "expected_revision": row["revision"]}
        if op == "snooze":
            kwargs["seconds"] = intent["seconds"]
        try:
            result = method(row["timer_id"], **kwargs)
        except TimerConflict:
            return "That timer changed. Please try again."
        if self.on_control:
            self.on_control(result)
        return {"cancel": "Timer cancelled.", "stop": "Timer stopped.", "snooze": "Timer snoozed."}[op]


class IntentTimers(PluginBase):
    def start(self):
        self.intent = TimerIntent(self.ctx.get("timers", None), self.cfg.priority, enabled=self.cfg.enabled)
        self.ctx.provide("intent", self.intent)

    def apply(self, changed, cfg):
        self.cfg = cfg
        self.intent.enabled, self.intent.priority = cfg.enabled, cfg.priority
        self.intent.store = self.ctx.get("timers", None)

    def status(self):
        return {"enabled": self.intent.enabled, "available": self.intent.store is not None}


SPEC = PluginSpec(
    name="intent.timers", kind="intent", version="1", machine="listener", provides=("intent",),
    summary="Persistent local timers, stop and snooze.", create=lambda ctx, cfg: IntentTimers(ctx, cfg),
    order=145, toggle="live", required=False, default_enabled=False, knobs=(
        Knob("enabled", "bool", False, "Enable timer intents after the shared store is wired."),
        Knob("priority", "int", 120, "Higher runs first among intents.", unit="rank", min=0, max=1000),
    ), tests=("wall/tests/test_timers.py",),
)
