"""tests/test_packaging.py - verify packaging/build.py, packaging/flickcut.spec, and packaging/windows/flickcut.iss."""
from __future__ import annotations

import hashlib
import importlib.util
import io
import os
import py_compile
import re
import shutil
import sys
import tempfile
import types
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
PKG = ROOT / "packaging"
BUILD_PY = PKG / "build.py"
SPEC_FILE = PKG / "flickcut.spec"
ISS_FILE = PKG / "windows" / "flickcut.iss"


def _load_build_module():
    spec = importlib.util.spec_from_file_location("flickcut_packaging_build", BUILD_PY)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


def test_py_compile() -> None:
    py_compile.compile(str(BUILD_PY), doraise=True)
    py_compile.compile(str(SPEC_FILE), doraise=True)
    print("  ok  1. py_compile passes for packaging/build.py and packaging/flickcut.spec")


def test_module_discovery_and_spec_filtering() -> None:
    build = _load_build_module()

    # Check real workspace modules (excludes launcher, _version, conftest, test_*, check_*, setup_*)
    mods = build.discover_runtime_modules(ROOT)
    assert "app" in mods and "bot" in mods and "paths" in mods and "updater" in mods
    assert "launcher" not in mods and "_version" not in mods

    # Synthetic workspace with Phase 3 modules + invalid/stray files
    tmp = Path(tempfile.mkdtemp(prefix="fc_pkg_mods_"))
    try:
        for name in (
            "app.py", "bot.py", "studio_api.py", "live_recorder.py", "render_effects.py",
            "launcher.py", "_version.py", "conftest.py",
            "test_helper.py", "check_env.py", "setup_dev.py",
            "foo.bar.py", "bad-name.py",
        ):
            (tmp / name).write_text("x = 1\n", encoding="utf-8")
        (tmp / "packaging").mkdir()
        (tmp / "static").mkdir()
        (tmp / "assets" / "whisper").mkdir(parents=True)

        discovered = build.discover_runtime_modules(tmp)
        assert discovered == ["app", "bot", "live_recorder", "render_effects", "studio_api"], discovered

        # Execute flickcut.spec with stubbed PyInstaller symbols and a fake FLICKCUT_COMPILED_DIR
        compiled_dir = tmp / "compiled"
        compiled_dir.mkdir()
        ext = ".pyd" if sys.platform.startswith("win") else ".so"
        for stem in ("app", "studio_api", "foo.bar", "test_helper", "stray"):
            (compiled_dir / f"{stem}.cp312-win_amd64{ext}").write_bytes(b"fake")

        fake_hooks = types.ModuleType("PyInstaller.utils.hooks")
        fake_hooks.collect_data_files = lambda pkg: []
        fake_hooks.collect_dynamic_libs = lambda pkg: []
        fake_hooks.collect_submodules = lambda pkg: []
        fake_utils = types.ModuleType("PyInstaller.utils")
        fake_utils.hooks = fake_hooks
        fake_pyi = types.ModuleType("PyInstaller")
        fake_pyi.utils = fake_utils

        captured = {}

        class FakeAnalysis:
            def __init__(self, scripts, **kwargs):
                captured["hiddenimports"] = list(kwargs["hiddenimports"])
                self.scripts = scripts
                self.pure = [(m, f"{m}.py", "PYMODULE") for m in discovered] + [("waitress", "w.py", "PYMODULE")]
                self.binaries = []
                self.datas = []

        ns = {
            "__name__": "__main__",
            "SPECPATH": str(tmp / "packaging"),
            "Analysis": FakeAnalysis,
            "PYZ": lambda pure: ("PYZ", pure),
            "EXE": lambda *a, **kw: ("EXE", a, kw),
            "COLLECT": lambda *a, **kw: captured.update({"collect_binaries": a[1]}) or ("COLLECT", a, kw),
            "BUNDLE": lambda *a, **kw: ("BUNDLE", a, kw),
        }
        old_env = os.environ.get("FLICKCUT_COMPILED_DIR")
        os.environ["FLICKCUT_COMPILED_DIR"] = str(compiled_dir)
        try:
            with mock.patch.dict(sys.modules, {
                "PyInstaller": fake_pyi,
                "PyInstaller.utils": fake_utils,
                "PyInstaller.utils.hooks": fake_hooks,
            }):
                exec(compile(SPEC_FILE.read_text(encoding="utf-8"), str(SPEC_FILE), "exec"), ns)
        finally:
            if old_env is None:
                os.environ.pop("FLICKCUT_COMPILED_DIR", None)
            else:
                os.environ["FLICKCUT_COMPILED_DIR"] = old_env

        assert ns["RUNTIME_MODULES"] == discovered
        assert "_version" in captured["hiddenimports"]
        for bad in ("launcher", "conftest", "test_helper", "check_env", "setup_dev", "foo.bar", "bad-name"):
            assert bad not in captured["hiddenimports"], bad
        pure_names = {e[0] for e in ns["a"].pure}
        assert "app" not in pure_names and "studio_api" not in pure_names
        assert "bot" in pure_names and "waitress" in pure_names
        ext_names = {b[0] for b in captured["collect_binaries"]}
        assert ext_names == {
            f"app.cp312-win_amd64{ext}",
            f"studio_api.cp312-win_amd64{ext}",
        }, ext_names
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("  ok  2. runtime module discovery + flickcut.spec compiled filtering")


