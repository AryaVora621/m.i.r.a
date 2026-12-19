# Mira streaming speech

Implementation is unit-tested only. Nothing installed or deployed. Keep
`tts.streaming.enabled=false` until the integrator and real-room gates pass.
Chatterbox Nano is sentence-pipelined, not native token streaming.

## Authorized installation procedure

1. Create dedicated unprivileged `mira-tts` identity, grant read/execute access to
   `/home/aiserver/tts-mira` and GPU devices. Do not run as root. Prepare a Python
   3.11 venv at `/home/aiserver/tts-mira/venv` with the benchmark's isolated
   Nano-capable Chatterbox and Torch 2.6 cu124. Do not upgrade BlockCast's venv.
   Copy this checkout to `app`, preserve bundled Marius reference at
   `downloads/voice-male/marius.wav`, and prefetch weights separately. Offline
   mode is mandatory for service startup. Verify package versions/license and
   cache readability before service authorization.
2. Provision a dedicated bearer using a secret manager, without displaying it.
   Server path `/home/aiserver/.config/mira-tts/auth-token`, nano path
   `/home/claude/.config/mira/aiserver-tts-token`; mode 0600, owned by their
   respective service identities. No token value goes into JSON, unit, URL,
   journal, report, or command-line argument. Server reads the file at startup.
3. Prepare `/etc/mira-tts/config.json` with keys below. Bind only loopback behind
   a persistent SSH tunnel from nano (the client accepts plain HTTP only to loopback), or HTTPS on the
   interface. Exact peer IP allowlist is mandatory. Forwarded headers are ignored.
   Bare unencrypted LAN HTTP is refused by both service and client.
4. Set `CUDA_VISIBLE_DEVICES=GPU-<deployment-selected-P40-UUID>` in
   `/etc/mira-tts/device.conf`; set the same UUID as `gpu_uuid`. Never use a GPU
   index inferred from nvidia-smi display order.
5. Coordinate `/run/mira-gpu/tts.lock` with BlockCast and every non-Ollama GPU
   job. Create a shared group writable directory with no public write access.
   A trusted coordinator must refresh `idle_marker` at least once per second
   **only when no competing inference is active and no non-Ollama GPU job is
   present**. No marker, stale marker (>3 seconds), telemetry failure, hot GPU,
   low VRAM or lock conflict refuses work. This coordinator is an explicit
   deployment blocker, not implemented or presumed by this service.
6. Install the supplied unit only after review. CUDA needs actual GPU devices,
   so PrivateDevices is deliberately not used. Verify all paths and permissions
   as `mira-tts`, confirm proposed port 8772 is unallocated, then separately
   authorize startup. No command in this document is executed by the build.

Configuration keys: `bind`, `port` (8772), `token_file`, `peers` (exact IP array),
`gpu_uuid`, `gpu_lock`, `idle_marker`, `root` (/home/aiserver/tts-mira),
`idle_unload_s` (120). Unknown keys fail startup. No secrets belong in config.

## Coexistence and limitations

A residency lock is acquired before load and retained until unload. Free VRAM
must be at least 3440 MiB before load (2690 measured peak plus 750 reserve),
750 MiB while resident; temperature below 80 C and utilization below 20% at
admission. A 0.5-second monitor exits **only this service** above 86 C or on
missing active-job telemetry. No code stops, unloads, tunes or restarts Ollama.
Cold loading returns unavailable, rather than delaying a request. Model API
cancellation discards output promptly but cannot preempt an in-flight native
`generate()` call; retain single-job admission until it returns. OOM handling,
thermal guard during load, idle reacquisition fairness, and coordinated competing
inference still need hardening/runtime acceptance before enabling production.

Historical budget only: about 2.7 GB P40 VRAM and 4 GB host RSS; reserve 6 GiB
service RAM. Nano Pocket measured historically about 1.2 GB RSS, not measured in
this build. Streaming transport is small relative to the <0.10 GiB envelope.

## Wire protocol

Authenticated `GET /v1/health` (alias `/v1/tts/health`) returns
`{ready,provider,voice,streaming,sample_rates,queue_depth,busy}`. No paths,
processes, tokens, text, free-memory values or machine identifiers are returned.

Authenticated `POST /v1/tts`, JSON:
`{request_id:UUID,text,voice:"marius",format:"pcm_s16le",sample_rate:24000,sentence_index:0}`.
At most 600 text characters and 8192 body bytes; unknown keys rejected. One
active request plus one queued request; third gets 429. Unready/admission failure
gets 503. A duplicate active ID gets 409. This is ephemeral speech, not a durable
mutation receipt; do not blindly retry after audio starts.

