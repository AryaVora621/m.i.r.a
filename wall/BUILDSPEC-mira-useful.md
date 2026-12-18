# Mira usefulness build specification

**2026-12-18. Planning only. Build all stages together later, with staged acceptance and feature gates.** This extends `PLAN-mira-useful.md`; owner decisions below supersede its purchase and Stage-1-only recommendations. No implementation, deployment, purchase or runtime acceptance is implied.

## One-screen summary

Build one persistent attention queue, one listener-owned audio path, shared conversation/task context, verified action receipts, deliberate desk-camera capture, and a Mira client for Agent View. Use the existing Sonix USB 2.0 SV08 top camera, not a new MX Brio. Realistic streaming TTS runs on aiserver, with Pocket TTS on nano as fallback. Keep camera uploads consent-gated and local vision optional. Agent View is orchestrator-accepted, not release-passed: its host stays off until the wall pane ships; HTTP 503 means **Agent View is offline**. Browser CAD uses CPU-bound SwiftShader on nano. No power cap is proposed.

| Stage | Build scope | Release dependency |
|---|---|---|
| 0 | Shared schemas, feature switches, source health and resource baseline | Foundation for every stage |
| 1 | Printer/session attention queue, quiet policy, spoken controls | 0; speech remains opt-in |
| 2 | Follow-up, cancellation, context, timers, remote streaming TTS and Pocket fallback | 0; integrates with 1 |
| 3 | Task ledger, remember/forget, receipts, calendar/school/Fork and morning digest | 1 + 2 |
| 4 | Sonix desk capture, region selection, privacy, bounded vision observations | 2 + 3; hardware and upload gates |
| 5 | Mira Agent View session client, explicit AirPlay interruption, reference/port workflow | 3 + 4; wall pane and host release gate |
| 6 | Optional local vision and explicitly bounded watch mode | 4 + 5 resource acceptance; off unless earned |

**Document status:** all stages specified and saved incrementally after an early skeleton checkpoint. File paths marked NEW are proposed, not claims that code exists. Full CAD capability remains an explicit external contract/release dependency, not a capability falsely attributed to Agent View R2.

## 0. Foundation and source map

### 0.1 Scope and verified integration points

Path abbreviations: **M** = `~/Desktop/Personal Projects/mira`; **A** = `~/Desktop/Personal Projects/agentic-os`. All relative `wall/` paths below are in M; `pi/` paths are in A. NEW means proposed. Existing sources were reviewed locally, not interrogated on nano. Older root architecture instructions are historical; this spec extends the deployed Python wall stack rather than creating a competing Rust gateway.

| Existing component | Verified seam | Required extension |
|---|---|---|
| `wall/mira_listen.py`, `listener_plugins/loop_turns.py` | Existing turn lifecycle, 8 s follow-up, wake-word barge-in | Single scheduler, context and follow-up state, cancel generation |
| `listener_plugins/speaking.py` | `Speaker._synth_main`, `_play_main`, `_open_stream` | Consume actual streaming PCM, not just prebuilt sentence WAVs |
| `listener_plugins/playback_miraaudio.py` | `MiraAudio.open_stream`, `stop`, stream close | Bounded PCM writes and immediate cancellation |
| `listener_plugins/tts_remote.py`, `speech_link.py` | `TtsRemote.tts`, sentence chunking, pinned voice, WAV cache | Streaming negotiation and provider identity in cache key |
| `speech_plugins/server_http.py` | `make_handler`, `_tts`, authenticated `/tts` whole-WAV route | Add streaming route without breaking `/tts` |
| `brain/server.py`, `engine.py`, `brain_fast.py`, `brain_hermes.py` | Authenticated text-only `/v1/turn`, SSE, fast/Hermes routing | Versioned context and typed outcome events; no raw image bytes in turns |
| `brain/relay.py` | `relay()` returns true when handed over | Handoff receipt, not delivery proof |
| `brain/notes.py`, `sessions.py`, `daycontext.py` | Existing retrieval and source context | Scoped explicit persistence, freshness and deletion invalidation |
| A `pi/server/printer_poller.py` | `observe_state`, `announce`, `poll_printers_once` | Reuse observation stream; no second Moonraker poller |
| A `pi/server/fork.py`, `fork_messages.py` | `needs_you`, ordered messages with `from`, `seq`, `reply_to`, pickup/answer timestamps | Preserve direction; owner-to-agent waiting is not a question for owner |
| A `pi/server/ambient.py`, `screens.py`, `glance.py` | Existing morning/quick feeds and screen stack | One attention integration and richer result display |
| A `pi/docs/AGENT_VIEW_API.md` | R2 strict start/state/continue/stop, constrained document viewer | Mira adapter only initially; full CAD workflow needs separately accepted capability expansion |

### 0.2 Ownership and services

Agent OS owns attention persistence/policy and display. Listener owns all speech, alarms, mic state, cancellation and music ducking. Brain owns durable task/receipt orchestration, memory operations and Agent View client. Camera broker alone opens the desk camera. Aiserver owns remote TTS inference; it does not own microphone capture, wake detection or playback.

Existing units remain `mira-listen` and `mira-speech` user services, `mira-brain` and `agent-os` system services. Add only **NEW** `wall/deploy/nano/mira-camera.service` (nano, user mira, loopback :8773) and **NEW** `wall/deploy/aiserver/mira-tts.service` (aiserver, dedicated unprivileged service identity, private interface :8772). Attention runs inside Agent OS lifespan, not a second daemon. Timers and speech queue run inside the listener. Optional local vision uses a child process of camera broker, never a permanent service at initial release. Port allocation must be checked before deployment; these two ports are proposals, not observed listeners.

New configuration sections, disabled unless stated:

- `attention`: `enabled=false`, `speech_enabled=false`, `poll_s=15`, `hourly_speech=2`, `daily_speech=6`, `min_speech_gap_s=900`, `speech_max_s=8`, `card_gap_s=60`, `card_ttl_s=90`, `recent_engagement_s=600`, `night_start=22:00`, `night_end=06:00`, explicit IANA `timezone`, `focus_fault_speech=false`, `night_fault_speech=false`, `music_urgent_speech=false`.
- `conversation`: `context_ttl_s=180`, `followup_s=8` through existing loop knob, `followup_after_nudge=false`, `log_text=false`, `trace_retention_days=7`.
- `memory`: `writes_enabled=false`, `task_retention_days=30`, `receipt_retention_days=30`, `retrieval_max_chars=6000`.
- `vision`: `enabled=false`, `cloud_enabled=false`, `local_enabled=false`, `device_by_id` unset, `capture_mode` unset until enumerated, `frame_ttl_s=60`, `max_frame_bytes=8388608`, `max_upload_bytes=4194304`, `max_inflight=1`, `guest_allowed=false`, `provider` unset, `provider_model` unset, `consent_policy_version` unset, `watch_enabled=false`.
- `agent_view`: `enabled=false`, `base_url=http://127.0.0.1:3456`, `request_timeout_s=13`, `state_timeout_s=2`, `offline_retry_s=60`, `max_sessions=1`. Existing credential provisioning remains external to this spec.
- `tts.streaming`: `enabled=false`, `remote_url` unset, `connect_timeout_s=0.5`, `first_audio_timeout_s=1.5`, `stall_timeout_s=2`, `max_audio_s=30`, `buffer_ms=250`, `max_buffer_ms=1000`, `breaker_failures=3`, `breaker_s=30`, `fallback=pocket`, `remote_provider` and `voice_id` deployment-selected.

Non-secret defaults belong in NEW `wall/config/usefulness.example.json` and A NEW `pi/server/attention_defaults.py`. Existing nano listener/speech JSON configuration is changed by the integration owner only, using named plugin knobs. Never copy a live secret into examples. Each subsystem validates its own keys and rejects unknown keys. No model-generated endpoint, device path or config file is accepted.

### 0.3 Common contracts and storage

Publish NEW `shared/usefulness/v1/*.schema.json` in M for Event, Context, Receipt, Result, CameraObservation and SpeechEnvelope; use copied/version-pinned fixtures in A tests, not a runtime filesystem dependency on M. Contract version is `1`; unknown enum values fail closed. JSON object IDs are opaque UUIDs, UTC times are RFC3339; duration/deadline comparisons use monotonic time within a process. Across restart reconstruct bounded deadlines from UTC and detect clock jumps. A source clock more than 2 minutes ahead is unhealthy, not fresh.

All new local HTTP mutations require loopback peer plus a dedicated service bearer scope. LAN TTS requires authenticated encrypted transport through the existing approved private network route or TLS, an exact peer allowlist and request size limits. No permissive CORS, cookie auth or forwarding-header trust on machine hooks. Never put tokens in URLs. This planning run did not open credential files. Provisioning and permissions are deployment gates.

Common error: `{ "error": {"code":"stale_context", "message":"Select the item again", "retryable":false}, "request_id":"uuid" }`. Use 400 malformed, 401/403 unauthorized, 409 stale/confirmation mismatch, 413 oversized, 422 unsupported, 429 quota, 503 unavailable. HTTP 202 means accepted, never completed. Every mutation carries `request_id`; same ID and body returns the recorded result, same ID and different body returns 409. Keep idempotency records at least 7 days, longer than every retry window. A timeout after dispatch becomes `unknown`, reconciled by readback, never blind resend.

SQLite WAL stores are single-writer per service, directories 0700 and files 0600: Agent OS data `attention.sqlite3`; listener state `timers.sqlite3`; brain state `tasks.sqlite3`. Use bounded transactions and schema-version migrations with backup/rollback rehearsed on fixtures. Store no images/audio, raw model output or whole room transcripts. Task constraints and explicit saved facts are intentional records, not ambient capture. Metadata logs use IDs, durations, statuses and error codes only. Guest entry invalidates private caches and redacts current wall surfaces immediately.

