# Desk camera calibration and integration

Status (2026-12-20): switched ON on nano by owner decision of 2026-12-20. Requested and unsolicited looks may go to
Claude vision (claude-haiku-5-5), at most 6 unsolicited uploads per hour, wall indicator required, no frame storage,
guest mode blocks capture, "camera off" works before any LLM. The sections further down are the original design notes.

## Live deployment on nano (2026-12-20)

- Device: `/dev/v4l/by-id/usb-Sonix_Technology_Co.__Ltd._USB_2.0_Camera_SN0001-video-index0` (uvcvideo, card
  "USB 2.0 Camera: USB Camera", serial SN0001, bus usb-3610000.usb-2.4.3). `-index1` is the metadata node: never used.
  `/dev/video0` is not configured anywhere. The camera's USB microphone is untouched: Mira's default source stayed
  `alsa_input.usb-JOUNIVO_Co._Ltd._JOUNIVO_JV603_000000000000-00.mono-fallback` before and after.
- Advertised formats (`v4l2-ctl --list-formats-ext`, v4l-utils installed 2026-12-20): MJPG 1920x1080, 1280x720,
  800x600, 640x480, 640x360, 320x240 at 30/20/15/10/5 fps; YUYV 1920x1080 @5, 1280x720 @10/5, smaller sizes up to 30.
  Controls: brightness, contrast, saturation, hue, white_balance_automatic (on), gamma, gain, power_line_frequency
  (60 Hz), white_balance_temperature (inactive while auto), sharpness, backlight_compensation, auto_exposure
  (aperture priority), exposure_time_absolute (inactive), exposure_dynamic_framerate (on). No focus control: fixed focus.
- Chosen mode: native MJPG 1280x720 (`capture_mode`). Measured: one in-memory capture 0.56-0.73 s; frame 0 is near
  black (mean RGB 19,16,20), frames 1 on are exposed but pink (about 60,26,81, drifting as auto white balance settles).
  So `warmup_s` is 0.25 (ffmpeg output-side seek, packets dropped in RAM, capped at 0.33 s = ten frames at 30 fps);
  capture with warm-up takes about 0.95 s.
- Broker: user unit `~/.config/systemd/user/mira-camera.service` (from `wall/deploy/nano/mira-camera.service`),
  enabled, `Restart=on-failure`, listening on 127.0.0.1:8773 only. It runs a pinned copy, not the listener release
  (the release has no `vision/`): `/home/mira/.local/share/mira-camera/app/current -> <commit>`, holding `vision/*.py`
  and `brain/vision_client.py` from that mira commit. Venv `/home/mira/.local/share/mira-camera/venv` (Python 3.10,
  Pillow 12.3.0, anthropic 2.23.0). Update: copy those files into a new `app/<sha>`, repoint `current`, restart the
  unit (next point).
- Restart coupling (fixed in bed60f9): the broker forgets the wall privacy generation on restart. On each 30 s repeat
  push the listener reads `/v1/camera/state` and resends the generation if the broker lost it, so no listener restart
  is needed; looks are refused (`privacy_unknown`) for at most about 30 s (19 s measured on nano, 2026-12-20).
- Config: `vision` section of `/home/mira/.config/mira/usefulness.json` (listener `camera.enabled` true there too),
  `consent_policy_version` `owner-2026-12-20-requested-and-unsolicited-6ph-indicator-required`, state
  `/home/mira/.local/state/mira-camera/metadata.sqlite3` (quota, request ids and switches only). Credentials, paths only:
  brain role `camera.token` (listener) with a copy at `/home/agent/.config/mira-brain/camera.token` (brain runs as
  agent); wall role `camera-wall.token`, same value at `/opt/agent-os/data/wall_camera_token.txt` (Agent OS proxy);
  `vision-anthropic.key`. The brain reads `/home/agent/.config/mira-brain/usefulness.json` (vision on, memory writes
  off, agent view off) through `usefulness_config_file` and `camera_token_file` in its config.json. Agent OS
  `wall_settings.json` has `camera.enabled` and `results.enabled` true.
- Voice path: "camera off/on" is caught by the listener's intent.camera before any LLM. "What am I holding", "look at
  this" and "check the print" go to the brain, which says "Let me look." at once (the listener hands a turn to Hermes
  if no words come within 6 s; a look takes 4.6-6.9 s), then asks the broker for a lease, the wall shows "Camera
  capturing" and acknowledges through the Agent OS proxy, the broker captures, the wall switches to "Sending one selected
  frame" and acknowledges again, then one Haiku call. Earlier README text saying the broker did not expose leases is
  stale: the wall role sees `pending_lease`, and the brain polls `/v1/camera/indicator/status/<lease>`.
- Lease hold: freshness is checked at dispatch; while that capture or upload runs, the broker keeps the acknowledged
  lease (and so the wall indicator) alive. Before 2026-12-20 the five-second lease could lapse mid-capture or mid-upload
  and cancel a call whose bytes had already left.

### Open items

- `work_mat` is full frame and NOT calibrated: the whole desk view, including any screen or paper in it, can be sent.
  The owner should measure and set the mat.
