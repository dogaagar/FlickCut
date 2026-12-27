# PyInstaller recipe for Flickcut (Windows, macOS, Linux).  Build with:  python packaging/build.py
#
# Output: dist/Flickcut/  (onedir)
#   Flickcut[.exe]            the app (also runs clipping jobs: `Flickcut --run-bot ...`)
#   _internal/static/         UI
#   _internal/bin/            ffmpeg, ffprobe, deno for this OS (fetched by build.py into packaging/bin/<os>/)
# User data never goes inside the bundle - see paths.py.
import os
import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_dynamic_libs, collect_submodules

ROOT = Path(SPECPATH).resolve().parent
OS_KEY = "windows" if sys.platform.startswith("win") else ("macos" if sys.platform == "darwin" else "linux")
BIN_SRC = ROOT / "packaging" / "bin" / OS_KEY

datas = [(str(ROOT / "static"), "static")]
datas.append((str(ROOT / "assets" / "whisper"), "assets/whisper"))   # small speech-model files (huggingface.co drops them)
if (ROOT / "assets" / "llm").is_dir():          # Flickcut's own small fine-tune of the clip model (clip-lora.gguf)
    datas.append((str(ROOT / "assets" / "llm"), "assets/llm"))
for pkg in ("faster_whisper", "yt_dlp_ejs", "webview", "opencc", "certifi"):
    datas += collect_data_files(pkg)

binaries = []
for pkg in ("ctranslate2", "onnxruntime", "cv2", "av"):
    binaries += collect_dynamic_libs(pkg)
if BIN_SRC.is_dir():
    for f in BIN_SRC.iterdir():
        if f.is_file():
            binaries.append((str(f), "bin"))

EXCLUDE_MODULES = frozenset({"launcher", "_version", "conftest"})
EXCLUDE_PREFIXES = ("test_", "check_", "setup_")
RUNTIME_MODULES = sorted(
    p.stem
    for p in ROOT.glob("*.py")
    if p.is_file()
    and p.stem.isidentifier()
    and p.stem not in EXCLUDE_MODULES
    and not p.stem.startswith(EXCLUDE_PREFIXES)
)

hiddenimports = list(RUNTIME_MODULES) + (["_version"] if (ROOT / "_version.py").is_file() else []) + [
    "waitress", "flask", "pytchat", "PIL.Image", "numpy", "opencc",
]
hiddenimports += collect_submodules("yt_dlp.extractor") + collect_submodules("webview.platforms")
if OS_KEY == "windows":
    hiddenimports += ["winotify", "pystray._win32"]
elif OS_KEY == "macos":
    hiddenimports += ["pystray._darwin"]
else:
    hiddenimports += ["pystray._xorg", "pystray._appindicator", "pystray._gtk"]

icon = str(ROOT / "static" / ("icon.ico" if OS_KEY == "windows" else "icon.png"))

a = Analysis(
    [str(ROOT / "launcher.py")],
    pathex=[str(ROOT)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    excludes=["tkinter", "matplotlib", "torch", "tensorflow", "pytest", "IPython", "moviepy"],
    noarchive=False,
    # yt-dlp ships as plain files so a newer, verified copy in the data folder can take precedence (updater.py)
    module_collection_mode={"yt_dlp": "py", "yt_dlp_ejs": "py"},
)
# Release builds: Flickcut's own modules were compiled to native code by build.py (Nuitka). Ship those instead of
# their Python bytecode. Analysis above still read the .py sources, so their third-party imports are bundled.
COMPILED = os.environ.get("FLICKCUT_COMPILED_DIR", "").strip()
if COMPILED:
    allowed = set(RUNTIME_MODULES)
    compiled = {}
    for f in Path(COMPILED).iterdir():
        if f.is_file() and f.suffix in (".pyd", ".so"):
            stem = f.name.split(".", 1)[0]
            if stem in allowed:
                compiled[stem] = f
    a.pure = [e for e in a.pure if e[0] not in compiled]
    a.binaries += [(f.name, str(f), "EXTENSION") for f in compiled.values()]
    print(f"[spec] using native modules: {sorted(compiled)}")

pyz = PYZ(a.pure)
exe = EXE(
    pyz, a.scripts, [],
    exclude_binaries=True,
    name="Flickcut",
    console=False,                 # no terminal window; logs go to the data folder
    icon=icon,
    upx=False,
)
coll = COLLECT(exe, a.binaries, a.datas, name="Flickcut", upx=False)

if OS_KEY == "macos":
    app = BUNDLE(
        coll,
        name="Flickcut.app",
        icon=icon,
        bundle_identifier="app.flickcut.desktop",
        info_plist={
            "CFBundleShortVersionString": os.environ.get("FLICKCUT_VERSION", "0.1.0").strip().lstrip("vV") or "0.1.0",
            "NSHighResolutionCapable": True,
            "LSMinimumSystemVersion": "12.0",
        },
    )
