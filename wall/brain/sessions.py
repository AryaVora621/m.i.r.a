"""Claude session briefs for the CONTEXT block: fetch (cached, short timeout), decide relevance, render compact lines.

The model never calls a tool: everything it may say about sessions is printed into the user message here.
"""

import json
import os
import re
import ssl
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

from common import read_secret

SESSION_RE = re.compile(
    r"\b(sessions?|claude|agents?|what'?s going on with|status of|needs? me|waiting on me|anything need me|"
    r"answer|reply|tell the|ask the|working on)\b", re.I)

# The words that mean the Claude sessions and nothing else ("status of" alone also opens a question about a project).
SESSION_STRONG_RE = re.compile(
    r"\b(sessions?|claude|agents?|needs? me|waiting on me|anything need me|answer|reply|tell the|ask the)\b", re.I)

# Words that are in nearly every title or project name here and say nothing about which session he means.
STOP_WORDS = frozenset((
    "mira", "claude", "session", "sessions", "with", "from", "this", "that", "work", "working", "remote", "agent",
    "agents", "the", "and", "for", "your", "what", "when", "have", "will", "just", "about", "into", "code", "test",
    "tests", "fix", "build", "new", "task", "tasks", "project", "projects", "update", "check", "thing", "things"))

MAX_LINES = 12
Q_CHARS, A_CHARS, U_CHARS, SHORT_A_CHARS = 200, 220, 120, 100


def looks_session_related(text):
    return bool(SESSION_RE.search(text or ""))


def strongly_session_related(text):
    return bool(SESSION_STRONG_RE.search(text or ""))


def _words(s):
    return {w for w in re.findall(r"[a-z0-9]{4,}", (s or "").lower()) if w not in STOP_WORDS}


def make_ssl_context():
    """Apple's system Python ships without a CA bundle, so fall back to the macOS one when the default store is empty."""
    ctx = ssl.create_default_context()
    try:
        if ctx.cert_store_stats().get("x509_ca", 0) == 0 and os.path.exists("/etc/ssl/cert.pem"):
            ctx.load_verify_locations(cafile="/etc/ssl/cert.pem")
    except Exception:
        pass
    return ctx


def parse_when(v, now=None):
    """Seconds since an ISO 8601 string, epoch seconds or epoch milliseconds; None when it cannot be told."""
    now = time.time() if now is None else now
    try:
        if isinstance(v, (int, float)):
            ts = float(v)
            if ts > 1e12:
                ts /= 1000.0
            return max(0.0, now - ts)
        if isinstance(v, str) and v:
            s = v.strip().replace("Z", "+00:00")
            # Python 3.9's fromisoformat only takes 3 or 6 fractional digits.
            s = re.sub(r"\.(\d+)", lambda m: "." + (m.group(1) + "000000")[:6], s, count=1)
            d = datetime.fromisoformat(s)
            if d.tzinfo is None:
                d = d.replace(tzinfo=timezone.utc)
            return max(0.0, now - d.timestamp())
    except (ValueError, OverflowError):
        pass
    return None


