"""The DAY block of the CONTEXT: weather, calendar, school and printer facts from Agent OS's quick route.

The listener answers the plain questions ("what's the weather") itself, so a follow-up ("and tomorrow?", "when is the
physics test?", "is the print done yet?") reaches the brain with no data and used to escalate to Hermes (8 to 25 s).
Here the brain fetches the same four topics (GET /api/hooks/quick/<topic>, bearer token file, 60 s cache, 1.5 s
timeout, all stale topics in parallel) and prints a compact block into the user message when the text looks related.
A failed topic reads "unavailable" and is not retried for a short while, so one dead route never costs every turn
its timeout. Nothing here raises: the turn must never fail because the day data did.
"""

import json
import re
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

from common import read_secret

TOPICS = ("weather", "calendar", "school", "printers")

# Whole words only. "bed" and "test" are left to the school and printer lists below because they are ambiguous alone.
TOPIC_RE = {
    "weather": re.compile(
        r"\b(weather|forecast|temperature|degrees|rain|raining|rainy|snow|snowing|sunny|cloudy|windy|humid|storm|"
        r"cold|hot|warm|chilly|freezing|umbrella|jacket|coat|sunrise|sunset|outside)\b", re.I),
    "calendar": re.compile(
        r"\b(calendar|schedule|schedules|scheduled|meeting|meetings|appointment|appointments|events?|busy|plans|"
        r"agenda|practice|lesson|what'?s next|whats next|coming up|on deck)\b", re.I),
    "school": re.compile(
        r"\b(school|homework|assignments?|due|tests?|quiz|quizzes|exams?|classroom|physics|chemistry|chem|math|"
        r"calculus|history|english|biology|spanish|essay|missing|overdue|late work|turn in)\b", re.I),
    "printers": re.compile(
        r"\b(prints?|printing|printed|printers?(?! (settings?|profiles?|access|decisions?))|sv08|sovol|ender|filament|nozzle|benchy|gcode|bed temp|bed temperature|"
        r"layers?|done yet|finished yet)\b", re.I),
}
# A day word alone asks for the plan of the day, not the weather.
DAY_RE = re.compile(
    r"\b(today|tomorrow|tonight|this (week|weekend|morning|afternoon|evening)|next week|weekend|after school|"
    r"monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b", re.I)
DAY_TOPICS = ("calendar", "school")
# A short follow-up that names nothing: "and tomorrow?", "what about friday", "how long is left".
FOLLOWUP_RE = re.compile(
    r"^(and|what about|how about|what else|then|so|also|is it|is that|is the|will it|does it|how long|how much|"
    r"how many|when does|when is it|when is that|any|anything)\b", re.I)
FOLLOWUP_MAX_WORDS = 8

CHARS_CAP = {"weather": 360, "calendar": 620, "school": 760, "printers": 420}
CALENDAR_MAX, SCHOOL_MAX = 8, 10
SCHOOL_STALE_S = 10 * 3600  # the Classroom job posts three times a day


def topics_for(text, last_topics=()):
    """The topics this text may need, in a fixed order. A follow-up that names nothing inherits the previous turn's
    topics, or all four when there were none."""
    t = text or ""
    hit = {k for k, rx in TOPIC_RE.items() if rx.search(t)}
    named = bool(hit)
    if DAY_RE.search(t):
        hit.update(DAY_TOPICS)
        if not named and FOLLOWUP_RE.search(t.strip()) and len(t.split()) <= FOLLOWUP_MAX_WORDS:
            # "and tomorrow?" after a weather answer is the weather, not the calendar; with no history it is any of them
            hit = set(last_topics) or set(TOPICS)
    elif not hit and FOLLOWUP_RE.search(t.strip()) and len(t.split()) <= FOLLOWUP_MAX_WORDS:
        hit = set(last_topics) or set(TOPICS)
    return [k for k in TOPICS if k in hit]


def _clean(s, n=80):
    s = re.sub(r"[\x00-\x1f\x7f]+", " ", str(s or ""))
    s = re.sub(r"\s+", " ", s).strip()
    return s if len(s) <= n else s[: n - 1].rstrip() + "..."


# ---------------------------------------------------------------------------------------------------- the fetching

