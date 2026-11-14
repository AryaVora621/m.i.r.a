# mira-brain contract (fixed by the orchestrator, 2026-11-14). Workers must not change it.

Why: a voice turn through Hermes takes 7 s (trivial) to 27 s (tools) because Hermes spawns a new Claude CLI on the Pi
for every model call. A warm `claude -p --input-format stream-json` process on the Mac mini measured first token
0.5 to 2.0 s (subscription, model haiku). mira-brain is that warm process behind a tiny HTTP API; Hermes stays as fallback.

## Service (runs on the Mac mini, user aryavora, launchd)
- Bind 127.0.0.1 and 100.77.98.89 (Tailscale), port 8771. Never 0.0.0.0, never the LAN address.
- Auth: `Authorization: Bearer <token>`, token file `~/.config/mira-brain/token` (0600, made by `brain.py init`, never printed). Constant-time compare.
- `GET /health` -> `{"ok": true, "warm": <ready processes>, "model": "...", "claude_version": "..."}`
- `POST /v1/turn` body `{"text": str, "conversation": str|null, "source": "voice"}` -> `text/event-stream`, events in this order:
  - `event: meta`      data `{"conversation": "<id>"}` (always first, sent at once)
  - zero or more `event: delta` data `{"text": "<speech piece>"}`
  - exactly one terminal event:
    - `event: done`     data `{"text": "<full spoken text>", "ms_first_token": int|null, "ms_total": int, "actions": [ ... ]}`
    - `event: escalate` data `{"reason": "<short>"}`  (sent before any delta; the caller must hand this turn to Hermes)
    - `event: error`    data `{"message": "<short>"}`
- Client disconnect = cancel: the brain stops that turn (kill or interrupt the process; a spare takes over).

## Listener side (Pi)
- New plugin `brain.fast` tries mira-brain first for every turn that reached the brain stage (after local intents).
- Fall back to the existing `brain.hermes` for that turn on: `escalate`, `error`, connect failure, HTTP != 200,
  no `meta` within 1.5 s, or no first `delta`/terminal event within `first_wait_s` (default 6 s). If deltas were
  already spoken, never fall back (say the brain's `fail_reply` instead).
- `conversation` is reused inside the listener's follow-up window, like the Hermes session_ttl.
