"""
tests/test_api_robustness.py - throw broken input at every server endpoint. Nothing may crash (no 5xx), no path may
escape the data folder, and the clip's files must survive. Offline: outside network, real rendering and anything that
touches the PC (quit, installs, registry, explorer) are replaced by stand-ins.
"""

from __future__ import annotations

import io
import json
import shutil
import socket
import subprocess
import sys
import traceback
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
import _isolate  # noqa: E402

HOME = _isolate.temp_home("af_robust_")

_real_connect = socket.socket.connect


def _local_only(self, addr):
    if isinstance(addr, tuple) and addr[0] not in ("127.0.0.1", "::1", "localhost"):
        raise OSError("network disabled in this test")
    return _real_connect(self, addr)


socket.socket.connect = _local_only

import flask  # noqa: E402

import app  # noqa: E402
import render  # noqa: E402

SKIP = {("POST", "/api/quit"), ("POST", "/api/updates/install"), ("POST", "/api/gpu/install"), ("POST", "/api/gpu/remove"),
        ("POST", "/api/autostart"), ("POST", "/api/open-logs"), ("POST", "/api/review/open-folder"), ("POST", "/api/app/show"),
        ("POST", "/api/test-notification"), ("POST", "/api/setup/start"),
        ("POST", "/api/updates/check"), ("POST", "/api/clip-that")}
NAME = "robust_clip_30_short"
KEYS = ["video", "start", "end", "title", "channel", "words", "zooms", "sfx", "speeds", "cuts", "text_overlays", "cam_override",
        "layout", "game_focus_x", "caption_pos", "caption_style", "caption_size", "captions_enabled", "trim_start", "trim_end",
        "hook_text", "split_bg_video", "language", "wrong", "right", "names", "plan", "amount", "url", "q", "seconds", "id",
        "enabled", "email", "password", "description", "privacy", "accepted", "MAX_CLIPS_PER_HOUR", "COOLDOWN_SECONDS",
        "HYPE_MIN_SCORE", "CAPTION_FIXES", "CUSTOM_VOCAB", "TAGS", "HYPE_TITLES", "PROMO_TEXT", "CAPTION_STYLE", "MAX_LIVE_JOBS"]
JUNK = [None, True, -1, 0, 1e308, -1e308, float("nan"), float("inf"), "", "x" * 5000, "../../../windows/win.ini", "<script>alert(1)</script>",
        "1:2:3:4", [], {}, [None], [{}], [[]], [{"t": "x", "dur": None, "start": "a", "end": {}, "text": 5, "x": [], "y": {}, "w": -1, "h": 1e308}],
        {"x": "a", "y": None, "w": [], "h": {}}, [{"t": 1e308, "dur": 1e308, "rate": 0, "zoom": -5, "id": "../x", "gain_db": "z", "text": None}]]
PATHS = [NAME, "missing", "..", "..%2f..%2fwindows", "a" * 400, "a b", "x.mp4", "%00", "C:", "é"]

failures: list[str] = []
crash: dict = {}
statuses: Counter = Counter()


def _note(sender, exception, **kw):
    crash["tb"] = "".join(traceback.format_exception(type(exception), exception, exception.__traceback__)[-4:])


flask.got_request_exception.connect(_note, app.app)


def make_clip() -> tuple[Path, Path]:
    review = app.current_paths().review_dir
    review.mkdir(parents=True, exist_ok=True)
    mp4, meta = review / f"{NAME}.mp4", review / f"{NAME}.json"
    subprocess.run([render._find_tool("ffmpeg"), "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=270x480:r=30:d=4", "-f", "lavfi",
                    "-i", "sine=f=440:d=4", "-shortest", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(mp4)], check=True)
    meta.write_text(json.dumps({"body": {"snippet": {"title": "t", "description": "d", "tags": []}},
                                "video_id": "abc12345678", "offset": 2.0, "start": 0.0, "end": 4.0, "layout": "gameplay",
                                "status": "waiting", "created": 1.0}), encoding="utf-8")
    ed = review / f"{NAME}_edit"
    ed.mkdir(exist_ok=True)
    shutil.copyfile(mp4, ed / "raw.mp4")
    shutil.copyfile(mp4, ed / "base.mp4")
    (ed / "plan.json").write_text(json.dumps({"mode": "gameplay", "src_w": 270, "src_h": 480}), encoding="utf-8")
    (ed / "transcript.json").write_text(json.dumps({"language": "en", "script": "latin", "words": [
        {"start": .2, "end": .6, "text": "hello", "prob": .9}, {"start": .7, "end": 1.2, "text": "world.", "prob": .2}]}), encoding="utf-8")
    return mp4, meta


