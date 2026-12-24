"""Tests for mira-restart with a fake machine: no systemctl, sudo or network is touched.
Run: python3 -m pytest wall/deploy/nano/test_mira_restart.py"""
import importlib.machinery
import importlib.util
import io
import json
from pathlib import Path

import pytest

_PATH = str(Path(__file__).with_name("mira-restart"))
_loader = importlib.machinery.SourceFileLoader("mira_restart", _PATH)
_spec = importlib.util.spec_from_loader("mira_restart", _loader)
assert _spec is not None
mr = importlib.util.module_from_spec(_spec)
_loader.exec_module(mr)

UIDS = {"claude": 1000, "mira": 1001, "agent": 1002}


class Fake(mr.Deps):
    """A machine whose units come up after a restart unless listed in `broken`; time only moves when slept."""

    def __init__(self, broken=(), refused=(), status=None, connect_after=0.0, play_ok=True, euid=0):
        self.t = 0.0
        self.calls, self.http_calls = [], []
        self.broken, self.refused = set(broken), set(refused)
        self.status = status
        self.connect_at = connect_after
        self.play_ok = play_ok
        self.clock = lambda: self.t
        self.sleep = self._sleep
        self.euid = lambda: euid
        self.uid_of = lambda user: UIDS[user]
        self.python = "/usr/bin/python3"

    def _sleep(self, s):
        self.t += s

    def run(self, argv, timeout) -> "tuple[int | None, str]":
        self.calls.append(list(argv))
        if argv[0] == mr.LOGGER:
            return 0, ""
        unit = argv[-1]
        if argv[-2] == "restart":
            return (1, "") if unit in self.refused else (0, "")
        if argv[-2] == "is-active":
            return (3, "failed\n") if unit in self.broken else (0, "active\n")
        return 0, ""

    def http(self, method, path, body=None, timeout=3):
        self.http_calls.append((method, path, body))
        if method == "GET":
            if self.status is None:
                return None
            p = dict(self.status)
            if self.t >= self.connect_at and any(c[-2:] == ["restart", "spotify-nowplaying.service"] for c in self.calls):
                p["connected"] = True
            return {"ok": True, "player": p}
        return {"ok": True} if self.play_ok else None


def run(argv, deps):
    out = io.StringIO()
    code = mr.main(argv, deps, out)
    lines = out.getvalue().strip().splitlines()
    assert len(lines) == 1, lines
    return code, json.loads(lines[0])


def restarts(deps):
    return [c for c in deps.calls if "restart" in c and c[0] != mr.LOGGER]


def test_music_restarts_both_system_units_in_order():
    d = Fake()
    code, res = run(["music"], d)
    assert code == 0 and res["ok"] is True and res["target"] == "music"
    assert res["units"] == {"soloist.service": "active", "spotify-nowplaying.service": "active"}
    assert restarts(d) == [[mr.SYSTEMCTL, "restart", "soloist.service"],
                           [mr.SYSTEMCTL, "restart", "spotify-nowplaying.service"]]
    assert res["message"] == "The music player restarted."


def test_user_units_go_through_runuser_with_the_runtime_dir():
    d = Fake()
    code, res = run(["voice"], d)
    assert code == 0
    assert restarts(d) == [
        [mr.RUNUSER, "-u", "mira", "--", mr.ENV, "XDG_RUNTIME_DIR=/run/user/1001", mr.SYSTEMCTL, "--user", "restart",
         "mira-speech.service"],
        [mr.RUNUSER, "-u", "mira", "--", mr.ENV, "XDG_RUNTIME_DIR=/run/user/1001", mr.SYSTEMCTL, "--user", "restart",
         "mira-listen.service"]]
    run(["hermes"], d2 := Fake())
    assert restarts(d2)[0][:3] == [mr.RUNUSER, "-u", "agent"] and "XDG_RUNTIME_DIR=/run/user/1002" in restarts(d2)[0]
    run(["wall"], d3 := Fake())
    assert restarts(d3) == [[mr.RUNUSER, "-u", "claude", "--", mr.ENV, "XDG_RUNTIME_DIR=/run/user/1000", mr.SYSTEMCTL,
                             "--user", "restart", "glance-kiosk.service"]]


def test_all_runs_every_target_in_order_voice_last_and_survives_a_failure():
    d = Fake(broken={"agent-os.service"})
    code, res = run(["all"], d)
    order = [c[-1] for c in restarts(d)]
    assert order == ["soloist.service", "spotify-nowplaying.service", "glance-airplay.service", "agent-os.service",
                     "glance-kiosk.service", "mira-brain.service", "hermes-gateway.service", "mira-speech.service",
                     "mira-listen.service"]
    assert code == 3 and res["ok"] is False
    assert res["units"]["agent-os.service"] == "failed" and res["units"]["mira-listen.service"] == "active"
    assert res["message"] == "Everything restarted except Agent OS."


def test_a_refused_restart_is_failed_even_if_the_old_instance_is_active():
    d = Fake(refused={"mira-brain.service"})
    code, res = run(["brain"], d)
    assert code == 3 and res["units"] == {"mira-brain.service": "failed"}
    assert res["message"] == "The brain did not come back."


def test_a_unit_must_stay_active_for_the_settle_time():
    class Flappy(Fake):
        def run(self, argv, timeout) -> "tuple[int | None, str]":
            if argv[-2] == "is-active":
                self.calls.append(list(argv))
                # active on even polls only: never three seconds in a row
                return (0, "active\n") if int(self.t / mr.POLL_S) % 2 == 0 else (3, "activating\n")
            return super().run(argv, timeout)
    d = Flappy()
    code, res = run(["agentos"], d)
    assert code == 3 and res["units"] == {"agent-os.service": "failed"}
    assert d.t >= mr.ACTIVE_TIMEOUT_S