HTTP 200 uses `application/octet-stream` and explicit `X-Audio-Format`,
`X-Sample-Rate`, `X-Channels`, `X-Stream-Version`, `X-Mira-Provider`, and
`X-Mira-Voice` headers. PCM is signed 16-bit little endian, mono, 24000 Hz.
The binary protocol intentionally supersedes the spec's earlier NDJSON proposal.

Each frame is `struct !4sBB16sIII` (34 bytes): magic `MPCM`, version `1`, kind
`1` audio or `2` end, request UUID (16 bytes), sentence index (u32), sequence
(u32 starting at zero), byte count (u32). Audio body is 2..4800 bytes, aligned to
2. End has zero bytes and the next sequence. EOF without end is failure, never
completion. Reads need not align with frames. Maximum audio is 30 seconds.
Disconnect cancels that request. No resumable/replay promise is made.

## Nano integration

Use `RemoteProvider(url, token, ...)`, `PocketProvider(synth_callback)` and
`StreamingRouter(remote, pocket, StreamingConfig(enabled=True,...))`.
Call `listener.tts.configure_streaming(router)` only after explicit config
validation. The token must be loaded from the configured file by the startup
owner; use `speech.remote_server.load_token(path)` without logging exceptions.

Pocket callback signature: `(text, voice) -> (wav_bytes, provider_id, voice_id)`.
`Speech.pocket_wav` implements the existing local `/tts` route client but requires
truthful `X-Mira-Provider: pocket` and `X-Mira-Voice: marius` response headers.
The existing repo has **no Pocket backend**. W0 must supply the verified local
Pocket service/backend or a trusted callback. It must not relabel Kokoro.
No existing `/tts` server behavior was changed, and no new local proxy is needed.

Speaker automatically selects the PCM path only when installed router's flag is
true. Existing `playback.stream_play` must be enabled. Turn cancellation event
closes remote transport; existing listener playback.stop kills playback on accepted
wake. At most 250 ms initial grouping, bounded provider queue, and audio-clock
backpressure. First-audio failure falls back once; after any frame has been
committed, abort and retain full text, never replay that sentence. Subsequent
sentences stay on the first provider. Streaming bypasses WAV cache entirely.

Deployment gates: human audition, first-audible timing (not first network byte),
Pocket identity/availability, numerical text, bounded queues including OS audio
buffers, wake-to-stop, caption clock alignment, GPU coordinator, thermal/load/OOM,
20 voice turns, outage/no duplicated words, combined wall soak, and license pins.

## As deployed (2026-12-19)

- Service `mira-tts.service` on aiserver runs as the existing `aiserver` user (the Pascal torch, Chatterbox source
  and model cache live in its home), Python `venv311`, loopback 127.0.0.1:8772, config `/etc/mira-tts/config.json`
  (`config.example.json`), device file `/etc/mira-tts/device.conf` (P40 UUID), token
  `/home/aiserver/.config/mira-tts/auth-token` (0600). `idle_unload_s` is one year: the residency loop would
  otherwise unload and reload the model every two minutes. Numba needs `NUMBA_CACHE_DIR=/var/cache/mira-tts/numba`.
- GPU coordinator: `mira-gpu-idle.service` (`/usr/local/bin/mira-gpu-idle`) refreshes `/run/mira-gpu/idle` each second
  only while the P40 runs nothing but Ollama and this service. BlockCast or any other GPU job removes it, new speech
  gets 503 and nano uses Pocket. Nothing ever stops another GPU user.
- Tunnel: nano user `mira` runs `mira-tts-tunnel.service` (user unit) with key `~mira/.ssh/mira_tts_tunnel` and pinned
  host key `~mira/.ssh/known_hosts_aiserver`, to aiserver account `mira-tunnel` (nologin, root-owned home and
  authorized_keys, `restrict,port-forwarding,permitopen="127.0.0.1:8772"`). Checked: a shell is refused and a forward to
  any other port is "administratively prohibited". nano token copy: `/home/mira/.config/mira/aiserver-tts-token`.
- Measured through the tunnel from nano: first audio 636-678 ms, RTF 0.35-0.54 (short lines), 2.2 GB VRAM beside
  Ollama's 21 GB.
