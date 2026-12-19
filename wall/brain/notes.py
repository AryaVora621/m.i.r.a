"""The NOTES block of the CONTEXT: a fast local lookup in the owner's Obsidian vault, no model call.

When Arya asks about his projects, machines or decisions ("what's the status of RoboPet", "what printer settings do I
use") the brain finds the best one or two sections of a note under Projects/, Tools/ and Memories/ and prints them into
the user message, so haiku answers in two sentences instead of handing a 10 s turn to Hermes.

The index is in memory (note titles, headings, section text, token sets), rebuilt for changed files only, so a lookup
is a few milliseconds and never spawns a process (ripgrep costs 30 to 50 ms a start on this Mac mini and has no use
here). Credentials never get in: a Credentials-like heading drops its whole section at index time, and any line that
looks like a key, password, token, PIN or secret is dropped before the text is stored, so no later code path can leak
one. Only the scrubbed text lives in the index.
"""

import math
import os
import re
import threading
import time
from datetime import date, datetime

SUBDIRS = ("Projects", "Tools", "Memories")
MAX_CHARS = 1200  # section text in one block, as the owner asked
MAX_SECTIONS = 2
REFRESH_S = 30.0
MAX_FILE_BYTES = 400_000
MIN_SCORE = 9.0  # tuned on the real vault with the cases in tests/test_notes.py

STOP = frozenset((
    "a an the of to in on at for and or but is are was were be been am do does did have has had i me my mine we our you "
    "your it its this that these those what whats which who whom how when where why can could would should will shall "
    "tell about status please hey hi ok okay use using used get got give show say said any some there here with "
    "from by as if so than then just now still about up out off over into also very really much many more most one two "
    "know think need want like go going").split())

SECRET_HEADING = re.compile(
    r"credential|password|passcode|passwd|secret|token|api[ _-]?key|\bkeys\b|login|\bpin\b|private key|ssh key|"
    r"\bauth(entication)?\b|certificate|cookie", re.I)
SECRET_WORDS = re.compile(
    # A password-like noun with a value after it ("password is x", "passphrase: x", "api key = x", "secret `x`"). Prose that
    # only mentions one ("keeps password-only login", "rotate the SRT passphrase") is kept: it holds no value.
    r"\b(pass(word|code|wd|phrase)|pwd?|secret|api[ _-]?key|apikey|private[ _-]?key|client[ _-]?secret)s?\b"
    r"(?:[^.\n]{0,40}?(?:=|:|\bis\b|\bwas\b|\bare\b)\s*\S|[^.\n]{0,40}`)|"
    r"bearer\s+\S|credentials?\s*[:=]|"
    r"\b(token|key|pin)s?\s*(is|=|:)\s*\S*\d|\b(token|key)s?\s+(is|are|value)\b|"
    r"\bpin\b[^.\n]{0,24}\d{3,}", re.I)
SECRET_SHAPES = re.compile(
    r"sk-[A-Za-z0-9_\-]{16,}|gh[pousr]_[A-Za-z0-9]{16,}|github_pat_\w{16,}|xox[abprs]-[\w\-]{8,}|AKIA[0-9A-Z]{12,}|"
    r"AIza[0-9A-Za-z_\-]{20,}|eyJ[A-Za-z0-9_\-]{12,}\.|-----BEGIN|[A-Z][A-Z0-9_]{3,}=[^\s=]{8,}|"
    r"\b[0-9a-fA-F]{32,}\b|[A-Za-z0-9+/_\-]{28,}={0,2}")
LONG_MIXED = re.compile(r"[A-Za-z0-9+/_\-=]{24,}")

HEADING = re.compile(r"^(#{1,4})\s+(.+?)\s*#*\s*$")
STATUS_QUERY = re.compile(r"\b(status|progress|state|next|where|stand|standing|going|doing|done|left|current)\b", re.I)
LOG_HEADING = re.compile(r"\b(log|history|progress|timeline|changelog)\b", re.I)
STATUS_HEADING = re.compile(r"\b(status|progress|state|next|current|overview|for future agents|summary)\b", re.I)
QUESTION_START = re.compile(
    r"^(what|which|who|whom|where|when|how|is|are|was|were|did|does|do|can you tell|could you tell|tell me|remind me|"
    r"give me|show me|any|has|have|should)\b", re.I)
GREETING = re.compile(r"^\s*((hey|hi|ok|okay)[ ,]+)?mira[ ,]*", re.I)
ASK_RE = re.compile(
    r"\b(status of|what'?s the status|how'?s|how is|where is|where are|what did|did we|do we|what do i|what do we|"
    r"which|who|what are my|what'?s my|what is my|remind me|decided|decision|settings|setup|tell me about|"
    r"what'?s going on with|what happened|next step|next action)\b", re.I)