class QuickSource:
    """GET <agentos>/api/hooks/quick/<topic> with a per-topic cache. `get()` never raises."""

    def __init__(self, cfg, log=None):
        self.base = str(cfg["agentos_url"]).rstrip("/") + "/api/hooks/quick/"
        self.token_file = cfg["quick_token_file"]
        self.cache_s = float(cfg["quick_cache_s"])
        self.timeout = float(cfg["quick_timeout_s"])
        self.retry_s = float(cfg["quick_retry_s"])
        self.log = log
        self.lock = threading.Lock()
        self.entries = {}  # topic -> {"at": monotonic, "ok": bool, "data": dict|None, "err": str}
        self.inflight = {}  # topic -> threading.Event, so two turns never fetch the same topic twice at once
        # The tailnet must never ride a proxy variable, and a redirect would carry the token elsewhere.
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)

    def _fetch(self, topic):
        token = read_secret(self.token_file)
        if not token:
            return {"ok": False, "data": None, "err": "no quick token"}
        req = urllib.request.Request(self.base + topic, headers={"Authorization": "Bearer " + token,
                                                                  "Accept": "application/json"})
        try:
            with self.opener.open(req, timeout=self.timeout) as r:
                data = json.loads(r.read(1_000_000).decode("utf-8", "replace"))
            if not isinstance(data, dict):
                return {"ok": False, "data": None, "err": "bad payload"}
            return {"ok": True, "data": data, "err": ""}
        except urllib.error.HTTPError as e:  # 503 is the route's "no fresh data", the rest is a real problem
            return {"ok": False, "data": None, "err": "HTTP %d" % e.code}
        except Exception as e:  # timeouts, refused, bad JSON: all the same to the caller
            return {"ok": False, "data": None, "err": type(e).__name__}

    def _stale(self, topic, now):
        e = self.entries.get(topic)
        if e is None:
            return True
        return now - e["at"] >= (self.cache_s if e["ok"] else self.retry_s)

    def _refresh(self, topic):
        with self.lock:
            ev = self.inflight.get(topic)
            if ev is not None:
                return ev
            ev = self.inflight[topic] = threading.Event()

        def run():
            try:
                res = self._fetch(topic)
                res["at"] = time.monotonic()
                with self.lock:
                    prev = self.entries.get(topic)
                    if not res["ok"] and prev and prev["ok"] and time.monotonic() - prev["at"] < 3 * self.cache_s:
                        res = dict(prev, at=time.monotonic())  # a blip keeps the last good reading for a while
                    self.entries[topic] = res
                if not res["ok"] and self.log:
                    self.log.write(route="quick_error", topic=topic, error=res["err"])
            finally:
                with self.lock:
                    self.inflight.pop(topic, None)
                ev.set()

        threading.Thread(target=run, daemon=True).start()
        return ev

    def refresh_async(self, topics=TOPICS):
        """Keep the cache warm for the next turn without making this one wait."""
        now = time.monotonic()
        with self.lock:
            due = [t for t in topics if self._stale(t, now)]
        for t in due:
            self._refresh(t)

    def get(self, topics):
        """{topic: entry} after at most one timeout: stale topics are fetched in parallel; the rest come from cache."""
        now = time.monotonic()
        with self.lock:
            due = [t for t in topics if self._stale(t, now)]
        waits = [self._refresh(t) for t in due]
        end = time.monotonic() + self.timeout + 0.5
        for ev in waits:
            ev.wait(max(0.0, end - time.monotonic()))
        with self.lock:
            return {t: self.entries.get(t) or {"ok": False, "data": None, "err": "timeout", "at": now} for t in topics}


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


_NoRedirect = _NoRedirectHandler()


# ---------------------------------------------------------------------------------------------------- the wording

def _local(dt):
    return dt.astimezone()


def clock(dt):
    h = dt.hour % 12 or 12
    suffix = "am" if dt.hour < 12 else "pm"
    return "%d %s" % (h, suffix) if dt.minute == 0 else "%d:%02d %s" % (h, dt.minute, suffix)


