"""
packaging/build.py - build Flickcut for the current OS.

    python packaging/build.py                    tools + app + installer
    python packaging/build.py --tools-from-path  use ffmpeg/ffprobe/deno already installed on this machine
    python packaging/build.py --no-installer     stop after dist/Flickcut (fast local testing)
    python packaging/build.py --no-compile       skip compiling Flickcut's code to machine code (testing only)
    python packaging/build.py --msix             Microsoft Store package instead of the installer (Windows)
    python packaging/build.py --msix --reuse-app repackage the app already in dist/Flickcut

Flickcut's own modules are compiled to native code with Nuitka first (needs a C compiler: MinGW is downloaded
automatically on Windows; Xcode command line tools on macOS; gcc on Linux), then PyInstaller packages everything.

Output (in dist/):
    Windows  Flickcut-<version>-windows-x64-setup.exe     (Inno Setup; needs ISCC.exe)
    Store    Flickcut-<version>-windows-x64.msix          (Windows SDK; unsigned: Microsoft signs it after upload)
    macOS    Flickcut-<version>-macos-<arch>.dmg          (hdiutil)
    Linux    Flickcut-<version>-linux-x86_64.AppImage     (appimagetool, downloaded on first use)

Licensing note: the ffmpeg builds fetched here are GPL builds (they include libx264, which render.py uses).
They are shipped as separate programs that Flickcut runs, not linked into it; the installer carries ffmpeg's
licence and a link to its source code (static/legal/third-party-notices.txt, also shown in the app), as the GPL requires.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PKG = ROOT / "packaging"
DIST = ROOT / "dist"
VERSION = os.environ.get("FLICKCUT_VERSION", "0.1.0").strip().lstrip("vV") or "0.1.0"

OS_KEY = "windows" if sys.platform.startswith("win") else ("macos" if sys.platform == "darwin" else "linux")
ARCH = "arm64" if platform.machine().lower() in ("arm64", "aarch64") else "x64"
EXE = ".exe" if OS_KEY == "windows" else ""
BIN = PKG / "bin" / OS_KEY

# Pinned release URLs and SHA-256 digests for bundled tools (never trust floating "latest" tags without verification).
TOOLS = {
    ("windows", "x64"): {
        "ffmpeg": [
            (
                "https://github.com/FFmpeg-Builds/FFmpeg-Builds/releases/download/autobuild-2026-11-30-12-45/ffmpeg-N-129410-g7deb6639f9-win64-gpl.zip",
                "18fbb8bf7aea6afd9defd850778e71f5944131b7cab49f5e32931fe8826a3822",
            ),
            (
                "https://www.gyan.dev/ffmpeg/builds/packages/ffmpeg-9.1-essentials_build.zip",
                "b9bbbb3acece000cbeec994f856649354e52c773807841e78908374b24d658fd",
            ),
        ],
        "deno": [
            (
                "https://github.com/denoland/deno/releases/download/v2.9.8/deno-x86_64-pc-windows-msvc.zip",
                "cba84b26e0df5ae7f74fc66b86a95b866872a86292ebd84fa1e959927edd93bf",
            ),
        ],
    },
    ("linux", "x64"): {
        "ffmpeg": [
            (
                "https://github.com/FFmpeg-Builds/FFmpeg-Builds/releases/download/autobuild-2026-11-30-12-45/ffmpeg-N-129410-g7deb6639f9-linux64-gpl.tar.xz",
                "d6f0959892078e58b7e1c7f90c00a8385c69bbcbfbce7a26f53892523ab972d7",
            ),
        ],
        "deno": [
            (
                "https://github.com/denoland/deno/releases/download/v2.9.8/deno-x86_64-unknown-linux-gnu.zip",
                "e890975bc2549807bbcc0b584ffafda72cc7c93349dd99c80483dd784f6c4609",
            ),
        ],
    },
    ("macos", "arm64"): {
        "ffmpeg": [
            (
                "https://ffmpeg.martin-riedl.de/download/macos/arm64/1795207104_9.1/ffmpeg.zip",
                "1f66e9a690a7f1c9e60b012379f8869c11818d1797f45b21dbb2f2564ba61ae1",
            ),
        ],
        "ffprobe": [
            (
                "https://ffmpeg.martin-riedl.de/download/macos/arm64/1795207104_9.1/ffprobe.zip",
                "6ef2df5f575042923a28537ab37adf936f28bf3e7b85de23a1447ed447ec1dbd",
            ),
        ],
        "deno": [
            (
                "https://github.com/denoland/deno/releases/download/v2.9.8/deno-aarch64-apple-darwin.zip",
                "9f0bf660393da2eaff044cdc7444cb08c73f235849b61d224d825a194ce7c98e",
            ),
        ],
    },
    ("macos", "x64"): {
        "ffmpeg": [
            (
                "https://ffmpeg.martin-riedl.de/download/macos/amd64/1795212433_9.1/ffmpeg.zip",
                "35b3d82cccc2c1d644d49d15f5e57eb913a08ef68f798042c90eecec62c51f1e",
            ),
        ],
        "ffprobe": [
            (
                "https://ffmpeg.martin-riedl.de/download/macos/amd64/1795212433_9.1/ffprobe.zip",
                "41ca7b7cba7992e33f1da3f1bf54db8ec103a4d387b1bfac3162062e8b1074ad",
            ),
        ],
        "deno": [
            (
                "https://github.com/denoland/deno/releases/download/v2.9.8/deno-x86_64-apple-darwin.zip",
                "4b2f5edd2639b7470f034238b321d7002d8dfb4726d8558f52c17afac370eb2c",
            ),
        ],
    },
}
APPIMAGETOOL = (
    "https://github.com/AppImage/appimagetool/releases/download/1.9.1/appimagetool-x86_64.AppImage",
    "ed4ce84f0d9caff66f50bcca6ff6f35aae54ce8135408b3fa33abfc3cb384eb0",
)
WANTED = [f"ffmpeg{EXE}", f"ffprobe{EXE}", f"deno{EXE}"]


def log(msg: str) -> None:
    print(f"[build] {msg}", flush=True)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(1 << 20)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _download(url: str, dest: Path, sha256: str | None = None, attempts: int = 4) -> Path:
    import time

    last = None
    tmp = dest.with_suffix(dest.suffix + ".part")
    for attempt in range(attempts):
        log(f"download {url}" + (f" (try {attempt + 1})" if attempt else ""))
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Flickcut-build"})
            h = hashlib.sha256() if sha256 else None
            with urllib.request.urlopen(req, timeout=600) as r, open(tmp, "wb") as fh:
                while True:
                    chunk = r.read(1 << 20)
                    if not chunk:
                        break
                    fh.write(chunk)
                    if h is not None:
                        h.update(chunk)
            if h is not None:
                got = h.hexdigest()
                if got.lower() != sha256.lower():
                    tmp.unlink(missing_ok=True)
                    raise ValueError(f"checksum mismatch for {url}: expected {sha256}, got {got}")
            tmp.replace(dest)
            return dest
        except ValueError:
            raise
        except Exception as e:
            tmp.unlink(missing_ok=True)
            last = e
            log(f"  failed: {e}")
            time.sleep(20 * (attempt + 1))
    raise RuntimeError(f"could not download {url}: {last}")


def _download_any(sources, dest: Path) -> Path:
    """Try each (url, sha256) source in turn (each with retries)."""
    if isinstance(sources, str):
        items = [(sources, None)]
    elif isinstance(sources, tuple) and len(sources) == 2 and isinstance(sources[0], str):
        items = [sources]
    else:
        items = [(s, None) if isinstance(s, str) else s for s in sources]
    for i, (url, sha256) in enumerate(items):
        try:
            return _download(url, dest, sha256=sha256, attempts=4 if i == len(items) - 1 else 2)
        except (RuntimeError, ValueError) as e:
            log(f"  giving up on this source: {e}")
    raise SystemExit(f"no source worked for {dest.name}")


def _extract_wanted(archive: Path, out: Path) -> None:
    """Pull just ffmpeg/ffprobe/deno executables out of a zip or tar.xz, wherever they sit inside."""
    names = set(WANTED)
    if archive.suffix == ".zip":
        with zipfile.ZipFile(archive) as z:
            for info in z.infolist():
                base = Path(info.filename).name
                if base in names and not info.is_dir():
                    (out / base).write_bytes(z.read(info))
    else:
        with tarfile.open(archive) as t:
            for m in t.getmembers():
                base = Path(m.name).name
                if base in names and m.isfile():
                    (out / base).write_bytes(t.extractfile(m).read())


def fetch_tools(from_path: bool) -> None:
    BIN.mkdir(parents=True, exist_ok=True)
    if all((BIN / n).exists() for n in WANTED):
        log(f"tools already in {BIN}")
        return
    if from_path:
        for n in WANTED:
            src = shutil.which(n)
            if not src:
                raise SystemExit(f"{n} not found on PATH (install it, or run without --tools-from-path)")
            shutil.copy2(src, BIN / n)
            log(f"copied {src}")
    else:
        urls = TOOLS.get((OS_KEY, ARCH))
        if not urls:
            raise SystemExit(f"no tool downloads defined for {OS_KEY}/{ARCH}")
        tmp = PKG / "bin" / "_downloads"
        tmp.mkdir(parents=True, exist_ok=True)
        for key, src in urls.items():
            items = [src] if (isinstance(src, tuple) and len(src) == 2 and isinstance(src[0], str)) else list(src)
            for item in items:
                url = item[0] if isinstance(item, tuple) else item
                suffix = ".tar.xz" if url.endswith(".tar.xz") else ".zip"
                try:
                    _extract_wanted(_download_any([item], tmp / f"{key}{suffix}"), BIN)
                    break
                except SystemExit as e:
                    log(f"{key}: {e} - trying the next source")
            else:
                raise SystemExit(f"could not fetch {key} from any source")
        shutil.rmtree(tmp, ignore_errors=True)
    for n in WANTED:
        p = BIN / n
        if not p.exists():
            raise SystemExit(f"missing {p} after fetching tools")
        p.chmod(p.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    log(f"tools ready in {BIN}")


def write_version() -> None:
    """Stamp the version into the bundle (the updater compares it with releases)."""
    (ROOT / "_version.py").write_text(f'VERSION = "{VERSION}"\n', encoding="utf-8")


# Flickcut's own code. These are compiled to native machine code with Nuitka so the installed app doesn't contain
# readable Python (PyInstaller alone ships bytecode that decompiles easily). launcher.py stays a tiny plain script.
EXCLUDE_MODULES = frozenset({"launcher", "_version", "conftest"})
EXCLUDE_PREFIXES = ("test_", "check_", "setup_")


def discover_runtime_modules(root: Path = ROOT) -> list[str]:
    """Return importable Flickcut runtime module stems from `root`, ignoring non-module scripts and test helpers."""
    return sorted(
        p.stem
        for p in root.glob("*.py")
        if p.is_file()
        and p.stem.isidentifier()
        and p.stem not in EXCLUDE_MODULES
        and not p.stem.startswith(EXCLUDE_PREFIXES)
    )


OWN_MODULES = discover_runtime_modules()
COMPILED = ROOT / "build" / "compiled"


def compile_own_modules() -> Path:
    from concurrent.futures import ThreadPoolExecutor

    own_modules = discover_runtime_modules(ROOT)
    shutil.rmtree(COMPILED, ignore_errors=True)
    COMPILED.mkdir(parents=True)
    jobs = max(1, (os.cpu_count() or 2) // 4)
    nuitka_jobs = max(1, (os.cpu_count() or 2) // jobs)
    base = [sys.executable, "-m", "nuitka", "--module", "--nofollow-imports", "--no-pyi-file", "--remove-output",
            "--python-flag=no_docstrings", "--assume-yes-for-downloads", f"--jobs={nuitka_jobs}",
            f"--output-dir={COMPILED}"]
    if OS_KEY == "windows":
        base.append("--mingw64")         # same compiler locally and in CI; Nuitka downloads it on first use

    def one(mod: str) -> None:
        r = subprocess.run(base + [str(ROOT / f"{mod}.py")], cwd=ROOT, capture_output=True, text=True)
        if r.returncode != 0:
            raise SystemExit(f"Nuitka failed for {mod}:\n{(r.stdout + r.stderr)[-3000:]}")
        log(f"compiled {mod}")

    log(f"Nuitka: compiling {len(own_modules)} modules ({jobs} workers x {nuitka_jobs} gcc jobs)")
    # biggest first so the long ones overlap; compile smallest first synchronously to pre-warm MinGW/Nuitka cache
    order = sorted(own_modules, key=lambda m: -(ROOT / f"{m}.py").stat().st_size)
    if order:
        one(order[-1])
        rest = order[:-1]
    else:
        rest = []
    if rest:
        with ThreadPoolExecutor(jobs) as ex:
            list(ex.map(one, rest))
    built = {p.name.split(".", 1)[0] for p in COMPILED.iterdir() if p.is_file() and p.suffix in (".pyd", ".so")}
    missing = set(own_modules) - built
    if missing:
        raise SystemExit(f"Nuitka produced no module for: {sorted(missing)}")
    return COMPILED


def build_app(compile_code: bool = True) -> Path:
    version_file = ROOT / "_version.py"
    had_version = version_file.exists()
    write_version()
    try:
        env = dict(os.environ)
        if compile_code:
            env["FLICKCUT_COMPILED_DIR"] = str(compile_own_modules())
        else:
            env.pop("FLICKCUT_COMPILED_DIR", None)
            log("WARNING: --no-compile: the app will contain readable Python bytecode (testing only)")
        log("PyInstaller")
        subprocess.run([sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--distpath", str(DIST),
                        "--workpath", str(ROOT / "build"), str(PKG / "flickcut.spec")], check=True, cwd=ROOT, env=env)
        out = DIST / ("Flickcut.app" if OS_KEY == "macos" else "Flickcut")
        if not out.exists():
            raise SystemExit(f"PyInstaller produced no {out}")
        log(f"app built: {out}")
        return out
    finally:
        if not had_version:
            version_file.unlink(missing_ok=True)


def installer_windows() -> Path:
    iscc = shutil.which("ISCC") or next((str(p) for p in (
        Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Inno Setup 6" / "ISCC.exe",
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Inno Setup 6" / "ISCC.exe",
        Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Inno Setup 6" / "ISCC.exe") if p.exists()), None)
    if not iscc:
        raise SystemExit("Inno Setup not found (winget install JRSoftware.InnoSetup)")
    subprocess.run([iscc, f"/DAppVersion={VERSION}", f"/DSourceDir={DIST / 'Flickcut'}", f"/DOutDir={DIST}",
                    str(PKG / "windows" / "flickcut.iss")], check=True)
    out = DIST / f"Flickcut-{VERSION}-windows-x64-setup.exe"
    log(f"installer: {out}")
    return out


# Identity of the Store package. The real values come from Partner Center (Product identity); these only suit local tests.
MSIX_NAME = os.environ.get("FLICKCUT_MSIX_NAME", "Flickcut.Test").strip()
MSIX_PUBLISHER = os.environ.get("FLICKCUT_MSIX_PUBLISHER", "CN=Flickcut Test").strip()
MSIX_PUBLISHER_DISPLAY = os.environ.get("FLICKCUT_MSIX_PUBLISHER_DISPLAY", "Flickcut").strip()


def msix_version(version: str) -> str:
    """'1.2.3' -> '1.2.3.0'. The Store refuses a first number of 0 and keeps the fourth for itself."""
    parts = version.split(".")
    if len(parts) != 3 or not all(p.isdigit() and int(p) <= 65535 for p in parts) or int(parts[0]) < 1:
        raise SystemExit(f"FLICKCUT_VERSION must look like 1.2.3 (1.0.0 or higher) for a Store package, not {version!r}")
    return ".".join(str(int(p)) for p in parts) + ".0"


def msix_manifest(version: str) -> str:
    from xml.sax.saxutils import escape

    text = (PKG / "msix" / "AppxManifest.xml").read_text(encoding="utf-8")
    for key, value in {"NAME": MSIX_NAME, "PUBLISHER": MSIX_PUBLISHER, "PUBLISHER_DISPLAY": MSIX_PUBLISHER_DISPLAY,
                       "VERSION": msix_version(version)}.items():
        text = text.replace("{{" + key + "}}", escape(value, {'"': "&quot;"}))
    return text


def _sdk_tool(name: str) -> str:
    root = Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Windows Kits" / "10" / "bin"
    found = sorted(root.glob(f"10.*/x64/{name}"), key=lambda p: [int(x) for x in p.parts[-3].split(".")])
    if not found:
        raise SystemExit(f"{name} not found (install the Windows SDK: winget install Microsoft.WindowsSDK.10.0.26100)")
    return str(found[-1])


def _msix_assets(out: Path) -> None:
    from PIL import Image

    out.mkdir(parents=True)
    icon = Image.open(ROOT / "static" / "icon.png").convert("RGBA")

    def save(name: str, canvas: int, size: int) -> None:
        im = Image.new("RGBA", (canvas, canvas), (0, 0, 0, 0))
        at = (canvas - size) // 2
        im.paste(icon.resize((size, size), Image.LANCZOS), (at, at))
        im.save(out / name)

    save("StoreLogo.png", 50, 50)
    save("StoreLogo.scale-200.png", 100, 100)
    save("Square150x150Logo.png", 150, 100)
    save("Square150x150Logo.scale-200.png", 300, 200)
    save("Square44x44Logo.png", 44, 44)
    save("Square44x44Logo.scale-200.png", 88, 88)
    for px in (16, 24, 32, 48, 256):                 # taskbar, Start list and search; "unplated" = no coloured tile behind
        save(f"Square44x44Logo.targetsize-{px}.png", px, px)
        save(f"Square44x44Logo.targetsize-{px}_altform-unplated.png", px, px)
        save(f"Square44x44Logo.targetsize-{px}_altform-lightunplated.png", px, px)


def package_msix(app: Path) -> Path:
    """dist/Flickcut -> an unsigned .msix (build/msix keeps the unpacked layout)."""
    manifest = msix_manifest(VERSION)                 # checks the version before any slow work
    makepri, makeappx = _sdk_tool("makepri.exe"), _sdk_tool("makeappx.exe")
    res = ROOT / "build" / "msix-resources"           # only the logos: makepri would otherwise index every app file
    stage = ROOT / "build" / "msix"
    for d in (res, stage):
        shutil.rmtree(d, ignore_errors=True)
    _msix_assets(res / "Assets")
    (res / "AppxManifest.xml").write_text(manifest, encoding="utf-8")
    shutil.copytree(app, stage)
    shutil.copy2(stage / "Flickcut.exe", stage / "FlickcutStartup.exe")      # launcher.is_startup_exe
    shutil.copytree(res / "Assets", stage / "Assets")
    shutil.copy2(res / "AppxManifest.xml", stage / "AppxManifest.xml")
    cfg = ROOT / "build" / "priconfig.xml"
    subprocess.run([makepri, "createconfig", "/cf", str(cfg), "/dq", "en-us", "/o"], check=True, stdout=subprocess.DEVNULL)
    # without this, makepri moves the sharper scale-200 logos to a second file that only app bundles load
    text = re.sub(r"<packaging>.*?</packaging>", "", cfg.read_text(encoding="utf-8-sig"), flags=re.S)
    cfg.write_text(text, encoding="utf-8")
    subprocess.run([makepri, "new", "/pr", str(res), "/cf", str(cfg), "/mn", str(res / "AppxManifest.xml"),
                    "/of", str(stage / "resources.pri"), "/o"], check=True, stdout=subprocess.DEVNULL)
    out = DIST / f"Flickcut-{VERSION}-windows-x64.msix"
    subprocess.run([makeappx, "pack", "/d", str(stage), "/p", str(out), "/o"], check=True, stdout=subprocess.DEVNULL)
    log(f"Store package: {out} ({out.stat().st_size / 1e6:.0f} MB), identity {MSIX_NAME}")
    return out


def installer_macos(app: Path) -> Path:
    out = DIST / f"Flickcut-{VERSION}-macos-{ARCH}.dmg"
    stage = ROOT / "build" / "dmg"
    shutil.rmtree(stage, ignore_errors=True)
    stage.mkdir(parents=True)
    shutil.copytree(app, stage / app.name, symlinks=True)
    os.symlink("/Applications", stage / "Applications")
    out.unlink(missing_ok=True)
    subprocess.run(["hdiutil", "create", "-volname", "Flickcut", "-srcfolder", str(stage), "-ov", "-format",
                    "UDZO", str(out)], check=True)
    log(f"installer: {out}")
    return out


def installer_linux(app_dir: Path) -> Path:
    appdir = ROOT / "build" / "Flickcut.AppDir"
    shutil.rmtree(appdir, ignore_errors=True)
    shutil.copytree(app_dir, appdir / "usr" / "lib" / "flickcut", symlinks=True)
    (appdir / "AppRun").write_text('#!/bin/sh\nHERE="$(dirname "$(readlink -f "$0")")"\n'
                                   'exec "$HERE/usr/lib/flickcut/Flickcut" "$@"\n')
    (appdir / "AppRun").chmod(0o755)
    shutil.copy2(ROOT / "static" / "icon.png", appdir / "flickcut.png")
    shutil.copy2(PKG / "linux" / "flickcut.desktop", appdir / "flickcut.desktop")
    tool = ROOT / "build" / "appimagetool"
    tool_url, tool_sha = APPIMAGETOOL
    if not tool.exists() or _sha256_file(tool).lower() != tool_sha.lower():
        _download(tool_url, tool, sha256=tool_sha)
        tool.chmod(0o755)
    out = DIST / f"Flickcut-{VERSION}-linux-x86_64.AppImage"
    env = dict(os.environ, ARCH="x86_64", APPIMAGE_EXTRACT_AND_RUN="1")
    subprocess.run([str(tool), str(appdir), str(out)], check=True, env=env)
    log(f"installer: {out}")
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tools-from-path", action="store_true")
    ap.add_argument("--no-installer", action="store_true")
    ap.add_argument("--no-compile", action="store_true", help="skip Nuitka (faster; NOT for releases)")
    ap.add_argument("--msix", action="store_true", help="Microsoft Store package instead of the installer")
    ap.add_argument("--reuse-app", action="store_true", help="with --msix: package dist/Flickcut as it is")
    a = ap.parse_args()
    if a.msix:
        if OS_KEY != "windows":
            raise SystemExit("--msix needs Windows")
        msix_version(VERSION)
    log(f"Flickcut {VERSION} for {OS_KEY}/{ARCH}")
    if a.msix and a.reuse_app:
        package_msix(DIST / "Flickcut")
        return
    fetch_tools(a.tools_from_path)
    app = build_app(compile_code=not a.no_compile)
    if a.no_installer:
        return
    if a.msix:
        package_msix(app)
        return
    if OS_KEY == "windows":
        installer_windows()
    elif OS_KEY == "macos":
        installer_macos(app)
    else:
        installer_linux(app)


if __name__ == "__main__":
    main()
