"""Fine-tune the small clip model (Qwen3.5-2B) with LoRA on teacher-labelled clips.

    .venv-train/Scripts/python.exe -X utf8 tools/train_llm/train.py [--epochs 3] [--rank 16]

Input:  data/train_llm/shorts.jsonl  (make_inputs.py)  + data/train_llm/labels.jsonl  (teacher answers)
Output: data/train_llm/adapter/       (PEFT LoRA; convert with convert.py to a small GGUF that llama-server loads
                                        next to the unchanged base model with --lora)

The model sees exactly what the app sends it (clipcopy.prompt), and learns to answer with the teacher's JSON.
Loss is on the answer only. Items whose id ends in a held-out hash bucket are kept for evaluate.py.
Runs on a 6 GB laptop GPU: the base model is loaded in 4-bit (QLoRA), sequences are short.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
DATA = ROOT / "data" / "train_llm"
BASE = "Qwen/Qwen3.5-2B"
END = "<|im_end|>\n"                                 # how the chat template closes a turn
os.environ.setdefault("HF_HUB_OFFLINE", "1")            # the base model is downloaded once, then used offline


def held_out(vid: str) -> bool:
    """A fixed ~20% of items never used for training (the same split every run)."""
    return int(hashlib.sha1(vid.encode()).hexdigest(), 16) % 5 == 0


def interest_from(ratio_pct: float, teacher: int) -> int:
    """Teacher's 0-10 judgment, pulled toward how the Short really did on its own channel (percentile 0-1)."""
    return max(0, min(10, round(0.5 * teacher + 0.5 * ratio_pct * 10)))


def examples(split: str = "train") -> list[dict]:
    """[{id, name, system, user, answer(dict)}] for train or held-out ("test")."""
    import clipcopy
    shorts = {r["id"]: r for r in map(json.loads, (DATA / "shorts.jsonl").read_text(encoding="utf-8").splitlines())}
    ratios = sorted(r["ratio"] for r in shorts.values())
    out = []
    for line in (DATA / "labels.jsonl").read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        lab = json.loads(line)
        s = shorts.get(lab["id"])
        if not s or held_out(lab["id"]) != (split == "test"):
            continue
        name = lab.get("name") or None
        p = clipcopy.prompt(s["transcript"], name=name)
        a = dict(lab["answer"])
        pct = sum(x <= s["ratio"] for x in ratios) / len(ratios)
        a["interest"] = interest_from(pct, int(a.get("interest", 5)))
        if not p["lines"]:
            a["best_line"] = 0
        a["topic"] = a.get("topic") if a.get("topic") in p["topics"] else ""
        order = ["event", "mood", "best_line", "topic", "label", "title", "standalone", "interest"]
        out.append({"id": lab["id"], "name": name, "system": p["system"], "user": p["user"], "ratio": s["ratio"],
                    "answer": {k: a.get(k, "" if k not in ("best_line", "standalone", "interest") else 0)
                               for k in order}})
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--epochs", type=float, default=3)
    ap.add_argument("--rank", type=int, default=16)
    ap.add_argument("--lr", type=float, default=2e-4)
    args = ap.parse_args()

    import torch
    from peft import LoraConfig, get_peft_model, prepare_model_for_kbit_training
    from transformers import AutoModelForCausalLM, AutoTokenizer, BitsAndBytesConfig

    train = examples("train")
    print(f"{len(train)} training examples, {len(examples('test'))} held out")
    tok = AutoTokenizer.from_pretrained(BASE)
    model = AutoModelForCausalLM.from_pretrained(
        BASE, quantization_config=BitsAndBytesConfig(load_in_4bit=True, bnb_4bit_quant_type="nf4",
                                                     bnb_4bit_compute_dtype=torch.bfloat16,
                                                     bnb_4bit_use_double_quant=True),
        dtype=torch.bfloat16, device_map={"": 0}, use_kernels=False)
    model = prepare_model_for_kbit_training(model, use_gradient_checkpointing=True)
    lora = LoraConfig(r=args.rank, lora_alpha=args.rank * 2, lora_dropout=0.05, task_type="CAUSAL_LM",
                      target_modules=r".*language_model.*\.(q_proj|k_proj|v_proj|o_proj|gate_proj|up_proj|down_proj)"
                      if any("language_model" in n for n, _ in model.named_modules())
                      else ["q_proj", "k_proj", "v_proj", "o_proj", "gate_proj", "up_proj", "down_proj"])
    model = get_peft_model(model, lora)
    model.print_trainable_parameters()

    def encode(ex):
        msgs = [{"role": "system", "content": ex["system"]}, {"role": "user", "content": ex["user"]}]
        head = tok.apply_chat_template(msgs, tokenize=False, add_generation_prompt=True, enable_thinking=False)
        body = json.dumps(ex["answer"], ensure_ascii=False) + END
        h = tok(head, add_special_tokens=False)["input_ids"]
        b = tok(body, add_special_tokens=False)["input_ids"]
        return h + b, [-100] * len(h) + b

    data = [encode(e) for e in train]
    print("longest example:", max(len(x) for x, _ in data), "tokens")
    opt = torch.optim.AdamW([p for p in model.parameters() if p.requires_grad], lr=args.lr, weight_decay=0.0)
    steps = int(len(data) * args.epochs)
    accum = 4
    updates = max(1, steps // accum)
    sched = torch.optim.lr_scheduler.LambdaLR(opt, lambda i: min(1.0, (i + 1) / 5) * max(0.05, 1 - i / updates))
    model.train()
    g = torch.Generator().manual_seed(7)
    step, running = 0, 0.0
    while step < steps:
        for i in torch.randperm(len(data), generator=g).tolist():
            if step >= steps:
                break
            ids, labels = data[i]
            ids_t = torch.tensor([ids], device=model.device)
            lab_t = torch.tensor([labels], device=model.device)
            loss = model(input_ids=ids_t, labels=lab_t).loss / accum
            loss.backward()
            running += loss.item() * accum
            step += 1
            if step % accum == 0:
                torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
                opt.step()
                sched.step()
                opt.zero_grad()
            if step % 20 == 0:
                print(f"step {step}/{steps}  loss {running / 20:.3f}", flush=True)
                running = 0.0
    model.save_pretrained(DATA / "adapter")
    print("saved", DATA / "adapter")


if __name__ == "__main__":
    main()
