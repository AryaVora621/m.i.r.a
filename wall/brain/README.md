# mira-brain

A small stdlib-only Python service (3.9 and newer, no pip) that answers Mira's voice turns through warm Claude Code
processes. Hermes spawns a new Claude CLI for every model call (7 to 27 s a turn); mira-brain keeps `claude -p
--input-format stream-json` processes alive on the Mac mini, so the first spoken word arrives about 1 s after the question.
Hermes stays as the fallback: the service answers `escalate` for anything that needs tools, and the listener hands that
turn to Hermes. The API is fixed in `CONTRACT.md` in this folder.

## API (127.0.0.1 and the Tailscale address, port 8771; bearer token on every route)

- `GET /health` -> `{"ok": true, "warm": n, "model": "haiku", "claude_version": "2.1.319"}`
- `POST /v1/turn` `{"text", "conversation", "source": "voice"}` -> server-sent events: `meta` first, any number of `delta`,
  then exactly one of `done` (`text`, `ms_first_token`, `ms_total`, `actions`), `escalate` (before any delta) or `error`.
  Hanging up cancels the turn (the process is killed and the spare takes over).

## How a turn goes

1. `confirm step`: if the conversation has a pending dictated answer (60 s) and the text is "send / send it / yes send /
   yes send it / confirm", the relay runs and the reply is `Sent to <title>.` ("cancel / no / dont send / never mind" gives
   `Not sent.`). Any other text drops the pending answer. No model call.
