# FlickCut Architecture

Technical map of the FlickCut desktop app: what each file does, how a clip is made, the user interface, the website,
the cloud services and the build. Function-level boundaries are in [CONTRACTS.md](../CONTRACTS.md); external cloud/admin/email operations are in INFRASTRUCTURE.md; architectural rationale lives in [decisions/](decisions/README.md).

## 1. How a clip is made

1. **Find the moment** (`hype.py`): audio energy, plus chat speed on live streams, are scored; the best moments of a finished stream (or a live one, `LiveHype`) are picked.
2. **Download just that part** (`bot.py`, `yt-dlp`), with a few extra seconds so the clip can start and end on whole sentences.
3. **Find the camera** (`facecam.py`): split (camera on top, game below), dual camera, full camera or gameplay only.
4. **Subtitles** (`captions.py`): faster-whisper `large-v3-turbo`, word timings, styled `.ass` file.
5. **Render** (`render.py`): FFmpeg builds the 1080x1920 MP4 with subtitles, title, sounds and zooms.
6. **Review and edit** in the app (Clips page, Live Studio). Edits always re-render from the original clip.

## 2. Python modules

### Desktop shell
| File | Role |
| :--- | :--- |
| `app.py` | Flask + Waitress server on `127.0.0.1:8765`, core REST API, `pywebview` window, tray icon (`pystray`), notifications (`winotify`), jobs (`Jobs`), `TERMS_VERSION`, strict `script-src 'self'` CSP + explicit `.js`/`.css` MIME mapping. |
| `studio_api.py` | Live Studio API Flask Blueprint (`/api/review/<name>/*`) and Studio sanitizers/helpers extracted from `app.py`, sharing `BASE_GEN`/`BASE_BUSY` state and host hooks. |
| `launcher.py` | Starts the app (single instance, splash), checks the bundled `yt-dlp`. |
| `firstrun.py` | First start: folders, model downloads (Whisper repos pinned by sha + file sizes; small Whisper files in `assets/whisper/`), plus vision ONNX prefetch (`_VISION_MODELS`: `ferplus`, `textdet`, `textrec`). |
| `fastdl.py` | Model downloader: 32 connections in 8 MB pieces (one Hugging Face CDN connection is ~2 MB/s on some networks), stuck pieces restarted, expired links refreshed, finished pieces kept for resume. Whole first run ~4 min on a fast line (was 10+ min). Falls back to `huggingface_hub`. `FLICKCUT_DL_CONNECTIONS` overrides. |
| `autostart.py` | Start with Windows. |
| `updater.py` | Keeps `yt-dlp` current. App updates are off unless `FLICKCUT_UPDATE_REPO` names a releases repo. |
| `paths.py` | Where data, models and bundled tools live (`FLICKCUT_HOME` overrides); `LocalPaths`/`local_paths()` workspace layout, atomic `read_json`/`write_json` with Windows lock retries, and `find_tool` (`ffmpeg`, `ffprobe`, `deno`). |
| `_version.py` | Written by the build, not in git. |

