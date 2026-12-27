"""
tests/_isolate.py - run a test against a throwaway Flickcut data folder, never the real one.

    import _isolate; _isolate.temp_home()      # BEFORE importing app / bot / paths

The temp folder links (read-only use) to the real downloaded models and fonts so tests don't re-download 2 GB.
Everything a test writes (clips, state, settings, sounds) lands in the temp folder, which is removed on exit.
"""

from __future__ import annotations

import atexit
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SHARED = ("models", "fonts")          # big downloads: shared, only read by tests


def _link_dir(link: Path, target: Path) -> None:
    if os.name == "nt":                   # junction: no admin rights needed (symlinks need them on Windows)
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    else:
        link.symlink_to(target, target_is_directory=True)


def _unlink_dir(link: Path) -> None:
    """Remove only the link itself - never what it points to."""
    try:
        if os.name == "nt":
            os.rmdir(link)               # on a junction this removes the junction, not the target's files
        else:
            link.unlink()
    except OSError:
        pass


def temp_home(prefix: str = "af_test_") -> Path:
    if "paths" in sys.modules:
        raise RuntimeError("_isolate.temp_home() must run before Flickcut modules are imported")
    for old in Path(tempfile.gettempdir()).glob(prefix + "*"):   # empty folders Windows kept from earlier runs
        try:
            if old.is_dir() and not any(old.iterdir()):
                old.rmdir()
        except OSError:
            pass
    home = Path(tempfile.mkdtemp(prefix=prefix)).resolve()
    links = []
    for name in SHARED:
        src = ROOT / name
        if src.is_dir():
            _link_dir(home / name, src)
            links.append(home / name)

    def cleanup() -> None:
        import logging

        logging.shutdown()                           # release log files so the folder can be deleted (Windows)
        for link in links:
            _unlink_dir(link)
        if not any(l.exists() for l in links):      # links gone: safe to delete the rest
            shutil.rmtree(home, ignore_errors=True)

    atexit.register(cleanup)
    os.environ["FLICKCUT_HOME"] = str(home)
    os.environ.setdefault("FLICKCUT_LLM", "0")                       # titles stay deterministic: no local model
    return home
