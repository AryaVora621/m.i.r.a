"""mira-brain on nano (2026-12-14): the deploy config loads, binds loopback only and points every path at nano."""
import os
import re
import sys

BRAIN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BRAIN)

from common import load_config  # noqa: E402

DEPLOY = os.path.join(BRAIN, "deploy")


def test_the_nano_config_loads_and_binds_loopback_only():
    cfg = load_config(os.path.join(DEPLOY, "brain.nano.json"))
    assert cfg["bind"] == ["127.0.0.1"] and cfg["port"] == 8771
    assert cfg["agentos_url"] == "http://127.0.0.1:3456"
    assert cfg["claude_bin"] == "/home/agent/.local/bin/claude" and cfg["effort"] == "low"
    for key in ("token_file", "briefs_token_file", "quick_token_file", "sessions_dir", "state_dir", "log_file"):
        assert cfg[key].startswith(("/home/agent/", "/var/lib/mira-brain", "/var/log/mira-brain")), key
    assert cfg["notes_dir"] == "/srv/vault"
    # the persona is shipped next to the code (/opt/mira-brain/MIRA_WALL_IDENTITY.md), like the repo layout
    assert cfg["persona_file"].endswith("/MIRA_WALL_IDENTITY.md")


def test_the_unit_runs_as_agent_on_loopback_state_and_the_installer_never_prints_tokens():
    unit = open(os.path.join(DEPLOY, "mira-brain.service"), encoding="utf-8").read()
    assert "User=agent" in unit and "--config /home/agent/.config/mira-brain/config.json" in unit
    assert "StateDirectory=mira-brain" in unit and "LogsDirectory=mira-brain" in unit
    script = open(os.path.join(DEPLOY, "install-nano.sh"), encoding="utf-8").read()
    assert not re.search(r"\b(cat|echo|printf)\b[^\n]*token", script)
    for path in ("/home/mira/.config/mira/brain.token", "/opt/agent-os/data/briefs_token.txt",
                 "/opt/agent-os/data/quick_token.txt"):
        assert "-m 0400 -o agent -g agent " + path in script
    for text in (unit, script):
        assert chr(0x2013) not in text and chr(0x2014) not in text
