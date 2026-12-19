"""nano runs the listener and the speech server on one host as user mira (2026-12-14): the manifest's "kind" field, the
speech server's systemd drop-in, the second CLI command (mira-speech) and the restart and deploy paths for Linux."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

WALL = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(WALL))

from mirakit import cli as CLI  # noqa: E402
from mirakit import deploy as D  # noqa: E402
from mirakit import unitgen as U  # noqa: E402

from test_kit_deploy import FakeRemote, GitStub, repo_tree as base_repo_tree  # noqa: E402
from test_kit_unitgen import QuietRunner  # noqa: E402

def repo_tree():
    return {**base_repo_tree(), "wall/speech_plugins/tts_streaming.py": b"streaming = 1\n"}


NANO_TREE = {
    "wall/deploy/nano/mira-speech": (WALL / "deploy" / "nano" / "mira-speech").read_bytes(),
    "wall/deploy/mira-speech.dropin.tmpl": (WALL / "deploy" / "mira-speech.dropin.tmpl").read_bytes(),
}

GOLDEN_SPEECH_DROPIN = """# Rendered by `mira-speech unit apply` from the core.unit_* knobs in speech.json (nano). Do not edit by hand:
# change a value with `mira-speech set core.unit_nice=5` and render again.
[Service]
Nice=5
Restart=always
RestartSec=15
"""


# ---------------------------------------------------------------- manifest
def test_nano_entries_reuse_the_two_flows_on_one_host():
    m = D.load_manifest(WALL)
    assert D.machine_kind("pi", m["pi"]) == "listener" and D.machine_kind("speech", m["speech"]) == "speech"
    assert D.machine_kind("nano", m["nano"]) == "listener" and D.machine_kind("speech_nano", m["speech_nano"]) == "speech"
    # Keep the Pi rollback file list intact; nano additionally carries usefulness dependencies.
    assert m["nano"]["files"] == m["pi"]["files"] + [
        "speech/providers", "speech_plugins/tts_streaming.py",
        {"src": "../shared/usefulness", "dst": "shared/usefulness"},
    ]
    assert m["nano"]["root"] == m["pi"]["root"]
    assert m["nano"]["ssh"] == "mira" and m["nano"]["unit"] == "mira-listen"
    sp = m["speech_nano"]
    assert sp["ssh"] == "mira" and sp["root"] == "/home/mira/mira-speech" and sp["unit"] == "mira-speech"
    # its own config folder: the speech crash counter must not share state/starts with the listener's
    assert sp["config_dir"] != m["nano"]["config_dir"]
    # the listener owns ~/.local/bin/mira on this host; the speech CLI gets a second name
    assert sp["command"]["link"] != m["nano"]["command"]["link"]
    for _, dst in D.manifest_entries(sp):
        assert not dst.startswith("..")
    files = D.collect_from_tree(WALL, D.manifest_entries(sp))
    assert "bin/mira-speech" in files and "deploy/mira-speech.dropin.tmpl" in files and "server.py" in files


def test_an_unknown_kind_is_refused():
    with pytest.raises(D.DeployError):
        D.machine_kind("x", {"kind": "printer"})


# ---------------------------------------------------------------- speech on nano: deploy
@pytest.fixture
def nano(tmp_path):
    wall = tmp_path / "repo" / "wall"
    tree = dict(repo_tree(), **NANO_TREE)
    for name, data in tree.items():
        path = tmp_path / "repo" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    manifest = D.load_manifest(WALL)
    manifest["speech_nano"].update(root=str(tmp_path / "nano" / "mira-speech"), config_dir=str(tmp_path / "nano" / "cfg"))
    manifest["nano"].update(root=str(tmp_path / "nano" / "mira-listen"), config_dir=str(tmp_path / "nano" / "lcfg"))
    (wall / "deploy" / "manifest.json").write_text(json.dumps(manifest))
    home = tmp_path / "home"
    home.mkdir()
    out: list[str] = []
    dep = D.Deployer("speech_nano", wall, FakeRemote(home=home), local=GitStub(tree), out=out.append,
                     now=lambda: 1_700_000_000.0)
    return tmp_path, dep, out, home


def test_speech_nano_deploy_copies_flat_links_mira_speech_and_hints_systemd(nano):
    tmp_path, dep, out, home = nano
    assert dep.kind == "speech"
    dep.deploy_speech()
    root = tmp_path / "nano" / "mira-speech"
    assert (root / "server.py").read_bytes() == b"server v2\n"
    assert os.access(root / "bin" / "mira-speech", os.X_OK)
    assert (root / "deploy" / "mira-speech.dropin.tmpl").exists()
    link = home / ".local" / "bin" / "mira-speech"
    assert os.readlink(link) == str(root / "bin" / "mira-speech")
    assert not (home / ".local" / "bin" / "mira").exists()           # the listener's command is not touched
    text = "\n".join(out)
    assert "systemctl --user restart mira-speech" in text and "launchctl" not in text
    assert dep.runner.service_calls == []                             # copying never restarts


def test_the_mini_keeps_its_launchctl_hint():
    dep = D.Deployer("speech", WALL, D.Runner(None, dry_run=True), out=lambda s: None)
    assert "launchctl kickstart -k gui/501/org.aryavora.mira-speech" in dep.kickstart_hint()


# ---------------------------------------------------------------- the mira-speech command
def test_mira_speech_wrapper_runs_the_cli_as_the_speech_machine_with_its_own_config(tmp_path):
    root = tmp_path / "mira-speech"
    (root / "bin").mkdir(parents=True)
    (root / "venv" / "bin").mkdir(parents=True)
    wrapper = root / "bin" / "mira-speech"
    wrapper.write_bytes((WALL / "deploy" / "nano" / "mira-speech").read_bytes())
    wrapper.chmod(0o755)
    (root / "bin" / "mira").write_bytes((WALL / "bin" / "mira").read_bytes())
    (root / "bin" / "mira").chmod(0o755)
    fake_py = root / "venv" / "bin" / "python"
    fake_py.write_text('#!/bin/sh\necho "machine=$MIRA_MACHINE config=$MIRA_CONFIG path=$PYTHONPATH args=$*"\n')
    fake_py.chmod(0o755)
    # a listener install of the same user must not win
    listener = tmp_path / "home" / "mira-listen" / "venv" / "bin"
    listener.mkdir(parents=True)
    (listener / "python").write_text("#!/bin/sh\necho WRONG\n")
    (listener / "python").chmod(0o755)
    link = tmp_path / "home" / ".local" / "bin" / "mira-speech"
    link.parent.mkdir(parents=True)
    link.symlink_to(wrapper)
    env = {"HOME": str(tmp_path / "home"), "PATH": os.environ.get("PATH", "/usr/bin:/bin")}
    res = subprocess.run([str(link), "status", "--offline"], capture_output=True, text=True, env=env, timeout=20)
    assert res.returncode == 0, res.stderr
    assert "WRONG" not in res.stdout
    assert "machine=speech" in res.stdout
    assert f"config={tmp_path}/home/.config/mira-speech/speech.json" in res.stdout
    assert f"path={root}" in res.stdout and "args=-B -m mirakit.cli status --offline" in res.stdout


# ---------------------------------------------------------------- unitgen: speech under systemd
def test_speech_dropin_golden_and_keep_alive_off():
    assert U.render_speech_dropin(dict(U.SPEECH_DEFAULTS)) == GOLDEN_SPEECH_DROPIN
    text = U.render_speech_dropin({"unit_nice": 9, "unit_throttle_s": 30, "unit_keep_alive": False})
    assert "Nice=9\n" in text and "Restart=no\n" in text and "RestartSec=30\n" in text


def test_speech_on_linux_renders_the_systemd_dropin_not_a_plist(tmp_path):
    dest, data = U.render("speech", dict(U.SPEECH_DEFAULTS), tmp_path, platform="linux")
    assert dest == tmp_path / ".config/systemd/user/mira-speech.service.d/mira.conf"
    assert data.decode() == GOLDEN_SPEECH_DROPIN
    dest_mac, _ = U.render("speech", dict(U.SPEECH_DEFAULTS), tmp_path, platform="darwin")
    assert dest_mac.name == "org.aryavora.mira-speech.plist"


def test_speech_apply_on_linux_reloads_and_never_restarts(tmp_path):
    runner = QuietRunner()
    done = U.apply("speech", dict(U.SPEECH_DEFAULTS, unit_nice=7), tmp_path, runner, platform="linux")
    dest = tmp_path / ".config/systemd/user/mira-speech.service.d/mira.conf"
    assert "Nice=7\n" in dest.read_text()
    flat = " ".join(" ".join(c) for c in runner.calls)
    assert "daemon-reload" in flat and "restart" not in flat.replace("daemon-reload", "")
    assert any("systemctl --user restart mira-speech" in line for line in done)
    assert U.check("speech", dict(U.SPEECH_DEFAULTS, unit_nice=7), tmp_path, platform="linux")[0]
    assert not list(dest.parent.glob("*.tmp"))


# ---------------------------------------------------------------- cli: restart and deploy targets
def test_service_unit_names_the_systemd_unit_off_macos():
    assert CLI.service_unit("speech", "linux") == "mira-speech"
    assert CLI.service_unit("speech", "darwin") == "org.aryavora.mira-speech"
    assert CLI.service_unit("listener", "linux") == "mira-listen"


def test_speech_restart_on_linux_uses_systemctl(tmp_path, monkeypatch):
    monkeypatch.setattr(CLI.sys, "platform", "linux")
    rec = []

    def factory(**kw):
        r = QuietRunner()
        rec.append(r)
        return r
    cfg = tmp_path / ".config" / "mira-speech" / "speech.json"
    cfg.parent.mkdir(parents=True)
    cfg.write_text(json.dumps({"format": 1, "machine": "speech", "revision": 1, "core": {}, "plugins": {}}))
    out = []
    code = CLI.main(["restart", "--offline"], env={"HOME": str(tmp_path), "MIRA_MACHINE": "speech",
                                                   "MIRA_CONFIG": str(cfg)},
                    home=tmp_path, out=out.append, err=out.append, root=WALL, runner_factory=factory)
    assert code == 0, out
    flat = " ".join(" ".join(c) for r in rec for c in r.calls)
    assert "systemctl --user restart" in flat and "mira-speech" in flat and "launchctl" not in flat
    assert "restarted mira-speech" in "\n".join(out)


def test_deploy_accepts_the_nano_targets_and_a_per_target_ssh_override(tmp_path):
    wall = tmp_path / "repo" / "wall"
    tree = dict(repo_tree(), **NANO_TREE)
    for name, data in tree.items():
        path = tmp_path / "repo" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    (wall / "deploy" / "manifest.json").write_text((WALL / "deploy" / "manifest.json").read_text())
    targets = []
    remote = FakeRemote()
    remote.dry_run = True

    def factory(**kw):
        targets.append(kw.get("target"))
        return remote
    out, err = [], []

    def call(*argv, env=None):
        out.clear(), err.clear()
        base = {"HOME": str(tmp_path), "MIRA_MACHINE": "listener"}
        base.update(env or {})
        code = CLI.main(list(argv), env=base, home=tmp_path, out=out.append, err=err.append, root=wall,
                        runner_factory=factory, local_runner=GitStub(tree))
        return code, "\n".join(out)

    code, text = call("deploy", "speech_nano", "--dry-run")
    assert code == 0, err
    assert "systemctl --user restart mira-speech" in text and "launchctl" not in text
    assert targets[-1] == "mira"
    code, text = call("deploy", "nano", "--dry-run")
    assert code == 0 and "ln -sfn" in text and "systemctl" in text and targets[-1] == "mira"
    code, _ = call("deploy", "speech_nano", "--dry-run", env={"MIRA_DEPLOY_SPEECH_NANO_SSH": "mira@100.92.108.4"})
    assert code == 0 and targets[-1] == "mira@100.92.108.4"
    assert remote.service_calls == []


# ---------------------------------------------------------------- activation watches the journal nano really has
def test_activation_reads_the_system_journal_too_when_there_is_no_user_journal(tmp_path):
    """nano's journald is volatile: `journalctl --user` prints nothing, the startup line is only in the system journal
    under _SYSTEMD_USER_UNIT and the user's uid. Activation must see it there and not flip back."""
    wall = tmp_path / "repo" / "wall"
    for name, data in repo_tree().items():
        path = tmp_path / "repo" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    manifest = D.load_manifest(WALL)
    manifest["nano"].update(root=str(tmp_path / "nano" / "mira-listen"), config_dir=str(tmp_path / "nano" / "cfg"),
                            wait_s=3)
    (wall / "deploy" / "manifest.json").write_text(json.dumps(manifest))

    class VolatileJournal(FakeRemote):
        def __init__(self, home):
            super().__init__(True, home=home)
            self.journal_scripts = []

        def _exec(self, argv, input, timeout):
            text = " ".join(argv)
            if argv[0] == "sh" and "journalctl" in text:
                self.journal_scripts.append(argv[2])
                # only the system journal query (by _SYSTEMD_USER_UNIT) finds the line
                found = "_SYSTEMD_USER_UNIT=mira-listen.service" in argv[2] and '_UID="$(id -u)"' in argv[2]
                return D.Result(0, b"12:00:00 mira-listen up (mic), kws threshold 0.05\n" if found else b"")
            return super()._exec(argv, input, timeout)

    home = tmp_path / "home"
    home.mkdir()
    remote = VolatileJournal(home)
    fake_py = tmp_path / "fakepy"
    fake_py.write_text("#!/bin/sh\nexit 0\n")
    fake_py.chmod(0o755)
    clock = {"t": 1_700_000_000.0}
    out = []
    dep = D.Deployer("nano", wall, remote, local=GitStub(repo_tree()), out=out.append,
                     sleep=lambda s: clock.__setitem__("t", clock["t"] + s), now=lambda: clock["t"],
                     python_for_check=str(fake_py))
    name = dep.stage_pi()
    dep.activate_pi(name)
    assert any("startup line seen" in line for line in out), out
    assert remote.journal_scripts and "journalctl --user -u mira-listen" in remote.journal_scripts[0]
