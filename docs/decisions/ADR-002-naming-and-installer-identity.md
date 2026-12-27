# ADR-002: Unified `FlickCut` Naming & Stable Installer Identity

## Status
Accepted

## Date
2026-12-08

## Context
Remaining internal environment variables, database filenames, logger namespaces, packaging scripts, and temp prefixes needed full standardization on **FlickCut** (`https://flickcut.app`), while Windows installers (`packaging/windows/flickcut.iss`) still must upgrade existing user installations cleanly in place.

## Decision
Standardize all internal names, env vars (`FLICKCUT_*`), SQLite database path (`data/flickcut.db`), logger namespaces (`flickcut.*`), packaging specs (`packaging/flickcut.spec`, `packaging/windows/flickcut.iss`), and `FlickCut.vbs` on **FlickCut**, while preserving the Inno Setup `AppId` GUID (`{7C4B1E2A-5D3F-4A8E-9B61-AF2026D3E5C1}`) so Windows updates always upgrade existing installs in place.

## Alternatives Considered
- **Change Inno Setup `AppId` too:** Rejected because changing `AppId` breaks in-place Windows upgrades and creates duplicate Control Panel / Start Menu entries.
- **Keep mixed old/new internal names:** Rejected by owner decision to eliminate leftover pre-rename identifiers across the repo.

## Consequences
- Codebase, tests, packaging files, and documentation use `FlickCut` / `FLICKCUT_*` uniformly (enforced by `tests/test_docs_drift.py`).
- Windows users keep seamless in-place upgrades via the unchanged Inno Setup `AppId` GUID.
