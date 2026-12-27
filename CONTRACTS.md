# Module Contracts

The fixed boundaries between FlickCut's pipeline modules. If you change one of these signatures or behaviours,
update every caller and the tests in the same change.

```
hype.py (when)  ->  facecam.py (where is the camera)  ->  captions.py (what is said)  ->  render.py (1080x1920 video)
                              bot.make_short() runs the chain for one moment
```

---

## `layout_types.py`: shared types (stdlib only)

Canvas: `CANVAS_W, CANVAS_H = 1080, 1920`. Safe zone for faces and subtitles (Shorts buttons and title):
`SAFE_TOP=220`, `SAFE_BOTTOM=1540`, `SAFE_LEFT=60`, `SAFE_RIGHT=960`.

| Type | Fields (short) |
| :--- | :--- |
| `Box` | `x, y, w, h` in **source** pixels; `.cx`, `.cy`, `.clamp(W, H)` |
| `LayoutPlan` | `mode` (`"split"`, `"dualcam"`, `"fullcam"`, `"gameplay"`), `src_w`, `src_h`, `cam`, `cam2`, `face`, `face2`, `track` / `track2` (`[(t, cx, cy)]`), `content_focus_x`, `confidence`, `face_kind`, `debug` |
| `Geometry` | where things go on the **canvas**: `mode`, `cam_rect`, `content_rect`, `caption_y`, `caption_max_w`, `hook_y` |
| `Word` | `start`, `end` (seconds from the clip start), `text` (display-ready), `prob` |
| `Transcript` | `language`, `words`, `script` (`"latin"`, `"cjk"`, ...), `debug` |
| `Moment` | `peak`, `start`, `end` (seconds from the stream start), `score` (comparable within one stream), `reasons` |

---

## `hype.py`: when to clip

```python
find_moments(*, duration, chat=None, audio=None, heatmap=None, max_per_hour=6, min_gap=90,
             clip_len=(20, 60), min_score=None, limit=None, events=True, use_audio=True, use_chat=True,
             transcribe_fn=None, comments=None, clips=None, taste=None, verify=None) -> list[Moment]
file_features(path, *, events=True, progress=None) -> dict[str, np.ndarray]
class LiveHype:  feed_audio(t0, samples) / feed_chat(msg) / poll(now) -> moments, take_near(), accept(...)
```

- `find_moments` picks the best moments of a finished stream, sorted by time. The score decides how many; the rank
  blend (`RANK_BLEND`) decides which. `taste` and `verify` may re-order a 2x candidate pool but never change the count.
- `LiveHype` works on a stream that is still live, with bounded memory.
- Any change here must pass `benchmark/PROTOCOL.md`.

## `facecam.py`: where the camera is

```python
analyze_layout(video_path, *, samples=16, debug_dir=None, prior=None) -> LayoutPlan
reaction_score(video_path, *, fps=3.0, max_seconds=20.0) -> dict | None     # face reaction 0..1
motion_score(video_path, *, fps=6.0, max_seconds=20.0) -> dict | None       # sudden picture change
ensure_models(names=("yunet", "anime")) -> dict[str, Path | None]
```

- OpenCV + numpy + onnxruntime only (no torch).
- Never raises for analysis problems (falls back to `"gameplay"`); raises `RuntimeError` only when the video cannot be read.
- Pass the previous clip's plan as `prior` to keep one stream's layout consistent.
- A portrait source (narrower than tall: phone video, TikTok live, a clip that is already vertical) is never `"split"` /
  `"dualcam"`: a big face gives `"fullcam"`, anything else `"gameplay"` (render shows it whole).

## `captions.py`: what is said

```python
transcribe(media, *, language=None, model=None, initial_prompt=None, script_hint=None, profile=None,
           start=0.0, duration=None, beam_size=5, time_budget_s=None, fill_gaps=True, hotwords=None,
           context_title="") -> Transcript
make_profile(...) / refine_profile(...)          # one profile per stream, so every clip looks the same
build_ass(transcript, out_path, geometry, *, style=None) -> Path
```

- faster-whisper `large-v3-turbo` on CPU or NVIDIA GPU (`gpu.py`).
- `transcribe` never raises because of bad audio; it returns an empty `Transcript` instead. Word times are relative to `start`.
- `build_ass` writes subtitles for the 1080x1920 canvas. An empty transcript gives a valid empty file.

## `render.py` & `render_effects.py`: the finished video