### 0.4 Stage 0 acceptance

Unit: strict schema round trips, unknown keys, stale revisions, idempotency conflicts, UTC/DST/clock rollback, crash during transaction, privacy log redaction. Contract fixtures run in both repos. Real-room deployment gate later: inventory current service identities, feed health, config version and baseline memory/frame/voice metrics without changing services. Done means the interface fixtures and ownership map agree, not that any runtime feature has shipped.

## 1. Attention queue

### 1.1 Components and exact seams

A NEW `pi/server/attention/{__init__,models,store,policy,sources,service,routes}.py` implements `AttentionStore.upsert_event/claim_delivery/resolve/snooze`, `evaluate_delivery(event, room, budget)`, `SourceAdapter.snapshot()`, `AttentionService.tick()` and route handlers. A `pi/server/app.py` lifespan starts/stops this service and includes its router. A `printer_poller.py:observe_state` publishes its normalized observation to `sources.on_printer_observation`; it must not block printer polling on display or speech. Session snapshots come from the same authenticated briefs source already consumed by Mira, `GET /api/hooks/sessions/briefs`. Do not add credentials to the browser client.

M NEW `wall/listener_plugins/intent_attention.py` handles deterministic controls; NEW `wall/listener_plugins/attention_queue.py` provides `enqueue`, `cancel`, `claim_at_turn_boundary` and terminal delivery acknowledgements. Its HTTP surface is added through `wall/mirakit/control.py` by the integration owner, with separate attention-delivery scope, not the existing agent tuning permission. `mira_listen.py` invokes the scheduler at idle boundaries. Existing screen push protocol is used through A `screens.py`; a result is shown only after the actual wall client supports its template. No unimplemented template is silently considered delivered.

### 1.2 Persistent event and transitions

Event shape:

```json
{"schema":1,"event_id":"uuid","source":"printerhub","entity_id":"p2s/job-42","source_version":"completion-1","dedupe_key":"printerhub:p2s:job-42:complete","kind":"print_complete","observed_at":"2026-12-18T18:00:00Z","source_updated_at":"2026-12-18T18:00:00Z","expires_at":"2026-12-18T20:00:00Z","urgency":"normal","privacy":"private","title":"P2S finished","summary":"Let the plate cool before removal.","action":{"kind":"open_printer","target_id":"p2s"},"status":"pending","revision":1}
```

Limits: title 80 chars, summary 240, IDs 128, body 16 KiB. Actions are closed enums with typed IDs, never arbitrary commands/URLs. Internal columns add `first_seen`, `last_seen`, `snooze_until`, `wall_delivered_at`, `speech_claimed_at`, `speech_delivered_at`, `acknowledged_at`, `resolved_at`, `resolution_reason`, `source_health`, `delivery_attempt_id`. Unique dedupe key plus source version protects restarts. Content changes without a meaningful source-state transition do not create a new spoken version.

Transitions: `pending -> deferred | eligible -> delivering -> delivered`; owner ack -> `acknowledged`; source resolved -> `resolved`; TTL -> `expired`. Snooze is a deadline overlay, not a new event. Failure before playback may release a delivery claim; crash during playback marks delivery uncertain and does not repeat unsolicited speech automatically. Reserve budget and claim atomically before enqueue. Recheck source freshness, policy, expiry and selected confirmation at the last playback boundary. An acknowledgement never mutates the upstream printer, assignment or agent.

On first boot, establish baselines without announcing historical finished prints. On later restart, reconcile persisted active IDs against a fresh complete snapshot before delivery. Missing item resolves only when a successful authoritative full snapshot says it is gone, not on a failed or partial fetch. Out-of-order versions cannot resurrect resolved events. Printer filenames alone are not job IDs: use hub job identity where available; otherwise combine printer, observed start epoch and filename, and suppress ambiguous terminal transitions after an offline gap.

### 1.3 Sources, triggers and expiry

| Source | Acquisition and cadence | Trigger / expiry / freshness |
|---|---|---|
| printerHub through existing printer poller | Reuse current poll cadence, approximately 30 s; consume `observe_state`, not duplicate hub requests | Known active job -> complete, paused, failed. Complete TTL 2 h; fault TTL 15 min renewed silently by fresh observations while unresolved. Require observation <=60 s. Offline is coverage loss, not print failure. Cancelled is not complete. Never claim cooled or visually safe. |
| Session handoffs | Poll briefs every 15 s, jitter 10%, one request in flight | Fresh `pending_question` with target session, question fingerprint and host non-stale. TTL 15 min, refresh while source question exists; require source <=120 s. Permission/network/worker waits excluded. Changed question revokes old reply confirmation. |
| ForkAI / fork messages | Stage 3, reuse snapshot and ordered messages every 30 s | Explicit owner-answerable `needs_you`, not `waiting` count. Message cursor persisted; `from=owner` awaiting pickup is outbound work, not nudge. Snapshot <=5 min; item TTL 1 h. Correlate session/question IDs to avoid duplicate cards. |
| Calendar | Stage 3, cached Google feed every 60 s | Timed event at start minus 10 min; expire at start plus 5 min. Require per-topic `calendar_updated_at` <=30 min. Stable calendar/event/recurrence IDs, cancellation invalidates. All-day events only in digest. |
| Classroom | Stage 3, local feed every 5 min, no new login polling | After-school digest on first positive engagement after 15:30, once/day; deadline nudge at 60 min before due if still unresolved. TTL until due plus 15 min; source <=12 h. Never infer submission from acknowledgement. |
| Morning | Stage 3, existing ambient mic-unmute/morning hook | First engagement 05:00-11:00; once per local day. Speech optional <=15 s, consolidated card. Persist delivery across restart. No clock-only empty-room speech. |
| Weather/inbox | Stage 3, existing cached context | Attach to morning/departure summary; weather <=1 h. Unread count alone never creates an urgent item. |

Delivery quota is global across all unsolicited sources, including digests. Morning speech's explicit 15 s exception replaces that morning's ordinary nudge, still counts toward hourly/daily quota. Other nudges <=8 s. No LLM in polling loops. Templates use source fields after validation and escaping. If a source cannot provide stable IDs and per-topic freshness, its adapter remains unavailable, not approximated from title or file modification time.

### 1.4 Policy, voice controls and APIs

Policy order: physical/software mute and guest/privacy -> active turn/confirmation -> explicit quiet/night -> focus -> AirPlay/Agent View -> music -> engagement -> rate budget. Most restrictive wins. Missing mode data means wall-only generic badge, no private text/speech. Guest mode always suppresses private content and camera; no urgent exception reveals details. Night defaults 22:00-06:00 local. Focus/night/music exceptions default false. Timers explicitly requested by owner have a separate alarm policy, but never override physical mute or disclose private labels to guests.

Focus queues cards rather than taking over. AirPlay and Agent View receive only a quiet count, never unsolicited navigation. Music ordinary items are wall-only; opted-in urgent speech uses listener duck/restore with a versioned music state so an owner's intervening volume change is not overwritten. Speech requires engagement within 10 min and idle listener. Max two/hour, six/local day, 15 min gap, one delivery/event version; wall one foreground card, one new card/minute, 90 s presentation TTL, then inbox. Event expiry is independent from card TTL. Quota timestamps survive restart and DST.

NEW Agent OS hooks:

- `GET /api/hooks/attention?cursor=...&limit=20` -> `{schema:1, items:[Event], next_cursor:null, active_event_id:null, mode:{guest:false,focus_until:null,quiet_until:null}, health:[{source,status,updated_at}]}`. Sanitization is caller-specific; wall guest view exposes counts only.
- `POST /api/hooks/attention/control` body `{request_id,event_id,expected_revision,op:"snooze",seconds:600}` -> `{event_id,revision:2,status:"deferred",snooze_until:"..."}`. Other ops: `ack`, `category_mute`, `category_wall_only`, `category_enable`, `set_focus`, `set_quiet`, `set_guest`. Category/mode ops require explicit category/mode fields and no unrelated event fields. Snooze 60 s-24 h; absolute quiet times resolved in configured timezone and echoed.
- `POST /api/hooks/attention/delivery` -> request `{request_id,event_id,revision,attempt_id,channel:"speech",phase:"started|completed|cancelled|failed",reason:null}`; response `{accepted:true,status:"delivered"}`. Start means audible output actually began, not HTTP acceptance.
- Listener NEW `POST /ctl/v1/attention/enqueue` body `{request_id,event_id,revision,expires_at,text,privacy,urgency}` -> `202 {delivery_id,state:"queued"}`; `POST /ctl/v1/attention/cancel` `{delivery_id,reason}` -> `{state:"cancelled"}`. Queue <=10, stale entries dropped; no caller can bypass listener policy by setting urgency. Callback uses the Agent OS delivery hook.

Voice binding: `not now` = active nudge snooze 30 min; `remind me in ten minutes` = snooze 600 s; `stop that kind of nudge` = persistent category mute; `only show that` = wall-only; `what needs me` = explicit summary without unsolicited quota. Bind each to active event ID and revision captured when speech starts. With no selection, ask which item. `done` only acknowledges. `focus for 45 minutes`, `quiet until six`, `guests are here`, `guest mode off` are deterministic, with visible mode receipt. A nudge never steals an existing `send`/memory confirmation target or opens a wake-free approval window.

### 1.5 Acceptance

