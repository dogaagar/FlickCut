# Changelog

All notable changes to FlickCut are documented in this file. Format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and tags follow Semantic Versioning (`vMAJOR.MINOR.PATCH`). User-facing release notes also live on [website/updates.html](website/updates.html).

## [Unreleased]

### Removed
- Accounts: no sign-in, plans, trial, device limit, daily limit or watermark. Every feature is open and the app no longer needs a FlickCut server (ADR-009; `account.py` deleted, `app.py`, `studio_api.py`, `static/`).
- YouTube: links, search, followed channels and live streams. YouTube links are refused with a plain message; clips already made stay (`bot.py`, `discover.py`, `platforms.py`).
- "Save a video" (keeping a whole TikTok, X or Twitch video) and "Use my browser's sign-in" (`savevideo.py`, `/api/downloads`, `/api/cookies/check`).
- The in-app support form; "Email us" and "Copy diagnostics" stay.
- App updates from GitHub and the release build workflow. `yt-dlp` still updates itself.

### Added
- Microsoft Store package: `packaging/build.py --msix`. The Store build doesn't update itself from GitHub, opens Windows' startup settings for "Start with my computer" and keeps its data in the package folder (`paths.py`, `updater.py`, `launcher.py`).
- Settings and Terms say that titles are written by an AI model on the computer.

### Changed
- Twitch search finds a channel by its exact name (`discover.py`).
- Up to 8 jobs can run at a time, for everyone (`app.MAX_JOBS`).
- Terms and Privacy Policy rewritten for an app without accounts (`TERMS_VERSION` 2026-12-28).

- The website links to the code on GitHub. Prices, sign-up, the launch e-mail form and the account pages are gone.

### Fixed
- Opening a channel's past streams failed since 0.1.14 because of a missing import (`app.py`).
- Checking whether the local title model can run crashed because of a missing import (`llm.py`).

## [0.1.19] - 2026-12-12

### Changed
- One plan, Flickcut Pro, at $5 a month or $39 once, with a 7-day trial of everything for new accounts (ADR-008). After the trial the limited Free mode stays. The site shows a single plan card and a "What does it cost?" FAQ; the app shows "Pro trial" with its end date (`account.py`, `static/app.js`, `website/index.html`, `supabase/2026-12-12_single_plan_trial.sql`).

## [0.1.18] - 2026-12-11

### Changed
- Back to Free / Clipper / Pro plans (ADR-007 rejected): Free is again 720p30 with a watermark, Classic captions, 2 auto clips a day and 1 bot on 1 PC; live clipping, following channels, Ctrl+Alt+C and ZIP export need Pro (`account.py`, `app.py`, `bot.py`, `static/app.js`, `supabase/2026-12-11_paid_limits_restore.sql`).

## [0.1.17] - 2026-12-11

### Changed
- FlickCut is now free for everyone (ADR-007): every signed-in account gets live clipping, follow channels / auto-clip, Ctrl+Alt+C, 1080p60, no watermark, all caption styles and ZIP export, with no daily auto-clip cap; 3 PCs and 3 bots at a time (`account.py`, `static/app.js`, `supabase/2026-12-11_free_for_everyone.sql`). The website keeps the Free / Clipper / Pro plans for now while pricing is decided (ADR-007 on hold).

### Fixed
- Fixed in-app updates silently stopping half-way on Windows: the installer's `taskkill /F /T /IM Flickcut.exe` tree kill also killed the installer itself, because the updater starts it as a child of `Flickcut.exe` (the app closed and stayed on the old version). Setup now stops `Flickcut.exe` without `/T` and stops bundled tools by path (`packaging/windows/flickcut.iss`, guarded in `tests/test_packaging.py`). Takes effect for updates to the next release and later.
- Signing out of the desktop app, the website account page or the admin panel no longer signs the same account out everywhere else: all three now call Supabase `/auth/v1/logout?scope=local` instead of the default global scope (`account.py`, `website/account.html`, `admin/admin.js`; asserted in `tests/test_milestone2.py`).

