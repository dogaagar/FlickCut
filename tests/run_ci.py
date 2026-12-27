"""Offline CI test runner: runs every tests/test_*.py script (all fast, offline, no testdata/ or 2 GB models).

Moment quality and consistency are judged by the owner, not by automated suites, so nothing here is skipped.
"""
from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent


def main() -> int:
    files = sorted(TESTS_DIR.glob("test_*.py"))
    failed: list[str] = []
    t_all = time.monotonic()
    for p in files:
        t0 = time.monotonic()
        r = subprocess.run([sys.executable, "-X", "utf8", str(p)], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=180)
        dt = time.monotonic() - t0
        ok = r.returncode == 0
        print(f"{'PASS' if ok else 'FAIL':4s} {p.name:30s} ({dt:5.1f}s)", flush=True)
        if not ok:
            failed.append(p.name)
            out = (r.stdout + "\n" + r.stderr).strip()
            print(out[-2000:], flush=True)
    print(f"\nRan {len(files)} offline test files in {time.monotonic() - t_all:.1f}s; failed={len(failed)}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
