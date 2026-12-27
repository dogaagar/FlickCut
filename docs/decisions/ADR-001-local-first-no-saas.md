# ADR-001: Local-First Desktop Architecture (No Multi-Tenant SaaS)

## Status
Accepted. The account part (`account.py`) is superseded by ADR-009.

## Date
2026-12-07

## Context
FlickCut originally carried dormant multi-tenant SaaS scaffolding (`tenants.py`, local dev-billing toggles, `/api/account*` routes, and `tests/test_saas_core.py`) alongside the single-user Windows desktop app (`pywebview` + Flask/Waitress + local SQLite + Supabase Auth/entitlements). Maintaining multi-user filesystem isolation and fake local billing paths created dead-code surface area and risked diverging from real Supabase entitlement checks.

## Decision
Remove dormant multi-tenant SaaS modules (`tenants.py`, local dev-billing toggles, `/api/account*`, `tests/test_saas_core.py`) and standardize on single-user local-first workspace storage via `paths.LocalPaths` (`paths.local_paths()`), backed by local SQLite (`db.py`) and Supabase Auth/entitlements (`account.py`) for account, device, and bot limits. Defer paid subscriptions (e.g., Polar.sh Merchant of Record) to Milestone 4 due to Türkiye tax/compliance requirements.

## Alternatives Considered
- **Keep `tenants.py` behind feature flags:** Rejected because unused multi-tenant branching complicated path resolution, tests, and security assumptions without serving any product goal.
- **Move video rendering to cloud servers:** Rejected because GPU rendering, Whisper transcription, and 2 GB models run locally at zero marginal server cost.

## Consequences
- Every desktop path resolves deterministically through `paths.DATA_DIR` and `paths.LocalPaths`.
- `account.py` handles device registration (`check_entitlement`, `list_devices`, `release_device`) and invite/plan gating against Supabase without local billing overrides.
- Re-introducing multi-user or web-hosted workspaces later would require a new ADR and explicit storage isolation.