Unit files NEW A `pi/server/tests/test_attention_{store,policy,sources,routes}.py`, M `wall/tests/plugins/test_lp_attention.py`: replay duplicates/out-of-order snapshots, restart baseline, resolution before enqueue/play, quotas across midnight/DST, stale-source expiry, snooze restart, queue overflow, crash after speech start, unknown policy, source outage, session target change, malicious source text displayed inertly. Matrix covers guest/focus/night/music/mute/active turn/AirPlay/Agent View, including changes mid-synthesis.

Real room later: replay one labelled test print completion and one fake pending question through isolated fixtures, then observe a real completion without issuing printer commands. Verify one card each, no duplicate after service restart, correct voice snooze, no overlapping output and no takeover during AirPlay. Record playback start/finish metadata and wall observation. Done: every policy case passes; proactive speech remains off if timing or privacy fails, while the wall-only queue may pass independently.

## 2. Conversation and speech

### 2.1 Shared turn state and follow-up

NEW `wall/mirakit/conversation.py`: `ConversationContext`, `begin_turn`, `select_item`, `apply_route_result`, `invalidate_confirmation`, `cancel_generation`. Listener is the live context owner. Context is passed to local intents, brain and Hermes, rather than relying on warm CLI memory. Shape:

```json
{"schema":1,"conversation_id":"uuid","turn_id":"uuid","generation":7,"context_revision":4,"topic":"robot bracket","selected":{"kind":"attention","id":"uuid","revision":2},"task_id":null,"facts":[{"text":"Hole spacing still unmeasured","source":"task:uuid","as_of":"2026-12-18T18:00:00Z"}],"pending_confirmation":null,"expires_at":"2026-12-18T18:03:00Z"}
```

Max 12 facts/6000 chars; selected IDs require readback. Confirmation is `{id,kind,target_id,target_revision,payload_hash,expires_at}` with 60 s expiry. It is never inferred from a model's memory. New target, cancellation, guest entry, reconnect or expired context clears confirmation. A local weather/music/printer intent returns a structured context delta so a subsequent `that one` is either grounded or asks for clarification. Do not inject internal IDs into spoken answers.

Add `/v2/turn` in `brain/server.py`, leaving `/v1/turn` compatibility intact: request `{schema:1,text,context:ConversationContext}`; SSE events `accepted {turn_id,generation}`, `text {delta}`, `result {Result}`, `receipt {Receipt}`, `context {revision,patch}`, `done {status}`, `error {code}`. All events carry turn ID/generation; listener drops late events. `brain/engine.py:run_turn` gains an optional context object via a new wrapper so old tests still pass. `brain_fast.py` and `brain_hermes.py` send the same bounded context and merge only matching revision responses. Hermes gets no automatic authority from a selected item.

Follow-up starts after the final audible sample, not last network byte. `loop_turns.py` retains 8 s default, tuned only after room results. `reporter_agentos.py` adds `listening_followup` with `until` and generation to existing voice hook; Agent OS maps it compatibly for old clients and exposes the countdown to the new wall component. Close on mute, guest, explicit cancel, timeout or new external task selection. No follow-up after unsolicited nudge by default. Background VAD is not authorization for external writes.

Barge-in remains wake-word based. Accepted wake increments generation, kills playback, closes remote stream, cancels synthesis and brain generation where supported, and invalidates queued old audio. Preserve existing self-wake guard. Target stop <=0.5 s from **accepted wake**, separately report wake detection latency. `forget that` currently appears in cancel vocabulary: plain phrase remains cancel unless a saved-fact selection exists; `forget the saved fact about ...` routes to memory deletion. Do not silently reinterpret cancellation as destructive memory deletion. Full-duplex arbitrary-speech interruption is out of scope until AEC is separately validated.

### 2.2 Remote TTS provider and Pocket fallback

The supplied aiserver result is evidence of feasibility: Chatterbox Nano FP32 first audio about 0.53 s with sentence pipeline, RTF 0.27, 2.7 GB VRAM next to Ollama. It is not a selected permanent model or a nano end-to-end latency result. Use a provider adapter so model changes do not alter listener APIs.

NEW `wall/speech/providers/{base,remote_stream,pocket_local}.py`: provider interface `health()`, `stream(request,cancel_event) -> AudioChunk`, `cancel(utterance_id)`. NEW `wall/speech/remote_server.py` runs on aiserver; actual model plugin implements `load`, `synthesize_stream`, `unload`. NEW `speech_plugins/tts_streaming.py` registers remote-primary/Pocket-fallback selection. Existing `tts_engine.py` exposes streaming capability while keeping `tts()` whole-WAV compatibility. Pocket runtime/version/license/ARM64 support and warm memory are deployment gates from the separate benchmark, not assumed results. Existing Kokoro can remain available for explicit rollback, but is not silently substituted and called Pocket.

Nano `speech_plugins/server_http.py` adds `POST /v1/tts/stream`, proxying to remote provider or Pocket. Request `{schema:1,utterance_id,turn_id,generation,sentence_index,text,voice_id:null,format:{encoding:"pcm_s16le",sample_rate:24000,channels:1},deadline_ms:1500}`. Text max 600 chars per sentence request; one active synthesis, one queued sentence. Remote adapter resamples once if needed and reports actual provider/voice/version. Request text is not logged or persisted.

Response is `application/x-ndjson`, records <=64 KiB: `{"type":"start","utterance_id":"...","provider":"remote","voice_id":"...","sample_rate":24000,"channels":1,"encoding":"pcm_s16le"}`, then `{"type":"audio","seq":0,"samples":2400,"pcm_b64":"..."}`, then `{"type":"end","samples_total":24000,"status":"complete"}` or `{"type":"error","code":"provider_unavailable","retryable":true}`. Base64 is transport-only, never logs. Validate sequence, decoded length, sample alignment, format and maximum duration. This deliberately bounded framing is simpler to test than an indefinite WAV header; a future binary protocol must retain the same cancellation/sequence semantics. `POST /v1/tts/cancel {utterance_id,generation}` -> `{cancelled:true}` is idempotent. Disconnect also cancels. `GET /v1/tts/health` -> `{ready,provider,streaming:true,sample_rates:[24000],queue_depth,breaker:"closed|open|half_open"}`, with no secrets or arbitrary model paths.

Extend `SpeechLink` and `TtsRemote` with `stream()`; `Speaker` consumes bounded chunks through `MiraAudio.open_stream`, not by assembling a whole reply first. Queue at most 1 s PCM, initial buffer 250 ms, backpressure synthesis at high-water. Compute level animation from PCM actually scheduled for playback, captions from audio clock, not token time. On cancellation close pipe immediately and discard all matching generation buffers. Cache only approved generic fixed phrases; key includes provider/model/voice/version/sample format. Never cache private answers. Existing cached `Done` is usable only after receipt verification.

Fallback semantics: connection or first-audio timeout before any audible samples -> cancel remote and synthesize same sentence with Pocket once. Three failures open breaker 30 s; one half-open health/synthesis trial, no retry storm. After playback begins, do not replay the partly spoken sentence through a fallback. Stop, show full text, optionally speak one local neutral failure notice if output remains usable; next owner turn can use Pocket. Subsequent sentences in the same utterance remain pinned to provider/voice. STT/wake/cancel stay local if aiserver disappears. No remote TTS failure may block mute or timer state.

### 2.3 Timers, latency and wall answers

NEW `wall/mirakit/timers.py` and `listener_plugins/intent_timers.py`: `create_timer`, `cancel_timer`, `snooze_timer`, `due_timers`, SQLite persistence. Timer `{timer_id,label,due_at,status,request_id,alarm_policy:"audible_if_unmuted",revision}`. Deterministic voice creates/cancels; mirror existing timer screen, but listener scheduler generates actual alarm. New control routes `/ctl/v1/timers` POST `{request_id,duration_s,label}` -> `201 {timer_id,due_at,status:"scheduled"}`; GET -> `{timers:[...]}`; `/ctl/v1/timers/control` POST `{request_id,timer_id,expected_revision,op:"cancel|snooze",seconds?}` -> updated timer. Duration 1 s-7 days, max 20 active, label <=80 chars. On restart overdue <=5 min alarms once; older becomes silent missed card. Persist dispatch claim before audio to avoid repeated alarm after crash; wall records uncertain alarm if crash occurs mid-play. Generic label in guest mode. Timers take priority over nudges, never overlap a turn; a due alarm can show immediately and sound at next safe boundary, with visible delay.

NEW `wall/mirakit/turn_metrics.py` records monotonic timestamps: speech_end, STT_done, route_selected, model_first_token, synth_request, first_PCM, first_audible, audio_end, tool_verified. Correlate request IDs without text. p50/p95 are computed from whole turns, not summed medians. Add playback sink timestamp estimate with separately measured speaker latency. Target ordinary local/fast p50 <2 s, p95 <4 s; report cold/warm and remote/fallback separately.

Result schema: `{schema:1,result_id,task_id,status:"partial|complete|failed",spoken_summary,display:{title,blocks:[{type:"paragraph|list|code",text?,items?,language?}],references:[{label,url,source_updated_at}]},receipt_ids:[]}`. Max 12 blocks/12,000 characters, 8 references; literal text only, no model HTML/scripts. NEW A `pi/server/mira_results.py` stores transient result with privacy/expiry and serves authenticated `/api/glance/mira-results/{id}`; NEW wall `MiraResultPane` renders escaped structured content. A NEW `/api/hooks/mira/results` POST `{request_id,result,privacy,ttl_s:600}` -> `{result_id,accepted:true}` means stored, not visible. Wall acknowledgement `/api/hooks/mira/results/{id}/presented` carries presentation generation and state. Listener says `It is on the wall` only after that acknowledgement; otherwise `The answer is ready, but the wall is unavailable`. Existing short answer/list templates remain fallback. Long content must not be truncated solely to the current three-line answer marker.

