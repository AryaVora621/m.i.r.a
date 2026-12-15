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

## Rollback

- Listener: `mira deploy nano --rollback` (or `--activate 013e27c405c7`, the Pi build); configs `*.bak-nano-20261214`.
- Speech: `systemctl --user disable --now mira-speech`; the listener then says "Speech is offline".
- Brain: `sudo systemctl disable --now mira-brain`; brain.fast falls back to Hermes.
- Audio: remove `~claude/.config/pulse/default.pa` and unload the module (`pactl unload-module <index>` as claude);
  `sudo cp /usr/local/bin/mira-audio.bak-pi-pipewire /usr/local/bin/mira-audio`.
