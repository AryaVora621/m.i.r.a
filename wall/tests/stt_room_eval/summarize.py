#!/usr/bin/env python3
"""Turns score.py JSON files into one markdown table and adds the wake accept rate.

    python summarize.py --wall /path/to/mira/wall A.json B.json ...

Wake accept = the share of clips whose reference opens with "Mira" that the listener's own has_wake (imported from
mira_listen.py in --wall, read only) still accepts on the hypothesis. A transcript that turns "Mira" into "Vera" can
still wake the wall, so this is reported next to the exact WER, not instead of it.
"""
import argparse
import json
import sys
from pathlib import Path


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--wall", required=True)
    ap.add_argument("files", nargs="+")
    a = ap.parse_args()
    sys.path.insert(0, a.wall)
    import mira_listen as ml
    print("| config | set | clips | WER | key words | all keys | wake accept | p50 ms | p95 ms | noise text |")
    print("|---|---|---|---|---|---|---|---|---|---|")
    for f in a.files:
        d = json.loads(Path(f).read_text())
        mira = [c for c in d["clips_detail"] if not c.get("noise") and c["ref"].lower().startswith("mira")]
        ok = sum(bool(c["hyp"].strip()) and ml.has_wake(c["hyp"]) for c in mira)
        lat = d["latency_ms"]
        print(f"| {d['label']} | {Path(f).stem.rsplit('-', 1)[-1]} | {d['clips']} | {d['wer'] * 100:.1f}% | {d['key_words']} | "
              f"{d['phrases_all_keys']} | {ok}/{len(mira)} | {lat['p50']} | {lat['p95']} | {d.get('noise_clips_with_text', '-')} |")


if __name__ == "__main__":
    main()
