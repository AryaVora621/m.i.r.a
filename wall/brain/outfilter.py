"""Streaming filter between the model's text and Mira's mouth.

Turns the raw text_delta pieces into speech pieces: decides within the first few characters whether the reply is the
`[[HERMES]]` escalation marker, removes `[[SEND <key>|<text>]]` lines (recorded, never spoken), removes any other stray
`[[...]]` marker, and replaces em and en dashes. Pure logic, no I/O.
"""

import re

HERMES_MARKER = "[[HERMES]]"
SEND_RE = re.compile(r"^SEND\s+(\S+?)\s*\|\s*(.*)$", re.S)
DASH_RE = re.compile(r"\s*[–—]\s*")
MAX_HELD = 600  # an opened `[[` that never closes is flushed (without the brackets) after this many characters


def clean_speech(s):
    s = DASH_RE.sub(", ", s)
    s = s.replace("*", "").replace("`", "")
    s = re.sub(r"\s*\n+\s*", " ", s)
    return s


class OutputFilter:
    def __init__(self):
        self.head = ""
        self.decided = False
        self.escalate = False
        self.buf = ""
        self.sends = []  # [(session_key, text)]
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
