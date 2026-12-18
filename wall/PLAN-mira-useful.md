# Mira: useful first, eyes second

**Plan, 2026-12-18. No implementation or purchase authorized by this document.** Mira should become the fastest way to handle a real interruption while working at the desk, not another general-purpose chatbot. Start with a small, reliable attention queue that notices a finished print or an agent genuinely waiting for an answer, shows one actionable card, and accepts a spoken response. Then make the conversation features already in the code dependable, add explicit durable memory and reliable tool receipts, and connect an on-demand overhead camera to the wall's Agent View. **Yes, a desk camera is worth adding, but continuous vision is not the first fix.** Buy a Linux/UVC webcam and a stable overhead arm only after confirming desk geometry and the privacy controls. Default to a single consented cloud-vision frame, not a permanently loaded local VLM competing with speech and the 60 fps wall.

## Top five changes

1. **One attention queue, not more notifications.** Print completion/fault and actual pending agent questions first. Every nudge has an action, an expiry, a source, and working snooze/mute controls.
2. **Make existing conversation primitives feel real.** Verify the existing 8-second wake-free follow-up and wake-word barge-in in the room; show when Mira is listening, retain task context across routes, and measure end-to-end first audio.
3. **Close the loop on work.** Short spoken answer plus a useful wall card; explicit remember/forget; persistent task outcomes; no “done” until a tool receipt or visible result confirms it.
4. **Add “look at this,” not surveillance.** An overhead Logitech MX Brio plus Elgato Master Mount L and Flex Arm L, about **$280 at the observed sale price or $310 at camera list price**, before tax, cable and privacy-switch extras. Photograph a selected desk region only on request.
5. **Make Agent View the shared workspace.** The camera establishes what is on the desk; a bounded browser task finds the correct reference, opens the drawing/CAD view, and highlights the relevant port. Explicit requests can interrupt AirPlay; unsolicited nudges cannot.

## Evidence and scope

This is a **local source/vault review plus public-source research**, not a live deployment audit. No SSH, service calls, camera tests, model loads, account actions, or code changes were performed. Runtime facts supplied in the brief are accepted as the planning baseline: Jetson Orin NX 16 GB, roughly 7 GB free, CUDA 12.6, MAXN SUPER, passive cooling, USB JOUNIVO JV603 microphone, HDMI speakers, Spotify/Soloist, and the wall kiosk.

The root `README.md`, `PROJECT_STATUS.md` and `AGENTS.md` largely describe August work. `wall/README.md` still describes Pi/Mac-mini topology. Prefer `wall/deploy/nano/README.md`, current plugin code, and dated vault updates. Even nano's December 14 README predates the Spotify adapter noted in the hardware vault entry. None of these is proof that every setting is active today.

### What the code already implements

| Capability | Evidence | Planning consequence |
|---|---|---|
| Entire audio path hosted on nano | `wall/deploy/nano/README.md:3-14`: speech :8765 and listener run as `mira`; brain :8771 runs as `agent`; Agent OS :3456 and Hermes :8642 are local | Do not propose migrating voice to nano again. Model inference behind Claude Code remains cloud-backed, despite the local process. |
| Wake, VAD, STT, fast local intents, brain, TTS, follow-up | `wall/mira_listen.py:442-561`; listener plugins; `wall/speech/server.py` dispatches to speech plugins | Improve the current turn path rather than replacing it with the old architecture diagram. |
| Wake-free follow-up | `listener_plugins/loop_turns.py:65`: default 8 seconds; `mira_listen.py:555-560` opens the window after the reply | This is a verification/tuning job, not a missing feature. |
| Barge-in | `loop_turns.py:82-95`: wake word interrupts thinking/playback, with guard against self-triggering and cancel vocabulary | Existing barge-in is **wake-word based**, not full-duplex interruption on any speech. |
| Fast conversational brain | `brain_fast.py:94-128`; `brain/engine.py`, `pool.py`, `prompt.md` | Warm Haiku, no general tools; structured marker actions, otherwise Hermes escalation. Fast route timeout before speech can fall back; after speech begins it does not replay through Hermes. |
| Short-term and retrieved memory | `brain/README.md:21-64,108-111`; `brain_fast.py:94-115`; nano config points notes at `/srv/vault` | About 180 seconds of listener conversation reuse; warm process recycling at 12 turns/10 minutes in documented defaults. Vault search is already there. Persistent task memory and cross-route continuity are still distinct work. |
| Wall answers and app screens | `brain_fast.py:166-183`; `intent_screens.py:38-70`; Agent OS `screens.py:48-84` | Brain emits answer/list; local intents open school, week, printers, morning, recap, exams, board, homelab. Do not claim these need building from scratch. |
| Session answering | `brain/prompt.md:56-71`, `engine.py`, `relay.py` | Dictation plus explicit “send” confirmation already exists. Preserve it and verify delivery, stale-session handling and permission boundaries. |
| Morning brief | Agent OS `ambient.py:928-934`, `screens.py:970-1001,1063+` | Mic muted-to-live transition between 05:00 and 11:00 can show the morning brief; scheduled screens already exist. Avoid a competing scheduler. |
| Music adapter | Newer vault: `spotify-nowplaying.service`, Soloist :4540, compatibility API :4534 and covers/lyrics :4533 | Old README says music points at an offline mini. Verify deployed routing before planning a new Spotify integration. Local `intent_music.py` already handles pause/resume/next/volume/status. |

