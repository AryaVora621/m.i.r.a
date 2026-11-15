import os
import time

import pytest

import notes as N
from conftest import wait_for

ROBOPET = """---
id: proj_robopet
type: project
status: active
updated: 2026-10-29T01:18:08
last_verified: 2026-10-29
next_action: "Wire null-modem UART between Pico and Zero; mount 8 servos."
---
## For Future Agents
- **Purpose:** Quadruped robotic pet companion.

## Overview
A quadruped on a Pico and a Pi Zero 2W. See [[Sovol SV08]] and [link](https://example.com/secret-path).

## Credentials
- wifi password: hunter2hunter2
- Pi login: pi / raspberry
### Sub credentials
- extra line that must never appear

## Progress Log
- 2026-10-20 wired the servos
- 2026-10-28 PETG shell printed; api key: sk-abcdefghijklmnopqrstuvwx
- 2026-10-29 token = ghp_abcdefghijklmnopqrstuvwxyz0123456789 set in env
- 2026-10-29 PIN 482913 for the door
- GITHUB_TOKEN=abcd1234efgh5678 in the shell
- 2026-10-29 gimbal PID tuned by hand on the dashboard
"""
SV08 = """---
status: active
updated: 2026-11-06
---
## For Future Agents
- The Sovol SV08 runs Klipper with Moonraker on port 7125.

## Slicing
Use the 0.32 mm Standard profile in OrcaSlicer, tree supports, PETG at 240 C.

```
password: nope
## Not a heading
```

## Secrets
- the admin password is correct-horse-battery
"""
DECISION = """---
status: active
updated: 2026-10-29
---
## For Future Agents
- Owner chose password-only login and left the SV08 open on the home network.
"""


@pytest.fixture
def vault(tmp_path):
    root = tmp_path / "vault"
    for rel, body in {"Projects/roboPet.md": ROBOPET, "Tools/Hardware/Sovol SV08.md": SV08,
                      "Memories/Decisions/Printer access decisions 2026-10-29.md": DECISION,
                      "Logbook/2026-11-14.md": "## Day\n- the SV08 was secretly outside the vault scope\n",
                      "Inbox/robopet notes.md": "## RoboPet\nsecret inbox text\n"}.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body, encoding="utf-8")
    for n in range(60):  # idf means little in a three-note vault: pad it to a size where the scores read like the real one
        (root / "Projects" / ("Filler %d.md" % n)).write_text(
            "## Overview\nA project about thing%d and widget%d with some words about builds and tests.\n" % (n, n * 7),
            encoding="utf-8")
    return str(root)


@pytest.fixture
def ix(vault):
    i = N.NotesIndex(vault)
    i.build()
    return i


def everything(ix):
    return "\n".join(s.text + "\n" + s.heading for n in ix.notes.values() for s in n.sections)


def test_only_the_three_folders_are_indexed(ix):
    rels = sorted(n.rel for n in ix.notes.values() if "Filler" not in n.rel)
    assert rels == ["Memories/Decisions/Printer access decisions 2026-10-29.md", "Projects/roboPet.md",
                    "Tools/Hardware/Sovol SV08.md"]


def test_credentials_never_enter_the_index(ix):
    text = everything(ix)
    for bad in ("hunter2", "raspberry", "extra line that must never", "sk-abcdef", "ghp_", "482913", "abcd1234efgh",
                "correct-horse", "password: nope", "Credentials", "Secrets", "Sub credentials"):
        assert bad not in text, bad
    assert "wired the servos" in text and "gimbal PID tuned" in text  # the safe lines of the same section survive
    assert "PETG shell printed" not in text  # that line carried an API key, so the whole line goes
    assert "Not a heading" not in text  # fenced code is not parsed as structure and not kept either


def test_prose_that_only_mentions_a_password_is_kept_but_a_value_is_not(ix):
    assert "password-only login" in everything(ix)  # no value in it: a decision note must stay readable
    assert "correct-horse" not in everything(ix)


def test_links_keep_words_not_addresses(ix):
    text = everything(ix)
    assert "Sovol SV08" in text and "example.com" not in text and "[[" not in text and "**" not in text


def test_status_question_gets_next_action_and_the_newest_log(ix):
    block, path = ix.lookup("what's the status of RoboPet")
    assert path == "Projects/roboPet.md"
    assert block.startswith("NOTES (from his vault; may be out of date)")
    assert "status active" in block and "17 days ago" not in block or "days ago" in block
    assert "next action: Wire null-modem UART" in block
    assert "hunter2" not in block


def test_the_lookup_block_stays_under_the_cap(vault):
    big = "## Overview\n" + "\n".join("- line %d about the bigbot project with plenty of words in it" % i for i in range(200))
    with open(os.path.join(vault, "Projects", "BigBot.md"), "w") as f:
        f.write("---\nstatus: active\n---\n" + big)
    i = N.NotesIndex(vault)
    i.build()
    block, path = i.lookup("what's the status of bigbot")
    assert path == "Projects/BigBot.md"
    body = "\n".join(block.split("\n")[2:])
    assert len(body) <= N.MAX_CHARS + 200


