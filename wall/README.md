# wall: Mira's voice for the wall

- `speech/server.py`: `mira-speech`, runs on the Mac mini. STT (sherpa-onnx Moonshine base) and TTS (sherpa-onnx Piper,
  amy-medium) over HTTP on :8765 with a bearer token. `speech/bench_stt.py`, `speech/bench_tts.py` made the choices.
  `speech/org.aryavora.mira-speech.plist` is the LaunchAgent.
- `mira_listen.py`: runs on the Pi. Wake word, VAD, then mini STT, Hermes, mini TTS, `mira-audio`; posts voice state to
  Agent OS. `--wav FILE` runs it on a recording on any machine with sherpa-onnx.
- `MIRA_WALL_IDENTITY.md`: the persona sent to Hermes as per-turn `instructions`.
- `tests/`: `python -m pytest -q` from this folder (needs the mini server and a token file, see `tests/conftest.py`).
  `python tests/kws_report.py` prints wake-word hit and false-trigger counts.
- `deploy/`: Pi service file and install steps (not installed).

## Time to first sound (2026-11-15)

Journal line `first_audio N ms after the text` is text to the first clip handed to the player; `stream ready N ms before the first
clip` says how far ahead the player was; `say start-up N ms` (clip by clip) and `stream drained N ms after the playhead end` say what
the player and the Bluetooth speaker add. On the Pi the stages are: synthesis through the splitter (about 0.4 s plus 0.007 s a
character), the duck (`mira-audio duck`), and the player's start-up (about 0.4 to 0.9 s through `mira-audio say`, up to 2.5 s when the
sink wakes). What moves them, all knobs: `playback.miraaudio.stream_play` (the reply's player is opened during synthesis and the clips are
written into it: needs `mira-audio say-stream` on the Pi, an older one is noticed and clips are played one by one), `duck_wait_s`,
`tts.remote.cache_items` / `cache_ttl_s` / `warm_lines` (short fixed lines are made once), `first_chunk_chars` and `first_chunk_hard_cut`
(how short the first chunk is). The Pi deploy files are in `agentic-os/pi/deploy/mira-audio` and `mira-speech-split`.