### 2.4 Acceptance

NEW tests: M `wall/tests/test_conversation.py`, `test_timers.py`, `test_turn_metrics.py`, `wall/tests/plugins/test_streaming_tts.py`, `wall/brain/tests/test_turns_v2.py`; provider contract tests with fake streaming server and synthetic PCM. Cover late chunks, corrupt format, disconnect before/after first audio, timeout, breaker, provider swap, queue bounds, stop during synthesis/playback, timer restart, stale confirmation, cross-route pronouns and wall acknowledgement loss.

Real room: 20 scripted turns with music off/on, >=18 correct, follow-ups without wake within visible window, no action from background conversation, 10 accepted-wake cancellation trials <=0.5 s, 10 remote outage trials with no duplicated words. Measure first audible output, not server first byte. Verify Pocket works with aiserver disconnected and timer survives restart. Done requires measured results and known failures documented; no full-duplex claim and no voice-model lock-in.

## 3. Memory, receipts and broader feeds

### 3.1 Task ledger and action receipts

NEW M `wall/brain/tasks.py`, `receipts.py`, `memory_ops.py`, `feed_context.py`; classes `TaskStore`, `ReceiptStore`, `MemoryCoordinator`. Extend `engine.py` orchestration and `relay.py` through `relay_with_receipt`, preserving legacy `relay()` boolean for existing callers. Task record `{task_id,title,topic,status,accepted_constraints:[{text,source,as_of}],open_question,next_step,source_refs,created_at,updated_at,revision}`. Status `open|waiting_owner|running|complete|failed|cancelled|unknown`. Explicit task context persists; ordinary chat does not automatically become a task.

Receipt `{schema:1,receipt_id,task_id,request_id,action_kind,target_id,state:"prepared|confirmed|submitted|verified|failed|unknown|cancelled",intent_hash,confirmation_id,submitted_at,verified_at,evidence:{kind,source_id,source_revision,summary},error_code:null}`. Store intent and idempotency key transactionally before dispatch. A source readback or correlated acknowledgement advances to verified. Transport success alone advances only to submitted. Unknown outcomes show `Submitted, delivery not confirmed`; never repeat side effects automatically. A restarted process reconciles outstanding submitted/unknown operations with provider readback. If no reconciliation exists, require owner review before retry.

NEW brain routes on :8771: `GET /v1/tasks/{id}` -> task; `GET /v1/receipts/{id}` -> receipt; `POST /v1/tasks` `{request_id,title,accepted_constraints,next_step}` -> `201 {task}`; `POST /v1/actions/prepare` `{request_id,task_id,kind,target_id,target_revision,payload}` -> `{receipt_id,confirmation:{id,payload_hash,expires_at},display_summary}`; `POST /v1/actions/confirm` `{request_id,receipt_id,confirmation_id,payload_hash}` -> `202 {receipt_id,state:"submitted"}`. These are narrow internal contracts, not generic shell/tool execution. Action kinds are registered adapters and enforced outside the model. For read-only operations confirmation can be omitted by the adapter's explicit policy, not by a caller flag.

Completion standards:

- Session reply: show exact session and message, explicit `send`; re-fetch question/target before dispatch. Existing `relay()` success is only handoff. Require correlated receiver acknowledgement to say delivered. If bridge cannot supply one, retain submitted/unknown with honest wording. A NEW receipt-capable relay adapter can return `{message_id,target_session_id,accepted_at,delivered_at:null}`; asynchronous acknowledgement must bind message ID and intent hash. Do not invent this capability as already available.
- Music: existing `intent_music.py` read status after action; confirm requested state/volume/track transition. A skipped track cannot be undone merely by cancelling speech. Snapshot duck state with music revision, restore only if still owned.
- Printer: route only through printerHub approved control flow, preserving bed photo/start token and ownership checks. Camera identification and `done` never approve a printer start. No new direct Moonraker write path.
- Account/send/delete/purchase/share: prepare exact target and scope, explicit confirmation, execute once, verify provider result. No general permission-dialog approval by voice.
- Wall: acknowledgement is presented state, not screen enqueue. Research: cite source and freshness; `complete` means result delivered, not that every source claim is independently proven.

### 3.2 Explicit remember and scoped forget

`remember this for the robot` selects the current task/fact, shows proposed canonical text and target note, then confirms when target/content is ambiguous or sensitive. Recommended first release confirms every durable write. NEW `memory_ops.py` calls a configured trusted vault-writer adapter through Hermes, not a free worker or arbitrary file write from the fast brain. Adapter contract `prepare_fact(scope,text,source)` -> proposal and `commit_fact(proposal_id,confirmation_id)` -> `{fact_id,note_ref,note_revision,content_hash,saved_at}`. A successful readback of the saved block is required before `I will remember that`.

Persist only owner-approved fact text, source, timestamp, note reference, revision and `fact_id`; do not save whole source emails, classroom records or connector responses as memory. Retrieved connector data remains ephemeral context; a bare source pointer may be stored. New correction supersedes old fact, preserving provenance without serving the old value as current. `NotesIndex` must invalidate by note revision and tombstone fact ID, not only periodic cache expiry. Warm brain conversations referencing deleted content are recycled; selected/context summaries are rebuilt. Guest mode disables memory readout and writes.

`forget the saved fact about X` resolves exact candidate IDs, displays scope, confirms if more than one or if deleting a durable record. Deletion transaction: tombstone immediately in retrieval -> trusted writer removes the owned fact block using expected revision -> verify absence -> invalidate NotesIndex/task summaries/warm process -> receipt verified. Conflict returns 409 and asks for re-selection, never deletes a changed whole note. Tombstones persist even if writer unavailable, with `hidden locally, source deletion pending`. `Forget this conversation` clears transient context, not task/vault data. `Forget that` without saved selection remains turn cancellation. Backups, provider logs and unrelated copies are outside local erasure; disclose that limit, do not promise global deletion.

NEW `POST /v1/memory/prepare` `{request_id,op:"remember|forget",scope:"project:robot",text?,fact_id?,expected_revision?}` -> `{proposal_id,preview,target_ref,confirmation_id,expires_at}`; `/v1/memory/confirm` `{request_id,proposal_id,confirmation_id}` -> `202 {receipt_id,state:"submitted"}`. `GET /v1/memory/operations/{receipt_id}` returns receipt and deletion scope. No API accepts arbitrary absolute paths. Bound note IDs to approved vault roots and fact blocks.

### 3.3 Rich source adapters and consolidated brief

A NEW `pi/server/attention/feeds.py` reads existing ambient/google/classroom/Fork stores and emits normalized source snapshots; extend `ambient.py:SchoolItem/_school_replace/_school_read` additively to preserve assignment `source_id`, `course_id`, `url`, `updated_at`, submission state if actually supplied. Existing SQLite replacement row IDs are not stable identities. Extend Google feed normalization to retain `calendar_id`, `event_id`, `recurrence_id`, `calendar_updated_at`, status and timezone. Missing IDs means digest-only until upstream supplies them. Do not silently use quick endpoints that discard identity/freshness.

A NEW internal `GET /api/hooks/attention/sources/{source}` -> `{schema:1,source,snapshot_id,complete:true,updated_at,health:"fresh|stale|unavailable",items:[{id,version,updated_at,title,due_at,status,url,correlation_ids:[]}]}`. Service consumes local functions directly where possible; this route is for Mira context and testability, not an extra independent poller. Limit 200 items/page with stable cursor and snapshot ID. Pages from different snapshots cannot be treated as one complete source.

Calendar copies of school assignments correlate by existing Classroom mapping/source URL/ID; titles alone are insufficient. Calendar mail refresh never refreshes `calendar_updated_at`. Classroom schedule currently documented as 07:00/15:30/21:00 on mini; actual host/login freshness is an implementation preflight, not presumed migrated. Show stale school coverage and omit deadline speech when old. Fork snapshot `needs_you` must carry actionable target identity; otherwise generic digest only. `fork_messages.py` sender direction and reply relationships are preserved. A plain agent message is not automatically a pending question; add an explicit structured owner-question field in a future additive producer contract or rely on existing session brief pending_question.

Morning uses `ambient.py` existing engagement/mic-unmute path and `screens.py` morning renderer. NEW `attention/briefs.py:build_brief(day,sources)` orders calendar next event, unresolved school digest, printer/agent needs, weather. Maximum four spoken facts/15 s; rest wall. One local-day key and source snapshot versions persist. Explicit `morning brief` always works on demand without unsolicited quota. No second morning cron. After-school digest similarly waits for positive engagement, not assumed presence from schedule.

### 3.4 Acceptance

NEW M `wall/brain/tests/test_{tasks,receipts,memory_ops,feed_context}.py`; A `pi/server/tests/test_attention_{feeds,briefs}.py`. Tests: failed tool never says done; crash before/after submission; repeated confirm; changed target/message; relay true without acknowledgement; note conflict; remember readback; deletion tombstone while writer offline; cache and warm-process invalidation; stale calendar despite fresh mail; repeated Classroom replacement preserves IDs; duplicate assignment calendar event; Fork owner waiting excluded; morning restart/DST and guest suppression.

Real room: remember one harmless project constraint, retrieve next day and after restart, forget it and verify exclusion from task/vault retrieval and recycled conversation. Send one labelled test reply to a willing test session and check actual receiver acknowledgement, or explicitly record delivery unverified. Show one stale-source example and no fabricated deadline. Done requires receipts for all claimed actions, deterministic duplicate protection, and no private guest disclosure.

## 4. Desk camera and vision

### 4.1 Reuse Sonix, with honest optical limits

