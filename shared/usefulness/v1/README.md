# Usefulness v1 contracts

Unit-tested only. No service is wired or authorized by these payloads. Import
`validate(kind, obj) -> list[str]`, `load_fixture(name) -> object` and
`SCHEMA_VERSION = 1` from `shared.usefulness` or `shared.usefulness.v1.contract`.
An empty error list means valid structure, not freshness, consent or completion.
`kind` is one of the case-sensitive schema names below. The validator uses only
Python's standard library, performs no I/O beyond its packaged schemas/fixtures,
and reports rule paths without echoing private values.

## Shapes and owners

Every shape has required `schema: 1` and UUID `request_id`. UUIDs use the canonical
hyphenated form; upstream entity/catalog/device IDs remain bounded typed strings.
UTC timestamps use RFC3339 with `Z` or `+00:00`. Every object is closed, including
nested objects and each union branch. `null` is allowed only where declared.

| Schema | Fields beyond schema/request_id | Producer -> consumer |
| --- | --- | --- |
| Event | event_id, source, entity_id, source_version, dedupe_key, kind, observed_at, source_updated_at, expires_at, urgency, privacy, title, summary, action {kind,target_id}, status, revision. Optional persistence fields: first_seen, last_seen, snooze_until, wall_delivered_at, speech_claimed_at, speech_delivered_at, acknowledged_at, resolved_at, resolution_reason, source_health, delivery_attempt_id. | W1/W5 Agent OS attention -> W1 listener, W2 context, W8 wall |
| Context | conversation_id, turn_id, generation, context_revision, topic, selected {kind,id,revision} or null, task_id or null, facts [{text,source,as_of}], pending_confirmation {id,kind,target_id,target_revision,payload_hash,expires_at} or null, expires_at. | W2 listener -> W0 brain routing, W4 tasks, W7 Agent View |
| Receipt | receipt_id, task_id or null, action_kind, target_id, state, intent_hash, confirmation_id or null, submitted_at/verified_at or null, evidence {kind,source_id,source_revision,summary} or null, error_code or null. | W4 brain actions and W7 client adapter -> W0 listener, W8 wall |
| Result | result_id, task_id or null, status, spoken_summary, display {title,blocks,references}, receipt_ids. Blocks are paragraph {type,text}, list {type,items}, or code {type,text,language?}; references are {label,url,source_updated_at}. Optional agent_view {task_state,board_revision,source_id,observation_id,cad_enabled,verified_port}. | W0/W4/W7 brain -> W0 listener, W8 result store/wall |
| CameraObservation | observation_id, capture_id, selection_id, expires_at, source, model_id, markings [{text,rect,confidence}], board {manufacturer,model,revision,evidence,confidence}, objects [{label,rect}], limitations, next_step, transform {source_frame_ref,rect,rotation,source_width,source_height}. rect is {x,y,w,h} in original normalized photo coordinates. | W6 camera/vision -> W0/W7 brain, W8 selection wall |
| SpeechEnvelope | Request: utterance_id, turn_id, generation, sentence_index, text, voice_id or null, format {encoding,sample_rate,channels}, deadline_ms. Stream records: start {type,utterance_id,provider,voice_id,provider_version,model_id,sample_rate,channels,encoding}; audio {type,seq,samples,pcm_b64}; end {type,samples_total,status}; error {type,code,retryable}. Cancel: {type:"cancel",utterance_id,generation}. | W3 listener -> W3 speech/provider; records return to listener |
| Error | error {code,message,retryable}. Code is closed across all errors, not provider text. | All new local services -> their callers |

## Integration decisions and bounds

- The common version and request ID are added to spec examples that omitted them,
  including error and speech records. Echo the originating request ID on every
  speech record. Separate mutations, including cancel, use their own request ID.
  Do not inject these keys into the existing strict Agent View R2 wire API.
- Speech request remains undiscriminated, matching section 2.2. Responses use
  `type`; cancel adds `type:"cancel"`. Start includes model/provider version so
  identity is not inferred from a cache key. PCM is 24 kHz mono signed 16-bit LE.
- Agent View-specific result metadata is optional and never changes the base
  `partial|complete|failed` result status. R2 `cad_enabled` and `verified_port`
  must be false. Offline is represented as a partial result with the exact useful
  spoken text `Agent View is offline`; task states include unsupported/offline.
  This is Mira metadata, not a new Agent View host capability or route.
- Camera transform provenance is required; a bare crop rectangle is not enough.
  Board revision is observed free text, unlike Agent View's closed revision enum.
- Event action kinds, source/kind names, receipt action kinds, confirmation kinds,
  next steps and error codes are explicitly frozen in the JSON files. Values not
  spelled out by the spec were given a narrow initial registry. W0 must reconcile
  producer names before wiring; never add an unrestricted string fallback.
- Schema assertions enforce field lengths, cardinalities, numeric limits, closed
  shapes and formats. Additional validator bounds enforce 6000 aggregate fact
  characters, 12000 aggregate block characters, normalized rectangle containment,
  PCM decoded length, 16 KiB event / 64 KiB speech / 256 KiB overall compact JSON
  ceilings. HTTP handlers must separately bound original wire bytes before JSON
  parsing. Additional bounds are Python rules, not portable JSON Schema keywords.
- Services still own temporal ordering, TTL/clock checks, 60-second confirmation
  expiry, stream sequence/total consistency across records, cancellation fencing,
  source revisions, action readback, idempotency, authorization, URL allowlists,
  text escaping and all privacy/consent policy. Hash fields carry hashes only;
  these contracts neither compute nor authorize an intent.

## Fixtures and verification

`fixtures/<Schema>.valid-NNN.json` and `.invalid-NNN.json` are stable synthetic
payload IDs. `fixtures/manifest.json` supplies kind, validity and expected error
rule for each. There are two valid/two invalid fixtures per schema, plus speech
records covering all six union branches. Copy/version-pin these files into Agent
OS tests; do not create an Agent OS runtime filesystem dependency on this repo.

Run `python3 -m pytest -q wall/tests/usefulness`. `check_schema(schema)` recursively
rejects unsupported keywords/formats/dialects; its audit test prevents adding a
schema keyword without validator support. Negative controls exercise every
assertion keyword. A schema mutation breaks a previously valid fixture.

The example config keeps feature master switches off. Its allowed policy is
22:00-07:00 America/New_York quiet hours, spoken focus/music nudges with ducking,
six unsolicited vision uploads/hour with indicator/no storage/no guests,
only-when-unclear memory confirmation, always-enabled forget intent, and selected
Chatterbox Nano FP32/Marius with Pocket fallback. `unsolicited_enabled:true` is a
permission under the disabled vision/cloud masters, not deployment enablement.
W0 must give the new focus/music policy keys precedence over legacy exception
flags, and gate watch separately. No credentials or remote endpoint are provided.
