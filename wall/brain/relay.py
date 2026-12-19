"""Relay a confirmed dictated answer to another Claude session.

`relay(target, text)` runs the configured relay command with one JSON object on stdin. With no configured command it
builds the default: a one-shot headless `claude -p` that uses SendMessage once to hand the line to the relay session.
That session is a local interactive session; headless `-p` addresses local sessions by their LOCAL name (the `name`
field of its ~/.claude/sessions/<pid>.json), so the name is looked up at send time by the relay session's bridge id.
Only the `name` and `bridgeSessionId` fields of those registry files are read, never the .key files beside them.
"""

import glob
import json
import os
import subprocess

from common import DEFAULTS, bin_argv, clean_env, expand_path

VOICE_PREFIX = "Arya (voice, confirmed): "


def resolve_relay_name(bridge_session_id, sessions_dir):
    """The local name of the session whose bridgeSessionId matches, or None."""
    for path in sorted(glob.glob(os.path.join(sessions_dir, "*.json"))):
        try:
            with open(path, "r", encoding="utf-8") as f:
                d = json.load(f)
        except (OSError, ValueError):
            continue
        if isinstance(d, dict) and d.get("bridgeSessionId") == bridge_session_id and d.get("name"):
            return str(d["name"])
    return None


def build_payload(target, text):
    return {
        "bridge_session_id": target.get("bridge_session_id", ""),
        "session_id": target.get("session_id", ""),
        "host": target.get("host", ""),
        "title": target.get("title", ""),
        "text": VOICE_PREFIX + text,
    }


def default_cmd(claude_bin, relay_name, payload):
    line = "RELAY " + json.dumps(payload, ensure_ascii=True, separators=(",", ":"))
    prompt = ("Use SendMessage exactly once to send the following line, verbatim, to the session named %s. "
              "Send nothing else. Then reply with the single word OK, or ERROR and a short reason if the send failed.\n"
              "%s" % (json.dumps(relay_name), line))
    # `=` forms: --tools and --allowedTools take lists and would otherwise swallow the prompt that follows.
    return bin_argv(claude_bin) + ["-p", "--model", "haiku", "--tools=SendMessage", "--allowedTools=SendMessage",
                                   "--strict-mcp-config", "--setting-sources", "", "--no-session-persistence",
                                   "--", prompt]


def relay(target, text, relay_cmd=None, claude_bin=None, bridge_session_id=None, sessions_dir=None, timeout=60.0,
          cwd=None, log=None, propagate_timeout=False):
    """True for handoff; never raises unless propagate_timeout is explicitly enabled."""
    claude_bin = claude_bin or expand_path(DEFAULTS["claude_bin"])
    bridge_session_id = bridge_session_id or DEFAULTS["relay_bridge_session_id"]
    sessions_dir = sessions_dir or expand_path(DEFAULTS["sessions_dir"])
    payload = build_payload(target, text)
    try:
        if relay_cmd:
            argv, stdin = list(relay_cmd), json.dumps(payload).encode("utf-8")
            strict_ok = False
        else:
            name = resolve_relay_name(bridge_session_id, sessions_dir)
            if not name:
                if log:
                    log.write(route="relay_error", error="relay session not found in the registry")
                return False
            argv, stdin, strict_ok = default_cmd(claude_bin, name, payload), None, True
        p = subprocess.run(argv, input=stdin, stdin=None if stdin is not None else subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, env=clean_env(),
                           cwd=cwd or None)
    except subprocess.TimeoutExpired:
        if propagate_timeout:
            raise
        if log:
            log.write(route="relay_error", error="timeout")
        return False
    except Exception as e:
        if log:
            log.write(route="relay_error", error=type(e).__name__)
        return False
    out = p.stdout.decode("utf-8", "replace").strip()
    ok = p.returncode == 0 and (out.upper().startswith("OK") if strict_ok else not out.upper().startswith("ERROR"))
    if not ok and log:
        log.write(route="relay_error", error="rc=%s out=%s" % (p.returncode, out[:60]))
    return ok


def relay_adapter(*, send=None, readback=None, validate_target=None, **relay_options):
    """Register once with ReceiptStore; readback must correlate receipt ID and intent hash.

    Legacy relay has no receiver acknowledgement. Without a readback callback it
    can only report submitted, never delivered. No automatic resend on timeout.
    """
    from receipts import ActionAdapter

    def dispatch(receipt, payload):
        sender = send or relay
        return sender(payload['target'], payload['text'], propagate_timeout=True, **relay_options)

    return ActionAdapter(dispatch, readback or (lambda receipt, payload: None),
                         requires_confirmation=True, validate_target=validate_target)


def relay_with_receipt(store, request_id, target, text, *, task_id=None, target_revision=None,
                       confirmation_id=None, payload_hash=None):
    """Prepare exact target/text; a second call with bound confirmation dispatches once."""
    target_id = target.get('session_id') or target.get('bridge_session_id')
    receipt = store.prepare(request_id, 'session_reply', target_id,
                            {'target': target, 'text': text}, task_id=task_id,
                            target_revision=target_revision)
    if confirmation_id is None:
        return receipt
    store.confirm(receipt['receipt_id'], confirmation_id, payload_hash)
    return store.execute(receipt['receipt_id'])