### Clipping pipeline
| File | Role |
| :--- | :--- |
| `platforms.py` | Link parsing for Twitch, Kick and TikTok (a stored channel id without a prefix is an old YouTube channel and is hidden). |
| `discover.py` | Streams search: Kick (kick.com public website endpoints; no official API), Twitch (exact channel name, via yt-dlp), links; TikTok cannot be searched. |
| `bot.py` | Job runner and CLI: `JobConfig`, `DvrCatchUp`, clip length presets (`short` 15-45 s default, `standard` 20-60 s), sentence-edge snapping, titles, `make_short`. |
| `live_recorder.py` | Live stream recording and watcher helpers extracted from `bot.py`: `LiveRecorder`, `LiveRecordingAudio`, `LiveLook`, `ClipNowWatcher`. |
| `hype.py` | Moment finding for finished and live streams (see 3). |
| `taste.py` | Learns per streamer which kinds of moments the user keeps or deletes (`taste.json`); re-orders picks, never changes how many. |
| `llm.py`, `clipcopy.py` | Small local model (Qwen3.5-2B via llama.cpp, offline, ~2 GB, any GPU or CPU) shared across processes via `DATA_DIR/locks/llm_server.*` (`llm_server.lock`, `llm_server.json`, `llm_server.touch`) with SHA-256 verified `llama.cpp` engine download (`ENGINE_SHA256`). Reads speech, chat and frames to produce titles, hook, and Ranking label after grounding checks; loads optional `clip-lora.gguf` (`tools/train_llm/`, see `docs/VIRAL_PLAYBOOK.md`). |
| `facecam.py` | Camera and face detection, layout choice, face reaction and picture motion scores; `face_path` gives the face's path over a clip so Live Studio texts/stickers can follow it (`GET /api/review/<name>/face_path`, cached in `face_path.json`). |
| `ytguard.py` | **Not reachable from the app since ADR-009** (YouTube links are refused); waiting for clean-up. YouTube politeness (2026-12-05). `pace()` makes every YouTube page/chat request (app polls, search, job lookups, chat replay via an httpx hook) wait its turn, `RATE`=3/s shared by all processes through a locked file in `data/`. `note_error()` turns a "confirm you're not a bot"/429 answer into a pause (30 min, 2 h, then 6 h within a day); while paused nothing asks YouTube without a browser sign-in (`bot.yt_gate`, `bot.guarded_ydl`), YouTube jobs are refused with the reason, the reason is logged. Clip downloads reuse the job's saved video details (`bot._download_section`) instead of 2 lookups per clip. Twitch/Kick yt-dlp calls use IPv4 (`bot.net_opts`): their servers reset IPv6 on some home networks. |
| `beats.py` | Finds a song's tempo and beat times (spectral flux + autocorrelation, offline) for "zooms on the beat" (`GET /api/music/<id>/beats`, cached as `<song>.beats.json`). |
| `screentext.py` | Reads big new on-screen text (wins, kills, alerts) near a moment. |
| `captions.py` | Speech to text, caption profiles per stream, word fixes, `.ass` subtitles (layouts 1 word / 2-3 words / full line, optional key-word highlight). |
| `render.py` | Core FFmpeg vertical (`1080x1920`) rendering, layout geometry, `render_short`, and `apply_canvas_edits` (zooms, SFX, text overlays, stickers). |
| `render_effects.py` | Post-render effects and merge passes extracted from `render.py` (re-exported by `render.py`): `apply_hits` (shake/flash/glitch/RGB split/blur/VHS), `add_freezes`, `apply_cuts`, `apply_speed_segments`, `add_cold_open`, `apply_finish` (colour/music/fades/voice clean + -14 LUFS loudness), `render_ranking_pngs`, and `merge_clips`. |
| `layout_types.py` | Shared data types (`Box`, `LayoutPlan`, `Geometry`, `Word`, `Transcript`, `Moment`). |
| `sfx.py` | Sound effects. |
| `gpu.py` | NVIDIA GPU detection and the optional GPU pack. |
| `loadctl.py` | Keeps the PC usable: low priority, at most 1-2 heavy steps at once across jobs, thread caps. Settings → Speed (`PERFORMANCE_MODE` light / balanced / max). A VOD job downloads the next 2 clips while it makes one (`bot.PREFETCH_DEPTH`, `FLICKCUT_PREFETCH_DEPTH`) and frees Whisper after 90 s without clips (`captions.release_models_when_idle`). |

### Storage
| File | Role |
| :--- | :--- |
| `db.py` | SQLite (WAL) in `data/flickcut.db` (`FLICKCUT_DB_PATH` overrides): settings, channels, jobs, clips (single local user via `paths.local_paths()`). |

## 3. Moment finding in detail

- **Rank blend** (`hype.RANK_BLEND`, on): the score decides how many moments, a within-stream ranking decides which.
  Proven on `benchmark/` (round 4: 0.734 vs 0.634 on 9 unseen streams).
- **Viewer signals**: chat speed on live streams; finished Twitch and Kick streams are scored on sound only. YouTube "most replayed", comments and Twitch viewer clips are no longer
  read by the app (ADR-009).