### Changed
- Reduced Windows desktop server startup time from `2.44s` to `0.86s` (`SO_EXCLUSIVEADDRUSE` port probe + main-thread Waitress socket bind), non-blocking cold `/api/state` GPU/NVENC probes (`682ms` -> `82ms`), lightweight `firstrun.status()` file checks (`589ms` -> `4ms`), and `mtime`-cached clip/SFX listings (`app.py`, `firstrun.py`, `llm.py`, `sfx.py`).
- Deferred `963 KB` of below-the-fold demo videos (`loading="lazy"`, `preload="none"` + `IntersectionObserver`) and added lazy-loading dimensions on offscreen images in `website/index.html`, cutting initial mobile page load weight by 62.5% (`1,503 KB` -> `563 KB`).
- Cached OpenCV face detectors per thread, added dark-region/8-frame prechecks to `facecam.analyze_layout` (`2.12s` -> `1.27s` cold), switched NVENC to balanced `p4` (`-tune hq`), and deferred `60fps` frame duplication until after static spatial compositing in `render.py` (`1080p60` render `5.44s` -> `3.73s` on NVENC, `7.14s` -> `4.88s` on CPU `x264`), guarded by `tests/test_perf_guards.py`.

## [0.1.16] - 2026-12-09

### Added
- Added **Continue with Google** (OAuth 2.0 PKCE `S256`) sign-up and sign-in to both the Windows desktop app (`POST /api/license/google`, `GET /auth/callback` in `app.py` and `account.py`) and the website account page (`website/account.html`), along with updated Privacy Policy disclosures (`static/legal/privacy.html`, `website/privacy.html`) and offline PKCE unit tests (`tests/test_milestone2.py`).

## [0.1.15] - 2026-12-08

### Fixed
- Fixed `.github/workflows/build.yml` Windows smoke test invoking `console=False` GUI `Flickcut.exe` directly from PowerShell (where `$LASTEXITCODE` stays `$null` and `$null -ne 0` exited `1` after building the installer) by waiting synchronously with `subprocess.run`.

## [0.1.14] - 2026-12-08

### Added
- Automatic clip editing from Twitch and Kick viewer clips: paste any Twitch clip (`clips.twitch.tv/...`, `twitch.tv/.../clip/...`) or Kick clip (`kick.com/.../clips/...`, `kick.com/...?clip=...`) link, or browse a Twitch/Kick channel's **Popular clips** list on Streams and click **Auto edit** to reframe to vertical (`1080x1920`), burn subtitles, trim leading/trailing dead air, add a headline box, and apply Studio-style punch-in zooms (`sfx.plan_auto_edit`).
- Direct local `Downloads` folder export (`POST /api/review/<name>/save-download`, `POST /api/review/bulk-save-download`, `POST /api/review/reveal-download`) with toast **Show** action and automatic save-before-download in Live Studio.

### Fixed
- Fixed clip card **Download**, Live Studio **Download**, keyboard `D` shortcut, and **Download ZIP** failing in the Windows WebView2 desktop window, and prevented Live Studio **Download** from exporting stale video when unsaved edits exist.
- Fixed `launcher.py --check-ytdlp` failing when called without a target path argument in the release CI smoke test, and fixed `updater.py` `yt-dlp` self-test rejecting PEP-440 normalized date versions (e.g. `2026.12.06` vs `2026.12.6`).

## [0.1.13] - 2026-12-08

