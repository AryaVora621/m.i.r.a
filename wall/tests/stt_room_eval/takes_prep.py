#!/usr/bin/env python3
"""Cuts the owner's own far-field takes into one WAV per utterance, for score.py (numpy only; audio stays out of the repo).

    python takes_prep.py TAKESDIR OUTDIR SILERO_VAD_ONNX      (needs numpy and sherpa_onnx)

Expected text per take comes from ../fixtures/stt/takes.json (the same file tests/stt_eval.py reads). Segmenting uses the
listener's Silero settings, but not its MicAGC (each clip is peak-normalised instead), and a take whose segment count does
not match its list is skipped and named on stderr rather than guessed at. A take marked "negative" is not scored here.
"""
import json
import sys
import wave
from pathlib import Path

import numpy as np

FIX = Path(__file__).resolve().parent.parent / "fixtures" / "stt" / "takes.json"
RATE = 16000


def segments(x, vad_model):
    """Utterances by the listener's Silero settings (as in tests/stt_eval.py vad_segments), as sample ranges with a short lead and tail."""
    import sherpa_onnx
    vc = sherpa_onnx.VadModelConfig()
    vc.silero_vad.model = str(vad_model)
    vc.silero_vad.threshold = 0.5
    vc.silero_vad.min_silence_duration = 0.7
    vc.silero_vad.min_speech_duration = 0.15
    vc.silero_vad.max_speech_duration = 30.0
    vc.silero_vad.window_size = 512
    vc.sample_rate = RATE
    vc.num_threads = 1
    vad = sherpa_onnx.VoiceActivityDetector(vc, buffer_size_in_seconds=60)
    out, pad = [], int(0.25 * RATE)

    def drain():
        while not vad.empty():
            s = vad.front
            out.append((max(0, s.start - pad), s.start + len(s.samples) + pad))
            vad.pop()

    for i in range(0, len(x), 512):
        vad.accept_waveform(x[i:i + 512])
        drain()
    vad.flush()
    drain()
    return out


def main():
    takes, out, vad_model = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
    out.mkdir(parents=True, exist_ok=True)
    expected = json.loads(FIX.read_text())
    manifest = []
    for name, refs in expected.items():
        if name.startswith("_") or not isinstance(refs, list) or not (takes / name).exists():
            continue
        with wave.open(str(takes / name), "rb") as w:
            rate, ch = w.getframerate(), w.getnchannels()
            x = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2").astype(np.float32).reshape(-1, ch).mean(axis=1) / 32768.0
        if rate != RATE:
            x = np.interp(np.arange(0, len(x) * RATE / rate), np.arange(len(x)) * RATE / rate, x).astype(np.float32)
        segs = segments(x, vad_model)
        if len(segs) != len(refs):
            print(f"skip {name}: {len(segs)} segments for {len(refs)} expected", file=sys.stderr)
            continue
        for i, ((a, b), ref) in enumerate(zip(segs, refs)):
            if ref is None:
                continue
            seg = x[a:b]
            peak = float(np.max(np.abs(seg))) or 1.0
            fn = f"take-{name[0]}-{i}.wav"
            with wave.open(str(out / fn), "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(RATE)
                w.writeframes((np.clip(seg * (0.5 / peak), -1, 1) * 32767).astype("<i2").tobytes())
            keys = [k for k in ("weather", "music", "calendar", "pause", "timer", "ten") if k in ref.lower()]
            manifest.append({"file": fn, "phrase": f"take{name[0]}", "voice": f"take-{name[2:].split('.')[0]}", "ref": ref,
                             "keys": keys, "seconds": round(len(seg) / RATE, 2)})
    (out / "manifest.json").write_text(json.dumps(manifest, indent=1))
    print(f"{len(manifest)} take clips in {out}", file=sys.stderr)


if __name__ == "__main__":
    main()
