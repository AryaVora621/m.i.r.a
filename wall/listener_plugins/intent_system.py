"""intent.system: "Mira, restart the music" / "Mira, reboot" restart nano's services through mira-restart.

Before this, such requests went to Hermes, which tried an interactive `clarify` question no voice turn can answer and
timed out. Here a fixed phrase table maps to a fixed target, and the restart itself is the root helper
/usr/local/sbin/mira-restart run as `sudo -n HELPER TARGET --delay N`: the helper schedules the restart N seconds out
and returns at once, so she can say "Restarting myself" before the listener is the thing restarted. She only says a
restart was started, never that it finished.

Rebooting the whole server takes a spoken yes: the first hit arms a one-shot for confirm_s seconds and asks; only the
next phrase can confirm or decline it. A bare yes or no while nothing is armed is not this intent's, so the brain's own
confirmations keep working.

FIXED: whole-phrase matching through quick_common.phrase_match (polite lead-in and tail), the delay of 3 s for music and
AirPlay and 6 s for the rest, and a 5 s limit on the sudo call.
"""

import re
import subprocess
import time

from mirakit.plugin import ConfigError, Knob, PluginBase, PluginSpec

from .common import expand_path
from .quick_common import phrase_match

LEGACY_CLASSES = ()

DEFAULT_HELPER = "/usr/local/sbin/mira-restart"
DEFAULT_PRIORITY = 110     # above intent.music (100), so "restart the music" is never read as play
DEFAULT_CONFIRM_S = 25.0
HELPER_TIMEOUT_S = 5
# music and AirPlay come back fast and nothing of hers is restarted, so they need only her short reply to finish
DELAYS = {"music": 3, "airplay": 3, "wall": 6, "agentos": 6, "hermes": 6, "voice": 6, "all": 6, "server": 6}

CONFIRMED, DECLINED = "server_confirmed", "server_declined"

_LEAD = r"(?:(?:can|could|would|will) you (?:please )?|please |(?:i need|i want|i'd like) you to |go ahead and )?"
_VERB = r"(?:restart|reboot|reset|fix)"
_END = r"(?: now| right now)?"


def _restart(objects, verb=_VERB):
    return (rf"{_LEAD}(?:{verb} (?:the )?(?:{objects})"
            rf"|turn (?:the )?(?:{objects}) off and (?:back )?on(?: again)?"
            rf"|turn off and (?:back )?on (?:again )?(?:the )?(?:{objects})){_END}")


# Tried in order; every one must match the whole phrase, so "restart the print" or "remind me to restart the
# server" match nothing and go on to the other intents or the brain.
PATTERNS = {
    "music": _restart(r"music|music player|spotify|spotify player"),
    "airplay": _restart(r"airplay|air play|screen mirroring"),
    "wall": _restart(r"wall|wall display|wall screen|screen|display|dashboard|kiosk"),
    "agentos": _restart(r"agent os|agentos|agent o s"),
    "hermes": _restart(r"hermes"),
    "voice": _restart(r"yourself|mira|your voice"),
    "all": _restart(r"everything|all|all services|all your services|all the services"),
    # only restart and reboot: "fix the computer" or "reset the system" is not a request to power-cycle nano
    "server": (rf"{_LEAD}(?:(?:restart|reboot)(?: (?:the )?(?:server|nano|computer|system|machine|whole thing|"
               rf"whole server|whole system))?|turn (?:the )?(?:server|nano|computer|machine|whole thing) off and "
               rf"(?:back )?on(?: again)?){_END}"),
}

CONFIRM_PATTERNS = {
    "yes": r"yes|yeah|yep|yup|confirm|confirmed|do it|go ahead|yes reboot|yes reboot it|yes do it|yes go ahead|reboot it",
    "no": r"no|nope|cancel|never mind|nevermind|stop|don't|do not|no don't|don't reboot|do not reboot",
}

REPLY_KEYS = ("music", "airplay", "wall", "agentos", "hermes", "voice", "all", "server", "confirm", "declined",
              "failed")
DEFAULT_REPLIES = {
    "music": "Restarting the music.", "airplay": "Restarting AirPlay.", "wall": "Restarting the wall.",
    "agentos": "Restarting Agent OS.", "hermes": "Restarting Hermes.", "voice": "Restarting myself. Back in a moment.",
    "all": "Restarting everything. Back in a minute.", "server": "Rebooting. Back in a few minutes.",
    "confirm": "Reboot the whole server? Say yes to confirm.", "declined": "Okay, not rebooting.",
    "failed": "I could not restart that.",
}

# (phrase, target or None): the core of the phrase table, pinned by the tests
CASES = [
    ("restart the music", "music"), ("reboot spotify", "music"), ("can you restart the music player", "music"),
    ("restart airplay", "airplay"), ("restart the wall", "wall"), ("restart agent os", "agentos"),
    ("restart hermes", "hermes"), ("restart yourself", "voice"), ("restart everything", "all"), ("reboot", "server"),
    ("restart", "server"), ("reboot the server", "server"), ("restart the print", None),
    ("restart my computer science homework", None), ("remind me to restart the server", None), ("yes", None),
    ("play the music", None),
]