### Added
- Extracted modular subsystems from monoliths without behavior drift: `studio_api.py` (Live Studio Flask Blueprint `/api/review/<name>/*`), `live_recorder.py` (`LiveRecorder`, `LiveRecordingAudio`, `LiveLook`, `ClipNowWatcher`), and `render_effects.py` (post-render effects and `merge_clips`, re-exported by `render.py`).
- Split `static/index.html` into zero-build external assets (`static/app.css`, `static/studio.js`, `static/app.js`) loaded with `defer`.
- Added offline CI runner (`tests/run_ci.py`), GitHub Actions CI workflow (`.github/workflows/tests.yml`), and new unit suites (`tests/test_llm_shared.py`, `tests/test_firstrun.py`, `tests/test_edge_perimeter.py`, `tests/test_pipeline_bugs.py`, `tests/test_render_bugs.py`, `tests/test_packaging.py`).
- Added `paths.py` atomic JSON helpers (`read_json`, `write_json` with Windows lock retries), `LocalPaths`/`local_paths()`, and `find_tool()` (`ffmpeg`, `ffprobe`, `deno`).
- Added `firstrun.py` prefetch for vision/OCR ONNX models (`_VISION_MODELS`: `ferplus`, `textdet`, `textrec`).
- Added `supabase/2026-12-07_switches_x.sql` extending `admin_set_app_config` emergency `disabled_platforms` allowlist with `x`.
- Added hierarchical agent documentation (`AGENTS.md`, `docs/INFRASTRUCTURE.md`, `docs/GIT_WORKFLOW.md`, `docs/decisions/README.md` + `ADR-001` through `ADR-006`, and `CHANGELOG.md`).

### Changed
- Shared a single cross-process local `llama-server.exe` via `DATA_DIR/locks/llm_server.*` (`llm_server.lock`, `llm_server.json`, `llm_server.touch`) with SHA-256 verification (`ENGINE_SHA256`) on engine download.
- Pinned release URLs and SHA-256 digests (`TOOLS`) in `packaging/build.py` for bundled `ffmpeg`, `ffprobe`, `deno`, and `appimagetool`; unified dynamic runtime module discovery (`discover_runtime_modules()`) between `build.py` and `packaging/flickcut.spec`.
- Hardened Windows installer (`packaging/windows/flickcut.iss`) with pre-install/uninstall `StopRunningProcesses()`, `[InstallDelete]` cleanup of `_internal`, and upgrade-safe autostart (`Check: not IsUpgrade` via `InitializeSetup`).
- Streamlined `tests/` to fast, offline AI-workflow tests only (removing `testdata/` fixture and slow moment-quality suites so `tests/run_ci.py` runs every remaining `test_*.py` with zero skips; owner evaluates moment quality directly).
- Standardized all internal identifiers, environment variables (`FLICKCUT_*`), SQLite DB (`data/flickcut.db`), logger namespaces (`flickcut.*`), launcher (`FlickCut.vbs`), and packaging specs (`flickcut.spec`, `flickcut.iss`) on **FlickCut** while preserving the Inno Setup `AppId` GUID.

### Fixed
- `hype.py` (`_make_moment`, `_score_block`, `_blend_pick`, `iter_audio_file`), `captions.py` (RLock `_MODEL_LOCK`, per-model ASR serialization, `_FONT_LOCK`, `_LAST_USED`/`_IDLE_TIMER` guards), and `facecam.py` (RLock `_model_lock`, `_fer_session` lock, small-box guard in `reaction_score`).
- `render_effects.py` (`_hits_filter` `pow(max(0, ...))` clamping, `apply_speed_segments` `TimeoutExpired` fallback, `apply_finish` invalid-duration guard) and `render.py` (`fonts_fb` fallback dir preservation, `math.isfinite` validation in `_stage_text`/`_stage_sfx`).
- `static/index.html` script defer order (`app.js` before `studio.js`) and Windows `.js`/`.css` MIME-type safety alongside `app.py` strict `script-src 'self'` CSP.
- Enabled `webview.settings["ALLOW_DOWNLOADS"] = True` in `app.py` (`run_native_window`) so clip **Download**, Live Studio **Download**, and **Download ZIP** buttons work in the native Windows app window.