def parse_iso(v):
    if not isinstance(v, str) or not v.strip():
        return None
    try:
        d = datetime.fromisoformat(v.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def day_word(d, now):
    off = (d.date() - now.date()).days
    if off == 0:
        return "today"
    if off == 1:
        return "tomorrow"
    if 1 < off < 7:
        return d.strftime("%A")
    if off == -1:
        return "yesterday"
    return d.strftime("%A %b ") + str(d.day)


def when(v, now, date_only=False):
    """'today 3 pm', 'tomorrow 11:59 pm', 'Friday', in local time; '' when it is not a timestamp."""
    d = parse_iso(v)
    if d is None:
        return ""
    if date_only or (isinstance(v, str) and len(v.strip()) == 10):
        d = datetime.combine(d.date(), datetime.min.time()).astimezone()
        return day_word(d, now)
    d = _local(d)
    return "%s %s" % (day_word(d, now), clock(d))


def _num(v):
    try:
        return int(round(float(v)))
    except (TypeError, ValueError):
        return None


def render_weather(d, now):
    bits = []
    t, fl = _num(d.get("temp_f")), _num(d.get("feels_f"))
    if t is not None:
        s = "now %d degrees" % t
        if fl is not None and fl != t:
            s += " (feels like %d)" % fl
        bits.append(s + ((", " + _clean(d.get("summary"), 40)) if d.get("summary") else ""))
    hi, lo, pp = _num(d.get("high_f")), _num(d.get("low_f")), _num(d.get("precip_pct"))
    today = []
    if hi is not None:
        today.append("high %d" % hi)
    if lo is not None:
        today.append("low %d" % lo)
    if pp is not None:
        today.append("%d percent chance of precipitation" % pp)
    if d.get("day_summary"):
        today.append(_clean(d["day_summary"], 40))
    if today:
        bits.append("today " + ", ".join(today))
    tm = d.get("tomorrow")
    if isinstance(tm, dict) and tm:
        parts = [_clean(tm.get("summary"), 40)] if tm.get("summary") else []
        for key, word in (("high_f", "high"), ("low_f", "low")):
            if _num(tm.get(key)) is not None:
                parts.append("%s %d" % (word, _num(tm[key])))
        if _num(tm.get("precip_pct")) is not None:
            parts.append("%d percent chance of precipitation" % _num(tm["precip_pct"]))
        if parts:
            bits.append("tomorrow " + ", ".join(parts))
    place = _clean(d.get("place"), 30)
    return ("%s: " % place if place else "") + "; ".join(bits) if bits else ""


def render_calendar(d, now):
    rows = []
    for e in d.get("events") or []:
        if not isinstance(e, dict) or not e.get("title"):
            continue
        s = parse_iso(e.get("start"))
        if s is None:
            continue
        all_day = bool(e.get("all_day")) or len(str(e.get("start"))) == 10
        end = parse_iso(e.get("end")) or s
        if all_day:
            start_local = datetime.combine(s.date(), datetime.min.time()).astimezone()
            if start_local.date() < now.date():
                continue
            key, label = start_local, "%s all day" % day_word(start_local, now)
        else:
            start_local, end_local = _local(s), _local(end)
            if end_local < now:
                continue
            label = "%s %s" % ("now until" if start_local <= now else day_word(start_local, now) + " " + clock(start_local),
                               clock(end_local) if start_local <= now else "")
            label = label.strip()
            key = start_local
        rows.append((key, "%s %s" % (label, _clean(e["title"], 60))))
    rows.sort(key=lambda r: r[0])
    if not rows:
        return "nothing on the calendar in the feed"
    return "; ".join(r[1] for r in rows[:CALENDAR_MAX])


def render_school(d, now):
    items = [i for i in d.get("items") or [] if isinstance(i, dict) and i.get("title")]
    age = parse_iso(d.get("updated_at"))
    lead = ""
    if age is not None and (now.astimezone(timezone.utc) - age).total_seconds() > SCHOOL_STALE_S:
        lead = "list is %d hours old; " % int((now.astimezone(timezone.utc) - age).total_seconds() // 3600)
    if not items:
        return lead + "nothing listed as due or missing"
    missing = [i for i in items if i.get("state") == "missing"]
    rest = [i for i in items if i.get("state") != "missing"]
    out = []
    if missing:
        out.append("%d missing" % len(missing))
    chosen = (missing[:3] + rest)[:SCHOOL_MAX]
    for i in chosen:
        due = when(i.get("due"), now)
        course = _clean(i.get("course"), 24)
        tag = "MISSING " if i.get("state") == "missing" else ""
        out.append("%s%s%s%s" % (tag, (course + ": ") if course else "", _clean(i["title"], 60),
                                 (" due " + due) if due else " no due date"))
    more = len(items) - len(chosen)
    if more > 0:
        out.append("%d more not listed" % more)
    return lead + "; ".join(out)


def render_printers(d, now):
    out = []
    for p in d.get("printers") or []:
        if not isinstance(p, dict) or p.get("enabled") is False:
            continue
        name = _clean(p.get("name") or p.get("id"), 30)
        if p.get("connected") is False:
            out.append("%s offline" % name)
            continue
        state = _clean(p.get("state"), 20) or "unknown"
        s = "%s %s" % (name, state)
        prog, eta = p.get("progress"), _num(p.get("eta_seconds"))
        if isinstance(prog, (int, float)) and state.lower() in ("printing", "paused"):
            s += " %d percent" % int(round(prog * 100 if prog <= 1 else prog))
            if eta is not None and eta > 0:
                s += ", about %s left" % _duration(eta)
        out.append(s)
    return "; ".join(out) if out else "no printers reported"


def _duration(seconds):
    m = int(round(seconds / 60.0))
    if m < 2:
        return "a minute"
    if m < 90:
        return "%d minutes" % m
    h, mm = divmod(m, 60)
    return "%d hours %d minutes" % (h, mm) if mm else "%d hours" % h


RENDER = {"weather": render_weather, "calendar": render_calendar, "school": render_school, "printers": render_printers}


def render_block(entries, now=None):
    """The DAY block for the user message. `entries` is {topic: {"ok", "data", "err"}} in the order to print."""
    now = (now or datetime.now()).astimezone()
    lines = ["DAY (read %s)" % clock(now)]
    for topic, e in entries.items():
        if not e or not e.get("ok"):
            lines.append("%s: unavailable" % topic.upper())
            continue
        try:
            body = RENDER[topic](e["data"], now)
        except Exception:  # a surprise in the feed must not fail the turn
            body = ""
        if not body:
            lines.append("%s: unavailable" % topic.upper())
            continue
        cap = CHARS_CAP[topic]
        lines.append("%s: %s" % (topic.upper(), body if len(body) <= cap else body[: cap - 3].rstrip() + "..."))
    return "\n".join(lines)