def test_server_needs_confirm_and_never_reboots_without_it():
    d = Fake()
    code, res = run(["server"], d)
    assert code == 4 and res["ok"] is False
    assert not any(c[:2] == [mr.SYSTEMCTL, "reboot"] for c in d.calls)
    code, res = run(["server", "--delay", "6"], d)
    assert code == 4 and not any(c[0] == mr.SYSTEMD_RUN for c in d.calls)
    code, res = run(["server", "--confirm"], d)
    assert code == 0 and [mr.SYSTEMCTL, "reboot"] in d.calls


@pytest.mark.parametrize("argv", [[], ["print"], ["soloist.service"], ["music", "extra"], ["--delay", "5"],
                                  ["music", "--delay", "0"], ["music", "--delay", "31"], ["music", "--delay", "x"],
                                  ["music", "--delay"], ["music", "--force"], ["--list", "music"], ["music;reboot"]])
def test_usage_errors_exit_2_and_touch_nothing(argv):
    d = Fake()
    code, res = run(argv, d)
    assert code == 2 and res["ok"] is False
    assert all(c[0] == mr.LOGGER for c in d.calls)


def test_not_root_is_refused_before_anything_runs():
    d = Fake(euid=1001)
    code, res = run(["music"], d)
    assert code == 2 and "root" in res["message"]
    assert all(c[0] == mr.LOGGER for c in d.calls)


def test_delay_schedules_a_detached_rerun_without_the_delay_and_returns_at_once():
    d = Fake()
    code, res = run(["voice", "--delay", "6"], d)
    assert code == 0 and res["ok"] is True and res["scheduled"] is True and res["delay_s"] == 6
    sched = [c for c in d.calls if c[0] == mr.SYSTEMD_RUN]
    assert len(sched) == 1
    argv = sched[0]
    assert argv[1:3] == ["--collect", "--quiet"] and argv[3].startswith("--unit=mira-restart-voice-")
    assert argv[4] == "--on-active=6s" and argv[5] == "--timer-property=AccuracySec=1s"
    assert argv[6:] == ["/usr/bin/python3", "-I", mr.SELF, "voice"]
    assert not restarts(d)
    code, res = run(["server", "--confirm", "--delay=8"], d2 := Fake())
    sched = [c for c in d2.calls if c[0] == mr.SYSTEMD_RUN][0]
    assert code == 0 and sched[4] == "--on-active=8s" and sched[-2:] == ["server", "--confirm"]


def test_delay_that_cannot_be_scheduled_is_a_failure():
    class NoTimer(Fake):
        def run(self, argv, timeout) -> "tuple[int | None, str]":
            if argv[0] == mr.SYSTEMD_RUN:
                self.calls.append(list(argv))
                return 1, ""
            return super().run(argv, timeout)
    code, res = run(["music", "--delay", "3"], NoTimer())
    assert code == 3 and res["ok"] is False


def test_music_that_was_playing_is_resumed_after_it_reconnects():
    d = Fake(status={"state": "playing", "connected": True, "stalled": False}, connect_after=7.0)
    code, res = run(["music"], d)
    assert code == 0 and res["resumed"] is True
    posts = [c for c in d.http_calls if c[0] == "POST"]
    assert posts == [("POST", "/x/echo/play", {})]
    assert res["message"] == "The music player restarted and the music is playing again."


def test_a_stalled_player_is_resumed_even_though_its_state_is_stopped():
    d = Fake(status={"state": "stopped", "connected": True, "stalled": True})
    code, res = run(["music"], d)
    assert code == 0 and res["resumed"] is True
    assert ("POST", "/x/echo/play", {}) in d.http_calls


@pytest.mark.parametrize("status", [{"state": "paused", "connected": True, "stalled": False},
                                    {"state": "stopped", "connected": False, "stalled": False}, None])
def test_paused_stopped_or_unknown_music_is_not_started(status):
    d = Fake(status=status)
    code, res = run(["music"], d)
    assert code == 0 and "resumed" not in res
    assert not [c for c in d.http_calls if c[0] == "POST"]


def test_resume_gives_up_when_the_player_never_reconnects():
    d = Fake(status={"state": "playing", "connected": False}, connect_after=10_000)
    code, res = run(["music"], d)
    assert code == 0 and res["resumed"] is False
    assert not [c for c in d.http_calls if c[0] == "POST"]
    assert res["message"] == "The music player restarted, but the music did not resume."


def test_every_run_is_logged_to_syslog_with_the_result_line():
    d = Fake()
    code, res = run(["airplay"], d)
    logs = [c for c in d.calls if c[0] == mr.LOGGER]
    assert logs and all(c[1:4] == ["-t", "mira-restart", "--"] for c in logs)
    assert json.loads(logs[-1][-1]) == res


def test_list_prints_the_table():
    out = io.StringIO()
    assert mr.main(["--list"], Fake(), out) == 0
    table = json.loads(out.getvalue())["targets"]
    assert table["music"] == ["soloist.service", "spotify-nowplaying.service"]
    assert table["all"] == ["music", "airplay", "agentos", "wall", "brain", "hermes", "voice"]
    assert set(table) == {"music", "airplay", "wall", "agentos", "brain", "hermes", "voice", "all", "server"}


def test_the_table_is_fixed_and_contains_no_shell_text():
    for target, units in mr.TARGETS.items():
        for owner, unit in units:
            assert owner in (None, "claude", "mira", "agent")
            assert unit.endswith(".service") and all(ch.isalnum() or ch in "-." for ch in unit)