def stem(w):
    if w.startswith(("decid", "decis")):
        return "decision"
    if len(w) > 4 and w.endswith("ies"):
        return w[:-3] + "y"
    if len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
        return w[:-1]
    return w


def tokens(s, title=False):
    if title:  # "OrcaSlicer" and "roboPet" are two words; a date in a title says nothing about the topic
        s = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", s or "")
    out = [stem(w) for w in re.findall(r"[a-z0-9]+", (s or "").lower()) if w not in STOP and len(w) > 1]
    return [w for w in out if not (title and w.isdigit())]


# Words he says that a note says another way. Weighted at half: they widen a match, they never make one alone.
EXPAND = {"setting": ("profile", "slicer", "slicing"), "slicing": ("slicer", "orca"), "slicer": ("slicing", "orca"),
          "slice": ("slicer", "orca"), "status": ("progress",), "progress": ("status",), "robot": ("robotics",)}


def squash(s):
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def scrub_line(line):
    """The line, or None when it looks like it holds a credential."""
    if SECRET_WORDS.search(line):
        return None
    for m in SECRET_SHAPES.finditer(line):
        chunk = m.group(0)
        # Prose and paths are long too: only a run that mixes letters and digits (or is a named prefix) is a secret.
        if re.search(r"\d", chunk) and re.search(r"[A-Za-z]", chunk):
            return None
        if re.match(r"sk-|gh[pousr]_|github_pat_|xox|AKIA|AIza|eyJ|-----BEGIN", chunk):
            return None
    return line


def clean_text(s):
    s = re.sub(r"\[\[([^\]|]*\|)?([^\]]*)\]\]", r"\2", s)  # wikilinks keep their words
    s = re.sub(r"\*\*|__|`", "", s)
    s = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", s)  # markdown links keep the label, never the address
    s = re.sub(r"https?://\S+", "", s)
    return re.sub(r"[ \t]+", " ", s).strip()


def parse_note(raw, rel):
    """(meta, sections) from a note's text. sections = [(heading, text)]; credential sections and lines are gone."""
    lines = raw.split("\n")
    meta = {}
    i = 0
    if lines and lines[0].strip() == "---":
        for j in range(1, min(len(lines), 60)):
            if lines[j].strip() == "---":
                i = j + 1
                break
            m = re.match(r"^(\w[\w-]*):\s*(.*)$", lines[j])
            if m:
                meta[m.group(1).lower()] = m.group(2).strip().strip('"')
        else:
            i = 0
    sections, cur_head, cur_lines, skip_level, in_code = [], "", [], None, False

    def close():
        text = "\n".join(l for l in cur_lines if l).strip()
        if text and not (skip_level is not None):
            sections.append((cur_head, text))

    for line in lines[i:]:
        if line.strip().startswith("```"):
            in_code = not in_code
            continue
        if in_code:
            continue
        m = HEADING.match(line)
        if m:
            level = len(m.group(1))
            if skip_level is not None and level > skip_level:
                continue  # a sub-heading inside a credentials section stays out too
            close()
            skip_level = level if SECRET_HEADING.search(m.group(2)) else None
            cur_head, cur_lines = clean_text(m.group(2)), []
            continue
        if skip_level is not None:
            continue
        kept = scrub_line(line)
        if kept is None:
            continue
        kept = clean_text(kept)
        if kept and kept not in ("-", "*"):
            cur_lines.append(kept)
    close()
    return meta, sections


class Section:
    __slots__ = ("heading", "text", "toks", "head_toks")

    def __init__(self, heading, text):
        self.heading, self.text = heading, text
        self.head_toks = frozenset(tokens(heading, title=True))
        self.toks = frozenset(tokens(text)) | self.head_toks


class Note:
    __slots__ = ("rel", "title", "mtime", "meta", "sections", "title_toks", "title_key")

    def __init__(self, rel, mtime, raw):
        self.rel, self.mtime = rel, mtime
        base = os.path.splitext(os.path.basename(rel))[0]
        self.title = base
        self.meta, secs = parse_note(raw, rel)
        self.sections = [Section(h, t) for h, t in secs]
        self.title_toks = frozenset(tokens(base, title=True))
        self.title_key = squash(base)


