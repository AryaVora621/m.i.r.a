#!/usr/bin/env python3
"""Builds the STT test clips: synthesise the phrases, then degrade them to sound like the wall mic across a bedroom.

No microphone and no speaker are involved; everything is a WAV file written to a scratch directory (never the repo).

  synth   (standard library only; run next to the TTS server)
      python make_clips.py synth OUTDIR --url http://127.0.0.1:8765 --token-file TOKEN --voices am_eric,am_adam [--tag kokoro]
  degrade (numpy and scipy)
      python make_clips.py degrade RAWDIR OUTDIR [--seed 7] [--snr-min 10 --snr-max 15] [--noise-clips 0]

The degradation chain, in order: resample to 16 kHz mono, a synthetic room impulse response (exponentially decaying
noise, RT60 0.3 to 0.6 s, direct-to-reverb ratio 0 to 6 dB, see ROOM below), distance
roll-off above 5 kHz, pink noise at 10 to 15 dB SNR, a gain between -6 and +2 dB, half a second of room noise
either side. The seed makes every run reproduce the same clips.
"""
import argparse
import io
import json
import sys
import urllib.request
import wave
from pathlib import Path

HERE = Path(__file__).resolve().parent


def load_phrases():
    rows = []
    for line in (HERE / "phrases.tsv").read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        pid, ref, spoken, keys = line.split("\t")
        rows.append({"id": pid, "ref": ref, "spoken": ref if spoken == "-" else spoken, "keys": keys.split(",")})
    return rows


def synth(args):
    out = Path(args.outdir)
    out.mkdir(parents=True, exist_ok=True)
    token = Path(args.token_file).read_text().strip()
    for voice in args.voices.split(","):
        for row in load_phrases():
            req = urllib.request.Request(args.url.rstrip("/") + "/tts", method="POST",
                                         data=json.dumps({"text": row["spoken"], "voice": voice}).encode(),
                                         headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=60) as r:
                data = r.read()
            (out / f"{args.tag}-{voice}-{row['id']}.wav").write_bytes(data)
        print(f"{args.tag} {voice}: {len(load_phrases())} clips", file=sys.stderr)


def read_wav(path):
    import numpy as np
    with wave.open(str(path), "rb") as w:
        rate, n, ch = w.getframerate(), w.getnframes(), w.getnchannels()
        x = np.frombuffer(w.readframes(n), dtype="<i2").astype(np.float32) / 32768.0
    return (x.reshape(-1, ch).mean(axis=1) if ch > 1 else x), rate


def pink(n, rng):
    import numpy as np
    spec = np.fft.rfft(rng.standard_normal(n))
    f = np.arange(len(spec), dtype=np.float32)
    f[0] = 1.0
    x = np.fft.irfft(spec / np.sqrt(f), n)
    return (x / (np.std(x) + 1e-9)).astype(np.float32)


# ROOM: direct sound versus the reverb tail. A speaker a few metres away in a furnished bedroom sits near a
# direct-to-reverberant ratio of 0 to 6 dB; the draw below covers it.
def degrade(x, rate, rng, snr_range=(10.0, 15.0)):
    import numpy as np
    from scipy.signal import butter, fftconvolve, resample_poly, sosfilt
    from math import gcd
    if rate != 16000:
        g = gcd(16000, rate)
        x = resample_poly(x, 16000 // g, rate // g).astype(np.float32)
    rt60 = rng.uniform(0.3, 0.6)
    n = int(16000 * rt60)
    t = np.arange(n) / 16000.0
    tail = rng.standard_normal(n) * np.exp(-6.9 * t / rt60)
    drr_db = rng.uniform(0.0, 6.0)
    tail *= (10 ** (-drr_db / 20)) / (np.sqrt(np.sum(tail ** 2)) + 1e-9)
    ir = tail.astype(np.float32)
    ir[0] += 1.0
    y = fftconvolve(x, ir)[: len(x) + n // 4].astype(np.float32)
    y = sosfilt(butter(2, 5000, btype="low", fs=16000, output="sos"), y).astype(np.float32)
    pad = int(0.5 * 16000)
    y = np.concatenate([np.zeros(pad, np.float32), y, np.zeros(pad, np.float32)])
    sig = float(np.sqrt(np.mean(y[pad:-pad] ** 2))) + 1e-9
    snr = rng.uniform(*snr_range)
    noise = pink(len(y), rng) * sig / (10 ** (snr / 20))
    y = (y + noise) * (10 ** (rng.uniform(-6.0, 2.0) / 20))
    return np.clip(y, -1.0, 1.0), snr, rt60


def write16(path, y):
    import numpy as np
    pcm = (np.clip(y, -1, 1) * 32767).astype("<i2").tobytes()
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(pcm)


def run_degrade(args):
    import numpy as np
    out = Path(args.outdir)
    out.mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(args.seed)
    phrases = {r["id"]: r for r in load_phrases()}
    manifest = []
    for p in sorted(Path(args.rawdir).glob("*.wav")):
        x, rate = read_wav(p)
        y, snr, rt60 = degrade(x, rate, rng, (args.snr_min, args.snr_max))
        pid = p.stem.rsplit("-", 1)[1]
        write16(out / p.name, y)
        manifest.append({"file": p.name, "phrase": pid, "voice": p.stem.rsplit("-", 1)[0],
                         "ref": phrases[pid]["ref"], "keys": phrases[pid]["keys"],
                         "seconds": round(len(y) / 16000, 2), "snr_db": round(snr, 1), "rt60": round(rt60, 2)})
    for i in range(args.noise_clips):
        # Room noise alone: the clips a vocabulary prompt must not turn into words ("close it" out of a fan).
        n = int(16000 * rng.uniform(2.0, 4.0))
        y = pink(n, rng) * 0.03 * (10 ** (rng.uniform(-6.0, 2.0) / 20))
        write16(out / f"noise-room-n{i:02d}.wav", y)
        manifest.append({"file": f"noise-room-n{i:02d}.wav", "noise": True, "phrase": "noise", "voice": "noise", "ref": "",
                         "keys": [], "seconds": round(n / 16000, 2)})
    (out / "manifest.json").write_text(json.dumps(manifest, indent=1))
    print(f"{len(manifest)} clips in {out}", file=sys.stderr)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("synth")
    s.add_argument("outdir")
    s.add_argument("--url", required=True)
    s.add_argument("--token-file", required=True)
    s.add_argument("--voices", required=True)
    s.add_argument("--tag", default="tts")
    s.set_defaults(fn=synth)
    d = sub.add_parser("degrade")
    d.add_argument("rawdir")
    d.add_argument("outdir")
    d.add_argument("--seed", type=int, default=7)
    d.add_argument("--snr-min", type=float, default=10.0)
    d.add_argument("--snr-max", type=float, default=15.0)
    d.add_argument("--noise-clips", type=int, default=0, help="extra room-noise-only clips, scored as hallucinations")
    d.set_defaults(fn=run_degrade)
    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
