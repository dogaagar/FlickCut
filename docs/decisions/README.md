# Architecture Decision Records (ADRs)

Short records of consequential architectural decisions in FlickCut, why they were chosen, what alternatives were rejected, and what tradeoffs follow.

## Index

| ID | Title | Status | Date |
| :--- | :--- | :--- | :--- |
| [ADR-001](ADR-001-local-first-no-saas.md) | Local-First Desktop Architecture (No Multi-Tenant SaaS) | Accepted (account part superseded by ADR-009) | 2026-12-07 |
| [ADR-002](ADR-002-naming-and-installer-identity.md) | Unified `FlickCut` Naming & Stable Installer Identity | Accepted | 2026-12-08 |
| [ADR-003](ADR-003-zero-build-split-frontend-strict-csp.md) | Zero-Build Split Frontend with Strict `script-src 'self'` CSP | Accepted | 2026-12-07 |
| [ADR-004](ADR-004-shared-local-llm-and-pinned-downloads.md) | Cross-Process Local LLM Sharing & SHA-256 Pinned Tool/Model Downloads | Accepted | 2026-12-07 |
| [ADR-005](ADR-005-platform-download-and-api-boundaries.md) | Platform-Specific Clip, Search, and Full-Video Download Boundaries | Accepted (YouTube and Twitch search changed by ADR-009) | 2026-12-05 |
| [ADR-006](ADR-006-lean-ai-tests-and-owner-quality-gate.md) | Lean Offline AI CI Suite & Owner-Owned Moment Quality Gate | Accepted | 2026-12-08 |

## Lifecycle

`Proposed` -> `Accepted` -> (`Superseded` by a newer ADR or `Deprecated` when retired). Never silently overwrite accepted ADRs; add a new ADR that supersedes the prior one when a core boundary changes.

## Doc-Drift Check (PowerShell 5.1)

When modifying architecture, module contracts, or external boundaries, check whether an ADR or Level-2 doc needs updating before committing:

```powershell
git diff --name-only main...HEAD; .\.\.venv\Scripts\python.exe -X utf8 tests\run_ci.py
```