- **Whole sentences**: clips are downloaded 8 s earlier and 5 s later (`SENTENCE_PAD_PRE/POST`) and trimmed to sentence edges.
- **Closer look** (off by default, no measured gain): face reaction, picture motion and on-screen text on short
  previews of the candidates (`FLICKCUT_FACE_REACTIONS`, `FLICKCUT_MOTION_SIGNAL`, `FLICKCUT_OCR_SIGNAL` = 1).
- **Live** (`LiveHype`, `bot.LiveLook`): every live moment gets a quick face and motion check; a calm, quiet moment is
  skipped and a near-miss with a big reaction is taken.
- **Your taste** (`taste.py`): picks more of the kinds of moments you keep.
- Every change is measured with `benchmark/` (`benchmark/PROTOCOL.md`).

## 4. The app UI (`static/`)

Static desktop frontend with no build step and no internet needed: `static/index.html` loads `static/app.css`, `static/studio.js`, and `static/app.js` (`defer`) under a strict `script-src 'self'` Content-Security-Policy enforced by `app.py` (no `'unsafe-inline'` in `script-src`, explicit `.js`/`.css` MIME types).

- **Top bar**: dot-matrix wordmark (left), three main pages on a small 3D ring ("orbit" nav: Streams, Clips, Live
  Studio; the open page in front), then Jobs and Settings icons and the light/dark switch. The bar has no background of its own; it blends into the page.
- **Streams**: your channels on the left (live first; drag the edge to resize, fold to pictures only; add a channel; click one to see its
  videos with Live alert / Auto-clip toggles) and Discover in the middle: a blank page with a search bar and Twitch / Kick / TikTok
  filters; nothing shows until you search or paste a link. Each result has Clip auto and Timestamp (From/To). Search is `discover.py` (`/api/discover`, `/api/channel/videos`): Kick via kick.com's public website endpoints,
  Twitch by exact channel name via yt-dlp; TikTok has no search (links only).
- **Clips**: finished clips with download, "Edit in Live Studio" and a "More" menu (copy title and hashtags, add 8 s before and after, show in folder, delete).
- **Live Studio**: preview, timeline (zooms, sounds, text, speed, cuts), subtitles, layout, Polish (P: zoom and sound on the peak), undo/redo.
- **Jobs**: running and past jobs with progress. **Settings**: clipping, live streams, subtitles, titles, backgrounds, speed, updates, app.
- The first-run tour lives at the end of the page.

### Design system ("Dot", v3)
- **Fonts** (bundled in `static/fonts/`, SIL OFL): **Doto** (`--dot`) for the wordmark, nav and page titles;
  **Space Mono** (`--label`) for small uppercase labels and numbers; **Inter** (`--font`) for everything else.
- **Colours**: light page `#EDEDED` with a faint dot grid, cards `#FFFFFF`, text `#0A0A0A`, muted `#6B6B6B`; dark page
  `#000000`, cards `#0C0C0C`, text `#F2F2F2`, muted `#8C8C8C`. Red (`#D71921` light, `#FF2D37` dark) only for live,
  recording and the logo dot.
- **Motion**: `--dur .15s`, `--dur-mid .25s`, `--dur-slow .7s`, easing `--ease`; reduced motion is respected.
- The CSS still contains the older v1 and v2 layers; v3 at the end of the first style block overrides them.

### Brand (`assets/brand/`)
Pixel wordmark built from Doto 900 on a 100-unit grid (each dot fills its whole cell, so letters are solid), the i's dot in red; app icon = that i alone. SVGs,
`spec.json` with every measurement, and `tools/` to rebuild them and the PNG/ICO icons. On screen the wordmark is
sized so each dot step is a whole number of pixels.

## 5. Website (`website/`, https://flickcut.app)

- Static landing page (`index.html` with the 3D hero `hero3d.html`; sections `#live`, `#studio`, `#range`,
  `#features`, `#faq`), legal pages and `updates.html`. No forms and no sign-up; every button links to the code on GitHub.
- `website/sync_legal.py` copies the legal pages and icons from `static/` so app and site match.
- Sizes follow one golden-ratio scale (`:root` in `index.html`): type 13/16/20/26/42/68/110 px (x sqrt(phi) steps),
  spacing in Fibonacci steps 8/13/21/34/55/89 px. Use the variables (`--fs-*`, `--s1..6`), not new numbers.
