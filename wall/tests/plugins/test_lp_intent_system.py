"""intent.system: restart phrases, the spoken reboot confirmation, the exact sudo argv, failures, and the loop around it
(the follow-up window feeding a bare yes to intents, and the cancel words that are checked before any intent)."""
import dataclasses
import subprocess
import sys
import types

import pytest

import test_lp_common as H
from listener_plugins import intent_system as si
from mirakit.plugin import ConfigError, PluginBase

SPEC = si.SPEC
HELPER = "/usr/local/sbin/mira-restart"


class Clock:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t


class Runner:
    def __init__(self, rc=0):
        self.rc, self.calls = rc, []

    def __call__(self, argv):
        self.calls.append(list(argv))
        return subprocess.CompletedProcess(argv, self.rc, '{"ok":true}', "")


def make(rc=0):
    clock, runner = Clock(), Runner(rc)
    return si.SystemIntent(runner=runner, clock=clock), clock, runner


POSITIVE = [
    ("restart the music", "music"), ("Restart the music.", "music"), ("reboot the music player", "music"),
    ("reset spotify", "music"), ("fix the music", "music"), ("restart spotify please", "music"),
    ("Mira, restart the music", "music"), ("hey mira can you restart the music", "music"),
    ("could you please restart the music player", "music"), ("please restart the music", "music"),
    ("turn the music off and on again", "music"), ("turn off and on again the music", "music"),
    ("restart the music now", "music"), ("restart airplay", "airplay"), ("restart air play", "airplay"),
    ("restart screen mirroring", "airplay"), ("fix AirPlay", "airplay"), ("restart the wall", "wall"),
    ("reboot the screen", "wall"), ("restart the display", "wall"), ("restart the dashboard", "wall"),
    ("reset the kiosk", "wall"), ("restart Agent OS", "agentos"), ("restart agent os", "agentos"),
    ("restart hermes", "hermes"), ("reboot Hermes", "hermes"), ("restart yourself", "voice"),
    ("reboot yourself", "voice"), ("restart mira", "voice"), ("restart your voice", "voice"),
    ("restart everything", "all"), ("restart all", "all"), ("restart all services", "all"),
    ("restart all your services", "all"), ("reboot everything", "all"), ("reboot", "server"), ("restart", "server"),
    ("Reboot.", "server"), ("Mira, reboot", "server"), ("please reboot", "server"), ("reboot the server", "server"),
    ("restart the server", "server"), ("reboot nano", "server"), ("restart the computer", "server"),
    ("reboot the system", "server"), ("restart the machine", "server"), ("reboot the whole thing", "server"),
    ("can you reboot the server", "server"), ("turn the server off and on again", "server"),
]
NEGATIVE = [
    "restart the print", "restart my computer science homework", "remind me to restart the server", "restart the song",
    "restart the timer", "reset the timer", "restart my computer", "don't restart the music",
    "what happens if I restart the server", "restart the music in five minutes", "reboot the router", "reset",
    "fix", "fix the computer", "reset the system", "play the music", "pause the music", "yes", "no", "cancel",
    "restart the music and the wall", "how do I restart hermes", "", "restarting", "never restart the server",
]


@pytest.mark.parametrize("text,target", POSITIVE)
def test_restart_phrases_map_to_their_target(text, target):
    i, _, _ = make()
    assert i.match(text) == target


@pytest.mark.parametrize("text", NEGATIVE)
def test_anything_longer_or_different_is_not_matched(text):
    i, _, runner = make()
    assert i.match(text) is None
    assert runner.calls == []


def test_the_module_case_table_holds():
    i, _, _ = make()
    for text, want in si.CASES:
        assert i.match(text) == want, text


@pytest.mark.parametrize("target,delay", [("music", "3"), ("airplay", "3"), ("wall", "6"), ("agentos", "6"),
                                          ("hermes", "6"), ("voice", "6"), ("all", "6")])
