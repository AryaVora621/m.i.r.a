"""The warm process pool.

Each process is one `claude -p --input-format stream-json` that has been started and is waiting for its first user
line (the CLI prints nothing until then, so "warm" means alive for `warm_after_s`, about the 4 s the CLI needs to start).
A conversation is bound to one process; a new conversation takes the already-warm spare, so it never waits for a cold
start, and a replacement spare is started at once.
"""

import itertools
import json
import os
import queue
import subprocess
import threading
import time

from common import bin_argv, clean_env, ensure_private_dir


class PoolBusy(Exception):
    pass


class Proc:
    """One child. `events` receives parsed stdout JSON objects, then None when the child's stdout closes."""

    _ids = itertools.count(1)

    def __init__(self, argv, env, cwd, warm_after_s):
        self.id = next(Proc._ids)
        self.argv, self.env, self.cwd, self.warm_after_s = argv, env, cwd, warm_after_s
        self.events = queue.Queue()
        self.popen = None
        self.started = time.monotonic()
        self.last_used = self.started
        self.turns = 0
        self.busy = False
        self.conversation = None
        self.dead = False
        self.stderr_tail = b""

    def start(self):
        self.popen = subprocess.Popen(self.argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                      cwd=self.cwd, env=self.env, close_fds=True)
        threading.Thread(target=self._read_out, daemon=True, name="proc%d-out" % self.id).start()
        threading.Thread(target=self._read_err, daemon=True, name="proc%d-err" % self.id).start()

    @property
    def pid(self):
        return self.popen.pid if self.popen else None

    def alive(self):
        return not self.dead and self.popen is not None and self.popen.poll() is None

    def warm(self):
        return self.alive() and time.monotonic() - self.started >= self.warm_after_s

    def _read_out(self):
        try:
            for raw in self.popen.stdout:
                try:
                    obj = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(obj, dict):
                    self.events.put(obj)
        except (OSError, ValueError):
            pass
        finally:
            self.dead = True
            self.events.put(None)

    def _read_err(self):
        try:
            for raw in self.popen.stderr:
                self.stderr_tail = (self.stderr_tail + raw)[-1000:]
        except (OSError, ValueError):
            pass

    def send_user(self, text):
        line = json.dumps({"type": "user", "message": {"role": "user", "content": text}}) + "\n"
        self.popen.stdin.write(line.encode("utf-8"))
        self.popen.stdin.flush()

    def drain_events(self):
        """Drop anything left from a finished turn (status lines, rate limit notices) before the next one."""
        try:
            while True:
                if self.events.get_nowait() is None:
                    self.events.put(None)
                    return
        except queue.Empty:
            pass

    def kill(self):
        self.dead = True
        p = self.popen
        if p is None:
            return
        try:
            if p.stdin:
                p.stdin.close()
        except OSError:
            pass
        try:
            p.kill()
        except OSError:
            pass
        try:
            p.wait(timeout=2)
        except Exception:
            pass
        # stdout and stderr are left to their reader threads: closing them from here would block while a grandchild
        # still holds the pipe open.


