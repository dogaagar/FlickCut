"""Turn the downloaded Shorts captions (data/viral/subs/*.json3) into plain transcripts for labelling and training.

    .venv/Scripts/python.exe -X utf8 tools/train_llm/make_inputs.py

Writes data/train_llm/shorts.jsonl: {id, ratio, channel, title, transcript}, one line per Short that has speech.
All of data/ is gitignored (it holds other people's titles and words, used only to learn from).
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
VIRAL = ROOT / "data" / "viral"
OUT = ROOT / "data" / "train_llm"


def caption_text(path: Path) -> str:
    d = json.loads(path.read_text(encoding="utf-8"))
    parts = []
    for e in d.get("events", []):
        t = "".join(s.get("utf8", "") for s in e.get("segs") or [])
        if t.strip():
            parts.append(t)
    s = " ".join(parts).replace("\n", " ")
    s = re.sub(r"\[[^\]]*\]", " ", s)            # [Music], [Applause], [ __ ]
    s = s.replace(">>", " ")
    return re.sub(r"\s+", " ", s).strip()


def main() -> None:
    picked = {r["id"]: r for r in json.loads((VIRAL / "picked.json").read_text(encoding="utf-8"))}
    OUT.mkdir(parents=True, exist_ok=True)
    rows = []
    for vid, r in picked.items():
        f = VIRAL / "subs" / f"{vid}.en-orig.json3"
        if not f.exists():
            f = VIRAL / "subs" / f"{vid}.en.json3"
        if not f.exists():
            continue
        text = caption_text(f)
        if len(text.split()) < 6:
            continue
        rows.append({"id": vid, "ratio": round(r["ratio"], 3), "channel": r["channel"], "title": r["title"],
                     "transcript": " ".join(text.split()[:260])})
    with (OUT / "shorts.jsonl").open("w", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r, ensure_ascii=False) + "\n")
    print(f"{len(rows)} Shorts with speech -> {OUT / 'shorts.jsonl'}")


if __name__ == "__main__":
    sys.exit(main())