2. Context: the user line is `CONTEXT (local time Saturday, 16:49)`, an optional `SESSIONS` block, then `ARYA SAID: <text>`.
   The block appears only for session-looking questions or when a word of a session title or project is spoken. It comes
   from Agent OS `GET /api/hooks/sessions/briefs` (10 s cache, 1.5 s timeout; on failure the block says "sessions
   unavailable").
2b. Two more context blocks, both built locally with no model call (added 2026-11-15, see "Day facts" and "Notes" below):
   `DAY` (weather, calendar, school, printers) and `NOTES` (the best sections of his vault notes), each only when the text
   looks related. Order in the message: CONTEXT line, SESSIONS, DAY, NOTES, `ARYA SAID: <text>`.
3. The model (haiku, no tools) answers. `[[HERMES]]` becomes `escalate`; a `[[SEND s2|text]]` line is never spoken and
   becomes the pending answer; em and en dashes, markdown stars and stray `[[...]]` markers are stripped.
   A reply may end with `[[SCREEN answer|<title>|<up to 3 lines separated by ;>]]` or `[[SCREEN list|<title>|item;item]]`:
   the line is never spoken and arrives as a `screen` action in the `done` event (see CONTRACT.md); the listener puts it on
   the wall. Use it for "put the formula on the screen" style requests that are a short answer or list.
4. An `escalate` event carries `context` (the last 3 answered exchanges of the conversation) so Hermes is not blind.

## Day facts (the DAY block)

`daycontext.py`. The listener answers "what's the weather" itself, so a follow-up ("and tomorrow?", "when is the physics
test?", "is the print done yet?") used to reach the brain with no data and escalate. Now the brain reads the same four
topics from Agent OS (`GET <agentos_url>/api/hooks/quick/{weather,calendar,school,printers}`, bearer token from
`quick_token_file`, default `~/.config/mira-brain/quick.token`, which the orchestrator copies from Agent OS's
`quick.token`; the route allows loopback and Tailscale peers, never the tunnel or the LAN). Per topic: 60 s cache
(`quick_cache_s`), 1.5 s timeout (`quick_timeout_s`), stale topics fetched in parallel, a failed topic is not retried for
15 s (`quick_retry_s`) so a dead route never costs every turn its timeout, and one blip keeps the last good reading for 3
cache periods. The block is added when the text names a topic (keywords), a day word ("tomorrow", "this week": calendar and
school), or is a short follow-up that names nothing ("and tomorrow?": the previous turn's topics, or all four). A failed
topic reads `unavailable` and the prompt tells the model to hand over. No token file or `agentos_url` = no DAY block, the old
behaviour. The log gets `day` (topics) and `ms_day`.

## Notes (the NOTES block)

`notes.py`. For a question about his projects, machines, people or decisions the brain searches the vault clone
(`notes_dir`, default `~/Desktop/Personal Projects/obsidianVault`, `""` turns it off) under Projects/, Tools/ and Memories/
only, and prints the best 1 or 2 sections (at most 1200 characters, plus the note title, folder, date, status and the
frontmatter `next_action`) as `NOTES`. The index is in memory (about 560 ms to build at start, then changed files only,
checked every 30 s), a lookup takes 2 to 12 ms (target 150), and no process is spawned: ripgrep costs 30 to 50 ms per start
on this machine and the in-memory index beats it. Scoring: title words and the squashed title ("RoboPet"), headings, then
body words, idf weighted; a question word is required (or a long exact title); a follow-up ("and the next step?") prefers
the note the previous turn quoted. Log sections (Progress Log) are cut from the end so the newest lines survive.
Credentials never get in: a heading that names credentials, passwords, secrets, tokens, keys, login or auth drops its whole
section (sub-headings too) at index time, and any line with a password-like word followed by a value, a bearer, an API key,
a PIN, a key prefix (sk-, ghp_, xox, AKIA...), an env assignment or a long random-looking token is dropped before the text
is stored, so no later code path can leak one. Links keep their words, never the address. The model is told the notes may be
stale and to hand over when they do not hold the answer or when something must be written. The log gets `notes` (the file
name) and `ms_notes`. When a note answers, "status of" alone no longer opens the SESSIONS block (explicit session words still do).

Speed: `effort` (config, default `"low"`, passed as `claude --effort`) stops haiku from thinking for 2 to 4 s before most
non-trivial answers: over 10 turns the median first word went from 4.5 s (ELO question) and 2.5 s (the follow-up formula
question) to 1.4 s and 1.2 s with the same answers. `""` leaves the CLI default. `MAX_THINKING_TOKENS=0`, `--max-thinking-tokens 0`,
`--thinking disabled`, `CLAUDE_CODE_DISABLE_THINKING=1` and `alwaysThinkingEnabled=false` were all tried on CLI 2.1.319 and
none of them stopped the thinking. A restart is needed (the warm processes carry the old flags).

The persona is `wall/MIRA_WALL_IDENTITY.md` (loaded at start, not copied) plus `prompt.md` (the voice rules), passed as
`--system-prompt`. Editing either needs a restart (the spare and bound processes already carry the old text).

## Files

`brain.py` (CLI, `init`, `serve`, `selftest`, `ask`), `server.py` (HTTP and SSE), `engine.py` (turn logic), `pool.py`
(warm processes), `outfilter.py` (marker and dash filter), `sessions.py` (briefs fetch and rendering), `daycontext.py`
(DAY block), `notes.py` (NOTES block), `relay.py`,
`common.py` (config), `prompt.md`, `brain.example.json`, `deploy/com.aryavora.mira-brain.plist.tmpl`, `tests/`.

## Install on the Mac mini (not done by the build; needs the owner's yes)

```
cd <repo>/wall/brain
python3 brain.py init                                  # makes ~/.config/mira-brain/token (0600), prints only the path
mkdir -p ~/.config/mira-brain && cp brain.example.json ~/.config/mira-brain/config.json
# put the Agent OS bearer for the briefs route in ~/.config/mira-brain/briefs.token (0600)
# put Agent OS's quick token (pi quick.token) in ~/.config/mira-brain/quick.token (0600); agentos_url must be the tailnet one
python3 brain.py selftest                              # must print SELFTEST OK
sed -e "s#@PYTHON@#/usr/local/bin/python3#" -e "s#@REPO@#<repo path>#" -e "s#@HOME@#$HOME#g" \
    -e "s#@CONFIG@#$HOME/.config/mira-brain/config.json#" deploy/com.aryavora.mira-brain.plist.tmpl \
    > ~/Library/LaunchAgents/com.aryavora.mira-brain.plist
mkdir -p ~/Library/Logs/mira-brain ~/.local/state/mira-brain
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.aryavora.mira-brain.plist
python3 brain.py ask "what time is it" --config ~/.config/mira-brain/config.json
```

The listener's `brain.fast` plugin reads the same token file (copy it to the Pi; it is never printed or logged).

## Rollback

`launchctl bootout gui/$(id -u)/com.aryavora.mira-brain`. The listener falls back to `brain.hermes` on connect failure, so
Hermes keeps working with no other change.

## Operating notes

- Memory: each warm process is about 300 MB. Defaults keep 1 spare plus at most 2 bound conversations (`pool_spares`,
  `pool_max_bound`), so about 1 GB on this 8 GB machine.
- A conversation is one process: after 12 turns, 10 minutes idle or a crash its next turn runs on the spare and starts
  without the earlier turns (the listener's follow-up window is 3 minutes, so this is rarely visible).
- The relay (`relay.py`) runs a one-shot `claude -p` that uses SendMessage once to hand the line to the relay session,
  which it finds at send time as the registry file whose `bridgeSessionId` equals `relay_bridge_session_id`. It takes
  about 8 s, longer than the listener's 6 s `first_wait_s`: set `"send_ack_text": "Sending."` so a first delta is spoken at
  once (the done text then reads "Sending. Sent to <title>."). `relay_cmd` (an argv list, JSON on stdin) swaps the mechanism.
- The log (`~/Library/Logs/mira-brain/brain.log`, JSON lines) holds route, timings, the first 60 characters of the text,
  and the token count of the prompt. Never tokens or keys.
- Tests: `python3 -m pytest wall/brain/tests -q`. They use `tests/fake_claude.py`, which speaks the stream-json protocol.
