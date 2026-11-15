#!/usr/bin/env python3
"""mira-brain: warm Claude Code processes behind a tiny HTTP API for Mira's voice turns (see README.md).

  brain.py init                    make the bearer token file if missing (prints only its path)
  brain.py serve --config FILE     run the service
  brain.py selftest                start the pool with the fake claude and run one turn end to end
  brain.py ask "text"              debug client: prints the deltas and the done line with timings

Stdlib only; runs on Python 3.9 and newer.
"""

import argparse
import json
import os
import secrets
import signal
import socket
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import common  # noqa: E402
from common import ConfigError, JsonLog, ensure_private_dir, expand_path, load_config, read_secret  # noqa: E402


def cmd_init(args):
    path = expand_path(args.token_file or common.DEFAULTS["token_file"])
    if not os.path.exists(path):
        ensure_private_dir(os.path.dirname(path))
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(secrets.token_urlsafe(48) + "\n")
    else:
        os.chmod(path, 0o600)
    print(path)
    return 0


def build_engine(cfg):
    from engine import Engine
    log = JsonLog(cfg["log_file"])
    ensure_private_dir(cfg["state_dir"])
    return Engine(cfg, log), log


def cmd_serve(args):
    from server import make_servers
    cfg = load_config(args.config)
    if not read_secret(cfg["token_file"]):
        print("no token at %s: run `brain.py init` first" % cfg["token_file"], file=sys.stderr)
        return 2
    if not os.path.exists(cfg["claude_bin"]):
        print("claude binary not found: %s" % cfg["claude_bin"], file=sys.stderr)
        return 2
    engine, log = build_engine(cfg)
    servers = make_servers(cfg, engine)
    engine.start()
    log.write(route="start", bind=cfg["bind"], port=cfg["port"], model=cfg["model"])
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    stop.wait()
    log.write(route="stop")
    for s in servers:
        threading.Thread(target=s.shutdown, daemon=True).start()
    engine.stop()
    return 0


def sse_events(resp):
    """(event, data dict, seconds since the call started reading) from a text/event-stream response."""
    event, t0 = None, time.monotonic()
    for raw in resp:
        line = raw.decode("utf-8", "replace").rstrip("\r\n")
        if line.startswith("event:"):
            event = line[6:].strip()
        elif line.startswith("data:") and event:
            try:
                data = json.loads(line[5:].strip())
            except ValueError:
                continue
            yield event, data, time.monotonic() - t0
            if event in ("done", "escalate", "error"):
                return


def post_turn(url, token, text, conversation=None, timeout=60):
    req = urllib.request.Request(url.rstrip("/") + "/v1/turn", method="POST",
                                 data=json.dumps({"text": text, "conversation": conversation, "source": "voice"}).encode(),
                                 headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
    return urllib.request.urlopen(req, timeout=timeout)


def cmd_ask(args):
    cfg = load_config(args.config)
    token = read_secret(cfg["token_file"])
    if not token:
        print("no token at %s" % cfg["token_file"], file=sys.stderr)
        return 2
    url = args.url or "http://127.0.0.1:%d" % cfg["port"]
    t0 = time.monotonic()
    try:
        resp = post_turn(url, token, args.text, args.conversation)
    except urllib.error.HTTPError as e:
        print("HTTP %d" % e.code, file=sys.stderr)
        return 1
    except OSError as e:
        print("cannot reach %s: %s" % (url, e), file=sys.stderr)
        return 1
    first = None
    last = None
    for event, data, _ in sse_events(resp):
        now = round((time.monotonic() - t0) * 1000)
        if event == "meta":
            print("[meta %dms] conversation=%s" % (now, data.get("conversation")))
        elif event == "delta":
            first = now if first is None else first
            print("[delta %dms] %s" % (now, data.get("text")))
        else:
            last = (event, data)
            print("[%s %dms] %s" % (event, now, json.dumps(data, ensure_ascii=False)))
    print("client: first_delta_ms=%s total_ms=%d" % (first, round((time.monotonic() - t0) * 1000)))
    return 0 if last and last[0] != "error" else 1


def cmd_selftest(args):
    from server import make_servers
    here = os.path.dirname(os.path.abspath(__file__))
    fake = os.path.join(here, "tests", "fake_claude.py")
    with tempfile.TemporaryDirectory(prefix="mira-brain-selftest-") as tmp:
        token_file = os.path.join(tmp, "token")
        with open(token_file, "w") as f:
            f.write("selftest-token\n")
        os.chmod(token_file, 0o600)
        cfg = load_config(None, {
            "bind": ["127.0.0.1"], "port": 0, "token_file": token_file, "claude_bin": fake,
            "state_dir": os.path.join(tmp, "cwd"), "log_file": os.path.join(tmp, "brain.log"),
            "agentos_url": "", "notes_dir": "", "warm_after_s": 0.0})
        engine, _ = build_engine(cfg)
        servers = make_servers(cfg, engine)
        engine.start()
        problems = []
        try:
            port = servers[0].server_address[1]
            url = "http://127.0.0.1:%d" % port
            t0 = time.monotonic()
            resp = post_turn(url, "selftest-token", "what time is it", None, timeout=15)
            evs = [(e, d) for e, d, _ in sse_events(resp)]
            names = [e for e, _ in evs]
            if names[:1] != ["meta"] or names[-1:] != ["done"] or "delta" not in names:
                problems.append("event order %s" % names)
            done = dict(evs[-1][1]) if evs else {}
            if done.get("text") != "Echo: what time is it":
                problems.append("done text %r" % done.get("text"))
            resp2 = post_turn(url, "selftest-token", "hermes please", None, timeout=15)
            names2 = [e for e, _, _ in sse_events(resp2)]
            if names2 != ["meta", "escalate"]:
                problems.append("escalate order %s" % names2)
            try:
                post_turn(url, "wrong", "x", None, timeout=5)
                problems.append("bad token was accepted")
            except urllib.error.HTTPError as e:
                if e.code != 401:
                    problems.append("bad token gave %d" % e.code)
            ms = int((time.monotonic() - t0) * 1000)
        except Exception as e:
            problems.append("%s: %s" % (type(e).__name__, e))
            ms = 0
        finally:
            for s in servers:
                s.shutdown()
            engine.stop()
    if problems:
        print("SELFTEST FAILED: " + "; ".join(problems))
        return 1
    print("SELFTEST OK: meta, delta, done, escalate and auth verified in %d ms with the fake claude" % ms)
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(prog="brain.py", description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("init", help="create the bearer token file if missing")
    p.add_argument("--token-file")
    p.set_defaults(fn=cmd_init)
    p = sub.add_parser("serve", help="run the service")
    p.add_argument("--config", required=True)
    p.set_defaults(fn=cmd_serve)
    p = sub.add_parser("selftest", help="end-to-end check with the fake claude")
    p.set_defaults(fn=cmd_selftest)
    p = sub.add_parser("ask", help="debug client")
    p.add_argument("text")
    p.add_argument("--config")
    p.add_argument("--url")
    p.add_argument("--conversation")
    p.set_defaults(fn=cmd_ask)
    args = ap.parse_args(argv)
    try:
        return args.fn(args)
    except ConfigError as e:
        print("config error: %s" % e, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