def test_pinned_hashes_and_download_verification() -> None:
    build = _load_build_module()

    hex64 = re.compile(r"^[0-9a-f]{64}$")
    for target, entries in build.TOOLS.items():
        for tool, sources in entries.items():
            assert isinstance(sources, list) and sources, (target, tool)
            for url, digest in sources:
                assert "/latest/" not in url and "/continuous/" not in url, url
                assert hex64.match(digest), (target, tool, digest)
    app_url, app_sha = build.APPIMAGETOOL
    assert "/continuous/" not in app_url and hex64.match(app_sha)

    tmp = Path(tempfile.mkdtemp(prefix="fc_pkg_dl_"))
    try:
        payload = b"flickcut-test-binary-payload"
        good_sha = hashlib.sha256(payload).hexdigest()
        bad_sha = "0" * 64

        class FakeResp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *args):
                self.close()

        dest = tmp / "tool.zip"
        with mock.patch.object(build.urllib.request, "urlopen", side_effect=lambda *a, **kw: FakeResp(payload)):
            out = build._download("https://example.invalid/tool.zip", dest, sha256=good_sha, attempts=1)
            assert out == dest and dest.read_bytes() == payload

        bad_dest = tmp / "bad.zip"
        with mock.patch.object(build.urllib.request, "urlopen", side_effect=lambda *a, **kw: FakeResp(payload)):
            try:
                build._download("https://example.invalid/bad.zip", bad_dest, sha256=bad_sha, attempts=1)
                raise AssertionError("expected ValueError on sha256 mismatch")
            except ValueError:
                pass
        assert not bad_dest.exists()
        assert not bad_dest.with_suffix(".zip.part").exists()

        # Fallback source succeeds if first source fails checksum
        fb_dest = tmp / "fb.zip"
        with mock.patch.object(build.urllib.request, "urlopen", side_effect=lambda *a, **kw: FakeResp(payload)):
            out = build._download_any(
                [("https://example.invalid/1.zip", bad_sha), ("https://example.invalid/2.zip", good_sha)],
                fb_dest,
            )
            assert out == fb_dest and fb_dest.read_bytes() == payload
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("  ok  3. pinned tool URLs, SHA-256 format, and _download verification")


def test_nuitka_prewarm_and_jobs() -> None:
    build = _load_build_module()
    tmp = Path(tempfile.mkdtemp(prefix="fc_pkg_nuitka_"))
    try:
        for name, content in (("big.py", "x = 1\n" * 20), ("mid.py", "x = 1\n" * 5), ("tiny.py", "x = 1\n")):
            (tmp / name).write_text(content, encoding="utf-8")
        compiled_dir = tmp / "build" / "compiled"
        calls: list[list[str]] = []
        ext = ".pyd" if sys.platform.startswith("win") else ".so"

        def fake_run(cmd, cwd=None, capture_output=False, text=False):
            calls.append(cmd)
            mod = Path(cmd[-1]).stem
            (compiled_dir / f"{mod}.cp312-win_amd64{ext}").write_bytes(b"ok")
            return types.SimpleNamespace(returncode=0, stdout="", stderr="")

        with mock.patch.object(build, "ROOT", tmp), \
             mock.patch.object(build, "COMPILED", compiled_dir), \
             mock.patch.object(build.os, "cpu_count", return_value=8), \
             mock.patch.object(build.subprocess, "run", side_effect=fake_run):
            out = build.compile_own_modules()

        assert out == compiled_dir
        assert len(calls) == 3
        # Smallest module is pre-warmed first synchronously before the thread pool
        assert Path(calls[0][-1]).stem == "tiny", calls
        for cmd in calls:
            assert "--assume-yes-for-downloads" in cmd
            assert "--jobs=4" in cmd, cmd
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("  ok  4. Nuitka MinGW pre-warm order and bounded --jobs")


