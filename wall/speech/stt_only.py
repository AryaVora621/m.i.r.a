#!/usr/bin/env python3
"""STT-only mira-speech for aiserver's Tesla P40: same /stt and /health contract as the mini's server.

Reuses the handler, token check and WAV reader from the mini's first-version server (server_v1.py; on aiserver a
verbatim copy named server_orig.py), and loads the Whisper model through the repo's own faster-whisper plugin so the device,
compute type, prompt and beam knobs mean the same thing here as on the mini. Text to speech never loads.

Env: MIRA_STT (faster-whisper:<model dir or name>), MIRA_STT_DEVICE (cuda|cpu), MIRA_STT_DEVICE_INDEX,
MIRA_STT_COMPUTE, MIRA_STT_BEAM, MIRA_STT_PROMPT, MIRA_STT_HOTWORDS, plus the server_orig ones (token file, bind, port).
"""
import os
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import numpy as np
try:
    import server_orig as S   # aiserver keeps a verbatim copy of server_v1.py under this name
except ImportError:
    import server_v1 as S
from speech_plugins import stt_faster_whisper as fw


class GpuStt:
    def __init__(self, kind):
        self.kind = kind
        opts = {"prompt": S.STT_PROMPT, "hotwords": S.STT_HOTWORDS, "beam_size": S.STT_BEAM,
                "compute": S.STT_COMPUTE, "language": "en",
                "device": os.environ.get("MIRA_STT_DEVICE", "cuda"),
                "device_index": int(os.environ.get("MIRA_STT_DEVICE_INDEX", "0"))}
        self._model = fw.load_model(kind, S.MODELS, S.THREADS, opts)
        self.lock = self._model.lock

    def transcribe(self, samples):
        return self._model.transcribe(samples)


class NoTts:
    name = "none"
    default_voice = ""


class SttOnlyHandler(S.Handler):
    server_version = "mira-stt"

    def do_POST(self):
        if self.path.split("?")[0] == "/tts":
            self.close_connection = True
            return self._json(404, {"error": "stt_only"})
        return super().do_POST()


def warm(stt):
    """The first decode of each audio length pays for CUDA kernel selection; pay it here, not on the owner's first word."""
    rng = np.random.default_rng(1)
    for secs in (1, 3, 6):
        stt.transcribe((rng.standard_normal(16000 * secs) * 0.02).astype(np.float32))


def main():
    S.State.token = S.load_token()
    if not S.State.token:
        raise SystemExit(f"no token in {S.TOKEN_FILE}")
    if "0.0.0.0" in S.BIND or "::" in S.BIND:
        raise SystemExit("refusing to bind a wildcard address")
    S.log(f"loading stt {S.STT_KIND}")
    S.State.stt = GpuStt(S.STT_KIND)
    S.State.tts = NoTts()
    warm(S.State.stt)
    S.log("stt warm")

    def serve(addr):
        warned = False
        while True:
            try:
                srv = S.Server((addr, S.PORT), SttOnlyHandler)
            except OSError as e:
                if not warned:
                    S.log(f"cannot bind {addr}:{S.PORT} yet ({e.strerror}); retrying")
                    warned = True
                time.sleep(5)
                continue
            srv.daemon_threads = True
            S.log(f"listening on {addr}:{S.PORT}")
            srv.serve_forever()

    ts = [threading.Thread(target=serve, args=(a,), daemon=True) for a in S.BIND]
    for t in ts:
        t.start()
    for t in ts:
        t.join()


if __name__ == "__main__":
    main()