- `colour_gains` are identity; the pink cast above is uncorrected.
- `retention_verified` is true on the owner's decision of 2026-12-20; the provider's exact retention term for this
  account was not checked.
- The wall indicator sits over the clock digits in the top right of the glance layout (cosmetic).
- The kiosk only picks up wall-settings file edits on reload or its 5-minute refetch; changes through the owner's
  settings route are pushed at once.


## Known hardware and outstanding checks

Owner measurements on 2026-12-19: Sonix USB id `0c46:636b`, video node `/dev/video0`, metadata node `/dev/video1`; one ffmpeg 1280x720 still works. It is overhead on the desk. These are supplied measurements, not results from this worker. Do not configure `/dev/video0`: enumerate the stable `/dev/v4l/by-id` video entry during an approved device preflight. Never select the metadata interface. The camera's USB microphone is prohibited; leave Mira's JOUNIVO JV603 microphone configuration untouched.

During that later preflight, run `ls -l /dev/v4l/by-id`, then `v4l2-ctl --device "$APPROVED_BY_ID" --list-formats-ext` and `--list-ctrls` for the selected device only. Record the actual by-id string, advertised MJPG width/height, controls and firmware here. No presumed maximum resolution, autofocus, frame rate or focus distance. The capture backend uses only a video input, `-an`, one MJPG frame to stdout, and a two-second hard capture budget. Warm-up is the measured `warmup_s` (0.25 s on nano, see above), within the allowed maximum of ten frames.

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

Install Pillow, ffmpeg and an official Anthropic SDK compatible with the configured model in the approved service environment. On nano they live in the camera venv and pinned app directory described above. Create state directory and provision credential files with owner-only permissions externally. The user unit does not set User=mira because it runs in mira's user manager. Verify user-namespace support for ProtectSystem/ProtectHome and device-group permissions on nano. Do not enable PrivateDevices, which would hide the selected camera. Device-specific udev permissions/cgroup allowlisting are a deployment gate; this unit alone is not a hardware access sandbox. A process lock prevents cooperating broker instances from opening the camera twice; an unrelated process with device access is outside that guarantee.

No frames are intentionally written to disk; buffers, JPEG codec and SDK can hold transient copies. Python cannot guarantee secure memory erasure, no swap, or reclaim bytes already transmitted. Assess swap, core dumps, tracing and provider retention before enabling. LimitCORE=0 and in-process RLIMIT_CORE are supplied. Disable SDK HTTP debug/body tracing in deployment. Resource planning envelope is 0.10-0.40 GiB transient CPU memory, no resident GPU model, not a measured nano peak. MemoryMax=400M is a service guard, not runtime acceptance. Test wall/voice contention and cancellation under real load later.


## Recovering from a failed privacy-switch save

If "camera off" or guest mode could not be saved, the broker writes `privacy-switch-failed` next to its state file and
reports `persist_failed: true` in `/v1/camera/state`. Every restart then comes up with the camera off and guest mode on.
To clear it, fix the storage problem (usually a full disk), turn guest mode off from the wall settings, then say
"camera on". A successful save removes the marker.

## Rollback (live nano deployment, 2026-12-20)

Do it in this order so the listener never talks to a missing broker:

1. As mira (`export XDG_RUNTIME_DIR=/run/user/1001`):
   `~/.local/bin/mira set intent.camera.enabled=false --reason "camera rollback"`, then
   `cp -p ~/.config/mira/usefulness.json.bak-camera-20261220 ~/.config/mira/usefulness.json` (camera.enabled false,
   no vision section), then `systemctl --user restart mira-listen`.
2. `systemctl --user disable --now mira-camera` (as mira). Optionally remove
   `~/.config/systemd/user/mira-camera.service`, run `systemctl --user daemon-reload`, and delete
   `~/.local/share/mira-camera`.
3. Brain (claude, sudo -n):
   - `cp -p /home/agent/.config/mira-brain/config.json.bak-camera-20261220 /home/agent/.config/mira-brain/config.json`
   - `cp -p /opt/mira-brain/wall/brain/usefulness.py.bak-camera-20261220 /opt/mira-brain/wall/brain/usefulness.py`
     (same for `vision_client.py`)
   - `systemctl restart mira-brain`
4. Agent OS: do NOT copy back `wall_settings.json.bak-camera-20261220`. It holds `privacy_generation` 0, and the live
   value is 2; the listener rejects lowering privacy at an older generation and would stay in guest mode. Instead, edit
   the live file and set only `camera.enabled` (and, if wanted, `results.enabled`) to false. Then restart agent-os and
   reload the kiosk.
5. Listener release: unchanged. The previous and current release is `b7a2a7e46e90`
   (`cd wall && python3 -m mirakit.cli deploy nano --activate b7a2a7e46e90` would be a no-op).
6. Optional credential cleanup: `camera-wall.token`, `/opt/agent-os/data/wall_camera_token.txt`,
   `/home/agent/.config/mira-brain/camera.token`. Keep `results.token`: removing it brings the RuntimeError back.
