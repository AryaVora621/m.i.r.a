# Mira's voice on nano (2026-12-14)

nano (Waveshare Orin NX 16 GB, JetPack 6.2, L4T r36.4.3, Ubuntu 22.04, aarch64) runs the whole voice path: wake word and
listener, speech to text and Kokoro on the Orin GPU, and mira-brain. No other machine is in the path. Everything binds
127.0.0.1. The Pi (`pi` manifest entry) and the Mac mini (`speech`) entries stay for rollback.

| Piece | Runs as | Unit | Address |
| --- | --- | --- | --- |
| speech server (`wall/speech/server.py` + `speech_plugins`) | mira | user `mira-speech` | 127.0.0.1:8765 |
| listener (`mira_launch.py` + `listener_plugins`) | mira | user `mira-listen` | (posts to Agent OS 127.0.0.1:3456) |
| mira-brain (`wall/brain`) | agent | system `mira-brain` | 127.0.0.1:8771 |
| Bluetooth watchdog (`/usr/local/sbin/mira-bt-watchdog`) | root | system `mira-bt-watchdog` | - |

Hermes is 127.0.0.1:8642 and Agent OS 127.0.0.1:3456 on the same host.

## GPU runtime (once, as claude)

Hold the board packages first, then install only runtime and build pieces from the existing r36.4 repo (never
`nvidia-jetpack`, `apt upgrade` or snapd; check `apt-get -s` first; it must show 0 upgraded and 0 removed):

    sudo apt-mark hold $(dpkg-query -W -f='${Package}\n' 'nvidia-l4t-*') snapd
    sudo apt-get install --no-install-recommends cuda-cudart-12-6 libcublas-12-6 libcudnn9-cuda-12 libcufft-12-6 \
        libcurand-12-6 cuda-nvcc-12-6 cuda-cudart-dev-12-6 libcublas-dev-12-6 libcurand-dev-12-6 libcudnn9-dev-cuda-12 cmake

Then `sh build-ctranslate2.sh` (CTranslate2 v4.5.0 with CUDA for sm_87 into /opt/mira-ct2, about 5 minutes; it
builds in a private folder under the builder's HOME and copies only the wheel to `OUT`, by default
`~/.cache/mira-ct2-build/out`; put it where mira can read it, for example
`sudo install -o mira -g mira -m 0644 WHEEL /home/mira/mira-speech/wheels/`). The 2026-12-14 wheel is in
/home/mira/mira-speech/wheels with the onnxruntime-gpu one. No wheel
fits: PyPI's aarch64 ctranslate2 is CPU only; the Jetson AI Lab ones (jp6/cu128, cu129) leave out libctranslate2.so.

## Speech server (user mira)

1. Venv: `sh install-speech.sh CT2_WHEEL ORT_GPU_WHEEL` (Python 3.10; the onnxruntime-gpu 1.24.0 cp310 wheel comes from
   `https://pypi.jetson-ai-lab.io/jp6/cu126`, sha256 checked by the script). It also builds `ortshim/` into the venv:
   the sherpa-onnx wheel bundles a CPU onnxruntime 1.24.4 and imports only `OrtGetApiBase@VERS_1.24.4`; the shim exports
   that symbol and forwards to the GPU build, so Kokoro runs with provider `cuda`. The CPU original stays beside it as
   `libonnxruntime.so.cpu-1.24.4`.
2. Models under `~/mira-speech/models`: `kokoro-multi-lang-v1_0` (fp32, from the k2-fsa `tts-models` release, sha256
   `60703707...e0f7a4` from the GitHub API) and the faster-whisper models, which download on first load into `models/fw`.
   Use the fp32 Kokoro on a GPU: the int8 one keeps its quantised operators on the CPU and took 5.5 s for a 60 character
   line on cuda, the same as CPU. The int8 folder is kept in `~/mira-speech/models-spare`.
