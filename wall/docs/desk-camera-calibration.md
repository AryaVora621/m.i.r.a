# Desk camera calibration and integration

Status: implementation is unit-tested only. No device opened, remote host contacted, real frame captured, or provider called in this work.

## Known hardware and outstanding checks

Owner measurements on 2026-12-19: Sonix USB id `0c46:636b`, video node `/dev/video0`, metadata node `/dev/video1`; one ffmpeg 1280x720 still works. It is overhead on the desk. These are supplied measurements, not results from this worker. Do not configure `/dev/video0`: enumerate the stable `/dev/v4l/by-id` video entry during an approved device preflight. Never select the metadata interface. The camera's USB microphone is prohibited; leave Mira's JOUNIVO JV603 microphone configuration untouched.

During that later preflight, run `ls -l /dev/v4l/by-id`, then `v4l2-ctl --device "$APPROVED_BY_ID" --list-formats-ext` and `--list-ctrls` for the selected device only. Record the actual by-id string, advertised MJPG width/height, controls and firmware here. No presumed maximum resolution, autofocus, frame rate or focus distance. The capture backend uses only a video input, `-an`, one MJPG frame to stdout, and a two-second hard capture budget. It discards zero warm-up frames, within the allowed maximum of ten. If first frames are not usable, calibrate a bounded warm-up before deployment rather than extending capture without measurement.

## Configuration

W0 merges these fields into its owned `vision` section. `VisionConfig.from_dict` rejects unknown keys. Baseline spec fields are accepted, but local/watch remain unavailable interface stubs.

- `enabled`, `cloud_enabled`: disabled by default until hardware/retention/indicator gates pass.
- `device_by_id`: fixed approved path. `capture_mode`: `{width:1280,height:720,fourcc:"MJPG"}` only after enumeration confirms it.
- `frame_ttl_s`: at most 60; `max_frame_bytes`: at most 8388608; `max_upload_bytes`: at most 4194304; `max_inflight`: exactly 1.
- `unsolicited_uploads_per_hour`: **6 by default**, separate from two requested analyses per rolling minute. Attempts count before dispatch; no automatic retries. Quotas and mutation receipts persist in `state_file`, not images.
- `token_file`: dedicated service bearer file path; `state_file`: `/home/mira/.local/state/mira-camera/metadata.sqlite3`.
- `provider`: `anthropic`; `provider_model`: explicit deployment-selected supported image model; `api_key_file`: path only. No model-selected endpoints or credentials.
- `retention_verified`: false until provider/account policy is recorded; `consent_policy_version`: the approved owner policy version. Owner permits requested and unsolicited frames, so there is no per-frame spoken confirmation requirement. Each capture still binds cloud permission, request provenance, purpose, turn, generation, selected region and frame lifetime.
- `colour_gains`: fixed `[red,green,blue]` gains, each 0.25 to 4, default `[1,1,1]`. No auto white-balance guessing in software.
- `work_mat`: normalized `[x,y,w,h]` allowed area in original orientation. Pixels outside it become black before preview or upload. Default full-frame is NOT calibrated privacy masking; deployment must set the measured mat and verify surrounding screens/papers are excluded.

## Pink cast and framing

Place a neutral grey/white reference on the mat under the actual task light. Compare measured RGB channels in a later approved local calibration, choose fixed gains, record reference values and lighting, then lock gains in configuration. Leave at identity until measured. Do not infer gains from an arbitrary scene or apply an auto correction model. If hardware exposes white-balance/exposure controls, record exact controls before locking them; this worker does not issue v4l2 control writes.

Check center and corner ruler markings and board labels at mechanically safe positions among 15, 25, 35, 45 and 60 cm. Record sharpness and nearest readable distance rather than inventing a focus specification. Require roughly 12-16 pixels per character and actual readable lettering; digital zoom cannot restore missing detail. Use diffuse lighting, stable mount, safe cable route, secondary tether and clearance from hot tools. Mount engineering review, printerHub former-top-camera coverage handoff and optical acceptance remain external release gates.

## HTTP and wall integration

Run as user mira using `python -m vision.server --config PATH` from `wall`. Dedicated bearer is required on every request; server binds `127.0.0.1:8773` only. No CORS or forwarding headers. Mutations require UUID request IDs with seven-day metadata idempotency. Unknown dispatch outcomes cannot be replayed under a fresh ID. Frames and provider prompts are never in receipts.

Spec routes are implemented: state, capture, frames, select, analyze, analyses read, off. Extensions:

- `POST /v1/camera/on {request_id}` arms only, never captures.
- `POST /v1/camera/guest {request_id,enabled}` must be called on both guest transitions. Startup privacy context must be wired before enabling capture.
- `POST /v1/camera/indicator {request_id,indicator_lease_id,privacy_generation,state}` acknowledges an actually visible `capturing` or `uploading` indicator. Lease lasts five seconds and must match current privacy generation. Only the trusted wall proxy receives service credentials; browser never does.
- `POST /v1/vision/analyses/cancel {request_id,analysis_id,generation}` invalidates the active job without waiting for inference.
- Frame GET requires `?privacy_generation=N`, returns JPEG with no-store and no-referrer. Proxy must enforce the same generation again after decode; revoke object URLs and clear pixels on off/guest/expiry.
- Capture accepts optional `requested` boolean (default true). Trusted proactive scheduler must send false, never let the model choose quota provenance.

State includes spec fields plus `capture_state: idle|capturing|uploading|cooldown`, turn `generation`, `frames_remaining`. The wall must display the requested indicator and acknowledge it BEFORE capture or upload. For held local frames show a local-only preview state from `state=selecting`, not a live-camera claim. Render cooldown until idle. A missing wall acknowledgement refuses capture, not merely hides the indicator. Lease freshness is checked at dispatch; wall loss after dispatch cannot retract transmitted bytes. The proxy must send cancellation immediately if visibility is lost. No generated lease is evidence of visible rendering.

Selection coordinates are normalized original-photo coordinates. Reject invalid or ambiguous spoken selections; wall reverses contain-fit letterboxing. Rotation is 0/90/180/270 clockwise, and transform provenance remains attached. Overview is reduced to 1600px maximum long edge; selected crops retain native resolution. JPEG re-encoding strips metadata. Quality fields currently report `unknown`, never claim validated blur/exposure detection.

## Integration hooks

`CameraBroker(config, backend, indicator, provider)` owns the only camera and upload lifecycle. `indicator(state, privacy_generation, lease_id)->bool` must synchronously acknowledge visibility. Provider interface: `analyze(jpeg, question, cancel_event, timeout_s)->{text,confidence}`. The Anthropic adapter is defined in `brain.vision_client` and instantiated inside broker service so cancellation, quotas and frame lifetime have one owner; the brain orchestrates through `VisionClient`, not a second image/upload cache.

`VisionClient(transport, indicator_ready).observe(question, *, turn_id, generation, purpose, rect=None, requested=True, cancel=None)` returns a bounded text observation. `indicator_ready(state, privacy_generation)->lease_id` must use the same lease for capture and upload, refreshing its acknowledged state. `off`, `on`, `set_guest` are direct controls. Off never waits for inference. Listener `IntentCamera.bind(dispatch)` accepts `dispatch(op)->verified_reply` for `off|on|look|holding|print`; bind controls to broker and observations to the current brain turn. Register its SPEC in W0-owned registry and keep off higher priority than LLM routing. Camera failures must not fall through to an LLM that claims it switched hardware off.

CameraObservation builder includes exact spec fields and additive `text,confidence,region,transform,generation,privacy_generation,captured_at,observed_at`. W0 must reconcile these with shared v1 schema. Text is visual evidence, board identity remains unknown, and no pinout/voltage verification is supplied. Do not persist images/base64 in turn logs. Stage 6 interface is intentionally unavailable, with no fallback cloud or resident model.

## Deployment and remaining limits

Install Pillow, ffmpeg and an official Anthropic SDK compatible with the configured model in the approved service environment. No dependencies were installed here. Unit assumes `/home/mira/mira/wall/.venv`; verify actual path. Create state directory and provision credential files with owner-only permissions externally. The user unit does not set User=mira because it runs in mira's user manager. Verify user-namespace support for ProtectSystem/ProtectHome and device-group permissions on nano. Do not enable PrivateDevices, which would hide the selected camera. Device-specific udev permissions/cgroup allowlisting are a deployment gate; this unit alone is not a hardware access sandbox. A process lock prevents cooperating broker instances from opening the camera twice; an unrelated process with device access is outside that guarantee.

No frames are intentionally written to disk; buffers, JPEG codec and SDK can hold transient copies. Python cannot guarantee secure memory erasure, no swap, or reclaim bytes already transmitted. Assess swap, core dumps, tracing and provider retention before enabling. LimitCORE=0 and in-process RLIMIT_CORE are supplied. Disable SDK HTTP debug/body tracing in deployment. Resource planning envelope is 0.10-0.40 GiB transient CPU memory, no resident GPU model, not a measured nano peak. MemoryMax=400M is a service guard, not runtime acceptance. Test wall/voice contention and cancellation under real load later.


## Recovering from a failed privacy-switch save

If "camera off" or guest mode could not be saved, the broker writes `privacy-switch-failed` next to its state file and
reports `persist_failed: true` in `/v1/camera/state`. Every restart then comes up with the camera off and guest mode on.
To clear it, fix the storage problem (usually a full disk), turn guest mode off from the wall settings, then say
"camera on". A successful save removes the marker.