The chosen camera is the SV08 **top** camera: Sonix USB 2.0, native MJPG, crowsnest cam 2 on port 8081, `/webcam2/`, Mainsail name `top`. The original HHW MGS1 `/webcam/` is a different wide gantry camera and does not replace the top bed-check view. Vault evidence does **not** establish Sonix sensor model, maximum resolution, actual frame rates, autofocus, minimum focus distance, FOV, mounting thread or LED behavior. Do not label it 1080p/4K or assign a macro distance without enumeration and a physical test. MX Brio and its $280-$310 package are superseded, not an outstanding purchase recommendation.

Implementation preflight later: identify stable `/dev/v4l/by-id` entry, record `v4l2-ctl --list-formats-ext` and `--list-ctrls` for only that device, select native MJPG mode actually advertised, and confirm one decoded still. Record resolution/fps/control names in NEW `wall/docs/desk-camera-calibration.md`. Never select first `/dev/video0`, which may change or be a non-capture interface. Do not change JOUNIVO microphone selection even if camera exposes audio.

Optical acceptance: photograph a ruler and the same board at 15, 25, 35, 45 and 60 cm **only where mechanically safe**; identify nearest distance with sharp center and corner markings. These are test positions, not claimed focus range. If fixed focus aimed at a printer bed, close desk work may be blurred; digital zoom cannot recover detail. MJPG is compressed JPEG and can erase thin silkscreen; use best available quality, diffuse task lighting, locked exposure/focus only if exposed, and stillness before capture. Compare actual lettering rather than a resolution label. Pixel estimate is measured frame width / measured desk width: for illustration, 1280 pixels across 500 mm is 2.56 px/mm, so a 1 mm character is unreadable; this is an example, not Sonix's specification. Aim for >=12-16 pixels in character height for reliable reading, then verify on real labels.

Mount: stable desk-edge clamp and short articulated overhead arm reaching the work mat, plus a compatible cradle if Sonix lacks a 1/4-inch socket. Measure edge thickness, reach, camera mass, lens-to-mat distance and cable route before selecting hardware. Use short joints, secondary tether, cable strain relief at arm and nano, and keep overhead mass away from hot tools. No presumed Elgato compatibility. Initial hard off is accessible physical USB unplug plus opaque lens cover if no shutter; only a verified data/power disconnect can replace unplugging. Mount must pass the owner's engineering-review process before use, not merely a CAD fit test.

Moving this camera removes printerHub's SV08 `top` bed-check camera. Before an approved physical move, stop any workflow relying on that photo, mark coverage unavailable, and have printerHub reject top-dependent starts/loop checks until a replacement bed view is explicitly verified. Do not substitute stale last image or the non-bed HHW view. No printerHub changes or physical move occurred in this planning job. Camera transfer is a coordinated deployment prerequisite, not part of Mira's read-only implementation worker scope.

### 4.2 Capture broker and privacy state machine

NEW M `wall/vision/{models,broker,v4l2_capture,regions,quality,cloud_adapter,local_adapter,privacy}.py`, entry `wall/vision/server.py`; `CameraBroker.capture/select/analyze/off`, `PrivacyGate.authorize`. NEW listener `intent_camera.py` catches `camera off` before any LLM, plus look/select requests. Brain NEW `vision_client.py` handles broker requests and typed observations. Camera service has access only to the selected video device, runtime RAM buffers and fixed provider endpoint; no printer or account-control permissions.

States `off -> armed -> capturing -> selecting -> analyzing -> off`, with `disabled` for physical unavailable and `blocked` for guest/privacy failure. Default device closed, no background preview. `look at this` authorizes one bounded capture, not future surveillance or cloud upload. Wall indicator must be acknowledged visible **before** opening camera; if wall/desk indicator unavailable refuse capture. Indicator states `capturing`, `frame held locally`, `sending one selected frame`, `off`. Device LED is tested, not assumed; physical disconnect is the hard guarantee. Voice off closes device, cancels pending work, invalidates refs/generations and clears overlays. In-flight cloud transmission cannot be retracted; off prevents further sends and discards later response, with honest status if bytes already left.

Privacy gate is checked before capture, before crop delivery, before network upload and after response. Guest entry immediately closes device, kills pending requests, clears RAM and wall previews. Default exclusion masks cover screens/papers outside the work mat. No face identification, guest profiling, continuous inventory or audio from camera. On-demand preview is one frozen still, not video. Frames only in bounded memory, TTL <=60 s; service disables core dumps, request-body logging, temporary-file capture, tracing and image caches. Avoid disk-backed `/tmp`; memory storage does not by itself prove no swap, so deployment must assess swap/core-dump behavior and state the remaining OS/provider retention limits. Never attach image bytes to CLI transcripts or browser task logs.

### 4.3 Exact broker API and region semantics

Authenticated loopback :8773:

- `GET /v1/camera/state` -> `{state,available,hardware_off:"unknown|disconnected",privacy_generation,mode:{width,height,fourcc:"MJPG"},cloud_enabled:false}`. Do not report hardware off from a software flag alone.
- `POST /v1/camera/capture` `{request_id,turn_id,generation,purpose:"board_identification",indicator_lease_id,consent:{capture:true,cloud:false}}` -> `201 {capture_id,frame_ref,width,height,orientation,expires_at,privacy_generation,quality:{blur:"ok|poor|unknown",exposure:"ok|poor|unknown"}}`. One frame only after bounded warm-up <=2 s/10 frames discarded in RAM; error if device/mode unavailable. `frame_ref` is random opaque ID, not path/URL.
- `GET /v1/camera/frames/{frame_ref}` -> JPEG, only authorized local wall proxy and matching privacy generation; `Cache-Control:no-store`, no referrer, expiry 410. Browser clears object URLs and pixels on off/expiry. This route is not exposed to general LAN viewers.
- `POST /v1/camera/select` `{request_id,frame_ref,privacy_generation,rect:{x:0.2,y:0.1,w:0.4,h:0.5},rotation:0}` -> `{selection_id,source_frame_ref,transform,expires_at}`. Coordinates normalized in original orientation, clipped/rejected out of range. Max one crop; expiration never extended. Wall contain-fit transform reverses letterboxing before sending. `top left`/`the connector on the right` proposes region for owner confirmation if ambiguous. Hand pointing is optional selection evidence, never authorization.
- `POST /v1/vision/analyze` `{request_id,selection_id,turn_id,generation,question,provider:"cloud|local",consent_id?}` -> `202 {analysis_id,state:"running"}`; `GET /v1/vision/analyses/{id}` -> `{state,observation?,error?}`. Cloud consent binds selection hash, provider, purpose and current policy version, expires with frame; cannot be reused for new image. Provider is fixed by validated configuration, not arbitrary URL from model.
- `POST /v1/camera/off` `{request_id,reason:"voice|guest|cancel|expiry"}` -> `{state:"off",privacy_generation:new_value,frames_remaining:0}`. Idempotent and higher priority than inference lock. Analysis cancel endpoint accepts `{analysis_id,generation}` and returns cancellation state.

Observation `{schema:1,observation_id,capture_id,selection_id,expires_at,source:"cloud|local",model_id,markings:[{text,rect,confidence:"high|medium|low"}],board:{manufacturer:null,model:null,revision:"unknown",evidence:[],confidence:"low"},objects:[{label,rect}],limitations:["Revision text blurred"],next_step:"request_closeup"}`. Coordinates remain in original photo frame with transform provenance. No pinout/voltage fact inferred from connector shape. Board identity is a hypothesis until markings match an authoritative source. If 8/10 parts cannot be read, explicitly abstain and ask to reposition, improve light or use phone close-up, not invent a sharper image.

### 4.4 Vision routing and acceptance

Default first path is consented selected frame to a configured **Claude vision API adapter**, not the text-only warm brain. Model ID is deployment configuration verified against supported image API; no hardcoded historical model. Adapter strips metadata, downsizes overview to max 1600 px long edge, retains selected native-resolution crop within provider limits, maximum one upload/request and two requested analyses/minute. Timeout 15 s; one retry only before dispatch, never automatic duplicate after uncertain upload. Provider privacy/retention settings and legal/account policy must be recorded before `cloud_enabled=true`; unknown retention keeps uploads off. Local quality checks and region selection always available without cloud; optional local OCR comes in Stage 6. Offline means ask for typed marking or local-only analysis if verified, not silently upload elsewhere.

NEW tests `wall/tests/vision/test_{privacy,capture,regions,cloud_adapter,observations}.py`: fake V4L2, wrong-device rejection, malformed/oversized JPEG, expiry during upload, guest/off races, stale region after move, out-of-bounds coordinates, logs free of frame/base64, network-off default and provider-timeout handling. No test fixture uses private desk images without explicit consent.

Real room: 10 representative boards/parts, readable marking correct >=8/10 or explicit abstention; zero unsupported pinout claims. Ten off/guest/unplug trials prevent new capture/upload, including off during selection and queued upload. Validate LED/indicator from desk, USB disconnect and selected microphone unchanged. Test 15-60 cm focus positions and record actual supported resolution. Done requires mount review, camera transfer safety handoff, retention gate and optical results; a working USB stream alone is not acceptance.

## 5. Agent View

### 5.1 Actual R2 contract, not imagined browser capabilities

`A/pi/docs/AGENT_VIEW_API.md` is the authority for current wire behavior. Owner update supersedes its older status wording: **orchestrator-accepted, not release-passed; host stays off until wall pane ships**. HTTP 503 must produce exactly the useful status **Agent View is offline**, a quiet wall receipt and no host-start attempt. Do not enable/restart services, forge telemetry, loosen browser isolation or retry-loop to make this pass.