3. Config: `speech.nano.json` to `~/.config/mira-speech/speech.json` (its own folder: the crash counter in `state/` must
   not mix with the listener's in `~/.config/mira`).
4. From the Mac: `mira deploy speech_nano` (add `--allow-dirty` for a working tree). It copies flat to `~/mira-speech`
   and links `~/.local/bin/mira-speech` (the listener owns `~/.local/bin/mira` for the same user).
5. Unit: `wall/deploy/mira-speech.service` to `~/.config/systemd/user/`, then `mira-speech unit apply` (renders Nice,
   Restart, RestartSec from `core.unit_*`) and `systemctl --user enable --now mira-speech`.

The journal names the device: `faster-whisper tiny.en loaded on cuda (compute float16)` and
`kokoro kokoro-multi-lang-v1_0 loaded on cuda`. User journals are not split on nano (volatile journald), so read them
with `journalctl _SYSTEMD_USER_UNIT=mira-speech.service` (any member of adm), not `journalctl --user`.

Measured 2026-12-14 in the 25W power mode, through HTTP, 10 warm runs:

| | median | notes |
| --- | --- | --- |
| /stt tiny.en cuda fp16, 1.8 s clip | 434 ms | exact text with the vocabulary prompt |
| /stt tiny.en cuda fp16, 2.2 s clip | 468 ms | exact text |
| /stt base.en cuda fp16, same clips | 836 and 916 ms | exact text (the first install) |
| /tts Kokoro fp32 cuda, 60 characters (3.1 s audio) | 1.73 to 1.76 s, first byte and total | the server sends the WAV whole |

Model choice: on the repo's domain phrases (tests/fixtures/stt/phrases.txt) spoken by four Kokoro voices, clean and with
noise, tiny.en got 9 of 240 words wrong at 306 ms and base.en 12 of 240 at 824 ms, a gap within noise (most misses are
"10" for "ten"). So there is no measured accuracy reason for base.en, and tiny.en (the mini's model, now on the GPU) is
the default because it meets the 0.5 s target. Synthetic voices are easy; with the owner's room takes base.en may still
win (`mira-speech --offline set stt.engine.kind=faster-whisper:base.en`, then `mira-speech --offline restart`).
Standalone, with a quieter GPU: base.en 0.61 s, tiny.en 0.31 s, small.en 1.8 s; Kokoro fp32 1.30 s. CPU (8 cores at
1.5 GHz): base.en int8 1.1 s, tiny.en 0.67 s, Kokoro int8 4.9 s. The 25W mode of this board's nvpmodel file
(`nvpmodel_p3767_0000_super.conf`, ID 3) caps the GPU at 408 MHz (it can run at 1173 MHz) and gates half of its TPCs, and
the wall kiosk's Chrome keeps it 16 to 42 percent busy. That is why Kokoro misses the 1 s first-audio target; the power
mode is the owner's call.

## Audio

The seat's PulseAudio (15.99, user claude, the wall kiosk's desktop session) owns every sound card: the USB mic when it
is plugged in, the HDMI output and, once paired, the Bluetooth speaker. It is the one server for the voice too. The
per-user PipeWire instances of mira and agent load no ALSA or Bluetooth monitor (pipewire-media-session without the
`with-pulseaudio` marker), so they never open a device.

- `claude-pulse-default.pa` is `~claude/.config/pulse/default.pa`: the stock config plus one more socket,
  `/run/mira-pulse/native`, open to group audio only (`auth-group=audio`). The folder comes from `mira-pulse.tmpfiles`
  (`/etc/tmpfiles.d/mira-pulse.conf`, `0750 claude:audio`). On the install day the module was loaded live with
  `pactl load-module ...` (same arguments) so the desktop's sound server was not restarted. Nothing else of claude's
  session or the kiosk changed. Not yet proven: a fresh PulseAudio start (claude's next login or a reboot)
  reading default.pa; check `ls -l /run/mira-pulse/native` after the next reboot.
- mira's own PulseAudio is masked (`systemctl --user mask pulseaudio.socket pulseaudio.service`): mira is in group
  audio, so a socket-started PulseAudio of its own would open the cards and fight the seat's.
- `mira-record` (`/usr/local/bin`) is the listener's mic (`source.pipewire.record_bin`). It takes pw-record's
  arguments, waits quietly until a source matching `MIRA_MIC_MATCH` (default `^alsa_input\.usb-`) exists, records it
  with parec, and waits again if it goes away. Its stdout never closes, so a missing mic is a waiting listener, never
  a restart loop. A mic with another source name needs `Environment=MIRA_MIC_MATCH=...` in a drop-in of
  mira-listen.service (listen.env is regenerated from mira.json and would lose it).
- `mira-audio` (`/usr/local/bin`, the Pi's PipeWire copy is kept as `mira-audio.bak-pi-pipewire`) has the same commands
  and exit codes as the Pi's, on pactl, paplay and pacat. Until the speaker is paired the default sink is the HDMI
  output; after pairing run `mira-audio speaker-default`. The Bluetooth speaker needs
  `pulseaudio-module-bluetooth`, which is not installed (an orchestrator decision: it changes claude's sound server).
- `/etc/mira/say-volume` is 12 (the Pi's value) and `/etc/mira/speaker.env` pins the speaker's address.
- `mira-bt-watchdog.service` is the Pi's unit with its run folders made by systemd. It only polls BlueZ while the
  speaker is not paired.

## Listener (user mira)

1. Venv: `python3.10 -m venv ~/mira-listen/venv && ~/mira-listen/venv/bin/pip install "sherpa-onnx==1.12.40" numpy`.
2. Unit: `mira-listen.service` (here) to `~/.config/systemd/user/`: no PipeWire dependency, the shared Pulse socket,
   wants `mira-speech`.
3. From the Mac: `mira deploy nano --stage`, then `mira deploy nano --activate <release>`. The activation now also reads
   the system journal, because `journalctl --user` is empty on nano.
4. Settings changed on nano (`mira set ... --offline`, backups `*.bak-nano-20261214`): `speech.link.url`
   http://127.0.0.1:8765, `source.pipewire.record_bin` /usr/local/bin/mira-record, `brain.fast.url`
   http://127.0.0.1:8771. Agent OS, Hermes, persona and chime were already local and absolute. `intent.music.url` still
   points at the mini, which is offline; there is no music-api on nano.

### Level stream for the wall (reporter.level, 2026-12-14)

The wall's monolith draws a microphone and a voice-reactive waveform from two things the listener sends to Agent OS:

- the usual voice hook post (`POST 127.0.0.1:3456/api/hooks/voice`) now also carries `wake: true` once (the first post after
  the wake word), `source` ("mic" while listening, "tts" while speaking) and `speak_ms` (the reply audio's length, raised as
  chunks arrive). Knob `reporter.agentos.voice_fields` (default on) turns the three off.
- a WebSocket `ws://127.0.0.1:3456/api/hooks/voice-level` (plugin `reporter.level`, off in code, on in nano's mira.json):
  opened when a turn starts, closed at idle, nothing sent while idle, JSON frames of at most 512 bytes at about 25 a second
  (`{"t", "source", "level", "bands": [8]}`). Bands are log-spaced 80 Hz to 8 kHz; the scaling, smoothing and every other
  number are knobs (`docs/KNOBS.md`, module note of `listener_plugins/reporter_level.py`). It uses the stdlib WebSocket
  client in that module (no new package in the nano venv). A dead Agent OS costs nothing: frames are dropped, the socket
  reconnects with backoff, each failure kind is logged once a minute (`voice level stream: ...` in the journal).
- Enable on nano: `mira set reporter.level.enabled=true --offline` (a plugin switch; the file keeps a `.bak`), then a planned
  `mira restart --offline`.

## mira-brain (user agent)

`sh ../../brain/deploy/install-nano.sh WALL_DIR` (as claude): code to /opt/mira-brain, config
`/home/agent/.config/mira-brain/config.json` (`brain/deploy/brain.nano.json`), tokens installed by path (the listener's
brain.token, Agent OS's briefs and quick tokens), unit `brain/deploy/mira-brain.service` (system unit, `User=agent`, so
it uses the Claude Code login Hermes already has; state and log in /var/lib/mira-brain and /var/log/mira-brain).

## Kev shadow decisions (2026-12-20)

`kev-shadow.service` is a separate system unit, user claude, loopback port 8009, Nice=10 and
MemoryMax=2500M. It uses `/home/claude/kev-venv-t28` and the existing Kev checkout/model cache.
Install only this unit with `sudo install -m 0644 kev-shadow.service /etc/systemd/system/`, then
`sudo systemctl daemon-reload && sudo systemctl enable --now kev-shadow`. Its After directive names
mira-speech as requested, but the speech unit is a user unit, so this is not cross-manager startup ordering.
No live voice service needs a restart to install the model server.

The optional `kev_shadow` listener plugin is off by default. After deploying the reviewed listener release,
use `mira set kev_shadow.enabled=true` and the normal planned listener restart to attach it. Turn it off with
`mira set kev_shadow.enabled=false` and the normal restart (restart-scoped plugin). It observes completed
handle_clip calls, including silent and failed turns, and queues at most 20 observations. A daemon thread
calls only loopback Kev while capture, STT, replies and reporter speaking/listening states are idle. An
already-started request may overlap a new turn, so this is best-effort GPU isolation, not GPU preemption.
Guesses never change the live answer. Logs contain local utterance text even in guest mode and stay in
`/home/mira/.local/state/mira/kev-shadow.jsonl`, mode 0600, rotated at 5 MB with one `.1` backup.
The standalone `mira_shadow.py` is unrelated: it counts microphone wake hits without transcribing turns.

## Restarts by voice and the music watchdog (2026-12-24)

"Mira, restart the music" or "Mira, reboot" used to reach Hermes, which asked an interactive `clarify` question no
voice turn can answer and timed out. Now three pieces handle it:

- `mira-restart` (this folder), installed root-owned at `/usr/local/sbin/mira-restart`. `mira-restart TARGET
  [--confirm] [--delay N]` and `mira-restart --list`. Targets come from a fixed table, nothing runs through a shell:
  music (soloist + spotify-nowplaying, and press play again if it was playing or stalled), airplay, wall
  (glance-kiosk), agentos, brain, hermes, voice (mira-speech then mira-listen), all (voice last), server
  (`systemctl reboot`, refused with exit 4 unless `--confirm`). User units run as `runuser -u USER -- env
  XDG_RUNTIME_DIR=/run/user/UID systemctl --user restart UNIT`. `--delay N` (1 to 30) re-runs it from a transient
  `systemd-run --on-active` timer (AccuracySec=1s) and returns at once, so the caller can speak before it is restarted. Without it every
  unit must report active within 20 s and stay active 3 s. One JSON line out; exit 0 ok, 2 usage, 3 a unit failed,
  4 needs confirm. Every run is in syslog: `journalctl -t mira-restart`.
- Listener intent `intent.system` (priority 110, on by default): restart phrases run `sudo -n mira-restart TARGET
  --delay 6` (3 for music and AirPlay) and say "Restarting ..."; "reboot" asks "Reboot the whole server? Say yes to
  confirm." and only a yes within 25 s reboots. Cancel words drop the question. Hermes gets the same table as the wall
  MCP tool `restart_service` (agentic-os `pi/wall-mcp/server.py`, delay 8, server needs confirm=true).
- `spotify-wall/`: the live `/opt/spotify-wall/spotify_nowplaying.py` now also reports `player.stalled` and
  `player.stalled_s` (raw status buffering at speed 0, device active, 20 s without a new track or position change).
  `music_watchdog.py` (`music-watchdog.service`, root) reads 4534/status every 5 s and runs `mira-restart music` on a
  stall; 120 s cooldown, at most 4 restarts an hour, then it logs once and waits. An API that does not answer is not
  a stall.

Install (needs the owner's go-ahead). Copy the repo files to nano first (paths below are relative to a checkout of
mira and agentic-os there). mira and agent already have passwordless sudo, so the sudoers drop-in is optional: it only
keeps restarts working if that blanket rule is ever narrowed.

```bash
sudo install -o root -g root -m 0755 wall/deploy/nano/mira-restart /usr/local/sbin/mira-restart
sudo /usr/local/sbin/mira-restart --list
# optional: echo 'mira,agent ALL=(root) NOPASSWD: /usr/local/sbin/mira-restart' | sudo tee /etc/sudoers.d/mira-restart
# optional: sudo chmod 0440 /etc/sudoers.d/mira-restart && sudo visudo -cf /etc/sudoers.d/mira-restart
sudo cp -p /opt/spotify-wall/spotify_nowplaying.py /opt/spotify-wall/spotify_nowplaying.py.bak-20261224
sudo install -o root -g root -m 0644 wall/deploy/nano/spotify-wall/spotify_nowplaying.py wall/deploy/nano/spotify-wall/music_watchdog.py /opt/spotify-wall/
sudo systemctl restart spotify-nowplaying && curl -s 127.0.0.1:4534/status   # player.stalled is false
sudo install -o root -g root -m 0644 wall/deploy/nano/spotify-wall/music-watchdog.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now music-watchdog && journalctl -u music-watchdog -n 5
mira deploy nano --stage && mira deploy nano --activate <release printed by --stage>   # from the Mac: python3 -B -m mirakit.cli deploy nano ...
mira status        # (as mira on nano) intent.system must be listed active: the live mira.json has no entry, so it is on by its default
cp wall/MIRA_WALL_IDENTITY.md ~mira/mira-listen/   # the persona.file path
sudo install -o root -g root -m 0644 agentic-os/pi/wall-mcp/server.py /opt/wall-mcp/server.py   # then a new Hermes session (or gateway restart) loads restart_service
```

Rollback: `sudo systemctl disable --now music-watchdog && sudo rm /etc/systemd/system/music-watchdog.service`;
`sudo cp -p /opt/spotify-wall/spotify_nowplaying.py.bak-20261224 /opt/spotify-wall/spotify_nowplaying.py && sudo
systemctl restart spotify-nowplaying`; `mira disable intent.system` (or `mira deploy nano --rollback`);
`sudo rm /usr/local/sbin/mira-restart /etc/sudoers.d/mira-restart`. Without the helper the intent says "I could not
restart that." and the Hermes tool returns an error.

## Rollback

- Listener: `mira deploy nano --rollback` (or `--activate 013e27c405c7`, the Pi build); configs `*.bak-nano-20261214`.
- Speech: `systemctl --user disable --now mira-speech`; the listener then says "Speech is offline".
- Brain: `sudo systemctl disable --now mira-brain`; brain.fast falls back to Hermes.
- Audio: remove `~claude/.config/pulse/default.pa` and unload the module (`pactl unload-module <index>` as claude);
  `sudo cp /usr/local/bin/mira-audio.bak-pi-pipewire /usr/local/bin/mira-audio`.

## Usefulness integration: staged, all off (2026-12-19)

This section describes a future approved deployment, not work performed here. The
historical configuration above remains the rollback. Integration is unit-tested
only. Attention speech, immediate guest transitions and camera indicator leases
are release blockers, not completed features.

### Bundle layout and imports

Retain the repository layout in a listener release: `RELEASE/wall/mira_launch.py`,
`RELEASE/wall/mira_listen.py`, `RELEASE/wall/listener_plugins/`,
`RELEASE/wall/mirakit/`, `RELEASE/wall/speech/providers/`,
`RELEASE/wall/speech_plugins/tts_streaming.py`, and `RELEASE/shared/usefulness/v1/`
(including contract.py, schema JSON and fixtures). Copy the package __init__.py
files as well. `mirakit/__init__.py` adds RELEASE once, relative to its own file,
so wall cwd and installed entrypoints import the same shared schema. No vendored
schema and no PYTHONPATH workaround. The legacy flat deploy packager does not yet
produce this layout: W0 must update its manifest/entrypoint atomically before
activation. Do not place shared under wall or rely on a developer checkout.

Speech's separate bundle must include `speech/providers/{base,framing}.py` and
package initializers, as required by `speech_plugins/POCKET.md`. Pocket selection
is a separate approved provisioning step: add `tts.pocket` with enabled false,
config device cuda and threads 2, then switch it on while switching tts.engine
off. Never enable both tts providers. No model or wheel installation ran here.
The checked-in speech.nano.json remains the legacy rollback, byte-for-byte.

### M4 bridge acceptance limitations

The bridge changes are unit-tested only and are not release-ready. The existing
usefulness scenario that grants privacy through a GET now fails intentionally:
authenticated `/v1/privacy` push is required. W0 must migrate that fixture under
its test ownership rather than restore polling consent.

Update 2026-12-20: the lease path (brain request, wall ack through the Agent OS
proxy, broker status) works on nano and the camera is live; see
docs/desk-camera-calibration.md. The paragraph below is kept as history.
The broker does not currently expose acknowledged leases in its state response.
Brain rejects a missing lease before capture, but real wall acknowledgement binding
is still blocked on that cross-service API. Never synthesize leases in the brain.
Listener room music state is conservatively treated as playing; bind real cached
music/physical/software mute state and prove atomic final-sink fencing, timer versus
attention exclusion, and measured cancellation before enabling speech. Fake-player
cancellation timing is not physical audio acceptance.

### Config keys

Copy usefulness.nano.json to `/home/mira/.config/mira/usefulness.json` only during
approved deployment. Add these entries to the listener's plugins map, initially
all disabled:

```json
"usefulness.runtime": {"enabled": false, "config": {"config_file": "/home/mira/.config/mira/usefulness.json"}},
"intent.attention": {"enabled": false, "config": {}},
"attention.queue": {"enabled": false, "config": {}},
"intent.timers": {"enabled": false, "config": {"enabled": false, "priority": 120}},
"intent.camera": {"enabled": false, "config": {"priority": 200}}
```

All runtime/plugin changes in this guide require a coordinated listener restart;
live rebuild/rebinding is not accepted. Runtime keys:

- `enabled`: context/runtime master, default false. Requires brain.fast enabled;
  versioned failures never downgrade to context-unaware Hermes.
- `conversation.context_ttl_s`, `followup_after_nudge`, `log_text`: W2 hooks;
  followup duration stays `loop.turns.followup_s`, no duplicate duration knob.
- `timers.enabled`, `timers.path`: one private SQLite owner, bounded active timers.
- `attention.enabled`, `speech_enabled`: intent binding and bridge speech gate.
  Keep `speech_enabled=false` until the remaining integration blockers below pass.
  `origin`, `token_file`: dedicated loopback bridge credential; default token path
  `/home/mira/.config/mira/attention.token`, never a token value in JSON.
  `outbox_path`: `/home/mira/.local/state/mira-attention/outbox.sqlite3`, mode 0600.
  Outcomes retry until HTTP 200 or 24 hours. Request receipts last seven days.
  Interrupted deliveries become failed outcomes after restart, not replayed speech.
  Control HTTP exposes GET `/v1/attention/preflight` and POST
  `/v1/attention/speak`, `/v1/attention/cancel`, `/v1/privacy` with this token.
  Authenticated privacy pushes alone grant authority; before the first push,
  private results, memory and camera remain guest-blocked. Inbox GET is not consent.
- `attention.night_start=22:00`, `night_end=07:00`, `timezone=America/New_York`,
  `focus_speech=true`, `music_speech=true`, `duck_music=true`: owner policy pinned
  for Agent OS integration, not independently enforced by the listener scheduler.
- `results.origin`, `token_file`: POST /api/mira/results; accepted is not presented.
  Requires authoritative wall mode.privacy_generation, not conversation generation.
- `camera.enabled`, `origin`, `token_file`: local controls use the brain-scoped
  broker credential path. `unsolicited_per_hour=6`, `indicator_required=true`
  pin broker policy for W0. Listener never opens a camera. The existing
  `mira-camera.service` was enabled on 2026-12-20 on the owner's decision; its
  live setup and rollback are in docs/desk-camera-calibration.md.
- `memory.writes_enabled=false`, `confirm_only_when_unclear=true` and
  `agent_view.enabled=false`: cross-service stage declarations, not brain config
  setters. W0 must apply matching brain config separately.
- `streaming.enabled`: installs W3 configure_streaming router; false preserves WAV.
  `remote_url` must be TLS or an approved encrypted route's literal loopback end;
  localhost:8772 does not create or authorize a tunnel. `remote_token_file` is a
  path. Remote identity is chatterbox-nano-fp32, voice marius, route /v1/tts.
- `streaming.pocket_url`, `pocket_token_file`: authenticated /tts/stream, identity
  pocket. `kokoro_enabled=false`, `kokoro_url`, `kokoro_token_file`: explicitly
  provisioned separate last-resort WAV service, never mislabeled Pocket. Port
  8766 is proposed, not a provisioned service. Requires mono 24 kHz s16 WAV.
- Streaming bounds: `connect_timeout_s=.5`, `first_audio_timeout_s=1.5`,
  `stall_timeout_s=2`, `buffer_ms=250`, `max_buffer_ms=1000`, `max_audio_s=30`,
  `breaker_failures=3`, `breaker_s=30`. After committed PCM, interrupt and retain
  text rather than replay words. Seamless mid-sentence fallback is not supported.

Credential values never belong in JSON examples, logs or reports. Existing
credential helpers read configured paths only at request time.

### Stage order and checks

Run unit commands below from wall, then the separately approved room checklist in
`docs/usefulness-acceptance.md`. A unit pass never authorizes the next stage.

| Stage | Exact switches, after prerequisites | Check |
| --- | --- | --- |
| 0 | Keep all new enabled/writes_enabled/speech_enabled flags false | `python3 -m pytest -q tests/usefulness tests/test_unit.py tests/test_knob_coverage.py`; packaged import check from installed wall cwd; baseline measurements |
| 1 | listener plugins.usefulness.runtime.enabled=true, runtime enabled=true, attention.enabled=true, listener plugins.intent.attention.enabled=true; Agent OS attention.enabled=true, attention.speech_enabled=false | `python3 -m pytest -q tests/plugins/test_lp_attention.py`; wall-only fake event and guest redaction. Speech stays blocked pending endpoint/preflight/outbox/duck wiring |
| 2 | runtime timers.enabled=true, listener plugins.intent.timers.enabled=true and its config.enabled=true; after Pocket admission streaming.enabled=true | `python3 -m pytest -q tests/test_conversation.py tests/test_timers.py tests/plugins/test_streaming_tts.py tests/usefulness`; timer restart, 20 turns, 10 cancellations and 10 outage trials |
| 3 | runtime memory.writes_enabled=true AND brain usefulness file memory.writes_enabled=true; brain config usefulness_config_file points to that file | `cd brain && python3 -m pytest -q tests/test_turns_v2.py`; harmless remember/readback/forget after restart. Confirm only unclear intent |
| 4 | runtime camera.enabled=true, listener plugins.intent.camera.enabled=true; brain usefulness vision.enabled=true and vision.cloud_enabled=true only after retention approval | `python3 -m pytest -q tests/vision`; indicator before capture/upload, ten off/guest/unplug trials, optical gate. Broker unsolicited cap six/hour |
| 5 | runtime agent_view.enabled=true AND brain usefulness agent_view.enabled=true only after external pane/host release | brain turns-v2 gate plus exact R2 offline/receipt trials; no CAD/verified-port claims |

### Remaining integration blockers

- Agent OS attention needs durable listener enqueue/cancel, authoritative playback
  preflight, delivery outbox, nudge gain and version-aware duck/restore. Quiet-hour
  spoken/card-only behavior cannot be claimed end-to-end here.
- Bind a trusted wall privacy event feed immediately to context invalidation,
  camera guest/off, brain cancellation and actual audio sink stop. Sampling before
  a turn is not an immediate transition guarantee. Unknown guest fails closed.
- Bind actual acknowledged camera indicator leases on the brain side. No fabricated
  lease; camera observation requests pass through the brain, not local capture.
- Wall inbox currently has no authoritative privacy_generation; private typed
  results remain suppressed until supplied. Receipts/tasks are transient only.
- Follow-up hook runs after speaker wait; calibrated final audible timing and wall
  listening_followup acknowledgement remain unaccepted. Timer output uses legacy
  voice reporting, not dedicated timer cards; software-mute and timer stop-audio
  binding remain open. Playback checks are not atomic final-sink fencing.
- Local intent context deltas and M1 context_delta emission remain unimplemented.
  Forget that bypasses generic cancel vocabulary and reaches brain dispatch; absent
  a selected fact the brain asks for scope rather than guessing deletion.
- Runtime config is not a complete closed schema. Nested Kokoro fallback pinning
  across sentences needs another pass before enabling that optional last resort.
