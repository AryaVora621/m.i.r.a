#!/usr/bin/python3
"""music-watchdog: restart the Spotify wall player when it is stuck buffering.

Soloist can sit in "buffering" at speed 0 with pause and play doing nothing (2026-12-23); only a restart of
soloist.service cleared it. spotify_nowplaying.py reports that as player.stalled after 20 s, and this loop answers it
with `/usr/local/sbin/mira-restart music`, which also presses play again because the player was stalled.

Runs as root (music-watchdog.service). Python 3.10, stdlib only.
"""
import collections
import json
import subprocess
import sys
import time
import urllib.request

STATUS_URL = "http://127.0.0.1:4534/status"
RESTART_ARGV = ("/usr/local/sbin/mira-restart", "music")
INTERVAL_S = 5
COOLDOWN_S = 120          # the player gets this long after a restart to come back before another one
MAX_PER_WINDOW = 4        # past this, something else is wrong and restarting again only hides it
WINDOW_S = 3600
FETCH_TIMEOUT_S = 3
# mira-restart music can take two unit restarts (Soloist's stop alone allows 25 s), two settle polls and a 25 s
# reconnect wait; this is comfortably above that worst case.
RESTART_TIMEOUT_S = 300


def fetch_player(url=STATUS_URL, timeout=FETCH_TIMEOUT_S):
    """The player dict, or None when the API does not answer: an API that is down is not a stalled player."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url, timeout=timeout) as resp:
            if resp.status != 200:
                return None
            body = json.loads(resp.read(65536) or b"{}")
    except Exception:
        return None
    player = body.get("player") if isinstance(body, dict) else None
    return player if isinstance(player, dict) else None


def run_restart(argv, timeout):
    try:
        r = subprocess.run(list(argv), capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return None, ""
    except OSError as e:
        return 127, type(e).__name__
    return r.returncode, (r.stdout or "").strip()[-400:]


def log(line):
    print(line, flush=True)


class Watchdog:
    def __init__(self, fetch=fetch_player, runner=run_restart, clock=time.monotonic, log=log):
        self.fetch, self.runner, self.clock, self.log = fetch, runner, clock, log
        self.restarts = collections.deque()   # end times of recent restarts
        self.capped_logged = False

    def step(self):
        """One check: 'unreachable', 'ok', 'cooldown', 'capped' or 'restarted'."""
        now = self.clock()
        while self.restarts and now - self.restarts[0] >= WINDOW_S:
            self.restarts.popleft()
        if len(self.restarts) < MAX_PER_WINDOW:
            self.capped_logged = False
        player = self.fetch()
        if player is None:
            return "unreachable"
        if player.get("stalled") is not True:
            return "ok"
        if self.restarts and now - self.restarts[-1] < COOLDOWN_S:
            return "cooldown"
        if len(self.restarts) >= MAX_PER_WINDOW:
            if not self.capped_logged:
                self.log(f"music-watchdog: player still stalled after {MAX_PER_WINDOW} restarts in the last hour; "
                         "not restarting again until the oldest one is an hour old")
                self.capped_logged = True
            return "capped"
        self.log(f"music-watchdog: player stalled for {player.get('stalled_s', '?')} s, running mira-restart music")
        rc, out = self.runner(RESTART_ARGV, RESTART_TIMEOUT_S)
        # counted from the end, so a slow restart still gets the whole cooldown to recover
        self.restarts.append(self.clock())
        self.log(f"music-watchdog: mira-restart music exited {'timeout' if rc is None else rc}: {out}")
        return "restarted"

    def run(self, sleep=time.sleep, stop=lambda: False):
        self.log("music-watchdog: watching " + STATUS_URL)
        while not stop():
            try:
                self.step()
            except Exception as e:  # one bad cycle must not end the watch
                self.log(f"music-watchdog: check failed: {type(e).__name__}")
            sleep(INTERVAL_S)


if __name__ == "__main__":
    try:
        Watchdog().run()
    except KeyboardInterrupt:
        sys.exit(0)
