"""Judge the clip model on the held-out clips: base model vs. a fine-tune, side by side.

    .venv/Scripts/python.exe -X utf8 tools/train_llm/evaluate.py base
    .venv/Scripts/python.exe -X utf8 tools/train_llm/evaluate.py lora data/train_llm/clip-lora.gguf

Runs the app's own path (clipcopy.prompt -> llm.chat_json -> clipcopy.check), so it measures what users get.
Scores, per held-out clip, against the teacher's answer and against how the Short really did:
  json_ok      the answer parsed
  event_kept   an event survived the checks           title_kept   the model's own title survived the checks
  title_f1     word overlap of the kept title with the teacher's title (0 when dropped)
  line_hit     picked the same quotable line as the teacher        mood_hit   same mood
  interest_rho rank correlation of the model's interest with the Short's real views/channel-median
  s_per_clip   seconds per clip
Writes data/train_llm/eval_<tag>.json with every answer, for reading by eye.
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))
DATA = ROOT / "data" / "train_llm"


def f1(a: str, b: str) -> float:
    wa, wb = set(re.findall(r"\w+", a.lower())), set(re.findall(r"\w+", b.lower()))
    if not wa or not wb:
        return 0.0
    hit = len(wa & wb)
    if not hit:
        return 0.0
    p, r = hit / len(wa), hit / len(wb)
    return 2 * p * r / (p + r)


def spearman(x: list[float], y: list[float]) -> float:
    def ranks(v):
        order = sorted(range(len(v)), key=lambda i: v[i])
        r = [0.0] * len(v)
        i = 0
        while i < len(order):
            j = i
            while j + 1 < len(order) and v[order[j + 1]] == v[order[i]]:
                j += 1
            for k in range(i, j + 1):
                r[order[k]] = (i + j) / 2
            i = j + 1
        return r
    rx, ry = ranks(x), ranks(y)
    n = len(x)
    mx, my = sum(rx) / n, sum(ry) / n
    cov = sum((a - mx) * (b - my) for a, b in zip(rx, ry))
    sx = sum((a - mx) ** 2 for a in rx) ** 0.5
    sy = sum((b - my) ** 2 for b in ry) ** 0.5
    return cov / (sx * sy) if sx and sy else 0.0


def main() -> None:
    tag = sys.argv[1] if len(sys.argv) > 1 else "base"
    os.environ["FLICKCUT_LLM_LORA"] = sys.argv[2] if len(sys.argv) > 2 else "0"
    import clipcopy
    import llm
    from train import examples
    test = examples("test")
    s = {r["id"]: r for r in map(json.loads, (DATA / "shorts.jsonl").read_text(encoding="utf-8").splitlines())}
    rows, t0 = [], time.time()
    for ex in test:
        p = clipcopy.prompt(s[ex["id"]]["transcript"], name=ex["name"])
        raw = llm.chat_json(p["system"], p["user"], p["schema"], temperature=0.3, max_tokens=250)
        u = clipcopy.check(raw or {}, p, name=ex["name"])
        t = ex["answer"]
        rows.append({"id": ex["id"], "ratio": ex["ratio"], "json_ok": bool(raw), "raw": raw, "checked": u,
                     "teacher": t, "titles": clipcopy.titles(u, ex["name"])})
    secs = (time.time() - t0) / max(1, len(test))
    llm.stop()
    n = max(1, len(rows))
    res = {
        "tag": tag, "n": len(rows),
        "json_ok": sum(r["json_ok"] for r in rows) / n,
        "event_kept": sum(bool(r["checked"]["event"]) for r in rows) / n,
        "title_kept": sum(bool(r["checked"]["title"]) for r in rows) / n,
        "title_f1": sum(f1(r["checked"]["title"], r["teacher"]["title"]) for r in rows) / n,
        "line_hit": sum(r["checked"]["best_line_no"] == r["teacher"]["best_line"] for r in rows) / n,
        "mood_hit": sum(r["checked"]["mood"] == r["teacher"]["mood"] for r in rows) / n,
        "interest_rho": spearman([r["checked"]["interest"] for r in rows], [r["ratio"] for r in rows]),
        "s_per_clip": round(secs, 2),
    }
    (DATA / f"eval_{tag}.json").write_text(json.dumps({"summary": res, "rows": rows}, ensure_ascii=False, indent=1),
                                           encoding="utf-8")
    print(json.dumps(res, indent=1))


if __name__ == "__main__":
    main()