class NotesIndex:
    """The vault index. `lookup()` never raises and never blocks on a rebuild longer than a stat sweep."""

    def __init__(self, root, subdirs=SUBDIRS, log=None):
        self.root, self.subdirs, self.log = root, subdirs, log
        self.notes = {}
        self.df = {}
        self.lock = threading.Lock()
        self.built_at = 0.0
        self.building = False
        self.ready = False
        self.guest = False
        self.generation = 0
        self.hidden_notes = set()

    def invalidate(self, note_ref=None, *, tombstone=False):
        """Fence in-flight rebuilds and hide deleted notes before source deletion."""
        with self.lock:
            self.generation += 1
            if tombstone and note_ref:
                self.hidden_notes.add(note_ref)
            self.notes = {}
            self.df = {}
            self.ready = False
            self.built_at = 0.0

    def set_guest(self, guest):
        self.guest = bool(guest)
        self.invalidate()

    # -- building --------------------------------------------------------------------------------------------------
    def _scan(self):
        found = {}
        for sub in self.subdirs:
            base = os.path.join(self.root, sub)
            for dirpath, dirnames, filenames in os.walk(base):
                dirnames[:] = [d for d in dirnames if not d.startswith(".")]
                for fn in filenames:
                    if not fn.endswith(".md") or fn.startswith("."):
                        continue
                    p = os.path.join(dirpath, fn)
                    try:
                        st = os.stat(p)
                    except OSError:
                        continue
                    if st.st_size <= MAX_FILE_BYTES:
                        found[p] = st.st_mtime
        return found

    def build(self):
        """(Re)index changed files. Safe to call from a thread; one build at a time."""
        with self.lock:
            if self.building:
                return
            self.building = True
            generation = self.generation
        try:
            found = self._scan()
            notes = dict(self.notes)
            for p in [p for p in notes if p not in found]:
                del notes[p]
            for p, mt in found.items():
                old = notes.get(p)
                if old is not None and old.mtime == mt:
                    continue
                try:
                    with open(p, "r", encoding="utf-8", errors="replace") as f:
                        raw = f.read()
                except OSError:
                    continue
                notes[p] = Note(os.path.relpath(p, self.root), mt, raw)
            df = {}
            for n in notes.values():
                seen = set(n.title_toks)
                for s in n.sections:
                    seen |= s.toks
                for t in seen:
                    df[t] = df.get(t, 0) + 1
            with self.lock:
                if generation == self.generation and not self.guest:
                    self.notes, self.df, self.built_at, self.ready = notes, df, time.monotonic(), True
        except Exception as e:
            if self.log:
                self.log.write(route="notes_error", error=type(e).__name__)
        finally:
            with self.lock:
                self.building = False

    def start(self):
        threading.Thread(target=self.build, daemon=True).start()

    def _maybe_refresh(self):
        if time.monotonic() - self.built_at > REFRESH_S and not self.building:
            threading.Thread(target=self.build, daemon=True).start()  # the next lookup sees changed files

    # -- searching -------------------------------------------------------------------------------------------------
    def _idf(self, t, n_docs):
        return math.log(1.0 + n_docs / (1.0 + self.df.get(t, 0)))

    def search(self, text, prefer=None):
        """[(score, note, section)] best first, or []. `prefer` is a note path that gets a follow-up bonus."""
        text = GREETING.sub("", text or "")
        q = list(dict.fromkeys(tokens(text)))
        if not q:
            return []
        with self.lock:
            if self.guest:
                return []
            notes = {p: n for p, n in self.notes.items() if n.rel not in self.hidden_notes}
            n_docs = max(1, len(notes))
        qkey = squash(text)
        status_q = bool(STATUS_QUERY.search(text))
        scored = []
        idf = {t: self._idf(t, n_docs) for t in q}
        for t in list(q):
            for x in EXPAND.get(t, ()):
                if x not in idf:
                    q.append(x)
                    idf[x] = 0.5 * self._idf(x, n_docs)
        for path, n in notes.items():
            tit = sum(idf[t] for t in q if t in n.title_toks)
            tit_frac = (len([t for t in q if t in n.title_toks]) / len(n.title_toks)) if n.title_toks else 0.0
            squashed = len(n.title_key) >= 5 and n.title_key in qkey
            title_score = 0.0
            if squashed or tit_frac >= 0.5:
                title_score = 8.0 + 2.0 * tit + (6.0 if squashed else 0.0)
            elif tit:
                title_score = 1.5 * tit
            if path == prefer:
                title_score += 7.0
            for s in n.sections:
                body = sum(idf[t] for t in q if t in s.toks)
                head = sum(idf[t] for t in q if t in s.head_toks)
                score = title_score + body + 1.5 * head
                if status_q and STATUS_HEADING.search(s.heading or "For Future Agents"):
                    score += 1.5
                if score > 0:
                    scored.append((score, n, s))
        scored.sort(key=lambda r: -r[0])
        return scored

    # -- the block -------------------------------------------------------------------------------------------------
    def lookup(self, text, prefer=None, min_score=MIN_SCORE):
        """(block, note_path) or ("", None). Raises nothing."""
        try:
            if not self.guest:
                self._maybe_refresh()
            with self.lock:
                if not self.ready or self.guest:
                    return "", None
                generation = self.generation
            hits = self.search(text, prefer)
            if not hits:
                return "", None
            top = hits[0][0]
            ask = bool(ASK_RE.search(text) or QUESTION_START.search(GREETING.sub("", text))
                       or prefer is not None)  # a follow-up on the last note is a question about it
            # A bare topic word ("play some music") is not a question about the vault: without a question word only a
            # long, distinctive title counts.
            if top < min_score or (not ask and not (top >= min_score + 6.0 and hits[0][1].title_key
                                                    and len(hits[0][1].title_key) >= 6 and hits[0][1].title_key in squash(text))):
                return "", None
            picked = [hits[0]]
            for score, n, s in hits[1:]:
                if len(picked) >= MAX_SECTIONS:
                    break
                same = n is picked[0][1]
                if s is picked[0][2]:
                    continue
                if score >= (0.55 if same else 0.8) * top:
                    picked.append((score, n, s))
            block = render_block(picked)
            with self.lock:
                if self.guest or generation != self.generation:
                    return "", None
                return block, picked[0][1].rel
        except Exception as e:
            if self.log:
                self.log.write(route="notes_error", error=type(e).__name__)
            return "", None


