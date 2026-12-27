# ADR-006: Lean Offline AI CI Suite & Owner-Owned Moment Quality Gate

## Status
Accepted

## Date
2026-12-08

## Context
Running heavy `testdata/` fixture renders, 2 GB Whisper/LLM checks, and multi-hour moment-consistency suites (`tests/test_moment_consistency.py` taking ~111 minutes on CPU) inside AI coding sessions wastes hours of compute and blocks iteration, while subjective clip quality cannot be validated by automated assertions alone (as established in `benchmark/PROTOCOL.md` and the blind swipe test).

## Decision
Separate AI workflow verification from owner quality evaluation:
1. **Lean AI CI Suite (`tests/run_ci.py`):** Keep only fast, offline, zero-`testdata/`, zero-2GB-model workflow tests in `tests/`. Remove `SKIP_CI` so `tests/run_ci.py` runs every `tests/test_*.py` script in CI (`.github/workflows/tests.yml` and `.github/workflows/build.yml`).
2. **Owner-Owned Quality Gate:** Remove slow fixture/moment-consistency test scripts (`test_hype.py`, `test_captions.py`, `test_facecam.py`, `test_render.py`, `test_e2e_stress.py`, `test_live_recorder.py`, `test_moment_consistency.py`, `test_titles.py`, `test_vertical_layouts.py`, `test_wide_scenarios.py`, `test_audience_peaks.py`, `test_viewer_clips.py`, `e2e_real.py`) from the automated test directory. The owner judges moment quality and consistency directly on real clips and via `benchmark/` (`benchmark/PROTOCOL.md`, `benchmark/swipe/`).

## Alternatives Considered
- **Keep heavy fixture tests skipped via `SKIP_CI`:** Rejected because dead/skipped test scripts rot silently, diverge from refactored modules, and confuse AI agents into running multi-hour local suites.

## Consequences
- Every AI session verifies edits end-to-end in seconds via `tests/run_ci.py` with zero skipped tests (`failed=0`).
- Changes to `hype.py` moment selection still require explicit owner validation against `benchmark/PROTOCOL.md` before shipping.
