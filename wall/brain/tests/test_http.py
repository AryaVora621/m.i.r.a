import json
import subprocess
import sys

import pytest

import brain
from common import ConfigError, DEFAULTS, load_config, validate_bind
from conftest import BRAIN, FAKE, TOKEN


def test_auth_refused_without_or_with_a_wrong_token(rig):
    r = rig()
    assert r.turn("hello", token=None).status == 401
    assert r.turn("hello", token="wrong").status == 401
    assert r.turn("hello", token=TOKEN[:-1]).status == 401
    assert r.get("/health", token=None)[0] == 401
    assert r.get("/health", token="wrong")[0] == 401
    assert r.fake("turn") == []  # no refused request reached a process


def test_health(rig):
    r = rig()
    from conftest import wait_for
    # The version is read on a thread that runs the fake claude (a Python start, slow on the Mac mini): wait for it instead of
    # a fixed sleep, which made this test fail whenever the machine was busy.
    wait_for(lambda: json.loads(r.get("/health")[1])["claude_version"] != "unknown" and json.loads(r.get("/health")[1])["warm"] >= 1, 10.0)
    status, body = r.get("/health")
    h = json.loads(body)
    assert status == 200 and h["ok"] is True and h["model"] == "haiku"
    assert h["claude_version"] == "9.9.9" and h["warm"] >= 1


def test_bad_requests_and_unknown_routes(rig):
    r = rig()
    c = r.conn()
    c.request("POST", "/v1/turn", "not json", {"Authorization": "Bearer " + TOKEN})
    assert c.getresponse().status == 400
    c = r.conn()
    c.request("POST", "/v1/turn", json.dumps({"text": "  "}), {"Authorization": "Bearer " + TOKEN})
    assert c.getresponse().status == 400
    assert r.get("/nope")[0] == 404


def test_token_rotation_needs_no_restart(rig):
    import os
    r = rig()
    assert r.turn("x").status == 200
    open(r.token_file, "w").write("new-token\n")
    os.utime(r.token_file, (1, 1))  # make the change visible even inside one mtime tick
    assert r.turn("x").status == 401 and r.turn("x", token="new-token").status == 200


@pytest.mark.parametrize("addr", ["0.0.0.0", "", "::", "*", "192.168.1.50", "10.0.0.2", "8.8.8.8", "mira.local"])
def test_bind_refuses_wildcards_and_lan_addresses(addr):
    with pytest.raises(ConfigError):
        validate_bind(addr)


@pytest.mark.parametrize("addr", ["127.0.0.1", "127.0.0.2", "::1", "100.77.98.89"])
def test_bind_allows_loopback_and_tailscale(addr):
    assert validate_bind(addr) == addr


def test_default_bind_is_loopback_plus_tailscale():
    assert load_config(None)["bind"] == ["127.0.0.1", "100.77.98.89"] and load_config(None)["port"] == 8771


def test_serve_refuses_a_wildcard_bind(tmp_path):
    cfg = tmp_path / "bad.json"
    cfg.write_text(json.dumps({"bind": ["0.0.0.0"], "port": 0}))
    p = subprocess.run([sys.executable, brain.__file__, "serve", "--config", str(cfg)], capture_output=True, text=True,
                       timeout=20)
    assert p.returncode == 2 and "refusing to bind" in p.stderr


def test_config_rejects_unknown_keys(tmp_path):
    cfg = tmp_path / "c.json"
    cfg.write_text(json.dumps({"portt": 1}))
    with pytest.raises(ConfigError):
        load_config(str(cfg))


def test_init_makes_a_private_token_and_prints_only_the_path(tmp_path):
    path = tmp_path / "cfg" / "token"
    p = subprocess.run([sys.executable, brain.__file__, "init", "--token-file", str(path)], capture_output=True,
                       text=True, timeout=20)
    assert p.returncode == 0 and p.stdout.strip() == str(path)
    secret = path.read_text().strip()
    assert len(secret) >= 64 and secret not in p.stdout and secret not in p.stderr
    assert oct(path.stat().st_mode & 0o777) == "0o600"
    p2 = subprocess.run([sys.executable, brain.__file__, "init", "--token-file", str(path)], capture_output=True,
                        text=True, timeout=20)
    assert path.read_text().strip() == secret  # never overwritten


def test_selftest_prints_ok():
    p = subprocess.run([sys.executable, brain.__file__, "selftest"], capture_output=True, text=True, timeout=60)
    assert p.returncode == 0 and p.stdout.startswith("SELFTEST OK")


def test_ask_client_prints_deltas_and_timings(rig, tmp_path):
    r = rig()
    cfgfile = tmp_path / "ask.json"
    cfgfile.write_text(json.dumps({"token_file": r.token_file, "port": r.port}))
    p = subprocess.run([sys.executable, brain.__file__, "ask", "hello there", "--config", str(cfgfile)],
                       capture_output=True, text=True, timeout=30)
    assert p.returncode == 0, p.stderr
    assert "[meta" in p.stdout and "[delta" in p.stdout and "[done" in p.stdout and "first_delta_ms=" in p.stdout