def test_argv_is_exact_and_the_reply_never_claims_it_finished(target, delay):
    i, _, runner = make()
    reply = i.handle(target)
    assert runner.calls == [["sudo", "-n", HELPER, target, "--delay", delay]]
    assert reply == si.DEFAULT_REPLIES[target]
    assert "restarted" not in reply.lower() and "done" not in reply.lower()


def test_replies_match_the_owner_wording():
    r = si.DEFAULT_REPLIES
    assert [r[k] for k in ("music", "airplay", "wall", "agentos", "hermes", "voice", "all", "server")] == [
        "Restarting the music.", "Restarting AirPlay.", "Restarting the wall.", "Restarting Agent OS.",
        "Restarting Hermes.", "Restarting myself. Back in a moment.", "Restarting everything. Back in a minute.",
        "Rebooting. Back in a few minutes."]
    assert r["confirm"] == "Reboot the whole server? Say yes to confirm." and r["declined"] == "Okay, not rebooting."
    assert r["failed"] == "I could not restart that."


def test_server_asks_first_and_only_a_yes_reboots():
    i, clock, runner = make()
    assert i.match("Mira, reboot") == "server"
    assert not i.armed()  # matching alone arms nothing: a turn cancelled before it speaks leaves no arm
    assert i.handle("server") == "Reboot the whole server? Say yes to confirm."
    assert runner.calls == [] and i.armed()
    clock.t += 5
    intent = i.match("yes")
    assert intent == si.CONFIRMED
    assert i.handle(intent) == "Rebooting. Back in a few minutes."
    assert runner.calls == [["sudo", "-n", HELPER, "server", "--delay", "6", "--confirm"]]


@pytest.mark.parametrize("word", ["yes", "Yes.", "yeah", "yep", "confirm", "do it", "go ahead", "yes reboot",
                                  "okay do it", "yes please", "Mira, yes"])
def test_every_yes_word_confirms_while_armed(word):
    i, _, runner = make()
    i.handle("server")
    assert i.match(word) == si.CONFIRMED


@pytest.mark.parametrize("word", ["no", "nope", "cancel", "never mind", "stop", "No thanks", "don't"])
def test_every_no_word_declines_without_running_anything(word):
    i, _, runner = make()
    i.handle("server")
    intent = i.match(word)
    assert intent == si.DECLINED
    assert i.handle(intent) == "Okay, not rebooting."
    assert runner.calls == [] and not i.armed()


def test_the_arm_expires_after_confirm_s():
    i, clock, runner = make()
    i.handle("server")
    clock.t += 24.9
    assert i.match("yes") == si.CONFIRMED
    i.handle("server")
    clock.t += 25.0
    assert i.match("yes") is None
    assert runner.calls == []


def test_the_arm_is_one_shot():
    i, _, runner = make()
    i.handle("server")
    i.handle(i.match("yes"))
    assert i.match("yes") is None
    assert len(runner.calls) == 1


def test_any_other_phrase_disarms():
    i, _, runner = make()
    i.handle("server")
    assert i.match("what time is it") is None
    assert i.match("yes") is None
    # a new restart request said instead of the answer is still read as one, and the arm is gone
    i.handle("server")
    assert i.match("restart the music") == "music"
    assert i.match("yes") is None
    assert runner.calls == []


@pytest.mark.parametrize("word", ["yes", "yeah", "yep", "confirm", "do it", "go ahead", "yes reboot", "no", "nope",
                                  "cancel", "never mind", "stop"])
def test_yes_and_no_belong_to_other_flows_when_nothing_is_armed(word):
    i, _, runner = make()
    assert i.match(word) is None
    assert runner.calls == []


def test_on_cancel_drops_the_arm_and_says_the_decline_only_when_armed():
    i, _, runner = make()
    assert i.on_cancel() is None
    i.handle("server")
    assert i.on_cancel() == "Okay, not rebooting."
    assert i.match("yes") is None and runner.calls == []