def test_a_log_section_is_cut_from_the_end(vault):
    log = "## Progress Log\n" + "\n".join("- entry %03d for the longlog project" % i for i in range(120))
    with open(os.path.join(vault, "Projects", "LongLog.md"), "w") as f:
        f.write(log)
    i = N.NotesIndex(vault)
    i.build()
    block, _ = i.lookup("what's the status of longlog")
    assert "entry 119" in block and "entry 000" not in block


def test_setting_question_finds_the_slicing_section(ix):
    block, path = ix.lookup("what slicing settings do I use")
    assert path == "Tools/Hardware/Sovol SV08.md" and "0.32 mm Standard profile" in block


def test_decision_question_finds_the_decision_note(ix):
    _, path = ix.lookup("what did we decide about printer access")
    assert path == "Memories/Decisions/Printer access decisions 2026-10-29.md"


@pytest.mark.parametrize("text", [
    "what's the capital of france", "what time is it", "tell me a joke", "hey mira", "what is twelve times twelve",
    "play some robopet music", "thanks", "what's the weather",
])
def test_unrelated_text_gets_no_block(ix, text):
    assert ix.lookup(text) == ("", None)


def test_a_bare_topic_word_is_not_a_question(ix):
    assert ix.lookup("sovol")[0] == ""  # short, no question: nothing
    assert ix.lookup("tell me about the sovol sv08")[1] == "Tools/Hardware/Sovol SV08.md"


def test_not_ready_means_no_block(vault):
    i = N.NotesIndex(vault)
    assert i.lookup("what's the status of RoboPet") == ("", None)


def test_missing_dir_is_fine(tmp_path):
    i = N.NotesIndex(str(tmp_path / "nope"))
    i.build()
    assert i.lookup("what's the status of RoboPet") == ("", None)


def test_changed_files_are_picked_up(vault, ix):
    p = os.path.join(vault, "Projects", "roboPet.md")
    with open(p, "a") as f:
        f.write("\n## Update\n- 2026-11-15 the gimbal now holds level in the newestupdate test\n")
    os.utime(p, (time.time() + 5, time.time() + 5))
    ix.build()
    assert "newestupdate" in everything(ix)


def test_lookup_is_fast(ix):
    t = time.perf_counter()
    for _ in range(20):
        ix.lookup("what's the status of RoboPet")
    assert (time.perf_counter() - t) / 20 < 0.15


def test_follow_up_prefers_the_last_note(ix):
    _, path = ix.lookup("what's the status of RoboPet")
    block, p2 = ix.lookup("and the progress log?", prefer=path)
    assert p2 == path and "gimbal PID tuned" in block


def test_scrub_line_unit():
    keep = ["Port 7125 on the SV08", "Wi-Fi is the guest profile", "the pin is a standard hobby servo",
            "Agent OS keeps password-only login for the Browser page until he enrols two-factor",
            "rotate the SRT passphrase, run the supervised stream test", "Key constraints: gerald is an initialized git repo",
            "Claude Token Optimization token usage: down 40 percent"]
    drop = ["Bearer abcdefghijklmnop", "PASSWORD: x", "pin 4821 on the keypad", "ANTHROPIC_API_KEY=abc12345xyz",
            "sk-ant-api03-abcdefghijklmnopqrstuvwxyz", "token is 8f3a9c1d22b94e6f", "-----BEGIN PRIVATE KEY-----",
            "hash 0123456789abcdef0123456789abcdef0123", "Pi password: hunter2", "wifi password is correct-horse-battery",
            "the admin passphrase = blue sky 77", "password for the Pi is raspberry2", "the SV08 login password `pi123`",
            "client secret: abc", "secret `abc`"]
    for k in keep:
        assert N.scrub_line(k) == k, k
    for d in drop:
        assert N.scrub_line(d) is None, d


# ---------------------------------------------------------------------------------------------- through the service

def content(r):
    return r.fake("turn")[-1]["content"]


def test_notes_block_reaches_the_model_and_the_log(rig, vault):
    r = rig(notes_dir=vault)
    assert wait_for(lambda: r.engine.notes.ready)
    t = r.turn("what's the status of RoboPet")
    assert t.names[-1] == "done"
    c = content(r)
    assert "\nNOTES (from his vault; may be out of date)\nroboPet (Projects" in c
    assert c.rstrip().endswith("ARYA SAID: what's the status of RoboPet")
    assert "hunter2" not in c and "482913" not in c
    assert "SESSIONS" not in c  # "status of" alone does not open the sessions block when a note answers
    rec = [l for l in r.log_lines() if l.get("notes")][-1]
    assert rec["notes"] == "roboPet.md" and rec["ms_notes"] < 150


def test_session_words_still_get_the_sessions_block(rig, vault):
    r = rig(notes_dir=vault)
    assert wait_for(lambda: r.engine.notes.ready)
    r.turn("what's the status of my claude sessions")
    c = content(r)
    assert "SESSIONS" in c and "NOTES" not in c


def test_unrelated_turn_has_no_notes(rig, vault):
    r = rig(notes_dir=vault)
    assert wait_for(lambda: r.engine.notes.ready)
    r.turn("what time is it")
    assert "NOTES" not in content(r)


def test_notes_off_when_dir_empty(rig):
    r = rig()
    assert r.engine.notes is None
    r.turn("what's the status of RoboPet")
    assert "NOTES" not in content(r)
