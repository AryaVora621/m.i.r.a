"""Shared helpers for mira-brain: config, secrets, the clean child environment, bind rules and the JSON log.

Stdlib only; must run on Python 3.9 and newer.
"""

import ipaddress
import json
import os
import threading
import time

BRAIN_DIR = os.path.dirname(os.path.abspath(__file__))

DEFAULTS = {
    "bind": ["127.0.0.1", "100.77.98.89"],
    "port": 8771,
    "token_file": "~/.config/mira-brain/token",
    "claude_bin": "~/.local/share/claude-remote/claude",
    "model": "haiku",
    # `claude --effort`: haiku thinks before most non-trivial answers by default (3.5 to 5 s to the first word, measured
    # 2026-11-15 over 10 turns); "low" made the median 1.2 to 1.4 s with the same answers. "" leaves the CLI default.
    "effort": "low",
    "prompt_file": "prompt.md",
    "persona_file": "../MIRA_WALL_IDENTITY.md",
    "state_dir": "~/.local/state/mira-brain/cwd",
    "agentos_url": "https://os.arya-vora.org",
    "briefs_token_file": "~/.config/mira-brain/briefs.token",
    "briefs_cache_s": 10.0,
    "briefs_timeout_s": 1.5,
    # DAY block: Agent OS's quick route (tailnet callers, bearer token). "" token file or a missing file = no DAY block.
    "quick_token_file": "~/.config/mira-brain/quick.token",
    "quick_cache_s": 60.0,
    "quick_timeout_s": 1.5,
    "quick_retry_s": 15.0,
    # NOTES block: the owner's Obsidian vault clone, searched under Projects/, Tools/ and Memories/ only. "" turns it off.
    "notes_dir": "~/Desktop/Personal Projects/obsidianVault",
    "relay_cmd": None,
    "relay_bridge_session_id": "session_015JGQYbGtGppoiUxnvQSn7E",
    "relay_timeout_s": 60.0,
    "sessions_dir": "~/.claude/sessions",
    "pool_spares": 1,
    "pool_max_bound": 2,
    "warm_after_s": 4.5,
    "recycle_turns": 12,
    "recycle_idle_s": 600.0,
    "spare_max_age_s": 3600.0,
    "turn_timeout_s": 45.0,
    "pending_send_ttl_s": 60.0,
    "conversation_ttl_s": 1800.0,
    "send_ack_text": "",
    "usefulness_config_file": "",
    "camera_token_file": "",
    "agent_view_token_file": "",
    "log_file": "~/Library/Logs/mira-brain/brain.log",
}

PATH_KEYS = ("token_file", "claude_bin", "prompt_file", "persona_file", "state_dir", "briefs_token_file",
             "sessions_dir", "log_file", "quick_token_file")

# Child processes must never inherit an API key or a parent Claude Code's own settings: the warm processes use the
# subscription login, not whatever the launching shell happened to export.
DROP_ENV_PREFIXES = ("ANTHROPIC_", "CLAUDE_CODE_")
DROP_ENV_NAMES = ("CLAUDECODE",)


EFFORTS = ("", "low", "medium", "high", "xhigh", "max")


class ConfigError(Exception):
    pass


def expand_path(p, base=BRAIN_DIR):
    p = os.path.expanduser(str(p))
    return p if os.path.isabs(p) else os.path.normpath(os.path.join(base, p))


def validate_bind(addr):
    """Loopback and the Tailscale range (100.64.0.0/10) only. Never a wildcard, never a LAN address."""
    a = str(addr).strip()
    if a in ("", "0.0.0.0", "::", "*", "localhost6"):
        raise ConfigError("refusing to bind %r: use 127.0.0.1 or the Tailscale address" % a)
    try:
        ip = ipaddress.ip_address(a)
    except ValueError:
        raise ConfigError("bind %r is not an IP address" % a)
    if ip.is_unspecified:
        raise ConfigError("refusing to bind %r: use 127.0.0.1 or the Tailscale address" % a)
    if ip.is_loopback:
        return a
    if ip.version == 4 and ip in ipaddress.ip_network("100.64.0.0/10"):
        return a
    raise ConfigError("refusing to bind %r: only loopback and Tailscale (100.64.0.0/10) are allowed" % a)


def load_config(path=None, overrides=None):
    cfg = dict(DEFAULTS)
    if path:
        try:
            with open(os.path.expanduser(path), "r", encoding="utf-8") as f:
                user = json.load(f)
        except (OSError, ValueError) as e:
            raise ConfigError("cannot read config %s: %s" % (path, e))
        if not isinstance(user, dict):
            raise ConfigError("config must be a JSON object")
        unknown = [k for k in user if k not in DEFAULTS and not k.startswith("_")]
        if unknown:
            raise ConfigError("unknown config keys: %s" % ", ".join(sorted(unknown)))
        cfg.update({k: v for k, v in user.items() if k in DEFAULTS})
    if overrides:
        cfg.update(overrides)
    for k in PATH_KEYS:
        cfg[k] = expand_path(cfg[k])
    for k in ('usefulness_config_file', 'camera_token_file', 'agent_view_token_file'):
        if cfg.get(k):
            cfg[k] = expand_path(cfg[k])
    if isinstance(cfg["bind"], str):
        cfg["bind"] = [cfg["bind"]]
    cfg["bind"] = [validate_bind(a) for a in cfg["bind"]]
    if not cfg["bind"]:
        raise ConfigError("bind must list at least one address")
    if not isinstance(cfg["port"], int) or not 0 <= cfg["port"] <= 65535:
        raise ConfigError("port must be 0..65535")
    if cfg["notes_dir"]:
        cfg["notes_dir"] = expand_path(cfg["notes_dir"])
    if cfg["effort"] not in EFFORTS:
        raise ConfigError("effort must be one of: %s" % ", ".join(repr(e) for e in EFFORTS))
    if cfg["relay_cmd"] is not None and (not isinstance(cfg["relay_cmd"], list) or not cfg["relay_cmd"]):
        raise ConfigError("relay_cmd must be null or a non-empty argv list")
    return cfg


def clean_env(environ=None):
    env = {}
    for k, v in (os.environ if environ is None else environ).items():
        if k.startswith(DROP_ENV_PREFIXES) or k in DROP_ENV_NAMES:
            continue
        env[k] = v
    return env


def bin_argv(claude_bin):
    """argv prefix for the claude binary. A .py file (the test fake) runs under the current interpreter."""
    if str(claude_bin).endswith(".py"):
        import sys
        return [sys.executable, claude_bin]
    return [claude_bin]


def read_secret(path):
    """The first line of a secret file, or '' when it is missing. Never logged."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            return f.readline().strip()
    except OSError:
        return ""


def ensure_private_dir(path):
    os.makedirs(path, mode=0o700, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


class JsonLog:
    """One JSON object per line. Callers pass only route, timings and the first 60 characters of the spoken text."""

    MAX_BYTES = 5 * 1024 * 1024

    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        if path:
            try:
                os.makedirs(os.path.dirname(path), exist_ok=True)
            except OSError:
                self.path = None

    def write(self, **fields):
        if not self.path:
            return
        rec = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
        rec.update(fields)
        line = json.dumps(rec, ensure_ascii=False)
        with self.lock:
            try:
                try:
                    if os.path.getsize(self.path) > self.MAX_BYTES:
                        os.replace(self.path, self.path + ".1")
                except OSError:
                    pass
                with open(self.path, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
            except OSError:
                pass


def local_time_label(now=None):
    return time.strftime("%A, %H:%M", time.localtime(now))
