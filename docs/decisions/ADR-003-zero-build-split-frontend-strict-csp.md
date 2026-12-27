# ADR-003: Zero-Build Split Frontend with Strict `script-src 'self'` CSP

## Status
Accepted

## Date
2026-12-07

## Context
`static/index.html` had grown to nearly 10,000 lines containing inline CSS, inline `<script>` blocks, and both main app and Live Studio logic, requiring `'unsafe-inline'` in the desktop Content-Security-Policy (`script-src 'self' 'unsafe-inline'`). Meanwhile, adding a Node/Vite/Webpack bundler would slow down local development, complicate PyInstaller packaging, and require a build step for every UI tweak.

## Decision
Split `static/index.html` into plain static files — `static/app.css`, `static/app.js`, and `static/studio.js` (loaded via `defer` in `app.js` -> `studio.js` order, zero build step) — and enforce `script-src 'self'` (removing `'unsafe-inline'`) in `app.py` `_security_headers()`, paired with explicit `.js` (`text/javascript`) and `.css` (`text/css`) MIME registrations so Windows registry overrides never fail `X-Content-Type-Options: nosniff`. For public `website/_headers` and `admin/_headers`, permit Cloudflare Web Analytics (`static.cloudflareinsights.com` and `cloudflareinsights.com`), keeping `'unsafe-inline'` off `admin/_headers`.

## Alternatives Considered
- **Adopt a JS bundler (Vite/esbuild):** Rejected to keep `static/`, `website/`, and `admin/` runnable directly from Python/Waitress without Node build tooling in CI or packaging.
- **Keep monolithic inline `index.html`:** Rejected because inline scripts prevent strict `script-src 'self'` CSP and make parallel edits error-prone.

## Consequences
- Zero frontend build step; edits to `static/app.js`, `static/studio.js`, and `static/app.css` take effect on reload.
- All desktop UI logic must avoid inline `<script>` tags, inline `on*=` attributes, `eval()`, and `new Function()`.
- `static/index.html` must load `app.js` before `studio.js` because `studio.js` invokes `api()` at top-level load (`loadTextPresets()`).