def test_iss_hardening() -> None:
    iss = ISS_FILE.read_text(encoding="utf-8")

    assert "PrivilegesRequired=lowest" in iss
    assert "PrivilegesRequiredOverridesAllowed" not in iss

    assert "[InstallDelete]" in iss
    assert re.search(r'Type:\s*filesandordirs;\s*Name:\s*"\{app\}\\_internal"', iss), "missing _internal InstallDelete"

    run_line = next((line for line in iss.splitlines() if "Software\\Microsoft\\Windows\\CurrentVersion\\Run" in line and "Flickcut" in line), "")
    assert "Tasks: autostart" in run_line and "Check: not IsUpgrade" in run_line, run_line

    for required in (
        "function IsUpgrade(): Boolean;",
        "function InitializeSetup(): Boolean;",
        "UpgradeDetected := RegKeyExists(HKEY_CURRENT_USER, UninstallRegKey);",
        "function PrepareToInstall(var NeedsRestart: Boolean): String;",
        "procedure CurStepChanged(CurStep: TSetupStep);",
        "CurStep = ssInstall",
        "taskkill /F /IM Flickcut.exe",
        "ffmpeg.exe",
        "ffprobe.exe",
        "deno.exe",
        "StartsWith($app",
    ):
        assert required in iss, f"missing in flickcut.iss: {required}"
    # in-app updates start Setup as a child of Flickcut.exe: a tree kill (/T) in [Code] would kill Setup itself
    code = iss.split("[Code]", 1)[1]
    assert "taskkill /F /T" not in code, "Setup must not tree-kill Flickcut.exe (it would kill its own in-app update)"

    for folder in ("models", "gpu", "fonts", "updates", "work", "webview"):
        assert f"Base + '\\{folder}'" in iss, f"missing uninstall check/delete for {folder}"
    assert "HasDownloadedData()" in iss
    print("  ok  5. flickcut.iss hardening rules verified")


def test_msix_manifest_and_store_paths() -> None:
    import xml.etree.ElementTree as ET

    b = _load_build_module()
    assert b.msix_version("1.2.3") == "1.2.3.0"
    for bad in ("0.1.19", "1.2", "1.0.0-beta", ""):
        try:
            b.msix_version(bad)
            raise AssertionError(f"accepted {bad!r}")
        except SystemExit:
            pass
    with mock.patch.object(b, "MSIX_PUBLISHER", 'CN=A & "B"'):
        text = b.msix_manifest("1.0.0")
    assert "{{" not in text.split("-->", 1)[1]
    root = ET.fromstring(text)
    f = "{http://schemas.microsoft.com/appx/manifest/foundation/windows10}"
    ident = root.find(f + "Identity")
    assert ident is not None and ident.get("Version") == "1.0.0.0" and ident.get("Publisher") == 'CN=A & "B"'

    sys.path.insert(0, str(ROOT))
    import launcher
    import paths
    import updater

    app_id = root.find(f"{f}Applications/{f}Application").get("Id")
    assert app_id == "Flickcut" and f'!{app_id}"' in (ROOT / "paths.py").read_text(encoding="utf-8")
    assert launcher.is_startup_exe(r"C:\Program Files\WindowsApps\x\FlickcutStartup.exe")
    assert not launcher.is_startup_exe(r"C:\x\Flickcut.exe")
    assert paths.STORE_FAMILY == "" and paths.STORE_APP_ID == ""          # never when run from source
    assert paths.store_data_dir("F_1", {"LOCALAPPDATA": "L"}) == Path("L/Packages/F_1/LocalCache/Local/Flickcut")
    with mock.patch.object(paths, "STORE_FAMILY", "F_1"), \
            mock.patch.object(updater, "_get_json", side_effect=AssertionError("a Store app must not ask GitHub")):
        assert updater.check_app_update() == {"available": False}
        assert updater.install_app_update()["ok"] is False
        assert updater.status()["store"] is True
    print("  ok  6. Store package: manifest, version rule, startup exe, data folder, no self-update")


def main() -> None:
    print("=== test_packaging ===")
    test_py_compile()
    test_module_discovery_and_spec_filtering()
    test_pinned_hashes_and_download_verification()
    test_nuitka_prewarm_and_jobs()
    test_iss_hardening()
    test_msix_manifest_and_store_paths()
    print("ALL PACKAGING TESTS OK")


if __name__ == "__main__":
    main()