def test_a_failed_helper_raises_so_the_loop_says_the_fail_reply():
    i, _, _ = make(rc=1)
    with pytest.raises(si.RestartFailed):
        i.handle("music")
    assert i.fail_reply == "I could not restart that."
    assert i.done_reply == i.fail_reply  # an empty handle() result must never sound like success

    def timeout(argv):
        raise subprocess.TimeoutExpired(argv, si.HELPER_TIMEOUT_S)
    i.runner = timeout
    with pytest.raises(subprocess.TimeoutExpired):
        i.handle("voice")
    i2, _, _ = make(rc=4)
    i2.handle("server")
    with pytest.raises(si.RestartFailed):
        i2.handle(i2.match("yes"))


def test_default_runner_has_no_shell_no_stdin_and_a_five_second_limit(monkeypatch):
    seen = {}

    def fake_run(argv, **kw):
        seen["argv"], seen["kw"] = argv, kw
        return subprocess.CompletedProcess(argv, 0, "", "")
    monkeypatch.setattr(si.subprocess, "run", fake_run)
    si.SystemIntent().handle("wall")
    assert seen["argv"] == ["sudo", "-n", HELPER, "wall", "--delay", "6"]
    assert seen["kw"]["timeout"] == 5 and seen["kw"]["shell"] is False
    assert seen["kw"]["stdin"] is subprocess.DEVNULL and seen["kw"]["capture_output"] is True


def test_unknown_intent_runs_nothing():
    i, _, runner = make()
    assert i.handle("brain") is None and i.handle("nonsense") is None
    assert runner.calls == []


def test_match_never_raises():
    i, _, _ = make()
    i.clock = lambda: 1 / 0
    i._armed_until = 5.0
    assert i.match("yes") is None


# ------------------------------------------------------------------------------------------ the plugin

def test_service_attributes_and_priority_above_music():
    plugin, ctx, cfg = H.started("intent.system")
    i = ctx.get("intent")
    assert (i.name, i.mark, i.log_name, i.priority) == ("intent.system", "system", "mira-restart", 110)
    assert i.helper == HELPER and i.confirm_s == 25.0
    assert not hasattr(i, "music")  # Listener.music takes the first intent that has one
    _, mctx, _ = H.started("intent.music")
    music = mctx.get("intent")
    ordered = sorted([music, i], key=lambda p: (-p.priority, getattr(p, "name", "")))
    assert ordered[0] is i and music.match("restart the music") is None
    assert plugin.status() == {"priority": 110, "armed": False}
    assert SPEC.default_enabled is True and SPEC.required is False and SPEC.toggle == "live"


def test_live_knobs_apply():
    plugin, ctx, cfg = H.started("intent.system")
    i = ctx.get("intent")
    reps = dict(si.DEFAULT_REPLIES, music="On it.")
    H.assert_live_knobs(SPEC, plugin, {
        "priority": (7, lambda p: i.priority), "helper": ("/opt/x/restart", lambda p: i.helper),
        "confirm_s": (10.0, lambda p: i.confirm_s), "replies": (reps, lambda p: i.replies)})


def test_validate_refuses_bad_replies_and_helpers():
    good = {"priority": 110, "helper": HELPER, "confirm_s": 25.0, "replies": dict(si.DEFAULT_REPLIES)}
    si.validate(good)
    for bad, key in ((dict(good, replies={"music": "x"}), "replies"),
                     (dict(good, replies=dict(si.DEFAULT_REPLIES, music="  ")), "replies"),
                     (dict(good, helper="mira-restart"), "helper"), (dict(good, helper="/usr/bin/a b"), "helper")):
        with pytest.raises(ConfigError):
            si.validate(bad)


# ------------------------------------------------------------------------------------------ inside the loop

class _StandIn(PluginBase):
    """Wake and VAD stand-ins: handle_clip uses neither, and their real models need sherpa_onnx."""

    def __init__(self, ctx, cfg, service, obj):
        super().__init__(ctx, cfg)
        self.service, self.obj = service, obj

    def start(self):
        self.ctx.provide(self.service, self.obj)


