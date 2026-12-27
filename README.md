# FlickCut

**A local-first clip studio for Windows: it finds the best moments in streams and videos and turns them into
ready-to-post vertical (1080x1920) clips with subtitles.**

Everything runs on your own PC (CPU, or faster with an NVIDIA GPU). Website: https://flickcut.app

![FlickCut](website/og.png)

## What it does

- **Finds the moments**: sound, plus chat on live streams, decides what to clip; it learns which kinds of moments you keep.
- **Live clipping**: watches Twitch and Kick live streams; `Ctrl+Alt+C` grabs the last 30 or 60 seconds;
  follows channels and clips while you're away.
- **Time range**: paste a link with a start and end (up to 3 minutes).
- **Vertical layouts**: finds the facecam or VTuber and picks split, dual camera, full camera or gameplay.
- **Subtitles**: on-device Whisper (`large-v3-turbo`), word by word, 18+ languages.
- **Live Studio**: trim, zooms, sounds, text, speed and cuts on a timeline; fix subtitle words; undo/redo; every
  edit re-renders from the original, so there is no quality loss.
- **Posting**: viewer-style titles to copy, ZIP export; you post the clips yourself.

## Tech

Python 3.12, Flask + Waitress on `127.0.0.1:8765`, `pywebview` window, `yt-dlp`, `faster-whisper`, OpenCV +
onnxruntime, FFmpeg, SQLite. No account and no server of ours. Windows installer via Nuitka + PyInstaller + Inno
Setup; website on Cloudflare Pages.

## Quick Start & Commands (Windows PowerShell 5.1)

See [SETUP.md](SETUP.md) for prerequisites (Python 3.12, FFmpeg). Run from the project folder:

```powershell
# Desktop server (headless on 127.0.0.1:8765) or full window
.\.venv\Scripts\pythonw.exe app.py --no-window
.\.venv\Scripts\python.exe launcher.py

# Single-video CLI run & fast offline CI tests
.\.venv\Scripts\python.exe -X utf8 bot.py --url "<VOD_URL>" --max-clips 3
.\.venv\Scripts\python.exe -X utf8 tests\run_ci.py
```

## Architecture, ADRs & Contributing

- **Architecture & Decisions:** See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md), [CONTRACTS.md](CONTRACTS.md), and [docs/decisions/README.md](docs/decisions/README.md) for module boundaries and design rationales.

## Docs

| Document | Purpose |
| :--- | :--- |
| [SETUP.md](SETUP.md) | Set up, run, and test locally |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | What each file does, UI and design system, website, build, and CI |
| [docs/decisions/README.md](docs/decisions/README.md) | Architecture Decision Records (`ADR-001`–`ADR-006`) |
| [CONTRACTS.md](CONTRACTS.md) | Function boundaries between the pipeline modules |
| [CHANGELOG.md](CHANGELOG.md) | Curated release history (`0.1.0`–`0.1.19` + `[Unreleased]`) |
| [assets/brand/README.md](assets/brand/README.md) | Logo rules and files |

## License

Shared as a portfolio project. You may read the code and run it for yourself; no other rights are granted.
Third-party parts keep their own licenses: [static/legal/third-party-notices.txt](static/legal/third-party-notices.txt).
