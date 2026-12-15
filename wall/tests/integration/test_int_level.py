"""Integration: one calendar turn through the real facade with reporter.level on. The wake rides on the first
listening post only, listening carries source mic and speaking source tts with the reply length, and the level stream
opens for the turn and closes at idle. The WebSocket peer is a local stdlib server (see test_lp_reporter_level)."""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins"))  # the WebSocket peer lives with the unit tests

from test_int_facade import CAL_REPLY, CAL_TEXT, cal_audio, rig_factory  # noqa: F401  (the fixture is the rig's)
from test_lp_reporter_level import WsServer


def test_a_turn_posts_wake_source_and_speak_ms_and_opens_the_level_stream_for_the_turn(rig_factory):
    ws = WsServer()
    try:
        r = rig_factory(cal_audio(), stt=[CAL_TEXT], hermes=[CAL_REPLY], mode="file",
                        file_plugins={"reporter.level": {"enabled": True, "config": {"url": ws.url}},
                                      "reporter.agentos": {"config": {"voice_fields": True}}})
        r.run()
        posts = [p for _, p in r.hook.posts()]
        wakes = [p for p in posts if p.get("wake")]
        assert len(wakes) == 1 and wakes[0]["state"] == "listening" and wakes[0]["source"] == "mic"
        # nothing but listening and speaking posts carries a source, and each carries the right one
        assert all(p["source"] == {"listening": "mic", "speaking": "tts"}[p["state"]] for p in posts if "source" in p)
        speaking = [p for p in posts if p["state"] == "speaking"]
        assert speaking and all(p["source"] == "tts" for p in speaking)
        assert any(p.get("speak_ms", 0) > 0 for p in speaking)
        assert all("speak_ms" not in p for p in posts if p["state"] != "speaking")
        # the stream was opened for the turn and closed again (the core's shutdown closes any rest)
        assert ws.connects, "the level stream never connected"
        deadline = time.monotonic() + 3
        while not ws.closes and time.monotonic() < deadline:
            time.sleep(0.05)
        assert ws.closes
        assert all(__import__("json").loads(t)["source"] in ("mic", "tts") for _, t in ws.frames)
    finally:
        ws.stop()
