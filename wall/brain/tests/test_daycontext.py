import time
from datetime import datetime, timedelta

import pytest

import daycontext as D
from conftest import wait_for

NOW = datetime(2026, 11, 15, 16, 49).astimezone()


def iso(dt):
    return dt.astimezone().isoformat()


WEATHER = {"place": "Home", "temp_f": 49, "feels_f": 44, "summary": "Cloudy", "high_f": 55, "low_f": 41, "precip_pct": 20,
           "day_summary": "Rain", "date": "2026-11-15", "updated_at": "2026-11-15T14:00:00.000Z",
           "tomorrow": {"date": "2026-11-16", "summary": "Clear", "high_f": 60, "low_f": 40, "precip_pct": 5}}
CALENDAR = {"updated_at": iso(NOW), "events": [
    {"title": "Robotics meeting", "start": iso(NOW + timedelta(days=1, hours=-1)), "end": iso(NOW + timedelta(days=1)),
     "all_day": False},
    {"title": "Old thing", "start": iso(NOW - timedelta(hours=5)), "end": iso(NOW - timedelta(hours=4)), "all_day": False},
    {"title": "Dentist", "start": iso(NOW + timedelta(hours=2)), "end": iso(NOW + timedelta(hours=3)), "all_day": False}]}
SCHOOL = {"updated_at": datetime.now().astimezone().isoformat(), "items": [
    {"title": "Lab report", "course": "Chemistry", "due": None, "state": "missing"},
    {"title": "Projectiles Test", "course": "Physics", "due": iso(NOW + timedelta(days=2)), "state": "assigned"}]}
PRINTERS = {"printers": [
    {"id": "sv08", "name": "Sovol SV08", "enabled": True, "connected": True, "state": "printing", "progress": 0.42,
     "eta_seconds": 4200},
    {"id": "ender", "name": "Ender 5", "enabled": True, "connected": False, "state": "offline", "progress": None,
     "eta_seconds": None}]}


@pytest.mark.parametrize("text,last,expect", [
    ("what's the weather", (), ["weather"]),
    ("is it going to rain", (), ["weather"]),
    ("when is the physics test?", (), ["school"]),
    ("is the print done yet?", (), ["printers"]),
    ("what's on my calendar", (), ["calendar"]),
    ("and tomorrow?", ("weather",), ["weather"]),
    ("and tomorrow?", (), ["weather", "calendar", "school", "printers"]),
    ("what about friday", ("calendar",), ["calendar"]),
    ("what do I have tomorrow", (), ["calendar", "school"]),
    ("how long is left", ("printers",), ["printers"]),
    ("tell me a joke", ("weather",), []),
    ("what time is it", ("weather",), []),
    ("thanks", ("weather",), []),
    ("what is the capital of france", (), []),
])
def test_topics_for(text, last, expect):
    assert D.topics_for(text, last) == expect


def test_render_block_holds_the_facts_compactly():
    entries = {"weather": {"ok": True, "data": WEATHER}, "calendar": {"ok": True, "data": CALENDAR},
               "school": {"ok": True, "data": SCHOOL}, "printers": {"ok": True, "data": PRINTERS}}
    b = D.render_block(entries, NOW)
    assert b.startswith("DAY (read 4:49 pm)")
    assert "WEATHER: Home: now 49 degrees (feels like 44), Cloudy; today high 55, low 41, 20 percent chance" in b
    assert "tomorrow Clear, high 60, low 40, 5 percent chance of precipitation" in b
    cal = [l for l in b.split("\n") if l.startswith("CALENDAR")][0]
    assert "Old thing" not in cal and cal.index("Dentist") < cal.index("Robotics meeting")
    assert "today 6:49 pm" in cal and "tomorrow 3:49 pm Robotics meeting" in cal
    sch = [l for l in b.split("\n") if l.startswith("SCHOOL")][0]
    assert "1 missing" in sch and "MISSING Chemistry: Lab report no due date" in sch and "Physics: Projectiles Test due" in sch
    pr = [l for l in b.split("\n") if l.startswith("PRINTERS")][0]
    assert "Sovol SV08 printing 42 percent, about 1 hours 10 minutes left" in pr or "about 70 minutes left" in pr
    assert "Ender 5 offline" in pr
    assert len(b) < 1800


def test_unavailable_topic_and_bad_feed():
    b = D.render_block({"weather": {"ok": False, "data": None, "err": "HTTP 503"},
                        "school": {"ok": True, "data": {"items": "garbage"}}}, NOW)
    assert "WEATHER: unavailable" in b and "SCHOOL:" in b


def test_old_school_list_says_so():
    old = dict(SCHOOL, updated_at=(NOW - timedelta(hours=14)).isoformat())
    assert "list is 14 hours old" in D.render_school(old, NOW)


