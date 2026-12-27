# Setup

How to run FlickCut from source on Windows, run the tests, and work on the website.

## 1. Requirements

- Windows 10 or 11 (64-bit)
- Python 3.12
- FFmpeg (`ffmpeg` + `ffprobe`) on `PATH`:

```powershell
winget install Gyan.FFmpeg
```

## 2. Install

```powershell
git clone https://github.com/dogaagar/FlickCut.git; cd FlickCut
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

The first subtitle or camera run downloads the AI models (faster-whisper `large-v3-turbo`, ONNX models) into
`models/`. NVIDIA GPU support is optional (`gpu.py`, or the GPU pack in the app).

## 3. Run

```powershell
# Local server only, then open http://127.0.0.1:8765 in a browser
.\.venv\Scripts\pythonw.exe app.py --no-window

# Full desktop window
.\.venv\Scripts\python.exe launcher.py

# One video from the command line (clips go to output/)
.\.venv\Scripts\python.exe -X utf8 bot.py --url "<VIDEO_URL>" --max-clips 3
```

After editing `app.py`, `studio_api.py`, `bot.py`, or `static/` (`index.html`, `app.css`, `app.js`, `studio.js`), restart `app.py` and check `http://127.0.0.1:8765/api/settings`.

## 4. Tests

All automated tests run fast, offline, and without `testdata/` fixtures or 2 GB models (`tests/run_ci.py` runs every `tests/test_*.py` script with zero skipped suites). Moment quality and consistency are evaluated directly by the owner (see benchmark/PROTOCOL.md and [docs/decisions/ADR-006-lean-ai-tests-and-owner-quality-gate.md](docs/decisions/ADR-006-lean-ai-tests-and-owner-quality-gate.md)).

```powershell
# Fast offline CI test suite & dependency check
.\.venv\Scripts\python.exe -X utf8 tests\run_ci.py
.\.venv\Scripts\python.exe packaging\check_deps.py

# Individual targeted suites
.\.venv\Scripts\python.exe -X utf8 tests\test_milestone1.py
.\.venv\Scripts\python.exe -X utf8 tests\test_updater.py
```

Syntax check of all top-level Python files:

```powershell
Get-ChildItem *.py | ForEach-Object { .\.venv\Scripts\python.exe -m py_compile $_.Name; if ($LASTEXITCODE -ne 0) { exit 1 } }
```

## 5. Website

```powershell
# Copy legal pages and icons from static/ into website/
.\.venv\Scripts\python.exe website\sync_legal.py

# Stage the files that get deployed (build/site-deploy/)
.\.venv\Scripts\python.exe website\build_deploy.py
```

Pushing changes under `website/` to `main` deploys the site (`.github/workflows/website.yml`). New public files
must be added to the allowlist in `website/build_deploy.py`.

## 6. Logo and icons

```powershell
.\.venv\Scripts\python.exe assets\brand\tools\logo_build.py static\fonts\doto-latin-wght-normal.woff2 assets\brand
.\.venv\Scripts\python.exe assets\brand\tools\logo_raster.py assets\brand\flickcut-icon.svg static\icon.png static\icon.ico
```

Then run `website\sync_legal.py` so the site gets the same icons. `logo_build.py` needs `fontTools` in the venv.

## 7. Environment variables

| Variable | Purpose |
| :--- | :--- |
| `FLICKCUT_HOME` | Data folder (`config.json`, `data/`, `output/`, `models/`). |
| `FLICKCUT_DB_PATH` | Database path (default `data/flickcut.db`). |
| `FLICKCUT_UPDATE_REPO` | GitHub repo (`owner/name`) whose releases the app installs updates from. Empty by default: no app updates. |

Clip-finding switches (`FLICKCUT_RANK_BLEND`, `FLICKCUT_FACE_REACTIONS`, ...) are listed in
[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).
