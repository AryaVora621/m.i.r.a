#!/usr/bin/env python3
"""A fake `claude` for mira-brain's tests and selftest. Speaks the stream-json protocol the real CLI speaks.

Behaviour is chosen by the text after "ARYA SAID:" in the user line:
  crash            exit at once, no output
  crashmid         send one delta, then exit
  hermes           reply [[HERMES]]
  tell ...         reply a sentence, then a [[SEND s1|run the tests]] line split over several deltas
  slow             ten deltas, 0.25 s apart
  dash             reply with em and en dashes, markdown stars and a stray marker
  noresult         deltas but never a result line (hangs)
  anything else    "Echo: <text>"
Environment: MIRA_FAKE_LOG (file; JSON lines for every start and every turn), MIRA_FAKE_START_DELAY (seconds slept
before reading stdin, like the real CLI's startup). With `-p <prompt>` and no stream-json input it acts as the
one-shot relay: prints OK, or ERROR when the prompt contains FAILRELAY.
"""
import json
import os
import sys
import time


def log(rec):
    path = os.environ.get("MIRA_FAKE_LOG")
    if path:
        with open(path, "a") as f:
            f.write(json.dumps(rec) + "\n")


def out(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def delta(text):
    out({"type": "stream_event", "event": {"type": "content_block_delta", "index": 0,
                                           "delta": {"type": "text_delta", "text": text}}})


def main():
    argv = sys.argv[1:]
    if argv == ["--version"]:
        print("9.9.9 (Fake Claude)")
        return
    if "--input-format" not in argv:
        prompt = argv[-1] if argv else ""
        log({"event": "oneshot", "argv": argv, "pid": os.getpid()})
        print("ERROR fake failure" if "FAILRELAY" in prompt else "OK")
        return
    log({"event": "start", "pid": os.getpid(), "argv": argv, "cwd": os.getcwd(),
         "cwd_files": sorted(os.listdir(os.getcwd())),
         "env_bad": sorted(k for k in os.environ if k.startswith(("ANTHROPIC_", "CLAUDE_CODE_")) or k == "CLAUDECODE")})
    time.sleep(float(os.environ.get("MIRA_FAKE_START_DELAY", "0")))
    n = 0
    for line in sys.stdin:
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        content = (msg.get("message") or {}).get("content") or ""
        said = content.split("ARYA SAID:", 1)[-1].strip()
        n += 1
        log({"event": "turn", "pid": os.getpid(), "n": n, "content": content})
        out({"type": "system", "subtype": "init", "session_id": "fake"})
        if said.startswith("crash") and not said.startswith("crashmid"):
            os._exit(3)
        reply = []
        if said.startswith("crashmid"):
            delta("Partial ")
            os._exit(3)
        elif said.startswith("hermes"):
            for p in ("[[", "HERMES", "]]"):
                delta(p)
        elif said.startswith("tell"):
            for p in ("I will send that to the build session. ", "Say send to confirm.\n", "[[SEND ", "s1|run the ",
                      "tests]]"):
                delta(p)
        elif said.startswith("slow"):
            for i in range(10):
                delta("piece%d " % i)
                time.sleep(0.25)
        elif said.startswith("dash"):
            for p in ("wait — what", "–is *this*", " [[odd]] and [[", "HERMES]] ok"):
                delta(p)
        elif said.startswith("noresult"):
            delta("hello ")
            time.sleep(60)
        elif said.startswith("nostream"):
            out({"type": "assistant", "message": {"content": [{"type": "text", "text": "Whole message."}]}})
            out({"type": "result", "subtype": "success", "is_error": False, "result": "Whole message.", "usage": {}})
            continue
        elif said.startswith("apierror"):
            out({"type": "result", "subtype": "error_during_execution", "is_error": True, "result": "API Error: boom"})
            continue
        else:
            delta("Echo: ")
            delta(said)
        out({"type": "assistant", "message": {"content": [{"type": "text", "text": "x"}]}})
        out({"type": "result", "subtype": "success", "is_error": False, "result": "x",
             "usage": {"input_tokens": 2, "cache_read_input_tokens": 700, "cache_creation_input_tokens": 0}})


if __name__ == "__main__":
    main()