- First screen: big logo top centre (35 px = menu logo x 1.618; 24 px on phones), no menu bar; scrolling shrinks it into the bar's logo spot while the bar fades in (`.fly-logo`, scroll-linked). The flight ends before the headline reaches the bar. On phones the bar's logo is centred and the GitHub button (`#source`) floats over the phone image.
- `og.png` (1200x630) is the
  link-share picture, rebuilt with `assets/brand/tools/og_build.py` (headless Edge, the site's fonts, a demo clip frame).
- `website/_redirects` sends the old `/account`, `/confirmed` and `/reset-password` links to the home page.
- `website/build_deploy.py` stages an allowlist of static files into `build/site-deploy/` (refuses `.py`).
  `.github/workflows/website.yml` deploys it to the Cloudflare Pages project `flickcut` on every push to `main` that touches `website/`.

## 6. Cloud services

The desktop app and the website use no server of ours. The website is static, on Cloudflare Pages. Versions up to 0.1.19
had accounts on Supabase; that code isn't part of this copy.

- **Desktop flow**: Terms -> model setup -> app. At most `app.MAX_JOBS` (8) jobs run at a time.

## 7. Build, CI and tests

- **Packaging**: Nuitka native compilation + PyInstaller (`packaging/flickcut.spec`) + Inno Setup (`packaging/windows/flickcut.iss`), driven by `packaging/build.py`. `build.py` pins release URLs and SHA-256 digests (`TOOLS`) for bundled `ffmpeg`/`ffprobe`/`deno`/`appimagetool`, and shares dynamic `discover_runtime_modules()` rules with `flickcut.spec` so extracted modules (`studio_api`, `live_recorder`, `render_effects`) are picked up automatically. `flickcut.iss` stops running processes before install/uninstall, clears `_internal` via `[InstallDelete]`, and avoids resetting autostart on upgrades.
- **Microsoft Store**: `packaging/build.py --msix` packs `dist/Flickcut` with `packaging/msix/AppxManifest.xml` into an unsigned `.msix` (Windows SDK `makepri` + `makeappx`; Microsoft signs it after upload). Needs `FLICKCUT_VERSION` 1.0.0 or higher and, for an upload, `FLICKCUT_MSIX_NAME` / `FLICKCUT_MSIX_PUBLISHER` / `FLICKCUT_MSIX_PUBLISHER_DISPLAY` from Partner Center. `FlickcutStartup.exe` is a copy of the app that starts in the tray (a Store startup task can't pass arguments). Listing text: STORE_LISTING.md.
- **CI**: none any more; run `tests/run_ci.py` by hand.
- **Tests**: Fast, offline workflow `test_*.py` suites in `tests/`, isolated from real data by `tests/_isolate.py`. `tests/run_ci.py` runs every `tests/test_*.py` script in CI with zero skipped suites (`testdata/` fixture and slow moment-quality suites were removed; owner evaluates moment quality and consistency directly per [ADR-006](decisions/ADR-006-lean-ai-tests-and-owner-quality-gate.md)).
- **Benchmark**: `benchmark/` measures moment finding on unseen streams (`benchmark/PROTOCOL.md`).
- **Swipe test**: `benchmark/swipe/` (blind deck of clips played from YouTube, like/dislike + reasons; `server.py` on port 8771, `report.py`). A person's rating comes before the benchmark number.

## 8. Naming & installer identity

Every module, env var (`FLICKCUT_*`), SQLite DB (`data/flickcut.db`), logger (`flickcut.*`), launcher (`FlickCut.vbs`), and packaging file (`packaging/flickcut.spec`, `packaging/windows/flickcut.iss`) uses **FlickCut**. Only the Inno Setup `AppId` GUID (`{7C4B1E2A-5D3F-4A8E-9B61-AF2026D3E5C1}`) stays constant across versions so Windows upgrades overwrite existing installs cleanly in place ([ADR-002](decisions/ADR-002-naming-and-installer-identity.md)).