def stub_side_effects() -> None:
    def fake_render(src, out=None, *a, **k):
        target = out if out is not None and not isinstance(out, dict) else a[0]
        if Path(src) != Path(target):
            shutil.copyfile(src, target)
        return target

    render.render_short = lambda raw, plan, out, **k: fake_render(raw, out)
    render.apply_canvas_edits = lambda base, out, **k: fake_render(base, out)
    render.apply_speed_segments = lambda a, b, *x, **k: fake_render(a, b)
    render.apply_cuts = lambda a, b, *x, **k: fake_render(a, b)
    app._check_rate_limit = lambda *a, **k: None

    class FakeProc:
        def poll(self):
            return 0

    def fake_start(video, *a, **k):
        if not str(video).strip():
            raise ValueError("empty")
        return {"video_id": "abc12345678", "job_key": "abc12345678", "title": "t", "proc": FakeProc()}

    app.JOBS.start = fake_start
    if hasattr(app, "captions"):
        class T:
            words, language, script = [], "en", "latin"

        app.captions.transcribe = lambda *a, **k: T()


def call(client, method: str, url: str, **kw) -> None:
    crash.clear()
    try:
        r = client.open(url, method=method, headers={"Origin": "http://127.0.0.1:8765"}, **kw)
        code = r.status_code
        r.get_data()
        r.close()
    except Exception as e:                        # the server must answer, whatever it is sent
        code, crash["tb"] = 599, "".join(traceback.format_exception(type(e), e, e.__traceback__)[-3:])
    statuses[code // 100] += 1
    # "no internet" is a correct answer for routes that need the network
    if code >= 500 and not (code == 503 and "/api/discover" in url):
        body = str(kw.get("data", ""))[:110]
        failures.append(f"{code} {method} {url[:70]} body={body}\n{crash.get('tb', '(handled 5xx)').strip()[-420:]}")


def main() -> int:
    mp4, meta = make_clip()
    stub_side_effects()
    c = app.app.test_client()
    n_routes = 0
    for rule in sorted(app.app.url_map.iter_rules(), key=lambda r: r.rule):
        if not rule.rule.startswith("/api/"):
            continue
        params = list(rule.arguments)
        for method in sorted(rule.methods - {"HEAD", "OPTIONS"}):
            if (method, rule.rule) in SKIP:
                continue
            n_routes += 1
            destructive = method == "DELETE" or rule.rule.endswith(("/reject", "/bulk-reject"))
            for value in (PATHS if params else [""]):
                if destructive and value == NAME:
                    continue
                url = rule.rule
                for p in params:
                    url = url.replace(f"<{p}>", value)
                call(c, method, url)
                call(c, method, url + "?t=abc&q=%00&v=" + "z" * 300)
                if method == "GET":
                    continue
                for raw in ("{bad json", "[]", "null", '"x"', "5"):
                    call(c, method, url, data=raw, content_type="application/json")
                call(c, method, url, data=b"\xff\xfe\x00", content_type="application/octet-stream")
                call(c, method, url, data={"file": (io.BytesIO(b"not a video"), "../../evil.mp4")}, content_type="multipart/form-data")
                if value in (NAME, "") or len(PATHS) == 1:
                    for k in KEYS:
                        for j in JUNK:
                            try:
                                body = json.dumps({k: j})
                            except ValueError:
                                continue
                            call(c, method, url, data=body, content_type="application/json")
    uniq = {}
    for f in failures:
        uniq.setdefault(f.splitlines()[-1] + f.split(" body=")[0].split("?")[0], f)
    for f in list(uniq.values())[:40]:
        print("CRASH", f, "\n")
    print(f"{n_routes} endpoints, {sum(statuses.values())} requests, answers by class: {dict(sorted(statuses.items()))}")
    print(f"crashes: {len(failures)} ({len(uniq)} distinct)")
    intact = mp4.exists() and meta.exists()
    print(("PASS " if intact else "FAIL ") + "clip files survived")
    escaped = [p for p in (ROOT / "evil.mp4", ROOT.parent / "evil.mp4") if p.exists()]
    print(("PASS " if not escaped else "FAIL ") + "uploads stayed inside the data folder")

    # Upload is refused when too many jobs run, BEFORE saving any file to uploads_dir
    up_dir = app.current_paths().uploads_dir
    before_up = set(up_dir.iterdir()) if up_dir.exists() else set()
    orig_max, app.MAX_JOBS = app.MAX_JOBS, 0
    try:
        r_lim = c.post("/api/jobs/upload", headers={"Host": "127.0.0.1:8765", "Origin": "http://127.0.0.1:8765"},
                       data={"file": (io.BytesIO(b"0" * 1024), "blocked.mp4")}, content_type="multipart/form-data")
        after_up = set(up_dir.iterdir()) if up_dir.exists() else set()
        lim_ok = r_lim.status_code == 409 and after_up == before_up
        print(("PASS " if lim_ok else f"FAIL ({r_lim.status_code}: {r_lim.get_data(as_text=True)}) ") + "upload blocked by the job limit before saving to disk")
    finally:
        app.MAX_JOBS = orig_max

    ok = not failures and intact and not escaped and lim_ok
    print("ALL PASS" if ok else "SOME FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    code = main()
    sys.stdout.flush()
    sys.exit(code)
