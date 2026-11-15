import http.client
import http.server
import json
import os
import socket
import sys
import threading
import time

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
BRAIN = os.path.dirname(HERE)
sys.path.insert(0, BRAIN)

from common import JsonLog, load_config  # noqa: E402
from engine import Engine  # noqa: E402
from server import make_servers  # noqa: E402

FAKE = os.path.join(HERE, "fake_claude.py")
TOKEN = "test-token-not-a-secret"


class BriefsServer:
    """A stand-in for Agent OS: serves /api/hooks/sessions/briefs with a settable payload and status."""

    def __init__(self):
        self.payload = {"hosts": []}
        self.status = 200
        self.hits = 0
        self.auth = []
        self.quick = {}  # topic -> payload dict served at /api/hooks/quick/<topic>; a missing topic answers 503
        self.quick_hits = []  # topics asked for, in order
        self.quick_auth = []
        self.quick_delay = 0.0
        outer = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                if self.path.startswith("/api/hooks/quick/"):
                    topic = self.path.rsplit("/", 1)[1]
                    outer.quick_hits.append(topic)
                    outer.quick_auth.append(self.headers.get("Authorization"))
                    time.sleep(outer.quick_delay)
                    code, data = (200, outer.quick[topic]) if topic in outer.quick else (503, {"detail": "no data"})
                    body = json.dumps(data).encode()
                    self.send_response(code)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                outer.hits += 1
                outer.auth.append(self.headers.get("Authorization"))
                body = json.dumps(outer.payload).encode()
                self.send_response(outer.status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = "http://127.0.0.1:%d" % self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()


def brief(sid="sess-1", title="Build the thing", project="widget", status="working", pq=None, **kw):
    b = {"session_id": sid, "bridge_session_id": "session_bridge_" + sid, "title": title, "project": project,
         "cwd": "/x", "status": status, "last_user": "please build", "last_assistant": "I compiled the parts.",
         "pending_question": pq, "last_event_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 300))}
    b.update(kw)
    return b


def payload(*briefs, host="mini", stale=False):
    return {"hosts": [{"host": host, "label": "Mac mini", "updated_at": "2026-11-14T10:00:00Z", "stale": stale,
                       "briefs": list(briefs)}]}


class Turn:
    def __init__(self, events, status=200):
        self.events, self.status = events, status

    @property
    def names(self):
        return [e for e, _, _ in self.events]

    def data(self, name):
        return [d for e, d, _ in self.events if e == name]

    @property
    def deltas(self):
        return [d["text"] for d in self.data("delta")]

    @property
    def done(self):
        d = self.data("done")
        return d[0] if d else None

    @property
    def conversation(self):
        return self.data("meta")[0]["conversation"]


def read_sse(resp, until_delta=None):
    events, event, t0 = [], None, time.monotonic()
    while True:
        line = resp.readline()
        if not line:
            break
        line = line.decode("utf-8").rstrip("\r\n")
        if line.startswith("event:"):
            event = line[6:].strip()
        elif line.startswith("data:") and event:
            events.append((event, json.loads(line[5:].strip()), time.monotonic() - t0))
            if event in ("done", "escalate", "error"):
                break
            if until_delta and event == "delta" and sum(1 for e in events if e[0] == "delta") >= until_delta:
                break
    return events


class Rig:
    def __init__(self, tmp_path, monkeypatch, **over):
        self.tmp = tmp_path
        self.token_file = str(tmp_path / "token")
        open(self.token_file, "w").write(TOKEN + "\n")
        self.briefs_token_file = str(tmp_path / "briefs.token")
        open(self.briefs_token_file, "w").write("briefs-token-xyz\n")
        self.fake_log = str(tmp_path / "fake.jsonl")
        monkeypatch.setenv("MIRA_FAKE_LOG", self.fake_log)
        self.relay_in = str(tmp_path / "relay_in.json")
        relay_script = tmp_path / "relay_cmd.py"
        relay_script.write_text(
            "import os, sys\n"
            "open(%r, 'w').write(sys.stdin.read())\n"
            "print('ERROR nope' if os.environ.get('MIRA_TEST_RELAY_FAIL') else 'OK')\n" % self.relay_in)
        self.quick_token_file = str(tmp_path / "quick.token")
        open(self.quick_token_file, "w").write("quick-token-xyz\n")
        self.briefs = BriefsServer()
        self.briefs.payload = payload(brief())
        cfg_over = {
            "bind": ["127.0.0.1"], "port": 0, "token_file": self.token_file, "claude_bin": FAKE,
            "state_dir": str(tmp_path / "cwd"), "log_file": str(tmp_path / "brain.log"),
            "agentos_url": self.briefs.url, "briefs_token_file": self.briefs_token_file,
            "quick_token_file": self.quick_token_file, "notes_dir": "", "quick_retry_s": 0.0,
            "relay_cmd": [sys.executable, str(relay_script)], "warm_after_s": 0.0, "pool_spares": 1,
            "turn_timeout_s": 10.0}
        cfg_over.update(over)
        self.cfg = load_config(None, cfg_over)
        self.engine = Engine(self.cfg, JsonLog(self.cfg["log_file"]))
        self.servers = make_servers(self.cfg, self.engine)
        self.engine.start()
        self.port = self.servers[0].server_address[1]

    @property
    def pool(self):
        return self.engine.pool

    def conn(self):
        return http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)

    def turn(self, text, conversation=None, token=TOKEN, until_delta=None, close=True):
        c = self.conn()
        headers = {"Content-Type": "application/json"}
        if token is not None:
            headers["Authorization"] = "Bearer " + token
        c.request("POST", "/v1/turn", json.dumps({"text": text, "conversation": conversation, "source": "voice"}), headers)
        r = c.getresponse()
        if r.status != 200:
            r.read()
            c.close()
            return Turn([], r.status)
        events = read_sse(r, until_delta)
        if close:
            c.close()
            return Turn(events)
        t = Turn(events)
        t.conn = c
        return t

    def get(self, path, token=TOKEN):
        c = self.conn()
        c.request("GET", path, headers={"Authorization": "Bearer " + token} if token else {})
        r = c.getresponse()
        body = r.read()
        c.close()
        return r.status, body

    def fake(self, event=None):
        if not os.path.exists(self.fake_log):
            return []
        recs = [json.loads(l) for l in open(self.fake_log) if l.strip()]
        return [r for r in recs if event is None or r["event"] == event]

    def log_lines(self):
        p = self.cfg["log_file"]
        return [json.loads(l) for l in open(p)] if os.path.exists(p) else []

    def close(self):
        for s in self.servers:
            s.shutdown()
            s.server_close()
        self.engine.stop()
        self.briefs.close()


def wait_for(cond, timeout=5.0, step=0.05):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(step)
    return cond()


def pid_dead(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    # A killed child that nobody has waited on yet is a zombie: still signalable. Reaping happens in Proc.kill().
    return False


@pytest.fixture
def rig(tmp_path, monkeypatch):
    made = []

    def make(**over):
        r = Rig(tmp_path, monkeypatch, **over)
        made.append(r)
        return r

    yield make
    for r in made:
        r.close()
