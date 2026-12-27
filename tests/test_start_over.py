"""Start over (2026-12-05): a job can forget its analysis and look at the whole video again. Clips the user already
has stay (and block those moments), unfinished/failed ones are cleared."""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
import _isolate  # noqa: E402

HOME = _isolate.temp_home(prefix="fc_restart_")
import app  # noqa: E402

ok = True


def check(name, cond):
    global ok
    print(("PASS " if cond else "FAIL ") + name)
    ok = ok and bool(cond)


f = HOME / "restart_state.json"
f.write_text(json.dumps({
    "vod_analyzed": True, "analysis_version": 2, "audio_scanned_to": 999.0, "progress": {"stage": "clips"},
    "used_titles": ["a"],
    "clips": {"10.0": {"status": "review"}, "20.0": {"status": "failed"}, "30.0": {"status": "queued"},
              "40.0": {"status": "rejected"}, "50.0": {"status": "processing"}, "60.0": {}},
}), encoding="utf-8")
dropped, kept = app.reset_analysis(f)
st = json.loads(f.read_text(encoding="utf-8"))
check("counts what it dropped and kept", (dropped, kept) == (4, 2))
check("ready and deleted clips stay", set(st["clips"]) == {"10.0", "40.0"})
check("analysis is forgotten", not any(k in st for k in ("vod_analyzed", "analysis_version", "audio_scanned_to",
                                                            "progress")))
check("other memory (used titles) stays", st.get("used_titles") == ["a"])

c = app.app.test_client()
r = c.post("/api/jobs/nope/start-over")
check("unknown job says what to do", r.status_code == 404 and "Paste the link" in r.get_json()["error"])

print("ALL PASS" if ok else "SOME FAILED")
sys.exit(0 if ok else 1)