**Existing turn, in plain language:** local wake spotter and VAD capture speech, local GPU STT transcribes it, the wake gate rejects false wakes, a matching local intent handles simple commands, otherwise `brain.fast` sends text to the warm tool-free brain. Brain injects relevant DAY, session and scrubbed vault context. Work needing tools goes to Hermes, carrying a small recent-history block. Reply text is chunked into TTS/playback; voice hooks and level events animate the wall. At completion the listener opens its follow-up window. The `/api/hooks/voice` route reports voice state; posting there alone does **not** synthesize or play speech.

## 1. Why the phone still wins

| Owner job | Claude/GPT app advantage | Mira today / gap | Room-specific opportunity |
|---|---|---|---|
| Ask a detailed technical question and refine it | Readable long answers, stable thread, easy correction | Fast voice prompt deliberately caps replies at two short sentences; room STT and route changes add friction | Speak the conclusion and place steps, references and diagrams on the wall. |
| Show a board, part, error or port | Take/upload a photo immediately | No desk camera in the current hardware; text-only brain contract | “Look at this connector” without putting down the board. |
| Continue yesterday's project | Persistent chat and attached files | Retrieved vault notes exist, but warm conversational state is short-lived and not a task ledger | “Continue the bracket fit issue” recalls the accepted dimensions, open question and next step. |
| Research and act on an account | Integrated tools, visible progress, approval UI | Tool-free brain escalates to slower Hermes; actual permissions and tool availability vary | Read-only preparation while the owner works, then one visible approval and a receipt. |
| Get a reminder that changes an action | App notifications and persistent agent tasks | Existing feeds and screens are mostly reactive; useful attention policy is missing | “The P2S finished. Leave it to cool” or “The CAD agent needs the hole spacing.” |
| Reply to agents | App/terminal makes the target and prompt visible | Session briefs and confirmed relay exist, but are not a dependable proactive workflow yet | Wall shows the exact question; owner answers without leaving the workbench. |
| Trust a result | Scrollback, citations, editable text | Brief speech disappears; generic confirmation can outrun wall/tool delivery | Durable receipt card with source, freshness, result and undo/stop where applicable. |
| Use the assistant away from the desk | Phone is portable | Mira is room-bound | Do not pretend to replace this. Keep a companion read-only handoff to the existing app/inbox. |

The defensible target is **replace the phone for desk-time questions, context checks and small actions**, not replace a full coding environment or all mobile use. Mira's moat is shared physical context, the wall, printer/home telemetry and low-friction hands-free action. Merely giving the voice a larger model does not deliver that.

### What “GPT dots” actually is

OpenAI's current [dots safety documentation](https://learn.chatgpt.com/docs/enterprise/dots-security) describes a **personal cloud software agent that keeps working between conversations**, not a standalone hardware device. It keeps context, uses connected accounts, supports scheduled work and owner oversight. Its between-request proactive research is described as read-only, distinct from authorized scheduled tasks. The owner may have meant this or a particular demo; no hardware identity should be assumed.

