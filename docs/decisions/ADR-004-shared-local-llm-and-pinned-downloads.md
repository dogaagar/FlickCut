# ADR-004: Cross-Process Local LLM Sharing & SHA-256 Pinned Tool/Model Downloads

## Status
Accepted

## Date
2026-12-07

## Context
FlickCut spawns separate clipping job processes (`bot.py` / `--run-bot`) alongside the desktop server (`app.py`). Launching an independent `llama-server.exe` per process wastes ~2 GB+ of VRAM/RAM and causes GPU OOM failures. Separately, floating `"latest"` release URLs for bundled `ffmpeg`/`ffprobe`/`deno` and unverified engine archives expose builds and first-run setups to broken daily builds or tampered binaries.

## Decision
1. **Cross-process LLM server sharing (`llm.py`):** Coordinate a single `127.0.0.1` `llama-server.exe` instance across processes via `DATA_DIR/locks/llm_server.lock`, `llm_server.json` (`pid`, `port`, `key`), and `llm_server.touch` (idle shutdown after `IDLE_STOP_S = 180` s). Verify the downloaded `llama.cpp` Vulkan release zip against `ENGINE_SHA256`.
2. **Pinned packaging downloads (`packaging/build.py`):** Pin release URLs and SHA-256 digests in `TOOLS` for `ffmpeg`, `ffprobe`, `deno`, and `appimagetool`, streaming to `.part` files and failing on checksum mismatch.
3. **Atomic I/O & vision prefetch (`paths.py`, `firstrun.py`):** Centralize Windows lock-safe `read_json`/`write_json` and `find_tool()` in `paths.py`, and prefetch vision/OCR ONNX models (`ferplus`, `textdet`, `textrec`) in `firstrun.py`.

## Alternatives Considered
- **In-process Python bindings (`llama-cpp-python`):** Rejected due to native wheel/MSVC ABI fragility on Windows and lack of cross-process VRAM sharing.
- **Floating `"latest"` download URLs:** Rejected after upstream daily rebuild 404s broke CI and left binaries unverified.

## Consequences
- Multiple jobs and Live Studio share one local LLM process without duplicating GPU memory.
- When upstream pinned releases are rotated or pruned (e.g., BtbN or Deno releases), maintainers must bump the pinned URL + SHA-256 digest in `packaging/build.py` or `llm.py`.
