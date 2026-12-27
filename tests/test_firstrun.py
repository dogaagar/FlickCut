"""Tests for first-run model readiness and ONNX vision pre-fetch (firstrun.py)."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
import _isolate  # noqa: E402

home = _isolate.temp_home(prefix="fc_fr_")
# Replace the shared models junction with a local empty folder so we test missing-model state cleanly
models_link = home / "models"
if models_link.exists():
    _isolate._unlink_dir(models_link)
models_link.mkdir(parents=True, exist_ok=True)

import facecam  # noqa: E402
import firstrun  # noqa: E402


def main() -> None:
    st = firstrun.status()
    ids = [i["id"] for i in st["items"]]
    for req in ("speech", "speech_fast", "reactions", "font", "faces", "vision"):
        assert req in ids, ids
    vision_item = next(i for i in st["items"] if i["id"] == "vision")
    assert vision_item["ready"] is False and vision_item["have"] == 0, vision_item

    facecam.MODELS_DIR.mkdir(parents=True, exist_ok=True)
    for key in firstrun._VISION_MODELS:
        fname, _, min_size = facecam._MODEL_SPECS[key]
        (facecam.MODELS_DIR / fname).write_bytes(b"x" * min_size)

    firstrun._ready_cache.clear()
    st2 = firstrun.status()
    v2 = next(i for i in st2["items"] if i["id"] == "vision")
    assert v2["ready"] is True and v2["have"] == v2["size"], v2
    print("ALL FIRSTRUN TESTS OK")


if __name__ == "__main__":
    main()