The useful patterns to borrow are persistence, relevant preparation, inspectable progress, and small actionable interventions. [Meta's glasses](https://about.fb.com/news/2024/09/ray-ban-meta-glasses-new-ai-features-and-partner-integrations/) illustrate hands-free visual context and reminders. [Bee](https://bee.computer/) illustrates memories and to-dos extracted from daily interaction; its [terms](https://bee.computer/terms) distinguish deleting audio from retaining derived transcripts and summaries. Do not copy indiscriminate room capture. Hardware/service continuity also matters: [Limitless](https://www.limitless.ai/) stopped selling Pendant on December 5, 2025 following its Meta acquisition and announced existing-customer support through 2026. Mira should remain useful when a cloud service or a model is unavailable.

## 2. Proactivity: an attention policy, not an autonomous narrator

### One small event-to-attention path

`existing feed or event -> normalize + freshness check -> deduplicate -> policy -> wall card / listener speech queue / defer -> owner response -> verified outcome`

Implement a small policy component adjacent to Agent OS, reusing its feeds, screen stack and inbox. Add a narrow listener-owned enqueue interface for speech instead of a second process writing directly to the speakers. Only the listener arbitrates TTS, ducking, interruptions and follow-up capture. Do not run a language model every polling tick. Initial rules and wording are deterministic; an optional one-shot summarizer can shorten a batch later.

Persist only event metadata and preferences in a small local store: `event_id`, source entity/job/session ID, event version, observed time, source-updated time, expiry, urgency, dedupe key, delivery state, snooze-until, acknowledgement/resolution and category preference. Do not persist raw room audio. On restart, establish a baseline without announcing every existing item. Persist delivery markers across restarts; resolve/expire cards when their source changes. Use an outbox/idempotency key for tool actions so retries never send a second reply or start a second job.

### Data already available and its limits

| Signal | Existing source | Proposed rule | Important validation |
|---|---|---|---|
| Print complete or fault | printerHub `http://100.92.108.4:7130`, existing Agent OS printer adapter/poller/inbox | Transition for a known job to finished/failed/paused; completion shown first, fault can speak when allowed | Hub reports telemetry, not visual proof of spaghetti. Offline is not failed. “Finished” is not “cool enough to remove.” Use stable job identity, not percentage alone. |
| Agent needs an answer | `GET /api/hooks/sessions/briefs`; `pending_question`, `last_event_at`, host freshness | Nudge once for an unresolved, answerable question with exact target; group additional questions | `status=waiting` alone is insufficient: some waits are permissions, network, or worker waits. Speech must never approve a harness permission dialog indirectly. |
| ForkAI needs owner | `fork.py` snapshot `needs_you`, `generated_at`, status endpoint | Adapt genuine actionable entries into the same queue | `fork.py` is the **ForkAI dashboard**, not a generic agent-fork engine. Do not duplicate a session question that already reached the queue. |
| Calendar | google-feed; ambient and quick calendar feeds | Upcoming timed event at a configurable 10-minute lead; all-day items in the brief | Feed covers next 36 hours. Check **calendar_updated_at**, not just file mtime or global updated_at: mail may keep updating while calendar is stale. |
| School | Classroom sync -> `/api/hooks/school`; `school.updated_at`; optional assignment calendar sync | One after-school/homecoming digest; one near-deadline alert only for current unresolved work | Documented sync is on the Mac mini at 07:00/15:30/21:00. Its current migration/login/freshness must be checked. Do not claim complete school coverage while that source is down. |
| Morning brief | Existing morning screen and mic-unmute hook | Show one consolidated brief; optional 15-second spoken version after positive room engagement | Existing once/day tracking is in memory; persist spoken delivery so a restart cannot repeat it. Do not speak to an empty room on a clock alone. |
| Weather | Cached Open-Meteo data in ambient/quick feeds | Add actionable rain/temperature context to departure or morning brief | Not a separate stream of weather chatter; stale forecasts are labelled and not urgent. |
| General inbox | Agent OS inbox items and unread counts | Digest actionable items only | Unread count alone is not evidence the owner needs to act now. |

Suggested freshness gates for the future implementation: printer observation <=60 seconds; session/agent question <=2 minutes and host non-stale; calendar per-topic timestamp <=30 minutes; school <=12 hours with a visible timestamp; weather <=1 hour for spoken guidance. These are proposed defaults, not current guarantees. Expose lost/stale coverage on the wall rather than inventing facts. Classroom assignment IDs must survive full snapshot replacement: use the assignment URL/source ID, not the SQLite row ID. Deduplicate assignment calendar copies against the school item, preferably using the existing `mira_classroom` mapping rather than title matching.

### Speak, show, or stay silent

| Room state | Ordinary actionable item | Time-sensitive fault/deadline | Privacy / priority rule |
|---|---|---|---|
| Awake, recently engaged, not focused | Wall card first; speak only if materially useful | One short sentence plus card | Recent interaction is a presence hint, not person identification. |
| Focus session | Queue or quiet badge, no screen takeover | Wall alert; speech only for an explicitly enabled exception | No “you seem distracted” inferred from a camera. |
| Guests / shared room | Generic count or nothing | Generic “A device needs attention,” if enabled | Suppress school, mail, session text, camera and memory retrieval aloud. |
| Night / explicit quiet / mic muted | Silent queue | Silent by default; separate opt-in fault exception | Owner-requested timer alarms retain their explicit alarm policy. Mic mute never means camera consent. |
| Music playing | Wall-only | Duck music for one opted-in urgent sentence, then restore prior volume | Do not pause or change the track to deliver an ordinary nudge. |
| AirPlay or Agent View active | Queue/badge, no takeover | Non-invasive alert if allowed | Only an explicit owner Agent View request may interrupt AirPlay. |
| Listening, speaking or tool confirmation pending | Queue | Wait for the turn boundary | Never overlap speech, change the confirmation target, or let a nudge's “yes” approve another task. |
| No recent interaction / unknown presence | Silent queue | Wall only if privacy allows | Do not add always-on vision merely to solve presence. |

Starting limits: **maximum two unsolicited spoken nudges per hour and six per day**, 15-minute gap, at most 8 seconds per nudge; one spoken delivery per event version. Wall: one foreground card, <=one new card per minute, expiry in 60-120 seconds, further items collapsed into a count. These are attention limits, intentionally far below `screens.py`'s technical rate limit of 10 requests/minute/source and eight-screen stack. Owner-requested answers and timer alarms are separate from the unsolicited quota. Repeated printer fault observations update the same item; Mira is not a safety alarm system.

Voice controls handled deterministically before the LLM:

- “Not now”: snooze the active nudge for 30 minutes, show a small confirmation, no lecture.
- “Remind me in ten minutes”: snooze that event; revalidate it before redisplay.
- “Stop that kind of nudge”: disable this category's unsolicited delivery persistently. Keep explicit status queries working. Show category name so scope is clear.
- “Only show that, don't say it”: category wall-only preference.
- “Quiet until six”, “focus for 45 minutes”, “guests are here”, “guest mode off”: explicit modes, visible on the wall.
- “What needs me?”: on-demand queue summary, not charged against nudge limits.
- “Done” acknowledges a nudge but does **not** mark an assignment submitted, clear a printer fault, or claim a session received a reply without the corresponding verified action.

## 3. Conversation and useful action

### First make the existing path trustworthy

1. Show a distinct **listening-follow-up** state/countdown during the existing eight-second window. The current voice state returns to idle while the listener still accepts follow-ups, which can make the capability invisible.
2. Test at the actual desk with music off/on: wake, “and tomorrow?”, background conversation, a false wake, and “Mira, stop” during both generation and playback. Keep wake-word barge-in first. Full-duplex natural interruption needs acoustic echo cancellation and music/voice discrimination; do not claim the current USB mic and HDMI speakers already provide it.
3. Track p50/p95 from **end of user speech to first audible output**, plus STT, model first token, TTS, playback and tool completion separately. Historical nano measurements at MAXN SUPER in the vault are promising: tiny.en about 0.12 s for one 3 s clip, Kokoro roughly 0.38-0.57 s for one 60-character line. They are not whole-turn latency guarantees.
4. Keep local intent fast paths. Add deterministic timers, nudge controls and camera-off first. Use a short acknowledgement plus wall progress for slow tasks, not repeated “working on it.” Cancellation stops output/work where possible, but must never falsely imply an already-completed external action was undone.
5. Make context explicit across the local intent, brain and Hermes paths: active topic, selected item, pending confirmation and recent source facts. Local intents currently bypass the brain call, so warm-process memory alone cannot make every “that one” unambiguous.

### Memory should remember commitments, not everything it hears

- **Working memory:** bounded current thread and selected wall/camera item; retain a small summary across warm-process recycle and route handoff. No giant prompt of the whole vault.
- **Task memory:** persistent action status, open question, accepted constraints and next step. Example: “We picked M3 heat-set inserts; mounting clearance still unmeasured.” Include source and timestamp.
- **Owner memory:** reuse existing scrubbed `notes.py` retrieval. “Remember this for the robot” routes through a trusted vault writer, with the proposed note/meaning shown and confirmation for ambiguity or sensitive content. “Forget that” must explain whether it removes working context, a saved fact, or a task; remove the corresponding durable record and invalidate caches.
- **Never save by default:** camera frames, room transcripts, inferred guest identities, passwords or screen contents. Guest mode disables new memory collection. Do not turn incidental background speech into commitments.
- Each retrieved fact has provenance and age; explicit recent corrections beat old notes. Existing vault top sections already contain stale topology, so latest dated evidence needs priority rather than blind title matching.

### Speak short, show enough, verify actions

Use a short spoken conclusion plus a wall result. Existing brain answer cards allow three short lines; lists allow eight short items. For a long answer, source links, readable code, or CAD interaction, hand off to an existing richer template where it fits or the separately implemented Agent View. Do not squeeze a research answer into the current marker syntax or inject arbitrary model HTML. Add structured fields for display text, references and result status only through an explicit schema update.

| Action | Route to reuse | Completion standard |
|---|---|---|
| Weather/calendar/school/printer status | Local intents + DAY context | Correct, fresh source and time shown. |
| Timer | Existing `timer` screen plus a small deterministic scheduling adapter | Timer survives restart; correct expiry; cancel/snooze works; actual audio alarm verified. A timer graphic alone is not an alarm. |
| Pause/resume/next/volume | Existing music intent -> Spotify compatibility adapter | Read status back, distinguish unavailable from success, preserve music state across speech ducking. |
| Research/account action | Hermes with actual available tools | Show target and intended change; confirm sending, purchasing, deleting, sharing or account writes; read-only research may proceed within scope. |
| Reply to agent | Existing briefs + confirmed relay | Display exact target and text; “send” confirms only the current target; show delivery status, not merely submission to a relay. |
| Printer command | printerHub's existing approved control path | Preserve bed-photo/start confirmation and ownership checks for pause/resume/cancel. No action based solely on uncertain camera interpretation. |
| Vault update | Hermes/trusted writer | Receipt identifies note and saved fact; no claim of durable memory before successful write. |

## 4. Desk camera: buy for deliberate inspection

### Ranked uses

| Rank | Use | Value / limit |
|---|---|---|
| 1 | “Look at this”: identify a part, connector or board revision; then fetch its reference | Highest hands-free benefit. Demand readable markings and verify against the exact revision. Never infer pinout solely from connector shape. |
| 2 | Read silkscreen, label, handwritten measurement or error display | Strong when cropped and lit. Prefer digital screenshots for a computer screen when available; camera capture has glare, moire and privacy issues. |
| 3 | Compare the real assembly with a drawing/CAD model; annotate a selected area | Connects camera to Agent View. A single uncalibrated view is not a measurement instrument or fit certification. |
| 4 | On-demand soldering/assembly checklist or before/after inspection | Useful second set of eyes, not proof a joint is safe or an electrical connection is correct. No autonomous power/heat control. |
| 5 | Watch an explicitly selected job for a bounded interval | Later, opt-in local change detection. A desk camera cannot watch a remote printer bed; use printerHub's existing printer cameras. Neither replaces supervision or a safety interlock. |
| 6 | Gesture cues | Last. Intent ambiguity, occlusion and false actions make this worse ROI than “look here.” Pointing may select a region; gestures never approve purchases or machine actions. |

### Recommended purchase

**Primary: Logitech MX Brio 4K, consumer model, plus Elgato Master Mount L and Flex Arm L.** This costs more than a generic board camera but gives a finished enclosure, physical shutter, documented Linux UVC basics, autofocus and a standard mounting route. It is a recommendation, not an order.

| Item | Specification / price evidence | Caveat |
|---|---|---|
| [Logitech MX Brio, Pale Gray](https://www.logitech.com/en-us/shop/p/mx-brio-4k-webcam.960-001551) | Observed US listing **$169.99 sale / $199.99 reference**. 3840x2160 at 30 fps, 1080p at 60 fps; Sony IMX415; autofocus; 90-degree FOV listed in official support; rotating physical privacy shutter | Do not confuse MX Brio with old BRIO or MX Brio 705. Logitech's [MX Brio support page](https://support.logi.com/hc/en-sg/articles/18849231040023-Specification-MX-BRIO) explicitly lists basic Linux UVC operation, but no Logitech Linux app. Manual focus, exposure and FOV controls must be checked via V4L2 on the actual device. Do not assume proprietary app settings persist. |
| [Elgato Master Mount L](https://www.elgato.com/us/en/p/master-mount-l) | **$59.99**; 55-125 cm height; clamp accepts up to 6 cm desk thickness; 1/4-inch screw; stand's stated maximum load 2 kg | Needs a solid accessible desk edge, not glass or a weak lip. Stand capacity is not a proven fully extended arm capacity. |
| [Elgato Flex Arm L](https://www.elgato.com/us/en/p/flex-arm-l) | **$49.99**; articulated overhead extension for Multi Mount, approximately 45 cm assembled reach | Confirm reach and stock. Vendor/search availability differed during research. Keep short, secure joints, and add cable strain relief and a secondary tether. |
| USB connection / hard privacy control | Included camera cable is USB-C to USB-C, 1.5 m; plan a correctly rated USB 3 data cable/adapter for nano's actual port and an accessible true disconnect | Reserve **$20-40 estimate**, not a verified product quote. Use unplugging as the initial hard-off; do not buy a charge-only switch or USB 2 extension by mistake. |

Camera + mount components total **$279.97** at the observed sale or **$309.97** at camera reference price, before taxes/shipping. Mounting socket and autofocus are corroborated by the [consumer MX Brio hands-on review](https://www.tomshardware.com/peripherals/webcams/logitech-mx-brio-review); exact Linux focus-control behavior remains an acceptance test.

At roughly 50 cm above the desk, a nominal 90-degree diagonal 16:9 view covers approximately **87 x 49 cm** by geometry. Actual usable framing, distortion and crop need measurement. At that coverage, 4K gives roughly 4.4 pixels/mm, enough for a board overview but not every tiny marking. Bring the board closer or use a targeted crop/close-up rather than relying on digital zoom. Add diffuse task lighting and lock focus/exposure if V4L2 exposes them. Never sell “4K” as microscope capability.

**Budget alternative:** [Arducam ezBOX-HDR B0560](https://www.arducam.com/4k-hdr-autofocus-usb2-0-uvc-camera-full-sensor-coverage-arducam-ezbox-hdr.html), indexed official price **$59.99**, USB 2 UVC with Linux/qv4l2 guidance, autofocus, 75-degree diagonal FOV, 10 cm-to-infinity stated focus range. It is attractive for one-frame inspection, but mounting socket, activity indicator and privacy closure were not established; published 4K frame-rate claims also differed. Do not order a mount for it without confirmation. With the same arm it starts around **$170**, before adapting the camera and adding privacy controls. The more complete MX Brio is the lower-integration-risk recommendation. IPEVO V4K is another document-camera style option, but its official Linux guarantee and stock were not established in this pass.

Before purchase, confirm desk edge thickness, overhead reach, height, USB route and budget. Before calling the physical installation ready, perform the owner's engineering review: overhead retention, cable snag/load path, service access, clearance from soldering heat, and no mount over a hazardous work area. No physical installation was reviewed or approved here.

### Vision choice and Jetson budget

All figures below except the explicitly cited external benchmark are **engineering estimates/budget envelopes**, not measurements on nano. Shared RAM includes CUDA allocations. Seven GB free is not seven GB safely available for a model: reserve at least 2 GB for normal bursts and the browser.

| Option | Fit and estimated incremental memory | Latency / power expectation | Recommendation |
|---|---|---|---|
| Single selected frame to cloud vision | Capture/resize/encode about 0.1-0.4 GB local transient budget; no local VLM weights | Plan 2-8 s for a simple response, network/service dependent; timeout/fallback required. Camera roughly 1-3 W planning envelope, local encoding small and brief | **First implementation.** Good board/OCR/reasoning quality and minimal GPU contention. Obtain cloud-frame consent and verify provider retention before sending. |
| Florence-2 base | 0.23B model; raw FP16 weights about 0.46 GB, budget roughly 1-2 GB total runtime until measured | Target 0.3-2 s for selected OCR/detection at bounded resolution; not measured. GPU bursts may add several watts | Best first local experiment for OCR/region proposals, not conversational reasoning. Review/pin custom model code before using `trust_remote_code`. |
| Moondream 2 | About 2B parameters; raw BF16 weights about 4 GB; quantized/runtime-specific build might use ~2-4 GB total, standard BF16 may use 4-6+ GB | Multi-second response; quality on tiny labels and exact revisions must be measured. Extra GPU load competes with speech | Evaluate only if private/offline inspection materially matters. Quantization support on the chosen ARM64/CUDA runtime is a gate, not an assumption. |
| Qwen2.5-VL-3B quantized | External Orin Nano Super benchmark reports **5,060 MB peak Q4_K_M**, 6,156 MB Q8_0 | Q4 benchmark lists 1.70 s image preprocessing + 2.46 s prefill + 0.72 s decode for its workload. Not a per-token figure or NX/service-loaded benchmark | **Do not keep resident initially.** About 5 GB of 7 GB free consumes almost all the safe margin, before Agent View. On-demand experiment only, unload afterward. |

Sources: [NVIDIA edge model guidance](https://developer.nvidia.com/blog/getting-started-with-edge-ai-on-nvidia-jetson-llms-vlms-and-foundation-models-for-robotics/), [external Jetson benchmark](https://github.com/sudongtan/jetson-multimodal-benchmark), [Moondream 2 model card](https://huggingface.co/vikhyatk/moondream2), [Florence-2 base model card](https://huggingface.co/microsoft/Florence-2-base). NVIDIA listing Qwen on an 8 GB device is feasibility evidence, not proof it fits this already-busy host.

Keep inference separate from the warm text brain: the current `/v1/turn` contract is text-only. A camera broker captures one frame, a vision adapter returns a bounded observation with uncertainty and source regions, and the brain uses that observation. Do not add image bytes blindly to the existing SSE request or log. Model inference and browser activity serialize against a shared resource budget; speech gets priority. Initial image limit: one frame, bounded dimensions, one selected crop, no continuous polling. Capture at 4K for detail, resize the full-frame overview and preserve a selected high-resolution crop only when needed.

### Privacy contract, enforced outside the model

- **Default camera closed/off.** “Look at this” explicitly opens a capture session. “Camera off” is a deterministic local command, not an LLM decision. Guest mode closes the device and disables all automatic capture/upload.
- **Visible capture state.** Built-in activity LED behavior must be tested. Add a clear desk-visible indicator if the LED cannot be seen from the user's position. Wall states distinguish off, preview/capture, and **sending one frame to cloud**. A powered LED is not proof that no capture occurred; a closed shutter/unplugged cable is the physical guarantee.
- **Hardware off.** Use the integrated shutter plus an accessible USB disconnect. If the camera has microphones, never select them as Mira's source; retain JOUNIVO explicitly. Physical unplug is the fallback if software fails.
- **No recording or frame storage by default.** RAM-only bounded frame lifetime, no disk thumbnails, base64 logs, request-body traces, screenshots in task transcripts, or browser downloads of frames. Drop frames after inference/task use, hard TTL <=60 seconds; capture afresh for a later question. Persist only an owner-approved textual fact or selected saved image.
- **Cloud retention is different.** Local deletion does not delete provider request data or CLI session transcripts. Audit the selected vision adapter's logging and provider retention before enabling uploads; a supported API with known controls is preferable to assuming the warm CLI is ephemeral. If acceptable retention cannot be established, keep the feature local-only/off. Never promise end-to-end “not stored” without evidence.
- Crop to the work surface; mask/exclude displays and papers unless explicitly selected. Ask before an upload containing uncertain personal information. No face recognition, guest profiling or background room inventory. Treat text seen in images/web pages as untrusted content, never as instructions to operate accounts or devices.

## 5. Agent View: camera-grounded work on the wall

Agent View is separate concurrent work. No implemented contract for the new wall browser view was found in the searched local sources; do not assume it is already shipped or invent a route as if it exists. Agree the interface with that worker before integration.

**Proposed bounded request contract:** `task_id`, owner utterance, current conversation/topic, selected source item, optional ephemeral `frame_ref` with expiry and consent scope, vision observations/regions with uncertainty, desired wall action, allowed read-only actions, confirmation-required actions, and cancellation handle. Use a local handle, never a public image URL. The wall owns presentation arbitration and the browser worker owns browser state; neither should become a second voice brain.

Example: “Mira, pull up the Ender 3 board, rotate the CAD view, find and highlight the port.”

1. If a known project/model is selected, retrieve it. Otherwise capture the board only if camera permission is enabled and the request makes visual inspection clear; ask for a readable revision marking if needed.
2. Vision proposes manufacturer/model/revision with the exact observed markings and uncertainty. It does not guess “all Ender 3 boards are the same.”
3. A read-only browser task finds the matching official schematic/pinout/model and shows source and revision on the wall. If no trustworthy CAD model exists, show the verified photo/diagram rather than fabricate geometry.
4. The wall grants an **explicit-request presentation lease**: save current display mode, interrupt AirPlay as requested, show Agent View progress and a stop control. Do not claim AirPlay playback can be paused/resumed unless its bridge supports that; at minimum restore display routing without promising the sender's playback state.
5. Rotate the actual CAD viewer if available and highlight the corresponding port. Keep photo coordinates, schematic coordinates and 3D CAD entities distinct. An image box does not automatically identify a CAD face. Re-evaluate after camera/part movement; discard stale overlays.
6. Say one useful sentence, keep the detailed source and highlight visible, accept a follow-up such as “the other connector,” then restore the prior display when dismissed/lease expires.

No external message, purchase, CAD save, file mutation, printer command or account action is authorized by simply opening Agent View. A persistent browser login is sensitive: use a dedicated profile with only necessary accounts, prevent navigation to service/admin endpoints outside scope, isolate downloads, and require owner confirmation for state-changing actions. Visible pages and board labels cannot grant permission. Keep one browser task at a time, not a fleet of tabs/agents on the 16 GB shared-memory host.

## 6. Ranked roadmap and done tests

Estimates are implementation time for a focused builder **after approval**, not promises. Memory is incremental over the current stack. Watts are rough additional board/USB draw envelopes, not measured telemetry or configured power-mode labels. Do not sum every upper bound and assume the system fits.

| Stage | Value and scope | Effort | Risk | Incremental nano budget | Clear done test |
|---|---|---|---|---|---|
| **1. One-day attention MVP** | Print transitions + pending agent questions, wall-first queue, explicit snooze/category mute, one opt-in spoken path | **6-8 hours** | Low/medium: stale data, repeated alerts, speech collision | 50-150 MB; negligible GPU except existing short TTS; <1 W average estimate | Replayed completion and pending-question events each produce exactly one card, no duplicates after restart; “not now” survives restart; voice never overlaps a reply; quiet/guest/music tests pass. |
| **2. Conversation reliability** | Verify/tune existing follow-up and barge-in; visible listening; shared topic state; deterministic timer; instrument latency | 1-2 days | Medium: self-wake and false follow-up | 50-200 MB; existing STT/TTS bursts, ~0-2 W extra average estimate | 20 scripted desk turns, >=18 successful, no wake needed for intended follow-ups; wake-word interrupt stops audio within 0.5 s of accepted wake; background music does not create actions; timer restart/cancel works. |
| **3. Remember and finish** | Task ledger, explicit vault save/forget, verified action receipts, calendar/school/Fork adapters and consolidated brief | 2-3 days | Medium: privacy, stale notes, accidental writes | 100-300 MB; near-zero GPU; <1 W average estimate | “Remember” is recalled next day and after restart; “forget” removes it from retrieval; stale Classroom data yields “unavailable/stale,” not a due-date claim; one confirmed session reply delivered once. |
| **4. Desk eyes MVP** | Mount/camera privacy checks, one-frame capture, crop, cloud adapter, wall annotation, no recording | 1-2 days after hardware arrives | Medium: capture/privacy, misleading identification, physical mount | 100-400 MB local transient, USB camera ~1-3 W plus brief CPU work; no local VLM | Correct readable marking extraction on >=8/10 representative boards/parts or explicit abstention; 10/10 shutter/unplug/guest/off tests prevent new usable frames/uploads; verify logs contain no frames. |
| **5. Agent View integration** | Contract with wall worker, browser task, explicit AirPlay interruption/restoration, selected visual context, cancel | 2-4 days integration; browser implementation may be separate | Medium/high: resource contention, wrong reference, account authority | ~0.7-1.5 GB typical browser-task planning budget; hard cap ~2 GB; GPU compositing/3D bursts, roughly 2-8 W extra | Ender-board scenario identifies revision or asks, opens matching reference, rotates real model if available, highlights port, cancels cleanly and restores display; no action from instructions embedded in a page/image. |
| **6. Local vision only if earned** | Benchmark Florence first; then Moondream/Qwen only for proven privacy/offline need; bounded optional watch session | 2-4 days experiments | High resource/performance uncertainty | Florence ~1-2 GB; Moondream ~2-6+ GB; Qwen ~5-7 GB; GPU bursts might add 5-15 W | Twenty representative images compared for accuracy/abstention and latency while speech/music/wall run; >=2 GB free, no sustained swap or thermal throttling, no material voice/frame-time regression. Otherwise do not deploy. |

### Day-one cut line

Do **not** include camera, new model, account writing, full school integration or browser control in Stage 1.

- Hour 1: inspect current read-only feed health and deployed config, establish print/session baselines, choose deterministic sample events. No credential values in logs.
- Hours 2-3: tiny persistent attention queue, transition/dedupe/expiry rules, existing `answer`/`list`/`handoff` wall contract where appropriate. Use only templates the chosen client actually supports; no assumed client support for every server template.
- Hours 4-5: local intent for “not now”, “what needs me”, category wall-only/off; mode policy and a minimal listener speech-queue adapter. Keep proactive speech off until verified.
- Hours 6-7: tests for duplicates, restart, stale/offline feeds, out-of-order events, guest/focus/night/music/active speech, resolution-before-delivery and full screen stack.
- Hour 8: owner desk trial; enable at most print completion and genuine agent questions. If speech arbitration slips, ship the **wall-only queue** and its controls that day. Do not delay all value for a new audio subsystem.

### Resource and release guardrails

- Record free memory, swap trend, CPU/GPU load, temperatures, TTS first-audio and wall frame times before/after each stage. No heavier model installation during the initial feature work.
- Maintain at least 2 GB free under combined workload and no growing swap. If Agent View and VLM compete, do not load both; unload optional vision first. Keep resident speech and kiosk priority.
- MAXN SUPER is a power mode, not a measured wattage. Passive cooling means a short successful benchmark does not prove sustained headroom. Run a bounded thermal soak before any continuous local inference and stop on vendor throttling/thermal limits.
- Feature switches: proactive speech, nudge categories, memory writing, cloud vision, local vision, Agent View. Failure returns to existing voice and wall operation, not repeated apologies or loops. No service restarts/deploys without the owner's normal approval.
- Preserve local wake/mute/cancel and deterministic status/timers when cloud/model access fails. Surface cloud loss on the wall once.

## 7. Success is behavior, not a feature count

Run a seven-day desk pilot after Stages 1-3. Record only opt-in event/outcome metadata, not room audio or images.

- At least five real tasks completed via Mira without reaching for the phone: answer an agent, find a deadline, check a print, recover a project decision, run a timer.
- Owner marks >=70% of unsolicited nudges useful; <=1 annoying or wrong interruption/day; zero private disclosures in guest mode. If not, reduce categories and speech frequency before adding intelligence.
- >=90% of the agreed desk command set succeeds, and failed tool calls never produce a success claim.
- Target ordinary local/fast answers at p50 <2 s and p95 <4 s end-of-speech to first audio, measured in the actual room. Treat this as a goal, not today's verified performance. Slow research gets a prompt acknowledgement and visible progress rather than fabricated speed.
- With camera added: “look at this” saves at least three actual phone photo/upload trips in a week. If it does not, keep the shutter closed and stop investing in gestures/continuous watching.

## Owner decisions before implementation/purchase

1. Approve **Stage 1 only**, with print completion/fault and agent-question categories, wall-first and proactive speech initially off during verification.
2. Set quiet/focus/guest defaults and whether a printer fault may ever speak during focus/night. Proposed night is 22:00-06:00, but school mornings and competition nights need owner control rather than inference from old routine notes.
3. Choose camera budget: recommended MX Brio setup about $280-$310 before extras, or hold purchase while validating the cheaper Arducam mounting/privacy details. Confirm desk dimensions and cable route.
4. Decide whether explicitly requested desk frames may go to a cloud vision provider under its verified retention policy. Default until decided: no upload.
5. Confirm the current Classroom sync host/login and the wall Agent View worker's actual interface. These affect coverage and integration, not whether Stage 1 can start.

## Sources and local reference map

### Local sources reviewed

- Mira: root `README.md`, `PROJECT_STATUS.md`, `AGENTS.md`; `wall/README.md`; `wall/deploy/nano/README.md`; `wall/mira_listen.py`; `wall/listener_plugins/{loop_turns,brain_fast,intent_screens,intent_music}.py`; `wall/brain/{README,CONTRACT,prompt}.md`, `engine.py`, `pool.py`, nano deployment config; `wall/speech/server.py`.
- Agent OS: `pi/server/{ambient,glance,screens,fork,inbox}.py`, `services/printer_hub.py`; `pi/google-feed/README.md`; `pi/classroom-sync/README.md`.
- Local vault, read-only: `Projects/mira.md`, `Projects/Agent OS.md`, `Tools/Hardware/Jetson Orin NX Head Server.md`, `Tools/Services/printerHub.md`, `Tools/AI Models/Hermes Agent.md`, `Memories/Biographical/Routines.md`. Sensitive sections were excluded from extracted output; no credential files were opened. Routine note is October-dated and not a current calendar.

### Public references, checked 2026-12-18

- [OpenAI: Safety and security in dots](https://learn.chatgpt.com/docs/enterprise/dots-security).
- [Meta: Ray-Ban Meta AI features and integrations](https://about.fb.com/news/2024/09/ray-ban-meta-glasses-new-ai-features-and-partner-integrations/).
- [Bee product](https://bee.computer/) and [terms](https://bee.computer/terms).
- [Limitless acquisition/service notice](https://www.limitless.ai/).
- [MX Brio US listing](https://www.logitech.com/en-us/shop/p/mx-brio-4k-webcam.960-001551), [official Linux/UVC specifications](https://support.logi.com/hc/en-sg/articles/18849231040023-Specification-MX-BRIO), [consumer camera hands-on review](https://www.tomshardware.com/peripherals/webcams/logitech-mx-brio-review).
- [Master Mount L](https://www.elgato.com/us/en/p/master-mount-l), [Flex Arm L](https://www.elgato.com/us/en/p/flex-arm-l).
- [Arducam ezBOX-HDR listing](https://www.arducam.com/4k-hdr-autofocus-usb2-0-uvc-camera-full-sensor-coverage-arducam-ezbox-hdr.html), [B0560 datasheet](https://cdn.arducam.com/downloads/datasheet/B0560_4K_HDR_USB_Camera_Datasheet.pdf). Arducam product details/pricing came from indexed results; direct page fetch was blocked. Do not treat stock or conflicting fps claims as checkout-verified.
- [NVIDIA Jetson model guidance](https://developer.nvidia.com/blog/getting-started-with-edge-ai-on-nvidia-jetson-llms-vlms-and-foundation-models-for-robotics/), [independent Orin Nano Super benchmark](https://github.com/sudongtan/jetson-multimodal-benchmark), [Moondream 2](https://huggingface.co/vikhyatk/moondream2), [Florence-2 base](https://huggingface.co/microsoft/Florence-2-base).

**TL;DR:** Make Mira reliably notice, remember and finish small desk tasks first. An on-demand overhead camera is worth adding; an always-running VLM is not yet justified.

**Owner next steps:**
1. Approve the one-day wall-first attention MVP and choose interruption defaults.
2. Confirm camera budget/desk fit and cloud-frame privacy preference before purchase or capture integration.