def _age_words(d):
    try:
        days = (date.today() - datetime.strptime(d[:10], "%Y-%m-%d").date()).days
    except (ValueError, TypeError):
        return ""
    if days <= 0:
        return "updated today"
    if days == 1:
        return "updated yesterday"
    return "updated %s, %d days ago" % (d[:10], days)


def render_block(picked):
    """The NOTES block. picked = [(score, note, section)], at most MAX_SECTIONS, section text capped to MAX_CHARS."""
    lines = ["NOTES (from his vault; may be out of date)"]
    budget = MAX_CHARS
    seen_notes = []
    for idx, (_, n, s) in enumerate(picked):
        if n not in seen_notes:
            seen_notes.append(n)
            meta = n.meta
            head = "%s (%s" % (n.title, os.path.dirname(n.rel))
            when = _age_words(meta.get("last_verified") or meta.get("updated") or "")
            if when:
                head += ", " + when
            if meta.get("status"):
                head += ", status " + meta["status"][:20]
            head += ")"
            if meta.get("next_action") and idx == 0:
                head += " next action: " + clean_text(meta["next_action"])[:200]
            lines.append(head)
        share = budget if idx == len(picked) - 1 else budget * 2 // 3
        text = s.text
        if len(text) > share:
            if LOG_HEADING.search(s.heading):  # a log reads oldest first: the newest lines answer "what's the status"
                cut = text[-share:]
                if "\n" in cut:
                    cut = cut[cut.find("\n") + 1:]
                text = "... " + cut.lstrip()
            else:
                cut = text[:share]
                if "\n" in cut:
                    cut = cut[: cut.rfind("\n")]
                text = cut.rstrip() + " ..."
        budget -= len(text)
        lines.append(("%s: " % s.heading if s.heading else "") + text.replace("\n", " | "))
        if budget <= 80:
            break
    return "\n".join(lines)


class FactStore:
    """Owned fact blocks in the private ledger; remote note writes use a trusted adapter.

    Tombstones are durable and never returned by retrieval, even when the writer is offline.
    """
    def __init__(self, task_store):
        self.store = task_store
        with self.store.transaction() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS memory_facts (
                fact_id TEXT PRIMARY KEY, scope TEXT NOT NULL, body TEXT NOT NULL,
                hidden INTEGER NOT NULL DEFAULT 0)''')

    def save(self, fact, *, hidden=False):
        from tasks import canonical
        with self.store.transaction() as db:
            db.execute('INSERT INTO memory_facts VALUES (?,?,?,?)',
                       (fact['fact_id'], fact['scope'], canonical(fact), int(hidden)))

    def reveal(self, fact_id):
        with self.store.transaction() as db:
            db.execute('UPDATE memory_facts SET hidden=0 WHERE fact_id=? AND hidden!=2', (fact_id,))

    def get(self, fact_id, *, include_hidden=False):
        import json
        with self.store.lock:
            row = self.store.db.execute('SELECT body,hidden FROM memory_facts WHERE fact_id=?',
                                        (fact_id,)).fetchone()
            return json.loads(row[0]) if row and (include_hidden or not row[1]) else None

    def retrieve(self, scope):
        import json
        with self.store.lock:
            return [json.loads(r[0]) for r in self.store.db.execute(
                'SELECT body FROM memory_facts WHERE scope=? AND hidden=0 ORDER BY rowid', (scope,))]

    def tombstone(self, fact_id):
        with self.store.transaction() as db:
            db.execute('UPDATE memory_facts SET hidden=2 WHERE fact_id=?', (fact_id,))

    def hidden(self):
        import json
        with self.store.lock:
            return [json.loads(r[0]) for r in self.store.db.execute(
                'SELECT body FROM memory_facts WHERE hidden=2')]