class Pool:
    def __init__(self, cfg, system_prompt, log=None):
        self.cfg, self.system_prompt, self.log = cfg, system_prompt, log
        self.lock = threading.RLock()
        self.spares = []
        self.bound = {}  # conversation id -> Proc
        self.stopping = False
        self.env = clean_env()
        self.cwd = cfg["state_dir"]
        self.started_total = 0
        self.thread = None

    # -- lifecycle -------------------------------------------------------------------------------------------------
    def argv(self):
        c = self.cfg
        # --effort is the one setting the CLI honours for haiku's thinking: MAX_THINKING_TOKENS=0, --max-thinking-tokens 0,
        # --thinking disabled, CLAUDE_CODE_DISABLE_THINKING and alwaysThinkingEnabled=false all still thought (measured).
        effort = ["--effort", c["effort"]] if c.get("effort") else []
        return bin_argv(c["claude_bin"]) + [
            "-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
            "--include-partial-messages", "--model", c["model"], *effort, "--system-prompt", self.system_prompt,
            "--tools", "", "--strict-mcp-config", "--setting-sources", "", "--no-session-persistence"]

    def _spawn(self):
        ensure_private_dir(self.cwd)
        p = Proc(self.argv(), self.env, self.cwd, float(self.cfg["warm_after_s"]))
        p.start()
        self.started_total += 1
        return p

    def start(self):
        self._topup()
        self.thread = threading.Thread(target=self._maintain, daemon=True, name="pool-maint")
        self.thread.start()

    def stop(self):
        self.stopping = True
        with self.lock:
            procs = list(self.spares) + list(self.bound.values())
            self.spares, self.bound = [], {}
        for p in procs:
            p.kill()

    def _topup(self):
        """Start spares until the target number is alive. Popen returns at once; the child warms up on its own."""
        with self.lock:
            if self.stopping:
                return
            self.spares = [p for p in self.spares if p.alive()]
            while len(self.spares) < int(self.cfg["pool_spares"]):
                try:
                    self.spares.append(self._spawn())
                except OSError as e:
                    if self.log:
                        self.log.write(route="pool_error", error="spawn failed: %s" % type(e).__name__)
                    break

    def _maintain(self):
        while not self.stopping:
            time.sleep(0.5)
            try:
                self._sweep()
            except Exception as e:  # the maintenance loop must outlive any one bad step
                if self.log:
                    self.log.write(route="pool_error", error="sweep: %s" % type(e).__name__)

    def _sweep(self):
        now = time.monotonic()
        doomed = []
        with self.lock:
            for conv, p in list(self.bound.items()):
                if not p.alive():
                    doomed.append(p)
                    del self.bound[conv]
                elif not p.busy and now - p.last_used > float(self.cfg["recycle_idle_s"]):
                    doomed.append(p)
                    del self.bound[conv]
            old = float(self.cfg["spare_max_age_s"])
            for p in list(self.spares):
                if now - p.started > old:
                    self.spares.remove(p)
                    doomed.append(p)
        for p in doomed:
            p.kill()
        self._topup()

    # -- turns -----------------------------------------------------------------------------------------------------
    def acquire(self, conversation):
        """A busy-marked process for this conversation: its own while it is healthy, else the warm spare."""
        with self.lock:
            p = self.bound.get(conversation)
            if p is not None:
                if p.busy:
                    raise PoolBusy()
                stale = (p.turns >= int(self.cfg["recycle_turns"])
                         or time.monotonic() - p.last_used > float(self.cfg["recycle_idle_s"]))
                if p.alive() and not stale:
                    p.busy = True
                    return p
                del self.bound[conversation]
                threading.Thread(target=p.kill, daemon=True).start()
            p = None
            while self.spares and p is None:
                cand = self.spares.pop(0)
                if cand.alive():
                    p = cand
            if p is None:  # nothing warm (just crashed, or the pool is starting): a cold one beats an error
                p = self._spawn()
            p.busy, p.conversation = True, conversation
            self.bound[conversation] = p
            extra = len(self.bound) - int(self.cfg["pool_max_bound"])
            if extra > 0:
                idle = sorted((q for q in self.bound.values() if not q.busy and q is not p), key=lambda q: q.last_used)
                for q in idle[:extra]:
                    del self.bound[q.conversation]
                    threading.Thread(target=q.kill, daemon=True).start()
        self._topup()
        return p

    def release(self, p):
        """The turn finished normally. Recycle after `recycle_turns` turns."""
        with self.lock:
            p.turns += 1
            p.last_used = time.monotonic()
            p.busy = False
            if p.turns >= int(self.cfg["recycle_turns"]) or not p.alive():
                if self.bound.get(p.conversation) is p:
                    del self.bound[p.conversation]
                threading.Thread(target=p.kill, daemon=True).start()
        self._topup()

    def discard(self, p):
        """The turn failed or was cancelled: kill the process and let the spare take over."""
        with self.lock:
            if self.bound.get(p.conversation) is p:
                del self.bound[p.conversation]
            if p in self.spares:
                self.spares.remove(p)
            p.busy = False
        p.kill()
        self._topup()

    def stats(self):
        with self.lock:
            procs = list(self.spares) + list(self.bound.values())
            return {
                "warm": sum(1 for p in procs if p.warm() and not p.busy),
                "alive": sum(1 for p in procs if p.alive()),
                "spares": len(self.spares),
                "bound": len(self.bound),
                "started_total": self.started_total,
                "pids": [p.pid for p in procs if p.alive()],
            }