def _specs():
    import listener_plugins
    wake = types.SimpleNamespace(create_stream=lambda: object())
    vad = types.SimpleNamespace(new=lambda: types.SimpleNamespace(), config=types.SimpleNamespace())
    stand = {"wake.kws": ("wake", wake), "vad.silero": ("vad", vad)}
    out = []
    for s in listener_plugins.specs():
        if s.name in stand:
            svc, obj = stand[s.name]
            s = dataclasses.replace(s, create=lambda ctx, cfg, svc=svc, obj=obj: _StandIn(ctx, cfg, svc, obj))
        out.append(s)
    return out


@pytest.fixture
def loop(tmp_path, monkeypatch):
    sys.path.insert(0, str(H.WALL / "tests" / "integration"))
    from golden import scenarios
    import mira_listen as ml
    from test_int_facade import Rig
    rigs = []

    def make_rig(said, hermes=("Hermes here.",)):
        d = tmp_path / f"r{len(rigs)}"
        d.mkdir()
        r = Rig(d, monkeypatch, scenarios.silence(1.0), stt=list(said), hermes=list(hermes), plugin_specs=_specs())
        rigs.append(r)
        runner = Runner()
        intent = next(p for p in r.lis.intents if p.name == "intent.system")
        intent.runner = runner
        r.clip = scenarios.pause(ml)
        return r, intent, runner
    yield make_rig
    for r in rigs:
        r.close()


def _replies(r):
    return [d for k, d in r.lis.events if k == "reply"]


def _chats(r):
    return [c for c in r.hermes.calls if c["path"].endswith("/chat/stream")]


def test_loop_the_reboot_question_opens_the_window_and_a_bare_yes_reaches_the_intent(loop):
    r, intent, runner = loop(["Mira, reboot", "yes"])
    r.lis.handle_clip(r.clip, verify=True)
    assert _replies(r) == ["Reboot the whole server? Say yes to confirm."]
    assert r.lis.followup_until > 0 and r.marks()[-1] == "followup"
    # the follow-up window dispatches without the wake word, exactly as run() does
    r.lis.handle_clip(r.clip, verify=False)
    assert runner.calls == [["sudo", "-n", HELPER, "server", "--delay", "6", "--confirm"]]
    assert _replies(r)[-1] == "Rebooting. Back in a few minutes."
    assert "system" in r.marks() and _chats(r) == []


def test_loop_a_cancel_word_drops_the_reboot_question(loop):
    r, intent, runner = loop(["Mira, reboot", "never mind", "Mira, yes"])
    r.lis.handle_clip(r.clip, verify=True)
    r.lis.handle_clip(r.clip, verify=False)
    assert r.marks().count("cancel") == 1 and not intent.armed()
    assert r.lis._reply == "Okay, not rebooting."
    assert sum(c.startswith("say") for c in r.audio.calls()) >= 2  # the question, then the decline
    r.lis.handle_clip(r.clip, verify=True)
    assert runner.calls == []
    assert len(_chats(r)) == 1  # the later yes is an ordinary turn for the brain


def test_loop_an_unarmed_cancel_word_still_says_nothing(loop):
    # the old cancel behaviour (test_int_barge, which needs sherpa_onnx) must hold when no question is pending
    r, intent, runner = loop(["Mira, never mind"])
    r.lis.handle_clip(r.clip, verify=True)
    assert "cancel" in r.marks() and "reply" not in r.marks() and "followup" not in r.marks()
    assert not any(c.startswith("say") for c in r.audio.calls())
    assert r.lis.followup_until == 0.0 and runner.calls == [] and _chats(r) == []


def test_loop_restart_the_music_is_never_read_as_play(loop):
    r, intent, runner = loop(["Mira, restart the music"])
    r.lis.handle_clip(r.clip, verify=True)
    assert runner.calls == [["sudo", "-n", HELPER, "music", "--delay", "3"]]
    assert _replies(r) == ["Restarting the music."]
    assert not [c for c in r.music.calls if c["path"].startswith("/x/echo/")]
    assert _chats(r) == []


def test_loop_a_failed_restart_says_the_fail_reply(loop):
    r, intent, runner = loop(["Mira, restart hermes"])
    runner.rc = 1
    r.lis.handle_clip(r.clip, verify=True)
    assert _replies(r) == ["I could not restart that."]
    assert _chats(r) == []