```python
layout_geometry(plan, *, split_bg=False) -> Geometry
render_short(src, plan, out, *, ass_path=None, hook_text=None, watermark=None, zooms=None, sfx=None,
             text_overlays=None, split_bg_path=None, sfx_custom_dir=None, out_quality="1080p30",
             start=0.0, duration=None, fps=30, info=None, loudnorm=True, crf=20, preset="veryfast",
             encoder="x264", track_timebase="auto", min_duration=MIN_CLIP_S, verify_fonts=True,
             font_retries=2) -> Path
```

- Output: H.264 + AAC MP4 at **1080x1920**, always the full clip length (missing audio is padded with silence).
- `encoder="auto"` uses the NVIDIA encoder when it works and falls back to libx264 on any GPU error.
- Raises `ValueError` when less than `min_duration` of video is left after `start`.
- Live Studio save chain: `render_short` / `apply_canvas_edits` (`render.py`) -> `apply_hits` -> `add_freezes` -> `apply_cuts` ->
  `apply_speed_segments` -> `add_cold_open` (skipped when there are freezes) -> `apply_finish` (`render_effects.py`, re-exported by `render.py` so callers and tests using `render.*` stay unchanged).
- Studio preview video `<clip>_edit/base.mp4` = the clip with subtitles, without zooms/sounds/text. After a save that
  changes it (with a trim or effects) it is made again in the background (`app.BASE_BUSY`); `GET .../base_video` waits
  for that (up to `BASE_WAIT_S`) so the Studio never shows the old subtitles. "Redo subtitles" (`POST .../transcribe`)
  stores the new words at once and marks `transcript.json` `base_stale`, so the next save remakes base.mp4 even when
  the Studio was closed in between.
- `apply_hits(src, out, hits)`: hits `{t, kind: shake|flash|shakeflash|glitch|rgb|blur|vhs, dur <= 8, strength 0.3..1.5}`
  (`clean_hits`, `HIT_KINDS` = default lengths), stored as `hits` in `edits.json`; audio is copied unchanged. The Studio
  preview uses the same maths (`evalHitAt`; rgb/glitch/vhs via the SVG filter `#fc-rgbsplit`, VHS scan lines via
  `#ed-hit-scan`). Velocity = two speed segments (0.5x then 2x).
- `add_freezes(src, out, freezes)`: freezes `{t, dur 0.3..5}` (`clean_freezes`, max 6) hold the frame at `t` and pad the
  sound with silence, so the clip gets longer by the sum of `dur`. Later cuts/speeds move with `shift_for_freezes(items,
  freezes)`. Stored as `freezes` in `edits.json`; the preview pauses playback for `dur` (`freezePreview`).
- Text overlays (`text_overlays`, max 24): `anim` none|pop|fade|type (typewriter, `render_text_callout_png(visible_chars=)`)|
  bounce|shake (looping PNG sequences). A sticker is an overlay with `sticker: <id>` (uploaded image: PNG/JPG/WebP/GIF,
  GIFs loop; `app._sanitize_texts` resolves it to `image`) or an emoji-only `text`. Sticker files: `GET /api/stickers`,
  `POST /api/stickers/upload` (<= 15 MB, max 200), `DELETE /api/stickers/<id>`, `GET /api/stickers/<id>/image`; stored
  in `stickers/` next to the user's `backgrounds/`.
- `merge_clips(srcs, out, *, transition="cut"|"auto"|[names], whoosh=True, whoosh_path=None, out_quality=None,
  encoder="auto", info=None) -> Path` joins 2+ finished Shorts (scaled to 1080x1920, one fps, silence for clips without
  sound) with `MERGE_TRANSITIONS` (cut, flash, whip, zoom, pixel, fade) and an optional whoosh at each join. Used by
  `POST /api/review/merge` (background job, poll `GET /api/review/merge/<id>`); the result is a new clip (`kind: merge`).
