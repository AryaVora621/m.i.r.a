#!/usr/bin/env python3
"""Scores a speech server's /stt on a clip set made by make_clips.py (standard library only; runs on the Pi).

    python score.py CLIPDIR --url http://100.82.213.117:8767 --token-file TOKEN --label turbo [--json OUT] [--passes 1]

Per clip: word error rate against the reference (case, punctuation and spelling variants folded, see ALIASES) and
whether every key word of the phrase survived; noise-only clips (manifest "noise": true) count only how often the model
invents words. The JSON keeps every clip's hypothesis so summarize.py can add the wake rate. Latency is the whole HTTP round trip as the caller sees it, so
pointing --url at the splitter (127.0.0.1:8766) measures the splitter too. Nothing is recorded or played.
The first pass is a warm-up pass of three clips and is not counted. Prints one JSON summary on stdout.
"""
import argparse
import json
import re
import statistics
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ALIASES = [
    (r"\bsv ?(?:zero |oh |0)?(?:eight|8)\b", "sv08"), (r"\bs v (?:zero |oh |0)?(?:eight|8)\b", "sv08"),
    (r"\b3 ?d\b", "3d"), (r"\bthree d\b", "3d"), (r"\bon shape\b", "onshape"), (r"\bhome lab\b", "homelab"),
    (r"\b10\b", "ten"), (r"\bok\b", "okay"), (r"\bwhat s\b", "whats"), (r"\bhow s\b", "hows"),
    (r"\bso vol\b", "sovol"), (r"\bor ?cha slicer\b", "orcaslicer"),
]


def norm(text):
    t = text.lower().replace("-", " ").replace("'", " ").replace("’", " ")
    t = re.sub(r"[^a-z0-9 ]", " ", t)
    t = re.sub(r"\s+", " ", t).strip()
    for pat, rep in ALIASES:
        t = re.sub(pat, rep, t)
    return t


def edit_distance(a, b):
    prev = list(range(len(b) + 1))
    for i, x in enumerate(a, 1):
        cur = [i]
        for j, y in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (x != y)))
        prev = cur
    return prev[-1]


def keys_kept(keys, hyp):
    padded = f" {hyp} "
    return [k for k in keys if f" {norm(k)} " in padded]


def transcribe(url, token, wav):
    req = urllib.request.Request(url.rstrip("/") + "/stt", data=wav, method="POST",
                                 headers={"Authorization": f"Bearer {token}", "Content-Type": "audio/wav"})
    t0 = time.perf_counter()
    with urllib.request.urlopen(req, timeout=60) as r:
        body = json.load(r)
    return body.get("text", ""), (time.perf_counter() - t0) * 1000.0


def pct(xs, q):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(q * (len(xs) - 1))))]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("clipdir")
    ap.add_argument("--url", required=True)
    ap.add_argument("--token-file", required=True)
    ap.add_argument("--label", default="")
    ap.add_argument("--json", default="")
    ap.add_argument("--passes", type=int, default=1, help="extra timed passes over the set, latency only")
    a = ap.parse_args()
    token = Path(a.token_file).read_text().strip()
    clipdir = Path(a.clipdir)
    manifest = json.loads((clipdir / "manifest.json").read_text())
    for c in manifest[:3]:
        transcribe(a.url, token, (clipdir / c["file"]).read_bytes())
    errs = words = keys_total = keys_ok = full_ok = 0
    noise_total = noise_text = 0
    lat, per_clip, by_voice = [], [], {}
    for c in manifest:
        text, ms = transcribe(a.url, token, (clipdir / c["file"]).read_bytes())
        lat.append(ms)
        if c.get("noise"):
            # Noise-only clips have no reference: any words at all are a hallucination, counted apart from the WER.
            noise_total += 1
            noise_text += bool(norm(text))
            per_clip.append({"file": c["file"], "ref": "", "hyp": text, "noise": True, "errors": 0, "ms": round(ms)})
            continue
        ref, hyp = norm(c["ref"]).split(), norm(text)
        e = edit_distance(ref, hyp.split())
        kept = keys_kept(c["keys"], hyp)
        errs += e
        words += len(ref)
        keys_total += len(c["keys"])
        keys_ok += len(kept)
        full_ok += len(kept) == len(c["keys"])
        v = by_voice.setdefault(c["voice"], [0, 0, 0, 0])
        v[0] += e
        v[1] += len(ref)
        v[2] += len(kept)
        v[3] += len(c["keys"])
        per_clip.append({"file": c["file"], "ref": c["ref"], "hyp": text, "errors": e, "keys_missing": sorted(set(c["keys"]) - set(kept)),
                         "ms": round(ms)})
    for _ in range(a.passes - 1):
        for c in manifest:
            lat.append(transcribe(a.url, token, (clipdir / c["file"]).read_bytes())[1])
    out = {"label": a.label, "clips": len(manifest) - noise_total, "wer": round(errs / words, 4),
           "key_words": f"{keys_ok}/{keys_total}", "key_rate": round(keys_ok / keys_total, 4),
           "phrases_all_keys": f"{full_ok}/{len(manifest) - noise_total}", "noise_clips_with_text": f"{noise_text}/{noise_total}",
           "latency_ms": {"p50": round(statistics.median(lat)), "p95": round(pct(lat, 0.95)), "max": round(max(lat))},
           "by_voice": {k: {"wer": round(v[0] / v[1], 3), "key_rate": round(v[2] / v[3], 3)} for k, v in sorted(by_voice.items())},
           "clips_detail": per_clip}
    if a.json:
        Path(a.json).write_text(json.dumps(out, indent=1))
    summary = {k: v for k, v in out.items() if k != "clips_detail"}
    print(json.dumps(summary))


if __name__ == "__main__":
    main()
