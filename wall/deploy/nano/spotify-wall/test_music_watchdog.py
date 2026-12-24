#!/usr/bin/python3
"""music_watchdog with an injected clock, status and runner: nothing is restarted for real."""
import importlib.util
import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

spec = importlib.util.spec_from_file_location('watchdog', Path(__file__).with_name('music_watchdog.py'))
w = importlib.util.module_from_spec(spec)
spec.loader.exec_module(w)


class Rig:
    def __init__(self, player=None, restart_takes=0.0):
        self.t = 0.0
        self.player = player
        self.runs, self.lines = [], []
        self.restart_takes = restart_takes
        self.dog = w.Watchdog(fetch=lambda: self.player, runner=self.runner, clock=lambda: self.t,
                              log=self.lines.append)

    def runner(self, argv, timeout):
        self.runs.append((tuple(argv), timeout))
        self.t += self.restart_takes
        return 0, '{"ok":true}'

    def advance(self, seconds):
        self.t += seconds
        return self.dog.step()


STALLED = {'state': 'stopped', 'connected': True, 'stalled': True, 'stalled_s': 21.0}
FINE = {'state': 'playing', 'connected': True, 'stalled': False, 'stalled_s': 0}


class Tests(unittest.TestCase):
    def test_a_stall_runs_mira_restart_music_once(self):
        r = Rig(STALLED)
        self.assertEqual(r.dog.step(), 'restarted')
        self.assertEqual(r.runs, [(('/usr/local/sbin/mira-restart', 'music'), w.RESTART_TIMEOUT_S)])
        self.assertGreater(w.RESTART_TIMEOUT_S, 100)

    def test_healthy_or_unreachable_status_never_restarts(self):
        for player in (FINE, None, {'state': 'stopped'}, {'stalled': 'yes'}):
            r = Rig(player)
            self.assertIn(r.dog.step(), ('ok', 'unreachable'))
            self.assertEqual(r.runs, [], player)

    def test_cooldown_of_two_minutes_after_a_restart(self):
        r = Rig(STALLED, restart_takes=60)
        self.assertEqual(r.dog.step(), 'restarted')
        self.assertEqual(r.advance(5), 'cooldown')
        self.assertEqual(r.advance(110), 'cooldown')  # cooldown counts from the end of the restart
        self.assertEqual(r.advance(5), 'restarted')
        self.assertEqual(len(r.runs), 2)

    def test_at_most_four_restarts_an_hour_then_one_log_line_and_wait(self):
        r = Rig(STALLED)
        results = [r.dog.step()] + [r.advance(w.COOLDOWN_S) for _ in range(10)]
        self.assertEqual(results[:4], ['restarted'] * 4)
        self.assertEqual(set(results[4:]), {'capped'})
        self.assertEqual(len(r.runs), 4)
        capped = [line for line in r.lines if 'not restarting again' in line]
        self.assertEqual(len(capped), 1)
        # the first restart was at t=0: once it is an hour old one more is allowed
        r.t = w.WINDOW_S - 1
        self.assertEqual(r.dog.step(), 'capped')
        r.t = w.WINDOW_S
        self.assertEqual(r.dog.step(), 'restarted')
        self.assertEqual(len(r.runs), 5)

    def test_a_check_that_raises_does_not_end_the_loop(self):
        calls = []
        def fetch():
            calls.append(1)
            if len(calls) == 1:
                raise ValueError('boom')
            return FINE
        lines = []
        dog = w.Watchdog(fetch=fetch, runner=lambda a, t: (0, ''), clock=lambda: 0.0, log=lines.append)
        sleeps = []
        dog.run(sleep=sleeps.append, stop=lambda: len(sleeps) >= 3)
        self.assertEqual(len(calls), 3)
        self.assertEqual(sleeps, [w.INTERVAL_S] * 3)
        self.assertTrue(any('check failed: ValueError' in line for line in lines))

    def test_fetch_reads_the_player_and_treats_errors_as_unreachable(self):
        body = {'ok': True, 'player': STALLED, 'device': 'Wall'}

        class H(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def do_GET(self):
                raw = json.dumps(body).encode() if self.path == '/status' else b'{}'
                self.send_response(200 if self.path == '/status' else 500)
                self.send_header('Content-Length', str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        server = ThreadingHTTPServer(('127.0.0.1', 0), H)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = 'http://127.0.0.1:%d' % server.server_port
        try:
            self.assertEqual(w.fetch_player(base + '/status'), STALLED)
            self.assertIsNone(w.fetch_player(base + '/broken'))
        finally:
            server.shutdown()
            server.server_close()
            thread.join()
        self.assertIsNone(w.fetch_player(base + '/status', timeout=1))  # nothing listens any more

    def test_runner_reports_timeouts_and_missing_binaries(self):
        self.assertEqual(w.run_restart(['/nonexistent/mira-restart', 'music'], 5)[0], 127)
        self.assertEqual(w.run_restart(['/bin/sleep', '5'], 0.2), (None, ''))


if __name__ == '__main__':
    unittest.main(verbosity=2)