def ago(seconds):
    if seconds is None:
        return "unknown"
    if seconds < 90:
        return "under a minute ago" if seconds < 60 else "1 minute ago"
    m = int(seconds // 60)
    if m < 90:
        return "%d minutes ago" % m
    h = m // 60
    if h < 36:
        return "%d hours ago" % h
    return "%d days ago" % (h // 24)


def classify(b):
    """needs, blocked, working or finished: the spoken order."""
    if b.get("pending_question"):
        return "needs"
    s = str(b.get("status") or "").lower()
    if any(w in s for w in ("need", "wait", "input", "permission", "approv", "ask")):
        return "needs"
    if any(w in s for w in ("block", "error", "fail", "stuck", "crash")):
        return "blocked"
    if any(w in s for w in ("work", "run", "active", "busy", "progress", "start", "think")):
        return "working"
    return "finished"


def _one_line(s, n):
    s = re.sub(r"\s+", " ", str(s or "")).strip()
    return s if len(s) <= n else s[: n - 1].rstrip() + "..."


class BriefsResult:
    def __init__(self, ok, sessions=None, stale_hosts=None, error="", fetched_at=0.0):
        self.ok, self.sessions, self.stale_hosts, self.error, self.fetched_at = (
            ok, sessions or [], stale_hosts or [], error, fetched_at)


def flatten(payload, now=None):
    """The flat session list and the stale hosts out of the briefs payload. Tolerant of missing fields."""
    now = time.time() if now is None else now
    sessions, stale = [], []
    for h in (payload or {}).get("hosts") or []:
        if not isinstance(h, dict):
            continue
        host = str(h.get("host") or "")
        label = str(h.get("label") or host)
        if h.get("stale"):
            stale.append("%s (updated %s)" % (label, ago(parse_when(h.get("updated_at"), now))))
        for b in h.get("briefs") or []:
            if not isinstance(b, dict) or not b.get("session_id"):
                continue
            rec = dict(b)
            rec["_host"], rec["_label"], rec["_stale"] = host, label, bool(h.get("stale"))
            sessions.append(rec)
    return sessions, stale


class SessionsSource:
    """Fetch with a 10 s cache and a short timeout. `get()` never raises."""

    def __init__(self, cfg, log=None):
        self.url = cfg["agentos_url"].rstrip("/") + "/api/hooks/sessions/briefs"
        self.token_file = cfg["briefs_token_file"]
        self.cache_s = float(cfg["briefs_cache_s"])
        self.timeout = float(cfg["briefs_timeout_s"])
        self.log = log
        self.lock = threading.Lock()
        self.last = None  # BriefsResult of the latest attempt, ok or not
        self.last_ok = None  # latest good one, kept for title matching only
        self.refreshing = False
        self.ctx = make_ssl_context() if self.url.startswith("https") else None

    def _fetch(self):
        token = read_secret(self.token_file)
        if not token:
            return BriefsResult(False, error="no briefs token", fetched_at=time.time())
        req = urllib.request.Request(self.url, headers={"Authorization": "Bearer " + token, "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout, context=self.ctx) as r:
                payload = json.loads(r.read(2_000_000).decode("utf-8", "replace"))
        except urllib.error.HTTPError as e:
            return BriefsResult(False, error="HTTP %d" % e.code, fetched_at=time.time())
        except Exception as e:  # timeouts, refused, bad JSON: all the same to the caller
            return BriefsResult(False, error=type(e).__name__, fetched_at=time.time())
        sessions, stale = flatten(payload)
        return BriefsResult(True, sessions, stale, fetched_at=time.time())

    def get(self):
        with self.lock:
            cur = self.last
            if cur is not None and time.time() - cur.fetched_at < self.cache_s:
                return cur
        res = self._fetch()
        with self.lock:
            self.last = res
            if res.ok:
                self.last_ok = res
        if not res.ok and self.log:
            self.log.write(route="briefs_error", error=res.error)
        return res

    def refresh_async(self):
        """Keep the title cache warm for the next turn without making this one wait."""
        with self.lock:
            if self.refreshing or (self.last is not None and time.time() - self.last.fetched_at < self.cache_s):
                return
            self.refreshing = True

        def run():
            try:
                self.get()
            finally:
                with self.lock:
                    self.refreshing = False

        threading.Thread(target=run, daemon=True).start()

    def matches_title(self, text):
        """Sessions whose title or project shares a distinctive word with `text` (from the cache; never blocks)."""
        with self.lock:
            cur = self.last_ok
        if cur is None:
            return False
        said = _words(text)
        return bool(said) and any(said & (_words(b.get("title")) | _words(b.get("project"))) for b in cur.sessions)


def matched_sessions(text, sessions):
    said = _words(text)
    if not said:
        return set()
    return {(b["_host"], b["session_id"]) for b in sessions
            if said & (_words(b.get("title")) | _words(b.get("project")))}


class KeyMap:
    """Stable short keys (s1, s2, ...) per conversation, so a key means the same session for the whole conversation."""

    def __init__(self):
        self.by_session = {}
        self.by_key = {}

    def key_for(self, b):
        sid = (b["_host"], b["session_id"])
        k = self.by_session.get(sid)
        if k is None:
            k = "s%d" % (len(self.by_session) + 1)
            self.by_session[sid] = k
        self.by_key[k] = {"host": b["_host"], "session_id": b["session_id"],
                          "bridge_session_id": b.get("bridge_session_id") or "", "title": b.get("title") or k}
        return k

    def resolve(self, key):
        return self.by_key.get(str(key).strip().lower())


def render_block(res, keymap, text="", now=None):
    """The SESSIONS block for the user message. `res` is a BriefsResult."""
    now = time.time() if now is None else now
    if not res.ok:
        return "SESSIONS: sessions unavailable (%s)" % (res.error or "unknown error")
    sess = res.sessions
    if not sess:
        return "SESSIONS: none listed" + (("; stale: " + ", ".join(res.stale_hosts)) if res.stale_hosts else "")
    order = {"needs": 0, "blocked": 1, "working": 2, "finished": 3}
    for b in sess:
        b["_cls"] = classify(b)
        b["_age"] = parse_when(b.get("last_event_at"), now)
    counts = {k: sum(1 for b in sess if b["_cls"] == k) for k in order}
    hit = matched_sessions(text, sess)
    ranked = sorted(sess, key=lambda b: (order[b["_cls"]], b["_age"] if b["_age"] is not None else 1e12))
    chosen = [b for b in ranked if (b["_host"], b["session_id"]) in hit]
    for b in ranked:
        if len(chosen) >= MAX_LINES:
            break
        if b not in chosen:
            chosen.append(b)
    chosen.sort(key=lambda b: (order[b["_cls"]], b["_age"] if b["_age"] is not None else 1e12))
    head = "SESSIONS (%d total: %d need him, %d blocked or errored, %d working, %d finished)" % (
        len(sess), counts["needs"], counts["blocked"], counts["working"], counts["finished"])
    lines = [head]
    if res.stale_hosts:
        lines.append("Note: data from %s is stale." % ", ".join(res.stale_hosts))
    for b in chosen:
        k = keymap.key_for(b)
        full = b["_cls"] in ("needs", "blocked") or (b["_host"], b["session_id"]) in hit
        parts = [k, b["_cls"].upper() if b["_cls"] != "needs" else "NEEDS HIM",
                 'title "%s"' % _one_line(b.get("title"), 80)]
        if b.get("project"):
            parts.append("project %s" % _one_line(b.get("project"), 40))
        if len(set(x["_host"] for x in sess)) > 1:
            parts.append("on %s" % b["_label"])
        parts.append("last activity %s" % ago(b["_age"]))
        pq = b.get("pending_question")
        if isinstance(pq, dict) and (pq.get("question") or pq.get("header")):
            opts = pq.get("options") or []
            opt_text = " / ".join(_one_line(o if isinstance(o, str) else (o.get("label") if isinstance(o, dict) else o), 60)
                                  for o in opts[:6])
            parts.append('asks "%s"%s' % (_one_line(pq.get("question") or pq.get("header"), Q_CHARS),
                                           (" options: " + opt_text) if opt_text else ""))
        if b.get("last_assistant"):
            parts.append('last said "%s"' % _one_line(b["last_assistant"], A_CHARS if full else SHORT_A_CHARS))
        if full and b.get("last_user"):
            parts.append('he last asked "%s"' % _one_line(b["last_user"], U_CHARS))
        lines.append(" | ".join(parts))
    if len(chosen) < len(sess):
        lines.append("(%d more sessions not listed)" % (len(sess) - len(chosen)))
    return "\n".join(lines)
