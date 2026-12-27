"""Check teacher labels with the app's own checks: every field the teacher writes must survive clipcopy.check,
otherwise the model would learn answers the app throws away.

    .venv/Scripts/python.exe -X utf8 tools/train_llm/check_labels.py
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
DATA = ROOT / "data" / "train_llm"


def main() -> int:
    import clipcopy
    shorts = {r["id"]: r for r in map(json.loads, (DATA / "shorts.jsonl").read_text(encoding="utf-8").splitlines())}
    bad = n = 0
    for line in (DATA / "labels.jsonl").read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        lab = json.loads(line)
        n += 1
        s = shorts.get(lab["id"])
        if not s:
            print("?? no transcript", lab["id"])
            continue
        p = clipcopy.prompt(s["transcript"], name=lab.get("name") or None)
        a = lab["answer"]
        u = clipcopy.check(a, p, name=lab.get("name") or None)
        lost = [k for k in ("event", "label", "title") if a.get(k) and not u.get(k)]
        if a.get("best_line") and not u.get("best_line"):
            lost.append(f"best_line({a['best_line']}/{len(p['lines'])})")
        if a.get("topic") and a["topic"] not in p["topics"]:
            lost.append(f"topic({a['topic']} not in {p['topics']})")
        if lost:
            bad += 1
            print(lab["id"], "LOST:", ", ".join(lost), "|", {k: a.get(k) for k in ("event", "label", "title")})
    print(f"{n} labels, {bad} with dropped fields")
    return 0


if __name__ == "__main__":
    sys.exit(main())