R2 is a disposable restricted document viewer, not an arbitrary research browser. Two catalog IDs only: `ender3-repository`, `ender3-pcb-v112`, pinned to the documented Creality commit. JavaScript, forms, downloads, frames, WebSockets and broad network navigation are disabled. The current host also launches Chrome with `--disable-webgl`; SwiftShader CPU cost applies to a future approved CAD-capable browser, not a currently functioning R2 3D viewer. `type` means local text search. `rotate_drag` is unsupported; `cad_enabled=false`. No verified connector map exists, including for revision 1.1.2. A matching PCB export proves document identity, not a port or voltage. No PDF/general search/photo-reading pipeline is installed in Agent View. Do not work around these bounds through generic browser tools.

M NEW `wall/brain/agent_view_client.py` implements `state`, `start`, `continue_action`, `stop`, `resume`; NEW `wall/brain/agent_view_tasks.py` implements bounded task transitions and observation handoff. `engine.py` dispatches an explicit owner Agent View request to this client; no attention source can start it. Listener cancellation calls brain cancellation, which invokes stop using last known identities even while a tool request is in flight. Brain owns the Mira integration credential; browser/model never receives it. Existing loopback source/origin/header restrictions remain unchanged.

Actual calls on Agent OS :3456:

```json
POST /api/hooks/agent-view/start
{"source_id":"ender3-repository","agent":"Mira","board_revision":"unknown","photo_ref":"opaqueAlphanumericIntakeId"}
```

All keys are optional per R2; omit absent photo rather than sending a URL/path/null of unknown validity. Board revision enum `unknown|1.1.2|4.2.2|4.2.7|other`. `photo_ref` is metadata only; R2 does not read the camera image. Mira's vision observation is held in its own task, and the agent uses markings to identify the board itself. Do not require owner to provide the identity up front, but ask for a better view when evidence is insufficient.

`GET /api/hooks/agent-view/state` returns sanitized metadata including `session_id`, `session_epoch`, `command_generation`, `document_generation`, `privacy_generation`, `geometry_id`, `state`, `source_id`, `frame_seq`, viewport, transform, `action`, `cad_enabled`, `presentation_lease`. `agent_view_host.py:metadata()` defines this flat metadata object; tool success returns `{...metadata, result:{...}}`, where find returns `matches` and highlight can return `rect` plus `verified_port:false`. Pin exact fixtures against `agent_view_host.py` and `agent_view_models.py`; refresh state before the next action rather than assuming an old response remains current. Do not add proposed keys to these strict R2 request models.

```json
POST /api/hooks/agent-view/continue
{"session_id":"actual32hex","session_epoch":"actual32hex","command_generation":2,"document_generation":1,"geometry_id":3,"tool":"find_text","text":"V1.1.2"}
```

Use actual immediately preceding identifiers, never example strings or locally incremented guesses. Allowed tools: navigate with catalog `source_id`; find_text/type with <=100-char text; click/highlight/report_rect with current observed handle; scroll delta -600..600; zoom 0.5..2; screenshot observation; hide/show/pause/resume/close; identify_board with enumerated revision. Each action serializes, server deadline 12 s, client 13 s. Stale state/handle refusal means fetch state and reassess, not automatic replay of a click. A timeout is unknown action outcome until state readback. Cancellation:

```json
POST /api/hooks/agent-view/stop
{"session_id":"actual32hex","session_epoch":"actual32hex","command_generation":2,"mode":"close"}
```

Stop bypasses tool lock and advances generation. Later old model actions must be dropped. `pause` preserves bounded task state but revokes pixels; `close` disposes browser. No resume without explicit owner request plus fresh telemetry.

### 5.2 Presentation, voice interaction and privacy

Presentation lease is currently `{owner:"agent-view",intent:"interrupt_airplay",requested:boolean,priority:"below_voice_alert_guest_night"}`. It is a **request**, not proof AirPlay was stopped or wall changed. Wall presentation owner saves prior routing, grants only explicit owner requests, shows stop control and restores the prior route on close/expiry if no newer owner selection has superseded it. Do not control UxPlay or promise sender playback pause/resume from Mira. Unsolicited cards cannot interrupt AirPlay.

R2 blocks frames while voice is listening/thinking/speaking, during guest/night/unknown policy, hidden presentation, bad wall metrics or thermal state. Sequence must therefore be: accept spoken request -> short acknowledgement if necessary -> return listener to idle -> wall grant/fresh telemetry -> start/show and observe -> talk about result only with awareness speech will revoke pixels. After speech, explicit owner `show that again` resumes with fresh observation; do not secretly override R2's explicit-resume rule to keep an image visible behind speech. If future wall integration wants automatic post-answer resume, that is an API/policy revision requiring separate acceptance. This restriction is a real usability limit, not a fabricated simultaneous voice/CAD demo.

Wall worker owns read-only `/api/glance/agent-view`, metadata SSE `/events`, latest binary `/frame?seq=N&session_epoch=E&privacy_generation=P`. It must check generations again after decode, keep one pending decode, blank immediately when blocked, and not cache historical pixels. Mira does not fetch/relay browser frames into its conversation logs. R2 has no event history; reconnect gets current state. `action.frame_seq=null` is not proof of an action result. `verified_port:false` stays visibly unverified.

### 5.3 Board/reference workflow and capability gap

Task states `requested -> capture_needed -> identifying -> reference_ready -> viewing -> awaiting_owner -> complete|unsupported|offline|cancelled`. Stage 4 supplies one observation with exact markings and uncertainty. Agent compares markings to reference identity; conflicting/illegible revision yields a request for closer image. Example Ender board path:

1. Explicit `look at this board and find the port` authorizes capture only. Obtain cloud consent separately if needed.
2. Vision extracts markings; agent decides revision from evidence. `identify_board` records that decision, does not verify electrical mapping.
3. R2 can show official pinned repository/1.1.2 PCB document and search/highlight matching text. For 4.2.2/4.2.7 or a port claim, say the installed reference set cannot verify it. Do not substitute 1.1.2.
4. A highlight without connector mapping is labelled document text, not a verified physical port. Camera pixel box, schematic location and CAD entity ID remain separate coordinate systems.
5. If CAD rotation requested today, return unsupported with static reference fallback. Never animate a fake rotation or claim a port found because a rectangle rendered.

To fulfill the full future port/CAD scenario in the one-go build, reserve a **separate Agent View capability package**, not a Mira client shortcut: revision-qualified source catalog and connector maps with source hashes; supported document/PDF intake if approved; a controlled CAD renderer with vetted assets; explicit `capabilities` response; typed entity/port references with revision and geometry generation; tests binding model entity to schematic and photo correspondence. Proposed future capability response `{api_version:3,capabilities:{catalog_search:false,pdf:false,cad_rotate:false,verified_ports:false},catalog_revision:"..."}` is **not an R2 route or accepted request field**. Implement only in the Agent View owner's files after a contract revision and independent safety/resource review. Broad browsing, logged-in account actions and arbitrary script execution remain out of scope. Restricted-source research can be done by the existing authorized Hermes read-only route and shown as a result card, but cannot inject new sources into R2's allowlist.

For CPU-bound SwiftShader, constrain approved CAD to one small verified model, bounded triangles/textures and timed rotation; measure wall and voice under load before enabling. Prefer verified static diagrams when it fails. No power cap requested or added. Existing cgroup CPU/memory protections and thermal gates are not a power cap and must not be removed.

### 5.4 Acceptance and release split

NEW M `wall/brain/tests/test_agent_view_{client,tasks}.py`: exact closed R2 request shapes, 401/403, 503 offline, stale generation, cancellation during tool lock, unsupported rotate, wrong revision, no verified-port claim, frame expiry, owner-only start, AirPlay request versus actual grant, timeout reconciliation. Use fake transport, never start production host during unit tests.

Real room after wall pane acceptance: explicit request interrupts display routing from AirPlay, unrelated nudge does not; start off returns offline once; approved host start still requires real telemetry and sandbox success. Board scenario identifies correct revision or asks, shows exact supported source, cancellation blanks and restores prior routing without overriding newer owner actions. Speaking revokes pixels as R2 requires. No embedded page/image instruction can authorize a new task or action.

Two acceptance labels are mandatory: **R2 Mira integration passed** can mean honest restricted document viewing and unsupported CAD; **full board/port/CAD workflow passed** requires the separately accepted capability package and correct real model rotation/verified mapping. Never use the first label as evidence for the second. Host remains off until the external wall-pane release gate is explicitly recorded.

## 6. Optional local vision

### 6.1 Build the adapter and benchmark, not a compulsory resident model

Stage 6 ships code and benchmark fixtures in the one-go build but remains disabled unless it earns deployment. NEW M `wall/vision/local_worker.py`, `resource_gate.py`, `watch.py`, `wall/tests/vision/benchmark_local.py`, `wall/docs/local-vision-results.md`. Extend Stage 4 `local_adapter.py` to launch one isolated inference child, enforce deadline, collect peak RSS/CUDA memory and unload after request/60 s idle. Avoid unreviewed remote model code and pin artifact hashes/runtime versions. First candidate is small OCR/region proposal such as Florence-class, not a promise of reasoning quality. Moondream/Qwen-class are optional experiments only after a measured need and remaining memory justify them.

Local provider implements the same Observation schema, with explicit OCR versus identification capabilities. `provider=local` never falls through to cloud without a new consent. GPU admission requires MemAvailable >=4 GiB before launch, projected post-load >=2 GiB, no active STT, no Agent View task, fresh thermal/wall telemetry, temperature <80 C and no throttling. Measure actual peak; reject a candidate whose peak plus reserve cannot fit. Speech preemption cancels/unloads optional vision within 1 s; if runtime cannot release promptly, it fails acceptance. One local model max; no model-download or install during normal turns.