def test_titles_are_cleaned():
    d = {"events": [{"title": "Line\x00break\nand " + "x" * 200, "start": iso(NOW + timedelta(hours=1)),
                     "end": iso(NOW + timedelta(hours=2))}]}
    out = D.render_calendar(d, NOW)
    assert "\x00" not in out and "\n" not in out and len(out) < 140


# ---------------------------------------------------------------------------------------------- through the service

def settle(r):
    """The start-up warm fetch runs in the background: let it finish, then count from zero."""
    assert wait_for(lambda: len(r.briefs.quick_hits) >= 4)
    time.sleep(0.2)
    r.briefs.quick_hits.clear()
    r.briefs.quick_auth.clear()


def fill(r):
    r.briefs.quick.update(weather=WEATHER, calendar=CALENDAR, school=SCHOOL, printers=PRINTERS)


def content(r):
    return r.fake("turn")[-1]["content"]


def test_a_weather_question_gets_a_day_block(rig):
    r = rig()
    fill(r)
    settle(r)
    r.engine.day.entries.clear()
    t = r.turn("what's the weather like")
    assert t.names[-1] == "done"
    c = content(r)
    assert "\nDAY (read " in c and "WEATHER: Home: now 49 degrees" in c and "SCHOOL" not in c
    assert c.rstrip().endswith("ARYA SAID: what's the weather like")
    assert set(r.briefs.quick_hits) == {"weather"} and r.briefs.quick_auth[0] == "Bearer quick-token-xyz"
    rec = [l for l in r.log_lines() if l.get("day")][-1]
    assert rec["day"] == "weather" and rec["ms_day"] >= 0


def test_unrelated_question_gets_no_day_block_and_no_wait(rig):
    r = rig()
    fill(r)
    r.briefs.quick_delay = 0.8
    t0 = time.monotonic()
    t = r.turn("tell me a joke")
    assert t.names[-1] == "done" and time.monotonic() - t0 < 0.7
    assert "DAY" not in content(r)


def test_follow_up_keeps_the_previous_topic(rig):
    r = rig()
    fill(r)
    settle(r)
    first = r.turn("what's the weather")
    r.turn("and tomorrow?", conversation=first.conversation)
    c = content(r)
    assert "WEATHER:" in c and "CALENDAR" not in c and "SCHOOL" not in c


def test_a_bare_follow_up_gets_all_topics(rig):
    r = rig()
    fill(r)
    r.turn("and tomorrow?")
    c = content(r)
    for k in ("WEATHER:", "CALENDAR:", "SCHOOL:", "PRINTERS:"):
        assert k in c


def test_cache_is_used_for_sixty_seconds(rig):
    r = rig()
    fill(r)
    settle(r)
    r.turn("what's the weather")
    r.turn("how cold is it")
    assert r.briefs.quick_hits == []  # the start-up fetch is still fresh


def test_cache_expires(rig):
    r = rig(quick_cache_s=0.2)
    fill(r)
    settle(r)
    r.turn("what's the weather")
    time.sleep(0.3)
    r.turn("what's the weather")
    assert r.briefs.quick_hits.count("weather") == 2


def test_failure_says_unavailable_and_is_not_retried_at_once(rig):
    r = rig(quick_retry_s=30.0)
    r.briefs.quick.clear()  # every topic answers 503
    settle(r)
    t = r.turn("is the print done yet?")
    assert t.names[-1] == "done"
    assert "PRINTERS: unavailable" in content(r)
    r.turn("how long is the print?")
    assert r.briefs.quick_hits == []  # the failure is remembered for quick_retry_s


def test_parallel_and_bounded_when_the_route_is_slow(rig):
    r = rig(quick_timeout_s=0.4)
    fill(r)
    settle(r)
    r.briefs.quick_delay = 2.0
    time.sleep(0.05)
    r.engine.day.entries.clear()
    t0 = time.monotonic()
    t = r.turn("and tomorrow?")
    took = time.monotonic() - t0
    assert t.names[-1] == "done" and took < 1.8  # four topics at 2 s each would be 8 s one after another
    assert "WEATHER: unavailable" in content(r)


def test_no_token_file_means_unavailable(rig):
    import os
    r = rig()
    os.unlink(r.quick_token_file)
    r.turn("what's the weather")
    assert "WEATHER: unavailable" in content(r)


def test_a_blip_keeps_the_last_good_reading(rig):
    r = rig(quick_cache_s=0.2)
    fill(r)
    settle(r)
    r.turn("what's the weather")
    r.briefs.quick.clear()
    time.sleep(0.3)
    r.turn("what's the weather")
    assert "now 49 degrees" in content(r)


def test_no_agentos_url_means_no_day_block(rig):
    r = rig(agentos_url="")
    r.turn("what's the weather")
    assert "DAY" not in content(r)
