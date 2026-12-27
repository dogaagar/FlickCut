"""
autostart.py - "Start Flickcut when I sign in" on Windows, macOS and Linux (stdlib only).

Flickcut is a background app (live clipping, followed channels): starting it with the computer means streams are
clipped even when the user forgets to open it. It starts quietly in the tray (--no-window).

    Windows  HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run  value "Flickcut"   (the installer's
             "Start Flickcut when I sign in" option writes the same value, and the uninstaller removes it)
    macOS    ~/Library/LaunchAgents/app.flickcut.desktop.plist   (RunAtLoad)
    linux    $XDG_CONFIG_HOME/autostart/flickcut.desktop          (freedesktop autostart)
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import paths

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
VALUE = "Flickcut"
MAC_LABEL = "app.flickcut.desktop"


def launch_command() -> list[str]:
    """How the OS should start Flickcut: quietly, tray only."""
    if paths.FROZEN:
        exe = os.environ.get("APPIMAGE") or sys.executable          # Linux AppImage: the .AppImage file itself
        return [exe, "--no-window"]
    py = Path(sys.executable)
    if os.name == "nt" and py.name.lower() == "python.exe" and (py.parent / "pythonw.exe").exists():
        py = py.parent / "pythonw.exe"                                # no console window at sign-in
    return [str(py), str(paths.SOURCE_DIR / "app.py"), "--no-window"]


def _quote(cmd: list[str]) -> str:
    return " ".join(f'"{c}"' if (" " in c or not c) else c for c in cmd)


def _mac_plist() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{MAC_LABEL}.plist"


def _linux_desktop() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "autostart" / "flickcut.desktop"


def supported() -> bool:
    return sys.platform.startswith(("win", "darwin", "linux"))


def is_enabled() -> bool:
    try:
        if sys.platform.startswith("win"):
            import winreg

            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
                val, _ = winreg.QueryValueEx(k, VALUE)
                return bool(str(val).strip())
        if sys.platform == "darwin":
            return _mac_plist().exists()
        return _linux_desktop().exists()
    except OSError:
        return False


def enable() -> None:
    cmd = launch_command()
    if sys.platform.startswith("win"):
        import winreg

        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            winreg.SetValueEx(k, VALUE, 0, winreg.REG_SZ, _quote(cmd))
    elif sys.platform == "darwin":
        import plistlib

        _mac_plist().parent.mkdir(parents=True, exist_ok=True)
        _mac_plist().write_bytes(plistlib.dumps({"Label": MAC_LABEL, "ProgramArguments": cmd, "RunAtLoad": True}))
    else:
        d = _linux_desktop()
        d.parent.mkdir(parents=True, exist_ok=True)
        d.write_text("[Desktop Entry]\nType=Application\nName=Flickcut\nComment=Clips your followed streams\n"
                     f"Exec={_quote(cmd)}\nIcon=flickcut\nX-GNOME-Autostart-enabled=true\nTerminal=false\n",
                     encoding="utf-8")


def disable() -> None:
    try:
        if sys.platform.startswith("win"):
            import winreg

            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
                winreg.DeleteValue(k, VALUE)
        elif sys.platform == "darwin":
            _mac_plist().unlink(missing_ok=True)
        else:
            _linux_desktop().unlink(missing_ok=True)
    except FileNotFoundError:
        pass


def set_enabled(on: bool) -> bool:
    (enable if on else disable)()
    return is_enabled()