Optional watch is explicit and bounded, not continuous room awareness. NEW `/v1/vision/watch` POST `{request_id,selection_id,duration_s:60,interval_s:10,condition:"visible_change",consent_id}` -> `{watch_id,expires_at,state:"active"}`; DELETE-like cancellation via POST `/v1/vision/watch/stop {watch_id}` -> `{state:"stopped"}`. Limits duration <=120 s, interval >=10 s, max 12 frames, local-only comparison, fixed work-mat ROI, visible countdown. No guest operation, cloud watch, background restart/resume, gesture approval, automatic printer/account action or safety guarantee. It reacquires frames under the explicit bounded session grant, deletes each after comparison and retains only the current baseline in RAM. Meaningful change produces one Stage 1 event keyed by watch ID, expires after 60 s, subject to all ordinary quiet/quota rules; explicit requested report can bypass unsolicited quota but not privacy. Camera off stops watch immediately. Movement outside ROI or changed camera pose invalidates baseline and asks for reselection.

### 6.2 Acceptance

Unit: admission estimates versus measured usage, missing telemetry denial, speech preemption, worker timeout/kill, unload memory recovery, watch expiry/restart/off, identical-image dedupe and no cloud requests. Real room benchmark 20 representative consented images with transcription/identity ground truth and abstention labels; compare local and approved cloud path for error rate, p50/p95 latency, peak memory, wall frame time and full-turn speech latency. Run wall/music/STT/Pocket plus local inference, then a separate Agent View workload, never assume both fit. Maintain >=2 GiB available, no growing swap, no throttling and <=10% voice p95 regression. Correctness target >=90% on readable markings with zero confident wrong revision/port claims; unreadable images must abstain. If failed, retain local quality/crop tooling only, leave model/watch disabled and mark Stage 6 evaluated, not deployed.

## 7. Resource budget and release gates

### 7.1 Budget, placement and admission

Baseline is owner-supplied approximately 7 GB free on 16 GB nano, not a measurement from this run. Use kernel MemAvailable and explicit GiB thresholds for gates, not an optimistic sum of process RSS. CUDA/shared graphics allocations count against host headroom. All ranges here are planning envelopes until deployment measurements replace them.

| Component | Incremental nano envelope | Placement / rule |
|---|---|---|
| Attention, context, task/receipt stores | 0.15-0.35 GiB combined | Nano CPU, bounded queues/SQLite; no model polling |
| Streaming buffers and metrics | <0.10 GiB | Nano; 1 s PCM upper bound, text/metadata caps |
| Pocket fallback | Reserve provisional 1.0 GiB, measure actual | Nano CPU preferred if benchmark passes; no acceptance without RAM/latency evidence |
| Capture/JPEG/crop/cloud adapter | 0.10-0.40 GiB transient | Nano CPU, one frame/crop in flight; no resident VLM |
| Agent View host plus Chrome | Typical 0.7-1.5 GiB, cgroup max 2 GiB | Nano; CPU-bound SwiftShader for any future 3D, one browser only |
| Optional small OCR/VLM | 1-2 GiB initial experiment; larger may exceed 5 GiB | Nonresident nano child, never alongside Agent View; reject if reserve fails |
| Realistic TTS | No weights on nano | Aiserver P40; supplied candidate 2.7 GB VRAM, coexistence with Ollama must be rechecked |
| Heavy research, asset conversion, model evaluation | Off nano | Existing authorized Hermes/cloud or aiserver; no new uncontrolled host jobs |

Conservative common workload reserve: 0.35 + 0.10 + 1.0 + 0.40 + 2.0 = 3.85 GiB beyond baseline, before fragmentation/untracked browser work. With approximately 7 GB free this is plausible but not a guarantee. Optional local vision is excluded from this concurrent sum. Drop optional vision first, then close Agent View, then refuse new capture; preserve wake/mute/cancel/STT and existing wall. Pocket and remote TTS model placement must not silently evict other P40 workloads; coordinate with the model owner before load. No changes to power mode or watt cap in this spec.

Agent View's existing admission is stricter than general 2 GiB floor: >=4 GiB available and telemetry <3 s before start; <3 GiB for 2 s closes browser. <58 fps or wall p95 >20 ms blocks frames; <55 fps for 5 s closes; >80 C/throttling closes; 3 s missing telemetry blanks and 15 s closes. Existing cgroup MemoryHigh 1536M, MemoryMax 2048M, TasksMax 128, CPUQuota 150%, low priority, no auto restart remain unchanged. These are current R2 rules, not new guarantees about physical safety.

### 7.2 Reproducible acceptance sequence

NEW `wall/docs/usefulness-acceptance.md` stores run ID, versions, feature flags, synthetic fixture IDs, measured results and pass/fail. NEW `wall/tests/usefulness/test_scenarios.py` exercises cross-component fixtures without actual accounts/printers. Integration owner records baseline 10 min idle wall/music and 20 voice turns, then each stage, then 30 min combined workload on passively cooled nano. Observe MemAvailable, swap growth, CPU/GPU utilization, hottest valid thermal sensor/throttling, wall fps/p95 frame time, TTS first PCM and end-speech-to-first-audible p50/p95. Use existing read-only telemetry; missing real data blocks acceptance rather than supplying ideal values.

Stop combined test on throttling, temperature >=80 C, MemAvailable <2 GiB, sustained swap growth, wall <55 fps for 5 s or broken mute/cancel. Agent View may stop sooner under its own stricter guards. Do not repeatedly restart failed workloads. Thermal soak must cover remote TTS loss and Pocket operation, not only normal remote path. No simultaneous local VLM/CAD load; CAD is CPU-bound and can still starve wall even without GPU contention.

Failure injection matrix: Agent OS down, brain timeout, aiserver disconnected, speech server unavailable, stale calendar/school, relay acknowledgement lost, disk full, SQLite locked, wall absent, camera unplug, guest toggled during capture/upload/playback, Agent View 503, telemetry missing, browser sandbox failure, clock jump, process restart after action submit. Expected default is quiet degraded operation and honest status, never duplicate side effect, private disclosure or success claim.

Deployment is a later owner-approved operation. Implement all components in one build train, gate feature exposure in order 0 -> 1 -> 2 -> 3 -> 4 -> 5; Stage 6 only after measured acceptance. Do not treat feature gating as a return to owner-rejected Stage-1-only planning. Keep old `/v1/turn`, `/tts` and short wall templates compatible until new end-to-end tests pass. Rollback disables new feature flags first, restores last known config and service package through approved deployment procedure, and keeps newer DB read compatibility or uses tested migration backup. No git stash/reset/checkout/restore or production changes are performed by this planning job.

### 7.3 Behavioral release gate

Seven-day pilot after build: >=5 real desk tasks completed without phone, >=70% nudges marked useful, <=1 wrong/annoying interruption/day, zero guest disclosure, >=90% agreed command-set success, no failed tool reported complete. Camera should save >=3 photo/upload trips/week to justify continued setup. Retain only opt-in event/outcome metadata, no room audio/images. All stages have unit and real-room evidence; unresolved hardware/provider/Agent View capability gates remain explicitly blocked rather than being called done.

## 8. Work order and parallel worker ownership

### 8.1 Build order

1. Integrator freezes v1 schemas, fixture IDs, ownership manifest and external Agent View contract. Verify file names before launch; concurrent wall work may have added components since this review. No worker edits outside its manifest.
2. Parallel pure modules: attention store/policy; listener context/timers; remote speech provider; task/receipt/memory modules; camera broker; Mira Agent View client; wall display components. Each uses fake boundaries and shared frozen fixtures.
3. Feed owner adds stable IDs/freshness and rich adapters; integration owner wires modules into existing lifecycle/plugin registries and configuration. No worker independently edits `app.py`, `engine.py` or `mira_listen.py`.
4. Run cross-repo contract tests and privacy/cancellation/failure matrix. Resolve all wire mismatches before hardware deployment.
5. Approved room preflight: camera relocation/bed-check handoff, mount review, remote TTS benchmark handoff, source health and credentials provisioned without printing values. Approve and perform deployment separately.
6. Sequential real-room gates, then combined soak and pilot. Agent View host remains off until wall owner explicitly accepts pane and runtime release prerequisites. Optional local vision runs last, one process only.

### 8.2 Disjoint implementation briefs

Every brief includes: search toolbox and vault first; no secrets in output; no production deploy/restart or account/printer action; report reusable findings; use synthetic fixtures; name exact tests and report path; no edits outside owned files; never claim runtime acceptance from unit tests. Before multiple heavy jobs, measure available RAM and one job's peak, reserve 4 GB on the Mac and run at most floor((free minus reserve)/peak). Without measurements run one heavy job. This is a later build split, not authorization to spawn workers now.

