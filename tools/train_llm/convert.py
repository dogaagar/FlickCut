"""Turn the trained LoRA (data/train_llm/adapter) into a small GGUF file that the app's llama-server loads with --lora.

    .venv-train/Scripts/python.exe -X utf8 tools/train_llm/convert.py [--install]

Uses llama.cpp's own converter from the same release the app ships (b12957), unpacked under
data/train_llm/llama_src/. Writes data/train_llm/clip-lora.gguf; --install also copies it next to the model
(models/llm/qwen35-2b/clip-lora.gguf), which is where llm.py looks for it.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DATA = ROOT / "data" / "train_llm"
SRC = DATA / "llama_src" / "llama.cpp-b12957"
OUT = DATA / "clip-lora.gguf"


def base_dir() -> Path:
    from huggingface_hub import try_to_load_from_cache
    return Path(try_to_load_from_cache("Qwen/Qwen3.5-2B", "config.json")).parent


def main() -> int:
    env = dict(os.environ, PYTHONPATH=str(SRC / "gguf-py") + os.pathsep + str(SRC), HF_HUB_OFFLINE="1")
    cmd = [sys.executable, str(SRC / "convert_lora_to_gguf.py"), "--base", str(base_dir()), "--outtype", "f16",
           "--outfile", str(OUT), str(DATA / "adapter")]
    r = subprocess.run(cmd, env=env, cwd=str(SRC))
    if r.returncode != 0 or not OUT.is_file():
        print("conversion failed")
        return 1
    print(f"{OUT} ({OUT.stat().st_size / 1e6:.1f} MB)")
    if "--install" in sys.argv:
        dst = ROOT / "models" / "llm" / "qwen35-2b" / "clip-lora.gguf"
        shutil.copy2(OUT, dst)
        print("installed", dst)
    return 0


if __name__ == "__main__":
    sys.exit(main())
