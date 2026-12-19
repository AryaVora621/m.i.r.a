# Pocket speech backend

Status: unit-tested only. No nano install, deployment, model download or runtime acceptance was performed.

## Select the engine

Merge these entries into the existing `~/.config/mira-speech/speech.json` under `plugins`, preserving all other entries and the existing `tts.engine.config` rollback settings:

```json
{
  "tts.engine": {"enabled": false},
  "tts.pocket": {"enabled": true, "config": {"device": "cuda", "threads": 2}}
}
```

Keep `core.engine` set to `plugins`. The nano launcher must continue setting `MIRA_SPEECH_CONFIG` to that config path: the generic server's default remains `~/.config/mira/speech.json`. Pocket is registered by the launcher only when the config contains a `tts.pocket` entry. Other consumers that construct the registry themselves must use `speech_plugins.specs(include_pocket=True)`.

Do not enable both TTS service providers. Keep `tts.kokoro`, `tts.piper` and `voices.catalog` available. Rollback is explicit: disable `tts.pocket`, enable `tts.engine` with the preserved Kokoro voice settings, then perform an owner-approved restart. Backend plugins alone do not load Kokoro while `tts.engine` is disabled. A config change requires a restart; hot switching is not implemented.

Pocket always uses built-in `marius`. `device` accepts `cuda` (default) or `cpu`; there is no silent device fallback. The model loads and warms once at plugin start, then is reused. Text is limited to 600 characters and output to 30 seconds. Speed other than 1 and peak overrides are rejected rather than silently ignored. Whole WAV retains the model's sample rate; streaming rejects a rate other than 24000 because MPCM v1 requires 24 kHz mono PCM16.

## Provisioning handoff, not executed

Run as user `mira` only during approved nano deployment. The speech environment is `~/mira-speech/venv`. Install the verified Jetson torch 2.9.1 wheel matching the benchmark's Python/JetPack/CUDA, not PyPI's generic torch. The exact verified wheel path and complete benchmark constraints must be supplied by the integrator; do not guess a download URL or reinstall torch blindly.

Example commands, with paths filled by the integrator:

```sh
~/mira-speech/venv/bin/python -m pip install /approved/path/to/jetson-torch-2.9.1-wheel.whl
~/mira-speech/venv/bin/python -m pip install --dry-run --constraint /approved/path/to/benchmark-constraints.txt 'pocket-tts==4.0.1'
~/mira-speech/venv/bin/python -m pip install --constraint /approved/path/to/benchmark-constraints.txt 'pocket-tts==4.0.1'
~/mira-speech/venv/bin/python -m pip check
```

Constraints must pin the exact installed Jetson torch version including its local build suffix. Inspect the dry run and stop if it replaces that wheel or cannot resolve dependencies. Verify CUDA availability and exact versions using the speech venv, provision model assets/cache for user `mira`, and test the benchmark calls there before enabling. Benchmark-venv success does not establish speech-venv compatibility. Model loading may need pre-provisioned assets; offline cache completeness is a deployment gate.

Deploy the changed speech plugins and launcher, plus W3's `speech/providers/{base,framing}.py` importable as `speech.providers`. The existing nano packaging may not copy that package. Do not copy credentials or alter services from this worker.

## HTTP contracts

`POST /tts` keeps its request, WAV format and legacy errors. Successful audio responses add `X-TTS-Provider`, `X-TTS-Model`, `X-TTS-Voice`. `X-Mira-Provider` and `X-Mira-Voice` mirror identity for W3's existing fallback client. Pocket returns `pocket`, `pocket-tts-4.0.1`, `marius`. Existing engine previews report the resolved backend/model/voice, including Kokoro previews from a Piper active voice.

`POST /tts/stream` uses the same bearer authentication and body limit, with W3's `request_payload(SpeechRequest(...))` JSON: `request_id` UUID, `text`, `voice: marius`, `format: pcm_s16le`, `sample_rate: 24000`, optional `sentence_index`. Oversize text returns 413; malformed input 400; unsupported engine/rate 503; busy synthesis 429. There is one admitted HTTP stream and one synthesis across Pocket WAV/stream requests; excess work is rejected rather than queued.

The response is close-delimited `application/octet-stream` with W3 MPCM frames and an explicit end frame. Headers include identity plus `X-Audio-Format: pcm_s16le`, `X-Sample-Rate: 24000`, `X-Channels: 1`, `X-Stream-Version: 1`. No end frame is sent on cancellation/failure. Consumers must call `FrameParser.finish()` and must not replay partially played audio. Socket read/write timeout is two seconds. Disconnect is checked every 20 ms, including before the first audio, and sets the provider cancellation event.

Native torch calls are not preemptible here. Cancellation stops consumption at the next native chunk and closes the iterator, retaining exclusive synthesis ownership until native generation returns. This is not a guarantee of sub-500 ms GPU cancellation. A stalled native call needs separate process supervision if hard interruption is required.

W3's current fallback uses `/tts` whole WAV and gains truthful identity immediately after integration. To use native streaming, M2/W0 must wire an authenticated client for `/tts/stream`; W3's existing `RemoteProvider` targets `/v1/tts`, so do not point it at this service unchanged. No listener files or defaults were changed.