| Worker | Owned files only | Deliverable and gates |
|---|---|---|
| W0 Integration/contracts | M `shared/usefulness/v1/**`, `wall/config/usefulness.example.json`, `wall/mira_listen.py`, `wall/mirakit/control.py`, `wall/listener_plugins/{__init__,brain_fast,brain_hermes,reporter_agentos}.py`, `wall/brain/{engine,server,prompt.md,CONTRACT.md}`, existing `wall/deploy/nano/*.json`, `wall/deploy/nano/README.md`; A `pi/server/{app,screens,glance,wall_settings}.py`, `pi/client/src/pages/Wall.tsx`, existing `pi/client/src/components/glance/screens/ScreenCanvas.tsx`, `pi/client/src/components/glance/screens/useScreens.ts`, `pi/client/src/api/{api,types}.ts` | Freeze schemas first, wire all owners' modules after their outputs, preserve legacy routes, own shared-file conflicts. NEW M `wall/tests/usefulness/**`, `wall/brain/tests/test_turns_v2.py`, `wall/docs/usefulness-acceptance.md`. No producer or provider implementation. |
| W1 Attention | A NEW `pi/server/attention/{__init__,models,store,policy,sources,service,routes}.py`, `pi/server/attention_defaults.py`, existing `pi/server/printer_poller.py`; A NEW tests `test_attention_{store,policy,sources,routes}.py`; M NEW `wall/listener_plugins/{intent_attention,attention_queue}.py`, `wall/tests/plugins/test_lp_attention.py` | Persistent queue, printer/session adapters, policy and delivery callbacks. No app/listener wiring. Validate restart/race/quota matrix. |
| W2 Conversation/timers | M NEW `wall/mirakit/{conversation,timers,turn_metrics}.py`, NEW `wall/listener_plugins/intent_timers.py`, existing `wall/listener_plugins/loop_turns.py`; NEW `wall/tests/test_{conversation,timers,turn_metrics}.py` | Context deltas, cancel generation, timers and metrics. Submit explicit hook signatures for W0, no edits to entrypoints. |
| W3 Speech transport/provider | M `wall/listener_plugins/{speaking,tts_remote,speech_link,playback_miraaudio}.py`, `wall/speech_plugins/{server_http,tts_engine}.py`, NEW `wall/speech_plugins/tts_streaming.py`, NEW `wall/speech/providers/**`, NEW `wall/speech/remote_server.py`, NEW `wall/deploy/aiserver/mira-tts.service`, NEW `wall/tests/plugins/test_streaming_tts.py` | Remote streaming, Pocket adapter, cancellation/backpressure/fallback; generic model interface. Read separate benchmark report, measure only in approved later run. No nano config edits. |
| W4 Tasks/memory | M NEW `wall/brain/{tasks,receipts,memory_ops,feed_context}.py`, existing `wall/brain/{relay,notes,sessions,daycontext}.py`, `wall/listener_plugins/intent_music.py`, NEW `wall/brain/tests/test_{tasks,receipts,memory_ops,feed_context}.py` | Receipt readback, explicit memory and delete invalidation, music readback. Pass fake-writer/relay outage and duplicate tests. Request W0 dispatch wiring. |
| W5 Feeds/briefs | A NEW `pi/server/attention/{feeds,briefs}.py`, existing `pi/server/{ambient,fork,fork_messages}.py`, `pi/google-feed/{google_feed,test_google_feed}.py`, `pi/classroom-sync/{classroom_sync,test_classroom_sync}.py`, NEW `pi/server/tests/test_attention_{feeds,briefs}.py` | Durable source IDs/per-topic freshness, direction-correct Fork semantics, one consolidated morning path. No new login or scheduler. |
| W6 Camera/local experiment | M NEW `wall/vision/**`, `wall/listener_plugins/intent_camera.py`, `wall/brain/vision_client.py`, `wall/deploy/nano/mira-camera.service`, `wall/tests/vision/**`, `wall/docs/{desk-camera-calibration,local-vision-results}.md` | Stage 4 and optional Stage 6 module ownership stays together; no second worker edits local_adapter. Privacy and geometry tests, hardware checklist, no physical move or cloud upload. |
| W7 Mira Agent View | M NEW `wall/brain/agent_view_{client,tasks}.py`, `wall/brain/tests/test_agent_view_{client,tasks}.py` | Exact R2 adapter, 503/offline, generation fencing, task status and unsupported capability receipts. No A Agent View files or host operations. |
| W8 Result/attention wall UI | A NEW `pi/server/mira_results.py`, `pi/server/tests/test_mira_results.py`; NEW `pi/client/src/components/glance/usefulness/{AttentionCard,FollowupIndicator,MiraResultPane,CameraSelectionPane}.tsx`, NEW `pi/client/src/components/glance/usefulness/{contracts.ts,usefulness.css}`, colocated `*.test.tsx` | Typed escaped rendering, follow-up countdown, visible capture/selection/clear and presentation receipts. No `Wall.tsx` edits, submit component integration contract to W0. Camera image proxy must enforce generation/expiry, no cache. |
| W9 External Agent View owner | Existing A `pi/server/agent_view*.py`, `pi/agent-view/**`, `pi/deploy/agent-view/**`, `pi/docs/AGENT_VIEW_API.md`, associated existing Agent View tests; wall pane files allocated explicitly with current wall session before work | Separately owned prerequisite, not a spawned worker in this job. Own actual pane, telemetry and host acceptance. Full CAD/source expansion requires new reviewed contract and its own disjoint manifest. W0/W8/W7 do not touch these files. |

Existing shared wall integration is owned only by W0: `useScreens.ts`, `ScreenCanvas.tsx`, `api/api.ts`, `api/types.ts` and `Wall.tsx`. W8 owns only the new usefulness subtree and result server module. Coordinate with the current wall session before assigning W0 any already-claimed file; if claimed, that session becomes its sole integration owner and W0 supplies a patch proposal without editing. Any additional file is assigned once in the ownership manifest, then frozen; no opportunistic shared edits.

Every worker returns: files changed, exported signatures, fixture/schema version, commands run and outputs, tests skipped, residual blockers, memory/resource estimate, deployment changes required, reusable findings. Integrator verifies actual outputs/logs and reruns combined gates. Worker completion is not deployment authorization or full-stage acceptance.

## 9. Open decisions and final verification

### 9.1 Decisions already settled

- Plan every stage now and build in one later train. Do not ask again to build only Stage 1.
- Reuse SV08 Sonix top camera; no MX Brio purchase recommendation remains.
- Realistic voice inference on aiserver P40; Pocket on nano fallback; provider stays model-independent.
- Voice model chosen 2026-12-18 (owner: "Yes, use it"): Chatterbox Nano FP32 with the bundled Marius reference on the aiserver P40 (measured first audio 529 ms with the sentence pipeline, RTF 0.268, about 2.7 GB VRAM next to Ollama). Report: vault note Jetson Orin NX Head Server, section TTS on aiserver P40.
- Explicit Agent View requests may interrupt AirPlay; nudges may not. Agent identifies the board from evidence rather than requiring owner to know its model.
- No power cap. Resource priority, isolation, thermal shutdown and existing cgroup limits remain.
- Agent View acceptance is not release passage; host off until wall pane ships, start 503 -> offline.

### 9.1b Owner decisions 2026-12-18 (supersede the defaults below)

- **Camera frames to Claude:** "yes and not just request only". Mira may send desk frames to Claude vision on request AND on her own initiative (for example to check a print, a solder job or what he is holding), so Stage 4/6 watch behaviour is allowed, not off-by-default. Keep: a visible on-screen/on-light indicator whenever frames are captured or sent, no frame storage by default, guest mode disables capture, a voice and hardware off switch, and a per-hour cap on unsolicited uploads (set it in Stage 0 config and tell the owner the number).
- **Quiet hours:** "22:00-07:00 only". Proactive nudges are spoken outside 22:00-07:00 even during focus or music (duck the music), and shown as wall cards only during 22:00-07:00. Timezone America/New_York.
- **Memory:** "Only when unclear". Save directly when he clearly says remember; confirm only when the intent is unclear; "forget that" always works.

### 9.2 Remaining owner decisions, with safe defaults

| Decision | Default until decided | Blocks |
|---|---|---|
| Cloud upload permission and acceptable provider retention | No upload; local capture only after explicit request, no inference without approved path | Cloud vision usefulness, not attention/conversation |
| Night/focus/music urgent-speech exceptions and local timezone | Exceptions off; night 22:00-06:00 in explicitly configured timezone, no speech if timezone unknown | Proactive speech configuration only |
| Mount position/arm budget and physical camera move timing | No purchase/move; retain SV08 top until bed-check handoff approved | Real-room camera acceptance |
| Durable memory confirmation preference | Confirm every write/delete; guest disabled | No blocker for code or safe default pilot |

Engineering validations, not owner preference questions: actual Sonix resolution/focus/mount; Classroom feed host/login health; Pocket benchmark and ARM64 packaging; P40 coexistence; provider retention controls; Agent View wall/runtime gate; full port/CAD capability contract. Investigate those before asking owner to supply facts already available in code/hardware.

### 9.3 Verification status of this specification

This is a source-grounded planning deliverable, not implementation. Reviewed original plan, prior progress, actual Agent View R2 docs and host/routes, listener timing/audio/TTS seams, brain HTTP/relay/memory symbols, Agent OS feed/poller/message paths, and non-sensitive Sonix camera evidence. No nano/aiserver connections, camera captures, cloud image requests, installs, service starts, account actions, git mutations or code edits were performed. Only this spec and requested progress/report files were written. No token/key/password/credential/.env file was opened.

Existing-versus-proposed distinctions are explicit throughout. Source-derived facts: relay boolean means handoff; current speech route returns whole WAVs; real class is `Speaker`; Sonix optical specs are unestablished; Fork waiting is directional; current Agent View has no CAD/verified connector map and disables WebGL. Supplied benchmark numbers remain supplied evidence rather than rerun measurements. All new API shapes, thresholds beyond R2, file additions and services are design proposals with tests, not claims of deployment.

**TL;DR:** Build one coherent attention/conversation/action system, then deliberate desk vision and a capability-honest Agent View client. Keep remote streaming voice pluggable, local fallback dependable, and every side effect backed by a receipt.

**Owner next steps:**
1. At build scheduling, approve cloud-frame policy and camera move/mount timing; all undecided features stay safely off.
2. No action is needed now to preserve the plan. Implementation and runtime acceptance are separate future work.