def run_helper(argv):
    # no shell, no stdin: the helper's own table decides everything past the target word
    return subprocess.run(argv, capture_output=True, text=True, timeout=HELPER_TIMEOUT_S, shell=False,
                          stdin=subprocess.DEVNULL)


class RestartFailed(RuntimeError):
    pass


class SystemIntent:
    """The `intent` service: restart requests and the spoken reboot confirmation. No `music` attribute on purpose:
    the loop finds the music player as the first intent that has one, and this one sorts first."""

    name = "intent.system"
    mark = "system"
    log_name = "mira-restart"

    def __init__(self, helper=DEFAULT_HELPER, confirm_s=DEFAULT_CONFIRM_S, replies=DEFAULT_REPLIES,
                 priority=DEFAULT_PRIORITY, runner=run_helper, clock=time.monotonic):
        self.helper, self.confirm_s, self.replies, self.priority = helper, confirm_s, dict(replies), priority
        self.runner, self.clock = runner, clock
        self._armed_until = None

    @property
    def fail_reply(self):
        return self.replies["failed"]

    @property
    def done_reply(self):
        # handle() never returns empty on success, so an empty result must not sound like one
        return self.replies["failed"]

    def armed(self):
        return self._armed_until is not None and self.clock() < self._armed_until

    def match(self, text):
        try:
            if self._armed_until is not None:
                live = self.clock() < self._armed_until
                self._armed_until = None  # one-shot: the next phrase uses it up, whatever it is
                if live:
                    answer = phrase_match(text, CONFIRM_PATTERNS)
                    if answer == "yes":
                        return CONFIRMED
                    if answer == "no":
                        return DECLINED
            # Not a confirmation: an ordinary phrase is read as usual (a new restart request still works); a yes or
            # no lands here only when nothing was armed and matches nothing, so the brain gets it.
            return phrase_match(text, PATTERNS)
        except Exception:
            return None  # the loop calls match() outside its try block

    def on_cancel(self):
        """The loop's cancel words ("cancel", "never mind") are checked before any intent; it calls this so a pending
        reboot confirmation is dropped, and speaks the decline when there was one."""
        was = self.armed()
        self._armed_until = None
        return self.replies["declined"] if was else None

    def handle(self, intent):
        if intent == "server":
            # armed here, not in match(): a turn cancelled before it speaks must not leave a silent arm behind
            self._armed_until = self.clock() + self.confirm_s
            return self.replies["confirm"]
        if intent == DECLINED:
            return self.replies["declined"]
        target = "server" if intent == CONFIRMED else intent
        if target not in DELAYS:
            return None
        argv = ["sudo", "-n", self.helper, target, "--delay", str(DELAYS[target])]
        if target == "server":
            argv.append("--confirm")
        r = self.runner(argv)
        if r.returncode != 0:
            raise RestartFailed(f"mira-restart {target} exited {r.returncode}")
        return self.replies[target]


class IntentSystem(PluginBase):
    def start(self):
        c = self.cfg
        self.intent = SystemIntent(expand_path(c.helper, self.ctx.paths), c.confirm_s, c.replies, c.priority)
        self.ctx.provide("intent", self.intent)

    def apply(self, changed, cfg):
        self.cfg = cfg
        i = self.intent
        i.helper, i.confirm_s = expand_path(cfg.helper, self.ctx.paths), cfg.confirm_s
        i.replies, i.priority = dict(cfg.replies), cfg.priority

    def status(self):
        return {"priority": self.intent.priority, "armed": self.intent.armed()}


def validate(values):
    replies = values["replies"]
    if set(replies) != set(REPLY_KEYS):
        raise ConfigError(f"replies must have exactly the keys {', '.join(REPLY_KEYS)}", "replies")
    if any(not isinstance(v, str) or not v.strip() for v in replies.values()):
        raise ConfigError("every reply must be a short spoken sentence", "replies")
    helper = str(values["helper"])
    if not helper.startswith("/") or re.search(r"\s", helper):
        raise ConfigError("helper must be an absolute path without spaces", "helper")


SPEC = PluginSpec(
    name="intent.system", kind="intent", version="1", machine="listener", provides=("intent",),
    summary="Restart music, AirPlay, the wall, Agent OS, Hermes, Mira or everything, and reboot nano after a spoken yes.",
    create=lambda ctx, cfg: IntentSystem(ctx, cfg), order=100, required=False, default_enabled=True, toggle="live",
    validate=validate,
    knobs=(
        Knob("priority", "int", DEFAULT_PRIORITY, "Higher runs first among intents; music is 100, so keep this above.",
             unit="rank", min=0, max=1000),
        Knob("helper", "path", DEFAULT_HELPER, "Root restart helper, run as sudo -n HELPER TARGET --delay N."),
        Knob("confirm_s", "float", DEFAULT_CONFIRM_S, "How long the reboot question waits for a spoken yes.", unit="s",
             min=5, max=120),
        Knob("replies", "map[str,str]", dict(DEFAULT_REPLIES), "Spoken replies; none claims a restart finished.",
             unit=""),
    ),
    tests=("wall/tests/plugins/test_lp_intent_system.py",),
)