- `render_ranking_pngs(out_dir, *, headline, hook="", labels) -> list[Path]`: one full-frame overlay per clip in play
  order for the ranking layout (countdown: first clip is #n, last is #1; list shows #1 on top, the playing entry in green).
  Passed to `merge_clips(..., overlays=...)`; the merge API takes `ranking: {headline, hook, labels}`.

## `bot.py` & `live_recorder.py`: one clip, end to end

```python
make_short(stream, state, raw, ev, out, cfg=None) -> dict
```

Camera detection -> subtitles -> snap to word and sentence edges -> render. `bot.py` also owns downloading, clip
length presets (`short` 15-45 s, the default; `standard` 20-60 s), `DvrCatchUp`, and the CLI. Live stream segment
recording and watcher helpers (`LiveRecorder`, `LiveRecordingAudio`, `LiveLook`, `ClipNowWatcher`) live in
`live_recorder.py`.

## `app.py` & `studio_api.py`: desktop server & Live Studio API

- `studio_api.py` holds the Live Studio Flask Blueprint (`/api/review/<name>/*`) and Studio sanitizers/helpers extracted
  from `app.py`, sharing `BASE_GEN` / `BASE_BUSY` state and host helpers (`read_json`, `write_json`, `current_paths`).
- `paths.py` provides `LocalPaths` / `local_paths()`, atomic `read_json` / `write_json` (Windows lock retries), and
  `find_tool(name)` (`ffmpeg`, `ffprobe`, `deno`).
- `app.py` serves `static/` (`index.html`, `app.css`, `app.js`, `studio.js`) under a strict `script-src 'self'` CSP.

---

## `llm.py` + `clipcopy.py`: what a clip is about

```python
llm.available() -> bool; llm.has_vision() -> bool; llm.lora_path() -> Path | None
llm.chat(system, user, *, schema=None, max_tokens=300, temperature=0.7, images=None) -> str | None
clipcopy.prompt(transcript, *, name=None, stream_title="", kind="", cues=None, chat=None, n_frames=0)
    -> {"system", "user", "schema", "lines", "topics", "corpus", "words", "stream_title"}  # exact model input (app + training)
clipcopy.check(raw, prompt, *, name=None, seen_frames=False) -> dict      # a raw answer checked against the clip
clipcopy.understand(transcript, *, name=None, stream_title="", kind="", cues=None, chat=None, frames=None) -> dict | None
clipcopy.for_clip(transcript, *, name=None, used=None, **understand_kw) -> {"titles", "hook", "label", "about"} | None
bot.clip_frames(video, n=3, width=384) -> list[bytes]          # JPEG frames for clips nobody speaks in
```

- `llm.py` runs llama.cpp's `llama-server.exe` (Vulkan build, `models/llm/llama-vulkan/`, SHA-256 verified against `ENGINE_SHA256` on download) with Qwen3.5-2B Q4_K_M (`models/llm/qwen35-2b/`, + `mmproj-F16.gguf` vision part) on 127.0.0.1 with a random key. One server is shared across processes via `DATA_DIR/locks/llm_server.*` (`llm_server.lock`, `llm_server.json`, `llm_server.touch`), started on first use and stopped after 3 idle minutes (`IDLE_STOP_S`). `FLICKCUT_LLM=0` turns it off (tests do), `FLICKCUT_LLM_GPU=0` forces CPU. If `clip-lora.gguf` (Flickcut's own ~22 MB fine-tune) sits next to the model it is loaded with `--lora`; `FLICKCUT_LLM_LORA=0` leaves it out, `FLICKCUT_LLM_LORA=<path>` picks another file (comparisons).
- The model also writes its own `title` (name + what happens + twist, as viral clip channels do); it is kept only if
  most of its words occur in the clip, it is not a copy of the stream title, it is not first person and it is clean,
  and then it is the first title option.
- Fine-tuning lives in `tools/train_llm/` (own venv `.venv-train/`, data in gitignored `data/train_llm/`):
  `make_inputs.py` (Shorts captions -> transcripts), teacher labels in `labels.jsonl` checked by `check_labels.py`
  with the app's own checks, `train.py` (QLoRA on `Qwen/Qwen3.5-2B`, 20% held out by id hash), `convert.py`
  (llama.cpp's converter -> `clip-lora.gguf`), `evaluate.py` (held-out scores, base vs fine-tune). What the data
  taught is in `docs/VIRAL_PLAYBOOK.md`.
- `clipcopy.understand`: the model only *picks and describes* (numbered transcript lines -> `best_line`, topic from a
  list of words that occur in the clip, `event` = "<verb>s ...", `mood`, `label`, `standalone`/`interest` 0-10). Code
  checks every answer against the clip (grounding, no he/she, no first person) and builds titles from fixed patterns
  (`titles`, `hook`, `label`). None / empty fields = keep the old titles.
- Wired in `bot.build_metadata` (content titles first, the usual ones fill the options; chat lines and timestamped
  comments around the moment come in via `ClipEvent.context` from `moment_context`). Saved on the clip as `label`
  (Ranking default) and `about`. Existing clips: `POST /api/review/<name>/smart-titles`.

---

## Tests

`tests/run_ci.py` runs every `tests/test_*.py` workflow suite offline with zero skipped files, no `testdata/` fixtures,
and no 2 GB models (`tests/_isolate.py` isolates test state from real user data). Moment quality and consistency are
evaluated directly by the owner (`benchmark/PROTOCOL.md`).
