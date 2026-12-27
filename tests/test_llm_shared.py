"""Tests for shared cross-process llama-server coordination and verified engine downloads (llm.py)."""
from __future__ import annotations

import http.server
import json
import os
import sys
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
import _isolate  # noqa: E402

home = _isolate.temp_home(prefix="fc_llm_")
# This test writes a fake engine and model: use an empty local models folder, never the link to the real downloads
_isolate._unlink_dir(home / "models")
(home / "models").mkdir()                       # fails if the link is still there, before anything is written
os.environ["FLICKCUT_LLM"] = "1"
import fastdl  # noqa: E402
import llm  # noqa: E402
import paths  # noqa: E402


class _MockLLMHandler(http.server.BaseHTTPRequestHandler):
    calls = 0

    def log_message(self, fmt, *args):
        pass

    def do_GET(self):
        if self.path == "/health":
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"status":"ok"}')
            return
        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        if self.path == "/v1/chat/completions":
            _MockLLMHandler.calls += 1
            n = int(self.headers.get("Content-Length") or 0)
            _ = self.rfile.read(n)
            auth = self.headers.get("Authorization")
            if auth != "Bearer shared-secret-key":
                self.send_response(401)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"choices": [{"message": {"content": "ok-from-shared"}}]}).encode())
            return
        self.send_response(404)
        self.end_headers()


def main() -> None:
    llm.SERVER_DIR.mkdir(parents=True, exist_ok=True)
    llm.server_exe().write_bytes(b"fake")
    llm.model_path().parent.mkdir(parents=True, exist_ok=True)
    llm.model_path().write_bytes(b"fake-model")

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MockLLMHandler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        # 1. Existing shared server in locks/llm_server.json is adopted without spawning a second process
        paths.write_json(home / "locks" / "llm_server.json", {"pid": 999999, "port": port, "key": "shared-secret-key"})
        orig_popen = llm.subprocess.Popen
        spawned = []
        llm.subprocess.Popen = lambda *a, **kw: spawned.append(a)  # type: ignore[assignment]
        try:
            ans = llm.chat("sys", "hi")
            assert ans == "ok-from-shared", ans
            assert not spawned, f"should adopt shared server instead of spawning: {spawned}"
            assert _MockLLMHandler.calls == 1
        finally:
            llm.subprocess.Popen = orig_popen

        # 2. Unowned stop() does not kill the shared server or delete llm_server.json
        llm.stop(force=False)
        assert (home / "locks" / "llm_server.json").is_file()
        assert llm.chat("sys", "hi again") == "ok-from-shared"
        print("  ok  1. shared llama-server adopted across processes without duplicate spawn")

        # 3. get_engine() rejects checksum mismatch
        orig_fetch = fastdl.fetch_url
        def bad_fetch(url, dest, **kw):
            Path(dest).write_bytes(b"corrupted-zip-bytes")
            return Path(dest)
        fastdl.fetch_url = bad_fetch
        try:
            failed = False
            try:
                llm.get_engine()
            except RuntimeError as e:
                failed = "checksum" in str(e).lower()
            assert failed, "expected checksum mismatch error"
            assert not (llm.SERVER_DIR / "_engine.zip").exists()
        finally:
            fastdl.fetch_url = orig_fetch
        print("  ok  2. get_engine() verifies SHA-256 and cleans up temp archive")
    finally:
        srv.shutdown()
        srv.server_close()

    print("ALL LLM SHARED TESTS OK")


if __name__ == "__main__":
    main()
