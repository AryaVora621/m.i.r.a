"""Streaming filter between the model's text and Mira's mouth.

Turns the raw text_delta pieces into speech pieces: decides within the first few characters whether the reply is the
`[[HERMES]]` escalation marker, removes `[[SEND <key>|<text>]]` lines (recorded, never spoken), turns
`[[SCREEN answer|title|lines]]` and `[[SCREEN list|title|items]]` into a screen action for the wall (recorded, never
spoken), removes any other stray `[[...]]` marker, and replaces em and en dashes. Pure logic, no I/O.
"""

import re

HERMES_MARKER = "[[HERMES]]"
SEND_RE = re.compile(r"^SEND\s+(\S+?)\s*\|\s*(.*)$", re.S)
DASH_RE = re.compile("\\s*[\u2013\u2014]\\s*")
SCREEN_RE = re.compile(r"^SCREEN\s+(answer|list)\s*\|([^|]*)\|(.*)$", re.S | re.I)
# Agent OS's answer and list templates refuse angle brackets and URLs and cap every string; these caps are tighter.
SCREEN_TITLE_CHARS, SCREEN_LINE_CHARS, ANSWER_LINES, LIST_ITEMS = 80, 110, 3, 8
URL_RE = re.compile(r"(?:https?:|//)\S*", re.I)
MAX_HELD = 600  # an opened `[[` that never closes is flushed (without the brackets) after this many characters


def clean_speech(s):
    s = DASH_RE.sub(", ", s)
    s = s.replace("*", "").replace("`", "")
    s = re.sub(r"\s*\n+\s*", " ", s)
    return s


def _screen_text(s, cap):
    """One screen string: no angle brackets or addresses (the hook route refuses them), dashes as commas, capped."""
    s = URL_RE.sub(" ", re.sub(r"</?[a-zA-Z][^<>]*>", " ", s).replace("<", " ").replace(">", " "))
    s = DASH_RE.sub(", ", s).replace("*", "").replace("`", "")
    return re.sub(r"\s+", " ", s).strip()[:cap].strip()


def screen_action(kind, title, body):
    """The done event's screen action for a SCREEN marker, shaped as Agent OS's answer and list templates take it, or
    None when there is nothing to show. answer: question is the title, answer is up to three short lines (one per line
    of text); list: up to eight items."""
    kind = kind.lower()
    parts = [_screen_text(x, SCREEN_LINE_CHARS) for x in re.split(r"[;\n]", body)]
    parts = [x for x in parts if x]
    if not parts:
        return None
    title = _screen_text(title, SCREEN_TITLE_CHARS) or ("Answer" if kind == "answer" else "List")
    if kind == "answer":
        return {"type": "screen", "template": "answer", "data": {"question": title, "answer": "\n".join(parts[:ANSWER_LINES])}}
    return {"type": "screen", "template": "list", "data": {"title": title, "items": [{"text": x} for x in parts[:LIST_ITEMS]]}}


class OutputFilter:
    def __init__(self):
        self.head = ""
        self.decided = False
        self.escalate = False
        self.buf = ""
        self.sends = []  # [(session_key, text)]
        self.screens = []  # screen actions from [[SCREEN ...]] markers, in order
        self.dropped = 0  # markers removed that were not SEND or HERMES
        self.started = False

    def feed(self, piece):
        """Speech pieces (a list of strings, possibly empty) that may be spoken now. Check `escalate` afterwards."""
        if self.escalate or not piece:
            return []
        if not self.decided:
            self.head += piece
            s = self.head.lstrip()
            # Hold only while the text could still become the marker; anything else is released at once.
            if len(s) < len(HERMES_MARKER) and HERMES_MARKER.startswith(s):
                return []
            self.decided = True
            if s.startswith(HERMES_MARKER):
                self.escalate = True
                return []
            piece, self.head = self.head, ""
        return self._scan(piece)

    def finish(self):
        """Flush at the end of the turn. A held, unterminated marker is dropped, never spoken."""
        out = []
        if not self.decided:
            self.decided = True
            s = self.head.lstrip()
            self.head = ""
            if s and not s.startswith("[["):
                out = self._scan(s)
            elif s:
                self.dropped += 1
        if self.escalate:
            return []
        if self.buf:
            tail = self.buf
            self.buf = ""
            if tail.startswith("[["):
                self.dropped += 1
            elif tail != "[":
                out.extend(self._emit(tail))
        return out

    def _scan(self, piece):
        out = []
        self.buf += piece
        while True:
            i = self.buf.find("[[")
            if i < 0:
                keep = ""
                if self.buf.endswith("["):  # could be the first half of "[["
                    keep, self.buf = "[", self.buf[:-1]
                out.extend(self._emit(self.buf))
                self.buf = keep
                return out
            out.extend(self._emit(self.buf[:i]))
            rest = self.buf[i:]
            j = rest.find("]]", 2)
            if j < 0:
                if len(rest) > MAX_HELD:
                    out.extend(self._emit(rest[2:]))
                    self.dropped += 1
                    rest = ""
                self.buf = rest
                return out
            self._marker(rest[2:j])
            rest = rest[j + 2:]
            if rest.startswith("\n"):
                rest = rest[1:]
            self.buf = rest

    def _marker(self, inner):
        m = SEND_RE.match(inner.strip())
        if m:
            self.sends.append((m.group(1), m.group(2).strip()))
            return
        m = SCREEN_RE.match(inner.strip())
        action = screen_action(m.group(1), m.group(2), m.group(3)) if m else None
        if action:
            self.screens.append(action)
        else:
            self.dropped += 1

    def _emit(self, text):
        text = clean_speech(text)
        if not self.started:
            text = text.lstrip()
        if not text:
            return []
        self.started = True
        return [text]