### Security
- Enforced `script-src 'self'` (without `'unsafe-inline'`) in `app.py` desktop CSP and permitted Cloudflare Web Analytics (`static.cloudflareinsights.com` + `cloudflareinsights.com`) in `website/_headers` and `admin/_headers`.
- Hardened `workers/support-email/worker.js` with `resolveSender()` so `p_from_email` uses only the SMTP envelope sender (`message.from`) and keeps MIME `From:` display names only when addresses match.
- Added `authorize()` + `my_access()` standing checks in `supabase/functions/twitch-clips` and `supabase/functions/twitch-search` (rejecting suspended or pending accounts and failing closed on RPC errors).

### Removed
- Removed dormant multi-tenant SaaS leftovers (`tenants.py`, local dev-billing overrides, `/api/account*`, `tests/test_saas_core.py`) in favor of single-user local-first `paths.LocalPaths`, plus legacy pre-rename cleanup code in `paths.py` and `autostart.py`.

## [0.1.12] - 2026-12-05

### Added
- Jobs **Only from / to** range filter to search for moments only within a chosen portion of a stream or VOD.

## [0.1.11] - 2026-12-05

### Added
- **English captions** setting to translate non-English streams into English subtitles and titles using the offline local AI model, plus English target option in Live Studio **Redo subtitles**.

## [0.1.10] - 2026-12-05

### Added
- **Full Screen Game** vertical layout in Live Studio (with draggable horizontal crop) and **Full screen gameplay** setting for streams without a facecam.

## [0.1.9] - 2026-12-05

### Changed
- Enabled **Start with the peak** by default for new users and snapped cold-open teasers to whole word boundaries.

## [0.1.8] - 2026-12-05

### Fixed
- Wide webcam framing no longer splits edge-reaching room cameras on interior edges such as door frames or walls.

## [0.1.7] - 2026-12-05

### Added
- **Start over** action on jobs to clear failed/unfinished items and find fresh moments while keeping existing finished clips.

### Fixed
- Automatic cleanup of leftover temporary render folders when jobs are stopped mid-clip.

## [0.1.6] - 2026-12-05

### Fixed
- Pinned OpenCV 4 compatibility (`packaging/check_deps.py`) after OpenCV 5 dropped `CascadeClassifier`, and ensured clips still render if camera detection finds no facecam.

## [0.1.5] - 2026-12-05

### Added
- YouTube request pacing (`ytguard.py`), cooldown pausing with explanatory banner after bot-check responses, and clearer connection/network failure messages.

### Changed
- Reduced YouTube lookups per clip (reusing saved video metadata and spacing channel polls) and forced IPv4 for Twitch/Kick `yt-dlp` downloads.

### Fixed
- Suppressed empty console windows during audio analysis and prevented locked browser cookie stores from stopping jobs.

## [0.1.4] - 2026-12-05

### Fixed
- Unblocked long YouTube streams during chat replay parsing and stabilized Jobs list rendering during progress updates.

## [0.1.3] - 2026-12-05

### Added
- Live Studio major update: recipes, Auto edit, edit by words, batch apply, beat-synced zooms (`beats.py`), follow-the-face overlays, Simple mode, J/K/L shuttle, loop, scrub audio, split, multi-select, and **Save a video** (TikTok/X/Twitch).

### Changed
- Redesigned Streams layout (channel list + blank Discover search), responsive wide Settings columns, and Final-view timeline parity with saved renders.

## [0.1.2] - 2026-12-04

### Added
- Support for clipping finished TikTok and X videos.

## [0.1.1] - 2026-12-04

### Changed
- Parallelized first-run AI model downloads (`fastdl.py`) for faster initial setup.

## [0.1.0] - 2026-12-04

### Added
- Initial invite-only Windows release: moment detection for YouTube, Twitch, and Kick streams/VODs, automatic vertical framing + Whisper word-level captions, and Live Studio editor.
