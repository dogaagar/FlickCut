var $ = globalThis.$ || (s => document.querySelector(s));

/* ---------- Live Studio (3-Pane Editor) ---------- */
const ED = {
  name: null, title: "", duration: 30, trimStart: 0, trimEnd: 30, peakRel: null, hypeKind: "", hypeScore: null,
  videoUrl: "", baseUrl: "", rawFrameUrl: "", mode: "preview",
  hasRaw: false, detectedLayout: "gameplay", layout: "auto", captionStyle: "classic",
  captionsEnabled: true, captionSize: "normal", hookText: "", splitBgVideo: "",
  autoCamNorm: null, camOverride: null, showCropGuide: true, gameFocusX: null, captionPos: "normal",
  framing: null, frameT: null, subShift: 0, language: "", cuts: [], cutStart: null,
  zooms: [], sfx: [], texts: [], speeds: [], hits: [], freezes: [], words: [], subLines: [], wordsEdited: false, forceBurnSubs: false,
  crop: {fx: 0.5, fy: 0.42, zoom: 1.45, hold_s: 1.2, in_s: 0.35, out_s: 0.5, ease: "smooth"}, selZoom: -1, waveBars: [], previewStopAt: null,
  dirty: false, rendering: false,
  sfxCatalog: [], sfxCat: "pinned", sfxQuery: "",
  undoStack: [], redoStack: [],
  captionLayout: "short", captionKeywords: false, recipe: null, autoLast: null, channel: "", wordMode: false, wordSel: null,
  wordAnchor: null, facePath: null, hoverAnim: null, hoverHit: null, hoverFilter: null, ui: "full",
  rafId: null, lastPlayT: 0, activeAudios: [], previewAudio: null, badgeTimer: null, announceTimer: null,
};
const clamp = (v, lo, hi) => Math.max(lo, Math.min(hi, v));
const fmtT = s => {
  s = Math.max(0, Number(s) || 0);
  const m = Math.floor(s / 60), rem = Math.floor(s % 60);
  return `${String(m).padStart(2, "0")}:${String(rem).padStart(2, "0")}`;
};
/* Same, with tenths of a second ("00:12.4") for trimming and the playhead */
const fmtTP = s => {
  const ds = Math.round(Math.max(0, Number(s) || 0) * 10);
  const m = Math.floor(ds / 600), sec = Math.floor((ds % 600) / 10), d = ds % 10;
  return `${String(m).padStart(2, "0")}:${String(sec).padStart(2, "0")}.${d}`;
};
const ED_FRAME = 1 / 30;               // one video frame (Shorts are 30 or 60 fps; 1/30 s always moves the picture)
// Zoom lives in the Look tab: the zoom frame shows while the user works in its Zoom part or has a zoom selected
const edZoomTabOn = () => $("#ed-tab-subs")?.getAttribute("aria-selected") === "true"
  && (!!ED.zoomFocus || (ED.selZoom >= 0 && ED.selZoom < ED.zooms.length));
const edVid = $("#ed-video");
const edScrub = $("#ed-scrub");

function syncRangeSlider(el, valueText = null) {
  if (!el || el.type !== "range") return;
  el.style.setProperty("--attr-min", el.min !== "" ? el.min : "0");
  el.style.setProperty("--attr-max", el.max !== "" ? el.max : "100");
  el.style.setProperty("--control-value", el.value !== "" ? el.value : "50");
  if (valueText != null) el.setAttribute("aria-valuetext", valueText);
}
function syncAllSliders(root = document) {
  root.querySelectorAll('input[type="range"]').forEach(el => syncRangeSlider(el));
}
document.addEventListener("input", e => {
  if (e.target && e.target.type === "range") syncRangeSlider(e.target);
});

function announceDrag(msg) {
  const el = $("#ed-live-announce");
  if (!el) return;
  el.textContent = msg;
  clearTimeout(ED.announceTimer);
  ED.announceTimer = setTimeout(() => { if (el.textContent === msg) el.textContent = ""; }, 1100);
}

function activeCrop() {
  if (ED.selZoom >= 0 && ED.selZoom < ED.zooms.length) return ED.zooms[ED.selZoom];
  ED.selZoom = -1;
  return ED.crop;
}
function ensureActiveZoom(withUndo = true) {
  if (ED.selZoom >= 0 && ED.selZoom < ED.zooms.length) return ED.zooms[ED.selZoom];
  if (ED.zooms.length >= 16) return ED.zooms[ED.zooms.length - 1];
  if (withUndo) pushUndo();
  const t = Number(clamp(edVid.currentTime || 0, 0, Math.max(0, ED.duration - 0.25)).toFixed(2));
  const r = cropRectNorm(ED.crop);
  const cue = {
    t, zoom: Number(r.z.toFixed(2)),
    in_s: clamp(Number($("#insp-smooth").value) || 0.35, 0.08, 2.0),
    hold_s: clamp(Number(ED.crop.hold_s) || 1.2, 0.2, 5.0),
    out_s: clamp(Number($("#insp-out").value) || 0.5, 0.10, 2.5),
    ease: ED.crop.ease || "smooth",
    fx: Number(r.fx.toFixed(4)), fy: Number(r.fy.toFixed(4)), target: "canvas",
  };
  ED.zooms.push(cue);
  ED.zooms.sort((a, b) => a.t - b.t);
  ED.selZoom = ED.zooms.indexOf(cue);
  return cue;
}
function cropRectNorm(c) {
  const z = clamp(Number(c?.zoom) || 1.45, 1.10, 2.20);
  const w = 1 / z;
  const left = clamp((Number(c?.fx ?? 0.5)) - w / 2, 0, 1 - w);
  const top = clamp((Number(c?.fy ?? 0.42)) - w / 2, 0, 1 - w);
  return {z, w, left, top, fx: left + w / 2, fy: top + w / 2};
}
function syncInspectorZoomSliders() {
  const c = activeCrop();
  const z = clamp(Number(c.zoom) || 1.45, 1.10, 2.20);
  const hold = clamp(Number(c.hold_s) || 1.2, 0.2, 5.0);
  const sm = clamp(Number(c.in_s) || 0.35, 0.08, 2.0);
  const so = clamp(Number(c.out_s) || 0.5, 0.1, 2.5);
  $("#insp-out").value = so.toFixed(2);
  $("#insp-out-val").textContent = `${so.toFixed(2)}s`;
  syncRangeSlider($("#insp-out"), `${so.toFixed(2)} seconds zoom out`);
  document.querySelectorAll("#insp-ease-seg [data-zease]").forEach(b => b.classList.toggle("on", b.dataset.zease === (c.ease || "smooth")));
  const sEl = $("#insp-scale"), hEl = $("#insp-hold"), mEl = $("#insp-smooth");
  sEl.value = z.toFixed(2);
  $("#insp-scale-val").textContent = `${z.toFixed(2)}x`;
  syncRangeSlider(sEl, `${z.toFixed(2)}x zoom`);
  hEl.value = hold.toFixed(1);
  $("#insp-hold-val").textContent = `${hold.toFixed(1)}s`;
  syncRangeSlider(hEl, `${hold.toFixed(1)} seconds hold`);
  mEl.value = sm.toFixed(2);
  $("#insp-smooth-val").textContent = `${sm.toFixed(2)}s`;
  syncRangeSlider(mEl, `${sm.toFixed(2)} seconds smoothing`);
  const lbl = $("#ed-zoom-active-lbl");
  if (lbl) {
    lbl.textContent = (ED.selZoom >= 0 && ED.zooms[ED.selZoom])
      ? `Editing Zoom #${ED.selZoom + 1} @ ${fmtT(ED.zooms[ED.selZoom].t)}`
      : `Zoom at ${fmtT(edVid.currentTime || 0)}`;
  }
  const peakT = ED.peakRel != null ? Math.max(0, ED.peakRel - 0.15) : Math.min(2.0, ED.duration * 0.3);
  const hasPeak = ED.zooms.some(zm => Math.abs(zm.t - peakT) <= 0.85);
  const pp = $("#ed-peak-punch");
  if (pp) pp.checked = hasPeak;
}
$("#insp-scale").addEventListener("input", e => {
  if (ED.mode === "final") setEditorMode("preview", true);
  const v = Number(e.target.value);
  $("#insp-scale-val").textContent = `${v.toFixed(2)}x`;
  syncRangeSlider(e.target, `${v.toFixed(2)}x zoom`);
  const zc = ensureActiveZoom(true);
  const r = cropRectNorm(zc);
  commitCropChange(r.fx, r.fy, v, true);
});
$("#insp-hold").addEventListener("input", e => {
  if (ED.mode === "final") setEditorMode("preview", true);
  const v = Number(e.target.value);
  $("#insp-hold-val").textContent = `${v.toFixed(1)}s`;
  syncRangeSlider(e.target, `${v.toFixed(1)} seconds hold`);
  const c = ensureActiveZoom(true);
  c.hold_s = v;
  renderZoomList(); markEdDirty();
});
$("#insp-smooth").addEventListener("input", e => {
  if (ED.mode === "final") setEditorMode("preview", true);
  const v = Number(e.target.value);
  $("#insp-smooth-val").textContent = `${v.toFixed(2)}s`;
  syncRangeSlider(e.target, `${v.toFixed(2)} seconds zoom in`);
  const c = ensureActiveZoom(true);
  c.in_s = v;
  renderZoomList(); markEdDirty();
});
$("#insp-out").addEventListener("input", e => {
  if (ED.mode === "final") setEditorMode("preview", true);
  const v = Number(e.target.value);
  $("#insp-out-val").textContent = `${v.toFixed(2)}s`;
  syncRangeSlider(e.target, `${v.toFixed(2)} seconds zoom out`);
  const c = ensureActiveZoom(true);
  c.out_s = v;
  renderZoomList(); markEdDirty();
});
$("#insp-ease-seg").addEventListener("click", e => {
  const b = e.target.closest("[data-zease]");
  if (!b || !ED.name) return;
  if (ED.mode === "final") setEditorMode("preview", true);
  pushUndo();
  ED.crop.ease = b.dataset.zease;
  const c = ensureActiveZoom(false);
  c.ease = b.dataset.zease;
  document.querySelectorAll("#insp-ease-seg [data-zease]").forEach(x => x.classList.toggle("on", x === b));
  renderZoomList(); markEdDirty(); applyLiveFrame(edVid.currentTime || 0);
});
$("#ed-peak-punch").addEventListener("change", e => {
  const peakT = Number(clamp(ED.peakRel != null ? Math.max(0, ED.peakRel - 0.15) : Math.min(2.0, ED.duration * 0.3), 0, Math.max(0, ED.duration - 0.25)).toFixed(2));
  pushUndo();
  if (e.target.checked) {
    const r = cropRectNorm(activeCrop());
    const cue = {t: peakT, zoom: 1.50, in_s: 0.35, hold_s: 1.3, out_s: 0.55, ease: "smooth", fx: Number(r.fx.toFixed(4)), fy: Number(r.fy.toFixed(4)), target: "canvas"};
    ED.zooms.push(cue);
    ED.zooms.sort((a, b) => a.t - b.t);
    ED.selZoom = ED.zooms.indexOf(cue);
    seekTimeline(peakT);
    toast(`Zoom added at ${fmtT(peakT)}`, true);
  } else {
    ED.zooms = ED.zooms.filter(zm => Math.abs(zm.t - peakT) > 0.85);
    ED.selZoom = ED.zooms.length ? 0 : -1;
    toast("Zoom removed", true);
  }
  renderZoomList(); markEdDirty(); updateCropBoxUI(); applyLiveFrame(edVid.currentTime || 0);
});
$("#ed-crop-guide-on").addEventListener("change", e => {
  ED.showCropGuide = !!e.target.checked;
  updateCropBoxUI();
});
$("#ed-title-input").addEventListener("input", e => {
  ED.title = e.target.value;
  markEdDirty();
  renderTitleOptions();
});
// Clicking the title opens a small panel under it with the other title ideas; it closes when editing ends.
function renderTitleOptions() {
  const el = $("#ed-title-opts");
  if (!el) return;
  const cur = ($("#ed-title-input").value || "").trim();
  const opts = (ED.titleOptions || []).filter(Boolean);
  el.innerHTML = `<div class="title-opts-head"><span>${opts.length > 1 ? "Title ideas" : "Title"}</span><span class="tnum">${cur.length}/100</span></div>` +
    (opts.length > 1 ? opts.map((t, k) =>
      `<button type="button" class="title-opt${t.trim() === cur ? " on" : ""}" data-topt="${k}" title="Use this title">${esc(t)}</button>`).join("") : "");
}
const edTitleWrap = $(".ed-title-wrap");
function setTitleEditing(on) {
  if (on) renderTitleOptions();
  edTitleWrap.classList.toggle("editing", on);
}
$("#ed-title-input").addEventListener("focus", () => setTitleEditing(true));
edTitleWrap.addEventListener("focusout", e => { if (!edTitleWrap.contains(e.relatedTarget)) setTitleEditing(false); });
$("#ed-title-input").addEventListener("keydown", e => {
  if (e.key === "Enter" || e.key === "Escape") { e.preventDefault(); e.target.blur(); }
  else if (e.key === "ArrowDown") { const b = $("#ed-title-opts .title-opt"); if (b) { e.preventDefault(); b.focus(); } }
});
$("#ed-title-opts").addEventListener("mousedown", e => e.preventDefault());   // keep the title focused while picking
$("#ed-title-opts").addEventListener("click", e => {
  const b = e.target.closest("[data-topt]");
  if (!b) return;
  const t = ED.titleOptions[Number(b.dataset.topt)];
  if (!t) return;
  $("#ed-title-input").value = t;
  ED.title = t;
  markEdDirty();
  $("#ed-title-input").blur();
  setTitleEditing(false);
});

function edSnapshot() {
  return JSON.stringify({
    title: ED.title, trimStart: ED.trimStart, trimEnd: ED.trimEnd, layout: ED.layout, splitBgVideo: ED.splitBgVideo,
    captionStyle: ED.captionStyle, captionsEnabled: ED.captionsEnabled, captionSize: ED.captionSize,
    hookText: ED.hookText, zooms: ED.zooms, sfx: ED.sfx, texts: ED.texts, speeds: ED.speeds, hits: ED.hits, freezes: ED.freezes,
    camOverride: ED.camOverride, subLines: ED.subLines, wordsEdited: ED.wordsEdited,
    selZoom: ED.selZoom, gameFocusX: ED.gameFocusX, captionPos: ED.captionPos, subShift: ED.subShift, cuts: ED.cuts,
    finish: ED.finish, captionLayout: ED.captionLayout, captionKeywords: ED.captionKeywords, recipe: ED.recipe,
  });
}
function syncUndoButtons() {
  $("#ed-undo").disabled = ED.undoStack.length === 0;
  $("#ed-redo").disabled = ED.redoStack.length === 0;
}
function pushUndo() {
  ED.undoStack.push(edSnapshot());
  if (ED.undoStack.length > 30) ED.undoStack.shift();
  ED.redoStack = [];
  syncUndoButtons();
}
function applySnapshot(raw) {
  const s = JSON.parse(raw);
  ED._undoArmed = null;
  ED.selMulti = []; ED.selCue = null;                // the restored effects are new objects
  ED.title = s.title ?? ED.title;
  $("#ed-title-input").value = ED.title;
  ED.trimStart = s.trimStart; ED.trimEnd = s.trimEnd; ED.layout = s.layout; ED.splitBgVideo = s.splitBgVideo || "";
  ED.captionStyle = s.captionStyle; ED.captionsEnabled = s.captionsEnabled; ED.captionSize = s.captionSize;
  ED.hookText = s.hookText; ED.zooms = s.zooms; ED.sfx = s.sfx;
  ED.texts = s.texts || []; ED.speeds = s.speeds || []; ED.hits = s.hits || []; ED.freezes = s.freezes || []; ED.camOverride = s.camOverride || null;
  ED.subLines = s.subLines; ED.wordsEdited = s.wordsEdited;
  ED.gameFocusX = s.gameFocusX ?? null; ED.captionPos = s.captionPos ?? "normal"; ED.subShift = s.subShift || 0;
  ED.cuts = s.cuts || []; ED.cutStart = null; renderCuts();
  ED.finish = s.finish || defaultFinish(); renderFinishUI();
  ED.captionLayout = s.captionLayout || "short"; ED.captionKeywords = !!s.captionKeywords; ED.recipe = s.recipe || null;
  ED.autoLast = null; renderAutoStrip(); renderRecipeCards();
  refreshFraming();
  ED.selZoom = (s.selZoom >= 0 && s.selZoom < ED.zooms.length) ? s.selZoom : -1;
  renderZoomList(); renderSfxActive(); renderTextList(); renderSpeedList(); renderHitList(); renderFreezeList(); renderSubEditor(); updateCamCropUI();
  updateTrimUI(); updateCropBoxUI(); markEdDirty();
  // undone all the way back to what's saved: nothing left to save
  if (ED.savedSnap && edSnapshot() === ED.savedSnap) { ED.dirty = false; updateEdStatus(); updateStaleChip(); }
  applyLiveFrame(edVid.currentTime || 0); syncUndoButtons();
}
/* Typing in a box or dragging a slider makes ONE undo step (taken just before the first change), not one per letter.
   Capture phase, so the snapshot is taken before the field's own handler changes ED. */
const ED_UNDO_FIELDS = "#ed-cap-size-rng, #ed-cap-pos-rng, #ed-title-input, #ed-hook, #ed-sub-list [data-sub-idx], #ed-txt-list input, #ed-sfx-active input[type=range], #ed-spd-list input[type=range], #ed-color-card input[type=range], #ed-music-card input[type=range]";
(() => {
  const sec = document.querySelector('section[data-view="editor"]');
  if (!sec) return;
  sec.addEventListener("input", e => {
    const f = e.target.closest?.(ED_UNDO_FIELDS);
    if (!f || !ED.name || ED._undoArmed === f) return;
    pushUndo();
    ED._undoArmed = f;
  }, true);
  const disarm = e => { const a = ED._undoArmed; if (a && (e.target === a || !sec.contains(a))) ED._undoArmed = null; };
  sec.addEventListener("change", disarm, true);
  sec.addEventListener("focusout", disarm, true);
})();
function undoEd() { if (!ED.undoStack.length) return; ED.redoStack.push(edSnapshot()); applySnapshot(ED.undoStack.pop()); }
function redoEd() { if (!ED.redoStack.length) return; ED.undoStack.push(edSnapshot()); applySnapshot(ED.redoStack.pop()); }

function updateTrimUI() {
  const dur = Math.max(1, ED.duration || 1);
  const ts = clamp(ED.trimStart, 0, Math.max(0, dur - 1));
  const te = clamp(ED.trimEnd || dur, ts + 1, dur);
  const isTrimmed = ts > 0.03 || te < dur - 0.03;
  // the length you'll get: the kept part minus what's cut out of it
  const cutOut = (ED.cuts || []).reduce((n, c) => n + Math.max(0, Math.min(te, c.t + c.dur) - Math.max(ts, c.t)), 0);
  $("#ed-trim-lbl").textContent = isTrimmed ? `Trimmed to ${(te - ts - cutOut).toFixed(1)} s` : "";
  $("#ed-trim-info").classList.toggle("hidden", !isTrimmed);
}
function stopPreviewAudios() {
  try { $("#ed-music-audio").pause(); } catch {}
  ED.activeAudios.forEach(a => { try { a.pause(); a.currentTime = 0; } catch {} });
  ED.activeAudios = [];
  if (ED.previewAudio) { try { ED.previewAudio.pause(); ED.previewAudio.currentTime = 0; } catch {} ED.previewAudio = null; }
}
function stopEditorPlayback() {
  try { edVid.pause(); edVid.playbackRate = 1.0; } catch {}
  stopPreviewAudios();
  if (ED.rafId) { cancelAnimationFrame(ED.rafId); ED.rafId = null; }
}
function evalSpeedAt(t) {
  for (const s of ED.speeds) {
    const a = Number(s.t) || 0, b = a + (Number(s.dur) || 2.0);
    if (t >= a && t < b) return clamp(Number(s.rate) || 1.0, 0.5, 2.0);
  }
  return 1.0;
}
function playOneSfx(sfxId, gainDb = -4, isLibPreview = false) {
  const url = `/api/sfx/${encodeURIComponent(sfxId)}/audio`;
  if (isLibPreview) {
    if (ED.previewAudio && ED.previewAudio._sid === sfxId && !ED.previewAudio.paused) {
      ED.previewAudio.pause(); ED.previewAudio = null; return;
    }
    if (ED.previewAudio) { try { ED.previewAudio.pause(); } catch {} }
  }
  const a = new Audio(url);
  a._sid = sfxId;
  a.volume = clamp(Math.pow(10, (Number(gainDb) || -4) / 20), 0.05, 1.0);
  a.play().catch(() => {});
  if (isLibPreview) {
    ED.previewAudio = a;
    a.onended = () => { if (ED.previewAudio === a) ED.previewAudio = null; };
  } else {
    ED.activeAudios.push(a);
    a.onended = () => { ED.activeAudios = ED.activeAudios.filter(x => x !== a); };
  }
}
function flashLiveBadge(text) {
  const b = $("#ed-live-badge");
  b.textContent = text; b.classList.remove("hidden"); b.classList.add("active");
  clearTimeout(ED.badgeTimer);
  ED.badgeTimer = setTimeout(() => { b.classList.remove("active"); b.classList.add("hidden"); }, 950);
}
function sfxLabel(id) {
  const hit = ED.sfxCatalog.find(x => x.id === id);
  return hit ? hit.label : String(id || "").replace(/^custom_/, "").replace(/_/g, " ");
}
function markEdDirty() {
  ED.dirty = true;
  if (ED.mode === "final") setEditorMode("preview", true);
  updateEdStatus();
}
function updateEdStatus() {
  const applyBtn = $("#ed-apply");
  if (applyBtn && !ED.rendering) {
    applyBtn.classList.toggle("vermilion", !!ED.dirty);
    applyBtn.classList.toggle("primary", !ED.dirty);
    applyBtn.textContent = ED.dirty ? "Save changes" : "Saved";
    applyBtn.disabled = !ED.dirty;
  }
  updateTrimUI();
  renderEdMarkers();
  updateStaleChip();
}
/* The edit preview plays the last saved video underneath, so subtitle-look and layout changes only show after Save.
   Say so on the preview instead of letting it look like the change did nothing. */
const edSubsSig = () => JSON.stringify([ED.captionStyle, ED.captionsEnabled, ED.captionSize, ED.captionPos, ED.captionLayout, !!ED.captionKeywords]);
const edLayoutSig = () => JSON.stringify([ED.layout, ED.camOverride, ED.gameFocusX, ED.splitBgVideo, (ED.hookText || "").trim()]);
function rememberSavedLook() {
  ED.savedLook = {subs: edSubsSig(), layout: edLayoutSig()};
  ED.savedTimes = JSON.parse(JSON.stringify({ts: ED.trimStart || 0, te: ED.trimEnd || ED.duration || 0,
    cuts: ED.cuts || [], freezes: ED.freezes || [], speeds: ED.speeds || []}));
  ED._fmap = null;
  ED.savedSnap = edSnapshot();
  updateStaleChip();
}
function updateStaleChip() {
  const chip = $("#ed-stale-chip");
  if (!chip) return;
  const saved = ED.savedLook;
  const subs = !!saved && (saved.subs !== edSubsSig() || !!ED.wordsEdited);
  const lay = !!saved && saved.layout !== edLayoutSig();
  const show = ED.mode === "preview" && (subs || lay);
  chip.classList.toggle("hidden", !show);
  if (show) chip.textContent = subs && lay ? "Save to see subtitles + layout" : subs ? "Save to see subtitles" : "Save to see layout";
}
function updateCropBoxUI() {
  const box = $("#ed-cropbox");
  const isEditing = ED.selZoom >= 0 && ED.selZoom < ED.zooms.length;
  const r = cropRectNorm(activeCrop());
  box.style.left = `${(r.left * 100).toFixed(2)}%`;
  box.style.top = `${(r.top * 100).toFixed(2)}%`;
  box.style.width = `${(r.w * 100).toFixed(2)}%`;
  box.style.height = `${(r.w * 100).toFixed(2)}%`;
  box.classList.toggle("editing", isEditing);
  const hideBox = ED.mode === "final" || !edVid.paused || !ED.showCropGuide;
  const zoomTab = edZoomTabOn();
  box.classList.toggle("hidden-play", hideBox);
  box.classList.toggle("off-tab", !zoomTab);
  const stage = $("#ed-stage");
  stage.classList.toggle("playing", !edVid.paused);
  stage.classList.toggle("zoom-edit", zoomTab && !hideBox);
  stage.title = zoomTab && !hideBox
    ? (isEditing ? "Drag the frame to move this zoom · drag a corner or scroll to resize" : "Drag the frame to add a zoom here · drag a corner or scroll to resize")
    : "Click to play or pause";
  $("#ed-crop-tag").textContent = isEditing ? `#${ED.selZoom + 1} · ${r.z.toFixed(2)}x` : `Drag to zoom · ${r.z.toFixed(2)}x`;
  $("#ed-target-chip").textContent = ED.mode === "final"
    ? "Final"
    : !edVid.paused
      ? "Preview"
      : !zoomTab
        ? "Preview"
        : isEditing
          ? `Zoom #${ED.selZoom + 1} (${r.z.toFixed(2)}x)`
          : `New zoom (${r.z.toFixed(2)}x)`;
  $("#ed-new-zoom-mode").classList.toggle("hidden", !isEditing);
  syncInspectorZoomSliders();
}
function selectZoom(idx, jump = true) {
  if (idx < 0 || idx >= ED.zooms.length) {
    ED.selZoom = -1;
  } else {
    ED.selZoom = idx;
    if (jump) {
      edVid.pause(); stopPreviewAudios();
      seekTimeline(ED.zooms[idx].t);
    }
  }
  renderZoomList(); renderEdMarkers(); updateCropBoxUI();
}
function previewZoomCue(idx) {
  const z = ED.zooms[idx]; if (!z) return;
  ED.selZoom = idx;
  if (ED.mode === "final") setEditorMode("preview", true);
  const startT = clamp(z.t - 0.7, ED.trimStart, Math.max(ED.trimStart, ED.duration - 0.2));
  const span = (Number(z.in_s) || 0.16) + (Number(z.hold_s) || 1.1) + (Number(z.out_s) || 0.42);
  ED.previewStopAt = Math.min(ED.trimEnd || ED.duration, z.t + span + 0.45);
  seekEditor(startT);
  edVid.play().catch(() => {});
  renderZoomList(); renderEdMarkers(); updateCropBoxUI();
}
function activePlayDur() {
  if (ED.mode === "final" && isFinite(edVid.duration) && edVid.duration > 0.1) return edVid.duration;
  return Math.max(0.1, ED.duration || 1);
}
/* Final view: the saved video is trimmed, has cuts removed, freezes added and speed changes applied, so its clock
   differs from the timeline's (which always shows the original clip). Rebuild the same steps the server runs
   (trim -> freezes -> cuts -> speeds, maybe a short peak teaser in front) as a lookup table both ways. */
function edFinalMap() {
  const st = ED.savedTimes, vd = isFinite(edVid.duration) ? edVid.duration : 0;
  if (!st) return null;
  const key = `${vd.toFixed(2)}|${ED.duration}`;
  if (ED._fmap && ED._fmap.key === key) return ED._fmap;
  const ts = st.ts, te = Math.max(ts + 0.1, st.te || ED.duration || 1), len = te - ts;
  const fz = st.freezes.filter(f => ts + 0.05 < f.t && f.t < te - 0.05).map(f => ({t: f.t - ts, dur: clamp(Number(f.dur) || 1, 0.3, 5)}))
    .sort((a, b) => a.t - b.t);
  const afterFreeze = u => u + fz.reduce((n, f) => n + (f.t <= u ? f.dur : 0), 0);
  const cuts = st.cuts.map(c => [clamp(c.t - ts, 0, len), clamp(c.t + c.dur - ts, 0, len)]).filter(c => c[1] > c[0])
    .map(([a, b]) => [afterFreeze(a), afterFreeze(b)]);
  const afterCuts = v => {
    let rm = 0;
    for (const [a, b] of cuts) rm += v >= b ? b - a : v > a ? v - a : 0;
    return Math.max(0, v - rm);
  };
  const pre = u => afterCuts(afterFreeze(u));
  const spd = st.speeds.map(p => {
    const a = clamp(p.t - ts, 0, len), b = clamp(p.t + (Number(p.dur) || 0) - ts, 0, len);
    return {a: pre(a), b: pre(b), r: clamp(Number(p.rate) || 1, 0.5, 2)};
  }).filter(p => p.b > p.a + 0.01);
  const afterSpeed = w => w - spd.reduce((n, p) => n + Math.max(0, Math.min(w, p.b) - p.a) * (1 - 1 / p.r), 0);
  const fwd = u => afterSpeed(pre(u));
  // sample: source time -> saved time (freezes: the source time stands still while the saved video keeps going)
  const N = Math.min(20000, Math.max(200, Math.ceil(len / 0.01)));
  const src = [], out = [];
  for (let i = 0; i <= N; i++) {
    const u = len * i / N;
    src.push(u + ts); out.push(fwd(u));
  }
  // anything the saved video has on top (the peak teaser in front) shifts the whole thing
  const plain = !st.cuts.length && !st.speeds.length && !st.freezes.length;
  const extra = plain && vd > 0 ? Math.max(0, vd - out[out.length - 1]) : 0;
  const lead = extra > 0.3 ? extra : 0;
  ED._fmap = {key, src, out: out.map(x => x + lead), lead};
  return ED._fmap;
}
// timeline (original clip) time -> saved video time, and back
function savedTimeAt(t) {
  const m = edFinalMap();
  if (!m) return t;
  const {src, out} = m;
  if (t <= src[0]) return out[0];
  if (t >= src[src.length - 1]) return out[out.length - 1];
  let lo = 0, hi = src.length - 1;
  while (hi - lo > 1) { const mid = (lo + hi) >> 1; if (src[mid] <= t) lo = mid; else hi = mid; }
  const k = (t - src[lo]) / Math.max(1e-9, src[hi] - src[lo]);
  return out[lo] + (out[hi] - out[lo]) * k;
}
function sourceTimeAt(x) {
  const m = edFinalMap();
  if (!m) return x;
  const {src, out} = m;
  if (x <= out[0]) return src[0];
  if (x >= out[out.length - 1]) return src[src.length - 1];
  let lo = 0, hi = out.length - 1;   // last sample at or before x (a removed part maps to its end, a freeze to its frame)
  while (hi - lo > 1) { const mid = (lo + hi) >> 1; if (out[mid] <= x) lo = mid; else hi = mid; }
  const span = out[hi] - out[lo];
  return span < 1e-6 ? src[lo] : src[lo] + (src[hi] - src[lo]) * (x - out[lo]) / span;
}
// where the playhead sits on the timeline (original clip time) for a moment of the playing video
const tlHeadTime = (vt = edVid.currentTime || 0) => ED.mode === "final" ? sourceTimeAt(vt) : vt;
// seek from a timeline position: in the Final view go to the matching moment of the saved video
function seekTimeline(t) { seekEditor(ED.mode === "final" ? savedTimeAt(t) : t); }
function setEditorMode(mode, keepTime = true) {
  const wasFinal = ED.mode === "final";
  ED.mode = mode === "final" ? "final" : "preview";
  const wasPlaying = !edVid.paused;
  // keep the same moment, not the same clock reading: the two videos have different clocks
  const vt = edVid.currentTime || 0;
  const srcT = wasFinal ? sourceTimeAt(vt) : vt;
  const t = !keepTime ? 0 : (wasFinal === (ED.mode === "final") ? vt : ED.mode === "final" ? null : srcT);
  stopPreviewAudios();
  ED.previewStopAt = null;
  if (ED.mode === "final") edVid.playbackRate = 1.0;
  $("#ed-mode-preview").classList.toggle("on", ED.mode === "preview");
  $("#ed-mode-final").classList.toggle("on", ED.mode === "final");
  $("#ed-stage").classList.toggle("final-mode", ED.mode === "final");
  updateCropBoxUI();
  updateStaleChip();
  const wantedSrc = ED.mode === "final" ? ED.videoUrl : ED.baseUrl;
  if (edVid.getAttribute("src") !== wantedSrc) {
    if (!$("#ed-stage").classList.contains("loading")) setStageLoading(true, ED.mode === "final" ? "Loading saved video…" : "Loading preview…");
    edVid.src = wantedSrc;
    edVid.load();
    const seekGen = ED.seekGen || 0;
    edVid.addEventListener("loadedmetadata", () => {
      if (ED.mode === "preview" && isFinite(edVid.duration) && edVid.duration > 0.1) ED.duration = edVid.duration;
      const pd = activePlayDur();
      edScrub.max = pd.toFixed(2);
      ED._fmap = null;
      // a seek made while the video was loading (e.g. "play this zoom") wins over the old position
      const want = (ED.seekGen || 0) !== seekGen ? ED.pendingSeek : (t == null ? savedTimeAt(srcT) : t);
      edVid.currentTime = clamp(want ?? 0, 0, Math.max(0, pd - 0.02));
      ED.lastPlayT = edVid.currentTime;
      if (wasPlaying) edVid.play().catch(() => {});
      applyLiveFrame(edVid.currentTime);
    }, {once: true});
  } else {
    // same video as before (e.g. the clip was opened again): no load event will come, so don't leave "Loading" up
    if (edVid.readyState >= 2) setStageLoading(false);
    edScrub.max = activePlayDur().toFixed(2);
    applyLiveFrame(edVid.currentTime);
  }
}
function evalZoomAt(t) {
  let zSum = 0, fxNum = 0, fyNum = 0;
  for (const c of ED.zooms) {
    const t0 = Math.max(0, Number(c.t) || 0);
    const zAdd = clamp((Number(c.zoom) || 1.35) - 1, 0.03, 1.20);
    const inS = Math.max(0.06, Number(c.in_s) || 0.18);
    const holdS = Math.max(0.15, Number(c.hold_s) || 1.2);
    const outS = Math.max(0.10, Number(c.out_s) || 0.45);
    const t1 = t0 + inS, t2 = t1 + holdS, t3 = t2 + outS;
    let w = 0;
    const ease = c.ease || "smooth";
    if (t >= t0 && t <= t1) {
      const u = (t - t0) / inS;
      w = zAdd * (ease === "snap" ? Math.sin((Math.PI / 2) * u) : ease === "linear" ? u
        : ease === "bounce" ? 1 + 2.70158 * Math.pow(u - 1, 3) + 1.70158 * Math.pow(u - 1, 2) : 0.5 * (1 - Math.cos(Math.PI * u)));
    } else if (t > t1 && t <= t2) w = zAdd;
    else if (t > t2 && t <= t3) {
      const u = (t - t2) / outS;
      w = zAdd * (ease === "linear" ? 1 - u : 0.5 * (1 + Math.cos(Math.PI * u)));
    }
    if (w > 0) {
      zSum += w;
      fxNum += w * clamp(Number(c.fx ?? 0.5), 0, 1);
      fyNum += w * clamp(Number(c.fy ?? 0.42), 0, 1);
    }
  }
  const z = Math.min(2.2, 1 + zSum);
  const fx = zSum > 1e-5 ? (0.0001 * 0.5 + fxNum) / (0.0001 + zSum) : 0.5;
  const fy = zSum > 1e-5 ? (0.0001 * 0.42 + fyNum) / (0.0001 + zSum) : 0.42;
  return {z, fx, fy};
}
const TEXT_POS_Y = {top: 320 / 1920, center: 840 / 1920, bottom: 1380 / 1920};
function textXY(x) {
  return {px: x.x != null ? Number(x.x) : 0.5, py: x.y != null ? Number(x.y) : (TEXT_POS_Y[x.pos] ?? TEXT_POS_Y.top)};
}
function selectText(idx, scroll = false) {
  ED.selText = idx;
  document.querySelectorAll("#ed-txt-list .cue-card").forEach(c => c.classList.toggle("sel", Number(c.dataset.tidx) === idx));
  if (scroll) document.querySelector(`#ed-txt-list [data-tidx="${idx}"]`)?.scrollIntoView({block: "nearest"});
  renderLiveTextLayer(edVid.currentTime || 0);
}
function renderLiveTextLayer(t) {
  const layer = $("#ed-text-layer");
  if (!layer) return;
  if (ED.mode === "final" || !ED.texts.length) {
    if (layer._h !== "") { layer.innerHTML = ""; layer._h = ""; }
    return;
  }
  const active = [];
  ED.texts.forEach((x, idx) => {
    if (t >= (Number(x.t) || 0) && t <= (Number(x.t) || 0) + (Number(x.dur) || 2.2)) {
      active.push({x, idx});
    }
  });
  const k = (layer.clientWidth || 310) / 1080;
  const ha = ED.hoverAnim && ED.texts[ED.hoverAnim.idx] && !active.some(a => a.idx === ED.hoverAnim.idx)
    ? [{x: ED.texts[ED.hoverAnim.idx], idx: ED.hoverAnim.idx}] : [];
  const html = [...active, ...ha].map(({x, idx}) => {
    let {px, py} = textXY(x);
    const [fdx, fdy] = faceShift(x, t);
    px = clamp(px + fdx, 0.02, 0.98); py = clamp(py + fdy, 0.03, 0.97);
    // hovering an animation button replays that animation on its text, over and over
    const hov = ED.hoverAnim && ED.hoverAnim.idx === idx ? ED.hoverAnim : null;
    // paused on the selected text: show it settled (not mid-entrance, where it can be invisible) so it can be seen and moved
    const settled = !hov && edVid.paused && ED.selText === idx;
    const el = hov ? ((performance.now() - hov.t0) / 1000) % 1.6 : settled ? 30 : t - (Number(x.t) || 0);
    const u = clamp(el / 0.27, 0, 1);
    const an = hov ? hov.anim : settled ? "none" : x.anim || "none";
    const sc = an === "pop" ? 0.55 + 0.45 * u + 0.09 * Math.sin(Math.PI * u) : 1;
    const op = an === "pop" ? Math.min(1, u * 2.5) : an === "fade" ? u : 1;
    let extra = "";
    if (an === "bounce") extra = ` translateY(${(-Math.abs(Math.sin(Math.PI * el / 0.6)) * 9).toFixed(1)}%)`;
    if (an === "shake") extra = ` rotate(${(5 * Math.sin(2 * Math.PI * el / 0.333)).toFixed(2)}deg)`;
    const fs = 74 * (Number(x.size) || 1) * k;
    const col = x.color ? `color:${esc(x.color)};` : "";
    const chars = [...String(x.text || "")];
    const wds = String(x.text || "").split(/(\s+)/);
    const shown = an === "type" ? chars.slice(0, Math.ceil(chars.length * clamp(el / Math.max(0.2, chars.length * 2 / 30), 0, 1))).join("")
      : an === "words" ? wds.slice(0, 2 * Math.floor(el / (5 / 30)) + 1).join("") : x.text;
    const side = 420 * (Number(x.size) || 1) * k;
    const body = x.sticker ? `<img src="/api/stickers/${encodeURIComponent(x.sticker)}/image" alt="" style="max-width:${side.toFixed(0)}px;max-height:${side.toFixed(0)}px">` : esc(shown);
    return `<div class="ed-txt-item st-${isSticker(x) ? "sticker" : esc(x.style || "impact")}${ED.selText === idx ? " sel" : ""}" data-txt-idx="${idx}" title="Drag to move, drag the corner to resize"
      style="left:${(px * 100).toFixed(2)}%;top:${(py * 100).toFixed(2)}%;font-size:${fs.toFixed(1)}px;${col}transform:translate(-50%,-50%) scale(${sc.toFixed(3)})${extra};opacity:${op.toFixed(2)}">${body}<span class="ed-txt-rs" data-txt-rs="1"></span></div>`;
  }).join("") + (txtStageDrag && txtStageDrag.snap ? `<div class="ed-txt-vguide"></div>` : "");
  if (layer._h !== html) { layer.innerHTML = html; layer._h = html; }
}
function applyLiveFrame(t) {
  const dur = activePlayDur();
  edScrub.max = dur.toFixed(2);
  edScrub.value = t.toFixed(2);
  $("#ed-time").textContent = `${fmtTP(t).replace(/^0(\d:)/, "$1")} / ${fmtT(dur).replace(/^0(\d:)/, "$1")}`;
  const head = $("#ed-markers .ed-mk-head");
  const ht = tlHeadTime(t);
  const hp = `${clamp(ht / Math.max(0.1, ED.duration || 1) * 100, 0, 100).toFixed(2)}%`;
  if (head) head.style.left = hp;
  document.querySelectorAll("#ed-cue-lanes .ed-trk-head").forEach(h => { h.style.left = hp; });
  if (!edVid.paused) followPlayhead(ht);
  renderLiveTextLayer(t);
  finishPreview(t);
  const hit = evalHitAt(t);
  const fl = $("#ed-hit-flash");
  if (fl) fl.style.opacity = (ED.mode === "final" ? 0 : hit.flash).toFixed(3);
  const scan = $("#ed-hit-scan");
  if (scan) scan.style.opacity = ED.mode !== "final" && hit.vhs ? "1" : "0";
  if (ED.mode !== "final") {
    const fx = [];
    if (hit.blur) fx.push(`blur(${(hit.blur / 1080 * ($("#ed-stage").clientWidth || 310) * 1.6).toFixed(1)}px)`);
    if (hit.rgb || hit.vhs) fx.push("url(#fc-rgbsplit)");
    if (hit.vhs) fx.push("saturate(1.3) contrast(1.08)");
    if (fx.length) edVid.style.filter = `${edVid.style.filter} ${fx.join(" ")}`.trim();
    freezePreview(t);
  }
  if (ED.mode !== "final" && edVid.paused && ED.hoverHit && (hit.z || hit.dx || hit.dy)) {
    const sw = $("#ed-stage").clientWidth || 310, z = 1 + hit.z;
    edVid.style.transform = `translate(${(hit.dx * sw).toFixed(2)}px, ${(hit.dy * sw).toFixed(2)}px) scale(${z.toFixed(4)})`;
    return;
  }
  if (ED.mode === "final" || edVid.paused) {
    edVid.style.transform = "none";
    const r0 = ED.mode === "final" && !edVid.paused ? shuttleFwd() : 1.0;
    if (Math.abs((edVid.playbackRate || 1) - r0) > 0.01) edVid.playbackRate = r0;
    const b = $("#ed-live-badge");
    if (!b.classList.contains("active")) b.classList.add("hidden");
    return;
  }
  const spd = evalSpeedAt(t) * shuttleFwd();
  if (Math.abs((edVid.playbackRate || 1) - spd) > 0.01) edVid.playbackRate = spd;
  const zr = evalZoomAt(t), fx = zr.fx, fy = zr.fy, z = zr.z * (1 + hit.z);
  const b = $("#ed-live-badge");
  const badges = [];
  if (z > 1.002) {
    const sw = $("#ed-stage").clientWidth || 310, sh = $("#ed-stage").clientHeight || 551;
    const tx = -clamp(sw * (z * fx - 0.5) - hit.dx * sw, 0, Math.max(0, sw * (z - 1)));
    const ty = -clamp(sh * (z * fy - 0.5) - hit.dy * sw, 0, Math.max(0, sh * (z - 1)));
    edVid.style.transform = `translate(${tx.toFixed(2)}px, ${ty.toFixed(2)}px) scale(${z.toFixed(4)})`;
    badges.push(`${z.toFixed(2)}x`);
  } else {
    edVid.style.transform = "none";
  }
  if (Math.abs(spd - 1.0) > 0.03) badges.push(`${spd.toFixed(2).replace(/0$/, "")}x`);
  if (!b.classList.contains("active")) {
    if (badges.length) { b.textContent = badges.join(" · "); b.classList.remove("hidden"); }
    else b.classList.add("hidden");
  }
}
function editorLoop() {
  if (!ED.name || document.querySelector('section[data-view="editor"]').classList.contains("hidden")) {
    ED.rafId = null; return;
  }
  const t = edVid.currentTime || 0;
  if (!edVid.paused && ED.mode === "preview" && ED.cuts.length) {
    const c = ED.cuts.find(x => t >= x.t && t < x.t + x.dur - 0.03);
    if (c) edVid.currentTime = Math.min(ED.duration, c.t + c.dur);
  }
  if (!edVid.paused && ED.mode === "preview") {
    const stopAt = ED.previewStopAt != null ? ED.previewStopAt : (ED.trimEnd > ED.trimStart + 0.5 ? ED.trimEnd : null);
    const lr = ED.loop && ED.previewStopAt == null ? loopRange() : null;
    if (lr && t >= lr[1] - 0.02) {
      stopPreviewAudios();
      edVid.currentTime = lr[0]; ED.lastPlayT = lr[0];
    } else if (stopAt != null && t >= stopAt) {
      ED.previewStopAt = null;
      edVid.pause(); stopPreviewAudios();
      edVid.currentTime = stopAt;
    } else if (t >= ED.lastPlayT && t - ED.lastPlayT < 0.35) {
      for (const s of ED.sfx) {
        if ((s.t > ED.lastPlayT && s.t <= t) || (ED.lastPlayT === 0 && s.t === 0 && t > 0)) {
          playOneSfx(s.id, s.gain_db, false);
          flashLiveBadge(`SFX: ${sfxLabel(s.id)}`);
        }
      }
    }
    ED.lastPlayT = edVid.currentTime || t;
  }
  applyLiveFrame(edVid.currentTime || t);
  if (ED.mode === "preview" && Math.abs((ED._subNowT ?? -9) - t) > 0.2) { ED._subNowT = t; updateSubNow(t); }
  ED.rafId = requestAnimationFrame(editorLoop);
}
function seekEditor(t) {
  const nt = clamp(Number(t) || 0, 0, Math.max(0, activePlayDur() - 0.02));
  ED.seekGen = (ED.seekGen || 0) + 1; ED.pendingSeek = Number(t) || 0;
  stopPreviewAudios();
  edVid.currentTime = nt;
  ED.lastPlayT = nt;
  applyLiveFrame(nt);
  if (ED.mode === "preview") { ED._subNowT = nt; updateSubNow(nt); }
}
async function loadSfxCatalog(force = false) {
  if (ED.sfxCatalog.length && !force) return;
  try {
    const res = await api("/api/sfx");
    ED.sfxCatalog = res.items || [];
    $("#ed-sfx-lib-title").textContent = "Library";
  } catch (e) { toast("Could not load sound effects: " + e.message); }
}
function buildSubLines(words, script) {
  const lines = [];
  let cur = [];
  for (let i = 0; i < words.length; i++) {
    const w = words[i];
    if (cur.length && (w.start - cur[cur.length - 1].end > 0.55 || cur.length >= 6 || /[.?!。？！]$/.test(cur[cur.length - 1].text))) {
      lines.push(cur); cur = [];
    }
    cur.push({...w});
  }
  if (cur.length) lines.push(cur);
  return lines.map(ws => ({
    start: ws[0].start, end: ws[ws.length - 1].end, words: ws,
    text: script === "cjk" ? ws.map(w => String(w.text).trim()).join("") : ws.map(w => String(w.text).trim()).join(" "),
  }));
}
function rebuildWordsFromSubLines() {
  const out = [], isCjk = ED.script === "cjk";
  for (const ln of ED.subLines) {
    const raw = (ln.text || "").trim();
    if (!raw) continue;
    const toks = isCjk ? [...raw.replace(/\s+/g, "")] : raw.split(/\s+/).filter(Boolean);
    if (!toks.length) continue;
    if (toks.length === ln.words.length) {
      toks.forEach((txt, idx) => out.push({...ln.words[idx], text: txt}));
    } else {
      const span = Math.max(0.15, ln.end - ln.start), step = span / toks.length;
      toks.forEach((txt, idx) => out.push({
        start: Number((ln.start + idx * step).toFixed(3)),
        end: Number((ln.start + (idx + 1) * step).toFixed(3)),
        text: txt, prob: 1.0,
      }));
    }
  }
  return out;
}
async function loadWaveform(name) {
  ED.waveBars = [];
  try {
    const res = await api(`/api/review/${encodeURIComponent(name)}/waveform`);
    if (ED.name === name && Array.isArray(res.bars)) {
      ED.waveBars = res.bars;
      renderEdMarkers();
    }
  } catch {}
}
/* Timeline zoom: the waveform and effect tracks get wider and scroll sideways; track names stay put */
function renderRuler() {
  const el = $("#ed-ruler");
  if (!el) return;
  const dur = Math.max(0.1, ED.duration || 1);
  const pxPerS = (el.clientWidth || 600) / dur;
  const step = [0.25, 0.5, 1, 2, 5, 10, 15, 30, 60].find(st => st * pxPerS >= 46) || 60;
  let html = "";
  for (let t = 0; t <= dur + 1e-6; t += step) {
    const left = (t / dur * 100).toFixed(3);
    const lbl = step < 1 ? `${t.toFixed(t % 1 ? (step < 0.5 ? 2 : 1) : 0)}s` : fmtT(t).replace(/^0(\d:)/, "$1");
    html += `<i style="left:${left}%"></i>` + (t + step * 0.6 <= dur || t === 0 ? `<b class="${t === 0 ? "first" : ""}" style="left:${left}%">${lbl}</b>` : "");
  }
  if (el._h !== html) { el.innerHTML = html; el._h = html; }
}
function setTlZoom(z, anchorClientX = null) {
  const sc = $("#ed-tl-scroll"), inner = $("#ed-tl-inner");
  if (!sc || !inner) return;
  z = clamp(Number(z) || 1, 1, 12);
  const LBL = 34;
  const r = sc.getBoundingClientRect();
  const ax = anchorClientX == null ? r.left + LBL + (r.width - LBL) / 2 : anchorClientX;   // keep this spot still
  const oldW = Math.max(1, inner.clientWidth - LBL);
  const frac = clamp((ax - r.left + sc.scrollLeft - LBL) / oldW, 0, 1);
  ED.tlZoom = z;
  inner.style.setProperty("--tlz", z);
  const newW = Math.max(1, inner.clientWidth - LBL);
  sc.scrollLeft = Math.max(0, LBL + frac * newW - (ax - r.left));
  $("#ed-tlz").value = z;
  $("#ed-tlz-fit").classList.toggle("hidden", z <= 1.001);
  syncRangeSlider?.($("#ed-tlz"), `timeline zoom ${z.toFixed(1)} times`);
  renderRuler();
}
function followPlayhead(t, force = false) {
  const sc = $("#ed-tl-scroll"), inner = $("#ed-tl-inner");
  if (!sc || !inner || (ED.tlZoom || 1) <= 1 || cueDrag || waveDrag || (scrubDrag && !force)) return;
  const LBL = 34, w = inner.clientWidth - LBL;
  const x = LBL + clamp(t / Math.max(0.1, ED.duration || 1), 0, 1) * w;
  const viewL = sc.scrollLeft + LBL, viewR = sc.scrollLeft + sc.clientWidth - 20;
  if (x < viewL || x > viewR) sc.scrollLeft = Math.max(0, x - LBL - (sc.clientWidth - LBL) * 0.25);
}
$("#ed-tlz").addEventListener("input", e => setTlZoom(Number(e.target.value)));
$("#ed-tlz-in").onclick = () => setTlZoom((ED.tlZoom || 1) * 1.5);
$("#ed-tlz-out").onclick = () => setTlZoom((ED.tlZoom || 1) / 1.5);
$("#ed-tlz-fit").onclick = () => setTlZoom(1);
$("#ed-tl-scroll").addEventListener("wheel", e => {
  if (!(e.ctrlKey || e.metaKey)) {
    // zoomed in: the plain mouse wheel scrolls the timeline sideways
    if ((ED.tlZoom || 1) > 1 && Math.abs(e.deltaY) > Math.abs(e.deltaX)) { e.preventDefault(); e.currentTarget.scrollLeft += e.deltaY; }
    return;
  }
  e.preventDefault();
  setTlZoom((ED.tlZoom || 1) * (e.deltaY < 0 ? 1.18 : 1 / 1.18), e.clientX);
}, {passive: false});
window.addEventListener("resize", () => renderRuler());
function renderEdMarkers() {
  queueMicrotask(renderSelBar);
  const dur = Math.max(0.1, ED.duration || 1);
  const bars = ED.waveBars.length ? ED.waveBars : Array.from({length: 96}, (_, i) => 0.18 + 0.65 * Math.abs(Math.sin(i * 0.27)));
  const waveHtml = `<div class="ed-wave">${bars.map(v => `<i style="height:${Math.round(clamp(v, 0.08, 1) * 92)}%"></i>`).join("")}</div>`;
  const tL = clamp(ED.trimStart / dur * 100, 0, 98);
  const tRPos = clamp((ED.trimEnd || dur) / dur * 100, tL + 2, 100);
  const tR = Math.max(0, 100 - tRPos);
  const trimSnap = ED.trimSnap || "";
  const trimHtml = (tL > 0.15 ? `<div class="ed-mk-trim l" style="width:${tL.toFixed(2)}%"></div>` : "") +
                   (tR > 0.15 ? `<div class="ed-mk-trim r" style="width:${tR.toFixed(2)}%"></div>` : "") +
                   `<button type="button" class="ed-trim-handle l${trimSnap === "trim-l" ? " snapped" : ""}" data-trim-handle="l" style="left:${tL.toFixed(2)}%" aria-label="Trim start handle. Drag or use arrow keys." title="Clip starts at ${fmtTP(ED.trimStart)}"></button>` +
                   `<button type="button" class="ed-trim-handle r${trimSnap === "trim-r" ? " snapped" : ""}" data-trim-handle="r" style="left:${tRPos.toFixed(2)}%" aria-label="Trim end handle. Drag or use arrow keys." title="Clip ends at ${fmtTP(ED.trimEnd || dur)}"></button>`;
  const peakHtml = ED.peakRel != null
    ? `<div class="ed-mk-peak" data-jump="${Math.max(0, ED.peakRel - 0.3).toFixed(2)}" style="left:${clamp(ED.peakRel / dur * 100, 1, 99).toFixed(2)}%" title="Peak of the moment (${fmtT(ED.peakRel)})"></div>` : "";
  const headPos = clamp(tlHeadTime() / dur * 100, 0, 100).toFixed(2);
  const cutHtml = ED.mode === "final" ? "" : ED.cuts.map(c =>
    `<div class="ed-mk-cut" style="left:${clamp(c.t / dur * 100, 0, 100).toFixed(2)}%;width:${clamp(c.dur / dur * 100, 0.2, 100).toFixed(2)}%"></div>`).join("");
  $("#ed-markers").innerHTML = waveHtml + cutHtml + trimHtml + peakHtml + `<div class="ed-mk-head" style="left:${headPos}%"></div>`;
  renderRuler();

  /* Multi-Track Draggable Cue Lane */
  const lanesEl = $("#ed-cue-lanes");
  if (!lanesEl) return;
  const cues = [];
  ED.zooms.forEach((z, idx) => {
    const span = (Number(z.in_s) || 0.18) + (Number(z.hold_s) || 1.2) + (Number(z.out_s) || 0.42);
    cues.push({kind: "zoom", idx, t: z.t, dur: span, label: `${Number(z.zoom).toFixed(2)}x`, cls: `k-zoom${pillSel("zoom", z, idx) ? " sel" : ""}`});
  });
  ED.sfx.forEach((s, idx) => {
    cues.push({kind: "sfx", idx, t: s.t, dur: cueSpan("sfx", s), label: sfxLabel(s.id), cls: `k-sfx${pillSel("sfx", s) ? " sel" : ""}`});
  });
  ED.texts.forEach((x, idx) => {
    cues.push({kind: "text", idx, t: x.t, dur: Number(x.dur) || 2.2, label: x.sticker ? "Sticker" : x.text, cls: `k-text${pillSel("text", x) ? " sel" : ""}`});
  });
  ED.speeds.forEach((s, idx) => {
    cues.push({kind: "speed", idx, t: s.t, dur: Number(s.dur) || 2.0, label: `${Number(s.rate)}x`, cls: `k-speed${Number(s.rate) > 1 ? " fast" : ""}${pillSel("speed", s) ? " sel" : ""}`});
  });
  ED.hits.forEach((h, idx) => {
    cues.push({kind: "hit", lane: "zoom", idx, t: h.t, dur: Number(h.dur) || 0.6, label: HIT_NAMES[h.kind] || "Hit",
               cls: `k-hit${pillSel("hit", h) ? " sel" : ""}`});
  });
  (ED.freezes || []).forEach((f, idx) => {
    cues.push({kind: "freeze", lane: "speed", idx, t: f.t, dur: Number(f.dur) || 1.0, label: "Freeze",
               cls: `k-speed${pillSel("freeze", f) ? " sel" : ""}`});
  });
  const TRACKS = [["text", "Text"], ["zoom", "Zoom"], ["sfx", "Sound"], ["speed", "Speed"]];
  const ICON = {
    text: '<path d="M5 6V5h14v1M12 5v14M9 19h6"/>',
    zoom: '<circle cx="11" cy="11" r="6"/><path d="M15.5 15.5 20 20M11 8.5v5M8.5 11h5"/>',
    sfx: '<path d="M4 10v4h3l5 4V6L7 10H4zM16 9a4 4 0 0 1 0 6M18.5 6.5a7.5 7.5 0 0 1 0 11"/>',
    speed: '<path d="M4.5 16a8 8 0 1 1 15 0M12 13l4-4"/><circle cx="12" cy="13" r="1"/>',
  };
  const PLUS = '<path d="M12 6v12M6 12h12"/>';
  const RESIZABLE = {text: 1, speed: 1, zoom: 1, hit: 1, freeze: 1};
  lanesEl.innerHTML = TRACKS.map(([kind, name]) => {
    const mine = cues.filter(c => (c.lane || c.kind) === kind).sort((a, b) => a.t - b.t);
    const rowEnds = [];
    const placed = mine.map(c => {
      const left = clamp(c.t / dur * 100, 0, 100);
      const width = clamp(c.dur / dur * 100, 0, 100 - left);      // CSS min-width keeps very short ones grabbable
      let row = 0;
      while (row < rowEnds.length && left < rowEnds[row] + 0.4) row++;
      rowEnds[row] = left + width;
      return {...c, left, width, row};
    });
    const rows = Math.max(1, rowEnds.length);
    return `<button type="button" class="ed-track-lbl" data-track-add="${kind}" title="Add ${name.toLowerCase()}" aria-label="Add ${name.toLowerCase()}">
        <svg class="i-kind" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">${ICON[kind]}</svg>
        <svg class="i-add" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round">${PLUS}</svg></button><div class="ed-track" data-track="${kind}" style="height:${rows * 24 + 4}px">
      ${placed.map(c => `<div class="ed-cue-pill ${c.cls}" data-cue-kind="${c.kind}" data-cue-idx="${c.idx}" style="left:${c.left.toFixed(2)}%;width:${c.width.toFixed(2)}%;top:${c.row * 24 + 2}px" title="${esc(c.label)} · ${fmtT(c.t)}${RESIZABLE[c.kind] ? " · drag the right edge to change how long" : ""}">${esc(c.label)}${RESIZABLE[c.kind] ? `<span class="ed-cue-rs" data-cue-rs="1"></span>` : ""}</div>`).join("")}
      <div class="ed-trk-head" style="left:${headPos}%"></div></div>`;
  }).join("");
}
function renderZoomList() {
  const el = $("#ed-zoom-list");
  if (!ED.zooms.length) {
    el.innerHTML = "";
    return;
  }
  el.innerHTML = ED.zooms.map((z, idx) => {
    const sel = idx === ED.selZoom;
    return `<div class="cue-card${sel ? " sel" : ""}" data-zidx="${idx}">
      <div class="cue-head">
        <button type="button" class="btn small ${sel ? "primary" : ""}" data-zsel="${idx}">#${idx + 1} · ${fmtT(z.t)} (${Number(z.zoom).toFixed(2)}x)</button>
        <span class="nudge-grp">
          <button type="button" class="btn small" data-znudge="${idx}" data-delta="-0.2">-0.2s</button>
          <button type="button" class="btn small" data-znudge="${idx}" data-delta="0.2">+0.2s</button>
        </span>
        <button type="button" class="btn small" data-zprev="${idx}">Play</button>
        <button type="button" class="btn small danger" data-zdel="${idx}" style="margin-left:auto">✕</button>
      </div>
    </div>`;
  }).join("");
}
function renderSfxActive() {
  const el = $("#ed-sfx-active");
  if (!ED.sfx.length) {
    el.innerHTML = "";
    return;
  }
  // two lines: which sound and when (name gets the room), then move it a little and its volume
  el.innerHTML = ED.sfx.map((s, idx) => `<div class="sfx-row sfx-added" data-sidx="${idx}">
      <button type="button" class="btn small tnum" data-sjump="${idx}">${fmtT(s.t)}</button>
      <button type="button" class="btn small" data-splay="${esc(s.id)}" data-sgain="${s.gain_db}" aria-label="Play this sound">▶</button>
      <span class="sfx-name" title="${esc(sfxLabel(s.id))}">${esc(sfxLabel(s.id))}</span>
      <button type="button" class="btn small danger" data-sdel="${idx}" aria-label="Remove this sound">✕</button>
      <span class="sfx-break"></span>
      <span class="nudge-grp">
        <button type="button" class="btn small" data-snudge="${idx}" data-delta="-0.15" title="0.15 s earlier">-0.15</button>
        <button type="button" class="btn small" data-snudge="${idx}" data-delta="0.15" title="0.15 s later">+0.15</button>
      </span>
      <input type="range" min="-18" max="4" step="1" value="${s.gain_db}" data-sfield="gain_db" aria-label="Sound volume" title="Volume">
    </div>`).join("");
  syncAllSliders(el);
}
function renderSfxLibrary() {
  const cats = ["pinned", "all", ...new Set(ED.sfxCatalog.map(x => x.category))];
  $("#ed-sfx-cats").innerHTML = cats.map(c => {
    const lbl = c === "pinned" ? "Top" : c === "all" ? `All` : c;
    return `<button type="button" class="sfx-cat ${ED.sfxCat === c ? "on" : ""}" data-scat="${esc(c)}">${esc(lbl)}</button>`;
  }).join("");
  const q = ED.sfxQuery.trim().toLowerCase();
  const list = ED.sfxCatalog.filter(x => {
    if (q) return x.label.toLowerCase().includes(q) || x.id.toLowerCase().includes(q) || x.category.toLowerCase().includes(q);
    if (ED.sfxCat === "pinned") return x.pinned || x.custom;
    if (ED.sfxCat === "all") return true;
    return x.category === ED.sfxCat;
  });
  $("#ed-sfx-list").innerHTML = list.length ? list.map(x => `<div class="sfx-row">
      <button type="button" class="btn small" data-lib-play="${esc(x.id)}">▶</button>
      <span class="sfx-name" title="${esc(x.label)}">${esc(x.label)}</span>
      <button type="button" class="btn small primary" data-lib-add="${esc(x.id)}">+ Add</button>
      ${x.custom ? `<button type="button" class="btn small danger" data-lib-del="${esc(x.id)}">✕</button>` : ""}
    </div>`).join("") : `<div class="meta">No matches for “${esc(ED.sfxQuery)}”.</div>`;
}
function populateBgSelects() {
  const bgs = (S && S.backgrounds) || [];
  const opts = `<option value="">None</option>` + bgs.map(b => `<option value="${esc(b.id)}">${esc(b.label)}</option>`).join("");
  const edSel = $("#ed-split-bg");
  if (edSel) {
    if (edSel._h !== opts) { edSel.innerHTML = opts; edSel._h = opts; }
    if (document.activeElement !== edSel) edSel.value = ED.splitBgVideo || "";
  }
  const setSel = $("#s-SPLIT_BG_VIDEO");
  if (setSel) {
    if (setSel._h !== opts) {
      const cur = setSel.value;
      setSel.innerHTML = opts;
      setSel._h = opts;
      if (cur) setSel.value = cur;
    }
  }
  const bgList = $("#bg-list");
  if (bgList) {
    bgList.innerHTML = bgs.length ? bgs.map(b => `<span class="tag-mono" style="display:inline-flex;align-items:center;gap:6px;padding:4px 9px">
      ${esc(b.label)} (${b.size_mb} MB)
      <button type="button" class="btn small danger" data-bg-del="${esc(b.id)}" style="padding:1px 5px;font-size:11px">✕</button>
    </span>`).join("") : `<span class="meta">No custom background videos uploaded yet.</span>`;
  }
}
function renderSubEditorCore() {
  const laySel = $("#ed-layout");
  const layLabels = {auto: `Auto (${ED.detectedLayout})`, split: "Split (Cam on Top)", camb: "Split (Cam at Bottom)", dualcam: "Dual Cam 50/50", fullcam: "Full Cam Follow", gameplay: "Gameplay Frame", fill: "Full Screen Game", fit: "Whole Frame (no crop)"};
  laySel.innerHTML = ED.availableLayouts.map(l => `<option value="${esc(l)}">${esc(layLabels[l] || l)}</option>`).join("");
  laySel.value = ED.availableLayouts.includes(ED.layout) ? ED.layout : "auto";
  laySel.disabled = !ED.hasRaw;

  const canStyleCaps = ED.hasRaw || ED.words.length > 0;
  $("#ed-caps-on").checked = !!ED.captionsEnabled;
  $("#ed-caps-on").disabled = !canStyleCaps;
  $("#ed-cap-style").value = ED.captionStyle;
  $("#ed-cap-style").disabled = !canStyleCaps || !ED.captionsEnabled;
  document.querySelectorAll("#ed-cap-style-grid [data-cstyle]").forEach(b => {
    b.classList.toggle("on", b.dataset.cstyle === ED.captionStyle);
    b.disabled = !canStyleCaps || !ED.captionsEnabled;
  });
  const capOff = !canStyleCaps || !ED.captionsEnabled;
  const sz = capSizePx(ED.captionSize), off = capOffPx(ED.captionPos);
  $("#ed-cap-size-rng").value = sz; $("#ed-cap-size-rng").disabled = capOff;
  $("#ed-cap-size-val").textContent = `${sz}%`;
  $("#ed-cap-pos-rng").value = -off; $("#ed-cap-pos-rng").disabled = capOff;
  $("#ed-cap-pos-val").textContent = off === 0 ? "Default" : off < 0 ? `${-off} px higher` : `${off} px lower`;

  $("#ed-hook").value = ED.hookText || "";
  populateBgSelects();
  $("#ed-split-bg").disabled = false;
  $("#ed-legacy-note").classList.toggle("hidden", ED.hasRaw);
  const effectiveLay = ED.layout === "auto" ? ED.detectedLayout : ED.layout;
  $("#ed-hook-wrap").classList.toggle("hidden", !ED.hasRaw || effectiveLay !== "gameplay" || !!ED.splitBgVideo);

  const enBox = $("#ed-redo-en");
  if (enBox) enBox.checked = !!(settings && settings.CAPTIONS_ENGLISH);
  const langSel = $("#ed-redo-lang");
  if (document.activeElement !== langSel) {
    const lc = (ED.language || "").slice(0, 2);
    langSel.value = [...langSel.options].some(o => o.value === lc) ? lc : "";
  }
  $("#ed-sub-shift").textContent = `${ED.subShift > 0 ? "+" : ""}${ED.subShift.toFixed(1)} s`;
  const unsure = ED.subLines.filter(ln => ln.words.some(w => (w.prob ?? 1) < 0.3)).length;
  $("#ed-sub-check").innerHTML = !ED.subLines.length ? ""
    : unsure ? `<b>${unsure} line${unsure === 1 ? "" : "s"}</b> to check (yellow)`
    : "";

  const list = $("#ed-sub-list");
  if (!ED.captionsEnabled && canStyleCaps) {
    list.innerHTML = `<div class="meta">Subtitles off</div>`;
    return;
  }
  if (!ED.subLines.length) {
    list.innerHTML = `<div class="meta">No subtitles</div>`;
    return;
  }
  list.innerHTML = ED.subLines.map((ln, idx) => {
    const unsureLn = ln.words.some(w => (w.prob ?? 1) < 0.3);
    return `<div class="sub-row${unsureLn ? " unsure" : ""}">
      <button type="button" class="btn small tnum" data-sub-jump="${ln.start}">${fmtT(ln.start)}</button>
      <textarea class="sub-txt" rows="1" data-sub-idx="${idx}" spellcheck="false" aria-label="Subtitle line at ${fmtT(ln.start)}"${unsureLn ? ' title="Some words here may be wrong"' : ""}>${esc(ln.text)}</textarea>
      <button type="button" class="btn small sub-del" data-sub-del="${idx}" aria-label="Remove this line" title="Remove this line">✕</button>
    </div>`;
  }).join("");
}
function addZoomCue(preset = "custom") {
  if (ED.mode === "final") setEditorMode("preview", true);
  if (ED.zooms.length >= 16) { toast("Maximum 16 zoom cues per clip"); return; }
  pushUndo();
  const t = Number(clamp(edVid.currentTime || 0, 0, Math.max(0, ED.duration - 0.25)).toFixed(2));
  const cur = cropRectNorm(activeCrop());
  const holdS = Number($("#insp-hold").value) || 1.2;
  const inS = Number($("#insp-smooth").value) || 0.35;
  const outS = Number($("#insp-out").value) || 0.5;
  const ease = ED.crop.ease || "smooth";
  const map = {
    custom: {zoom: Number(cur.z.toFixed(2)), in_s: inS, hold_s: holdS, out_s: outS, ease},
    dramatic: {zoom: 1.75, in_s: 0.4, hold_s: 1.4, out_s: 0.6, ease: "smooth"},
    smooth: {zoom: 1.30, in_s: 0.7, hold_s: 1.6, out_s: 0.8, ease: "smooth"},
  }[preset] || {zoom: Number(cur.z.toFixed(2)), in_s: inS, hold_s: holdS, out_s: outS, ease};
  const cue = {t, ...map, fx: Number(cur.fx.toFixed(4)), fy: Number(cur.fy.toFixed(4)), target: "canvas"};
  ED.zooms.push(cue);
  ED.zooms.sort((a, b) => a.t - b.t);
  ED.selZoom = ED.zooms.indexOf(cue);
  renderZoomList(); markEdDirty(); updateCropBoxUI(); applyLiveFrame(edVid.currentTime || 0);
}
function addSfxCue(sfxId) {
  if (ED.mode === "final") setEditorMode("preview", true);
  if (ED.sfx.length >= 16) { toast("Maximum 16 sound effects per clip"); return; }
  pushUndo();
  const t = Number(clamp(edVid.currentTime || 0, 0, Math.max(0, ED.duration - 0.05)).toFixed(2));
  ED.sfx.push({t, id: sfxId, name: sfxId, gain_db: -4.0});
  ED.sfx.sort((a, b) => a.t - b.t);
  playOneSfx(sfxId, -4, true);
  renderSfxActive(); markEdDirty();
}
function addViralCombo(kind = "boom") {
  if (ED.mode === "final") setEditorMode("preview", true);
  if (ED.zooms.length >= 16 || ED.sfx.length >= 16) { toast("Reached max zoom/SFX limit"); return; }
  pushUndo();
  const t = Number(clamp(edVid.currentTime || 0, 0, Math.max(0, ED.duration - 0.25)).toFixed(2));
  const cur = cropRectNorm(activeCrop());
  const isRiser = kind === "prowler";
  const sid = isRiser
    ? (ED.sfxCatalog.some(x => x.id === "godzilla_prowler") ? "godzilla_prowler" : "cinematic_riser")
    : "vine_boom";
  const zSpec = isRiser
    ? {zoom: Math.max(1.45, Number(cur.z.toFixed(2))), in_s: 0.9, hold_s: 1.8, out_s: 0.6, ease: "smooth"}
    : {zoom: Number(cur.z.toFixed(2)), in_s: 0.25, hold_s: 1.15, out_s: 0.5, ease: "smooth"};
  const cue = {t, ...zSpec, fx: Number(cur.fx.toFixed(4)), fy: Number(cur.fy.toFixed(4)), target: "canvas"};
  ED.zooms.push(cue);
  ED.zooms.sort((a, b) => a.t - b.t);
  ED.selZoom = ED.zooms.indexOf(cue);
  ED.sfx.push({t, id: sid, name: sid, gain_db: -4.0});
  ED.sfx.sort((a, b) => a.t - b.t);
  playOneSfx(sid, -4, true);
  renderZoomList(); renderSfxActive(); markEdDirty(); updateCropBoxUI(); applyLiveFrame(edVid.currentTime || 0);
}
const TEXT_COLORS = [["", "Style color"], ["#FFFFFF", "White"], ["#FFE81F", "Yellow"], ["#22D3EE", "Cyan"],
                     ["#4ADE80", "Green"], ["#FF4D6D", "Red"], ["#F472B6", "Pink"], ["#FB923C", "Orange"], ["#111111", "Black"]];
function renderTextList() {
  const el = $("#ed-txt-list");
  if (!ED.texts.length) {
    el.innerHTML = "";
    return;
  }
  el.innerHTML = ED.texts.map((x, idx) => { const stk = isSticker(x); return `<div class="cue-card${ED.selText === idx ? " sel" : ""}" data-tidx="${idx}">
    <div class="cue-head">
      <button type="button" class="btn small tnum" data-tjump="${idx}">${fmtT(x.t)}</button>
      ${x.sticker ? `<img src="/api/stickers/${encodeURIComponent(x.sticker)}/image" alt="" style="height:28px;max-width:60px;object-fit:contain"><span style="flex:1;font-size:12.5px;font-weight:600">Sticker</span>`
        : `<input type="text" value="${esc(x.text)}" maxlength="80" data-tfield="text" style="flex:1;min-width:90px;padding:4px 8px" aria-label="${stk ? "Sticker" : "Text overlay"}">`}
      <button type="button" class="btn small${x.follow ? " primary" : ""}" data-tfollow="${idx}" aria-pressed="${x.follow ? "true" : "false"}" title="Move with the streamer's face">Follow face</button>
      <button type="button" class="btn small danger" data-tdel="${idx}">✕</button>
    </div>
    <div class="cue-controls">
      <div class="spread" style="align-items:center">
        <span class="nudge-grp">
          <button type="button" class="btn small" data-tnudge="${idx}" data-delta="-0.2">-0.2s</button>
          <button type="button" class="btn small" data-tnudge="${idx}" data-delta="0.2">+0.2s</button>
        </span>
        <span class="seg-pill" role="group" aria-label="Animation">
          ${TEXT_ANIMS.filter(([v]) => !(stk && (v === "type" || v === "words"))).map(([v, l]) => `<button type="button" data-tanim="${v}" class="${(x.anim || "none") === v ? "on" : ""}">${l}</button>`).join("")}
        </span>
      </div>
      ${stk ? "" : `<div class="spread" style="align-items:center">
        <span class="seg-pill" role="group" aria-label="Text style">
          ${[["impact", "White"], ["yellow", "Yellow"], ["banner", "Banner"], ["pill", "Pill"]].map(([v, l]) => `<button type="button" data-tstyle-set="${v}" class="${(x.style || "impact") === v ? "on" : ""}">${l}</button>`).join("")}
        </span>
      </div>
      <div class="txt-swatches" aria-label="Text color">
        ${TEXT_COLORS.map(c => `<button type="button" class="txt-sw${(x.color || "") === c[0] ? " on" : ""}" data-tcolor="${c[0]}" title="${c[1]}" style="background:${c[0] || "linear-gradient(135deg,#fff 50%,#FFE81F 50%)"}"></button>`).join("")}
        <input type="color" class="txt-sw-custom" data-tfield="color" value="${esc(x.color || "#ffffff")}" title="Any color">
      </div>`}
      <label>Size: <b>${Math.round((Number(x.size) || 1) * 100)}%</b>
        <input type="range" min="0.4" max="2.6" step="0.05" value="${Number(x.size) || 1}" data-tfield="size">
      </label>
      <label>Duration: <b>${Number(x.dur).toFixed(1)}s</b>
        <input type="range" min="0.5" max="6.0" step="0.1" value="${x.dur}" data-tfield="dur">
      </label>
      <div class="row" style="gap:6px">
        <button type="button" class="btn small" data-tcenter="${idx}" title="Put it in the middle, left to right">Center</button>
        <button type="button" class="btn small" data-tplace="${idx}" data-where="top">Top</button>
        <button type="button" class="btn small" data-tplace="${idx}" data-where="center">Middle</button>
        <button type="button" class="btn small" data-tplace="${idx}" data-where="bottom">Bottom</button>
      </div>
    </div>
  </div>`; }).join("");
  syncAllSliders(el);
}
const TEXT_ANIMS = [["none", "Cut"], ["pop", "Pop"], ["fade", "Fade"], ["type", "Type"], ["words", "Word by word"], ["bounce", "Bounce"], ["shake", "Wiggle"]];
const isSticker = x => !!x.sticker || (!!x.text && /^[\p{Extended_Pictographic}‍️\s]+$/u.test(x.text));
const STICKER_EMOJI = ["😂", "💀", "😭", "🔥", "😱", "🤯", "👀", "💯", "🗿", "😳", "🥶", "🤣", "❤️", "👑", "🏆", "⚡",
  "💥", "❗", "❓", "✅", "❌", "🎯", "🚨", "🙏", "😤", "😎", "🤡", "👻", "🎉", "📈", "📉", "💸", "🫡", "🤔", "😬", "🥵",
  "😡", "🐐", "🧢", "🤝"];
function addSticker(cue) {
  if (ED.mode === "final") setEditorMode("preview", true);
  if (ED.texts.length >= 24) { toast("Maximum 24 texts and stickers per clip"); return; }
  pushUndo();
  const t = Number(clamp(edVid.currentTime || 0, 0, Math.max(0, ED.duration - 0.2)).toFixed(2));
  const it = {t, dur: 2.0, pos: "center", style: "impact", anim: "pop", x: 0.5, y: 0.42, ...cue};
  ED.texts.push(it);
  ED.texts.sort((a, b) => a.t - b.t);
  ED.selText = ED.texts.indexOf(it);
  renderTextList(); markEdDirty(); applyLiveFrame(edVid.currentTime || 0);
}
function renderStickerPanel() {
  const em = $("#ed-stk-emoji");
  if (em && !em.childElementCount) em.innerHTML = STICKER_EMOJI.map(e => `<button type="button" data-stk-emoji="${e}" aria-label="Add ${e} sticker">${e}</button>`).join("");
  const mine = $("#ed-stk-mine");
  if (!mine) return;
  mine.innerHTML = (ED.stickers || []).map(s => `<div class="stk-it" data-stk-id="${esc(s.id)}" title="Add ${esc(s.label)}" role="button" tabindex="0">
    <img src="/api/stickers/${encodeURIComponent(s.id)}/image" alt="${esc(s.label)}" loading="lazy">
    <button type="button" class="btn small danger stk-del" data-stk-del="${esc(s.id)}" aria-label="Delete ${esc(s.label)}">✕</button></div>`).join("")
    || `<span class="meta" style="grid-column:1/-1">Upload a PNG, JPG or GIF to use it on any clip.</span>`;
}
async function loadStickers() {
  try { ED.stickers = (await api("/api/stickers")).items || []; } catch { ED.stickers = ED.stickers || []; }
  renderStickerPanel();
}
$("#ed-stk-emoji").addEventListener("click", e => {
  const b = e.target.closest("[data-stk-emoji]"); if (b) addSticker({text: b.dataset.stkEmoji, size: 2.2});
});
$("#ed-stk-mine").addEventListener("click", async e => {
  const del = e.target.closest("[data-stk-del]");
  if (del) {
    e.stopPropagation();
    try { ED.stickers = (await api(`/api/stickers/${encodeURIComponent(del.dataset.stkDel)}`, {method: "DELETE"})).items || []; renderStickerPanel(); }
    catch (err) { toast(err.message); }
    return;
  }
  const it = e.target.closest("[data-stk-id]"); if (it) addSticker({sticker: it.dataset.stkId, text: "", size: 1});
});
$("#ed-stk-mine").addEventListener("keydown", e => {
  const it = e.target.closest("[data-stk-id]");
  if (it && (e.key === "Enter" || e.key === " ")) { e.preventDefault(); addSticker({sticker: it.dataset.stkId, text: "", size: 1}); }
});
$("#ed-stk-file").addEventListener("change", async e => {
  const f = e.target.files?.[0]; e.target.value = "";
  if (!f) return;
  const fd = new FormData(); fd.append("file", f);
  try {
    const r = await fetch("/api/stickers/upload", {method: "POST", body: fd});
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(d.error || "Upload failed");
    ED.stickers = d.items || [];
    renderStickerPanel();
    addSticker({sticker: d.item.id, text: "", size: 1});
  } catch (err) { toast(err.message); }
});
function addTextCue(text, style = "impact", pos = "top") {
  if (ED.mode === "final") setEditorMode("preview", true);
  const clean = String(text || "").trim().slice(0, 80);
  if (!clean) { toast("Enter text first"); return; }
  if (ED.texts.length >= 24) { toast("Maximum 24 texts and stickers per clip"); return; }
  pushUndo();
  const t = Number(clamp(edVid.currentTime || 0, 0, Math.max(0, ED.duration - 0.2)).toFixed(2));
  const cue = {t, dur: 2.2, text: clean, pos, style, anim: "pop"};
  ED.texts.push(cue);
  ED.texts.sort((a, b) => a.t - b.t);
  ED.selText = ED.texts.indexOf(cue);
  renderTextList(); markEdDirty(); applyLiveFrame(edVid.currentTime || 0);
}
function renderSpeedList() {
  const el = $("#ed-spd-list");
  if (!ED.speeds.length) {
    el.innerHTML = "";
    return;
  }
  el.innerHTML = ED.speeds.map((s, idx) => `<div class="cue-card" data-spidx="${idx}">
    <div class="cue-head">
      <button type="button" class="btn small tnum" data-spjump="${idx}">${fmtT(s.t)}</button>
      <span style="font-weight:700;font-size:12.5px">${Number(s.rate)}x (${Number(s.dur).toFixed(1)}s)</span>
      <span class="nudge-grp" style="margin-left:auto">
        <button type="button" class="btn small" data-spnudge="${idx}" data-delta="-0.2">-0.2s</button>
        <button type="button" class="btn small" data-spnudge="${idx}" data-delta="0.2">+0.2s</button>
      </span>
      <button type="button" class="btn small danger" data-spdel="${idx}">✕</button>
    </div>
    <div class="cue-controls">
      <label>Duration: <b>${Number(s.dur).toFixed(1)}s</b>
        <input type="range" min="0.5" max="8.0" step="0.1" value="${s.dur}" data-spfield="dur">
      </label>
    </div>
  </div>`).join("");
  syncAllSliders(el);
}
function normalizeCuts(list) {
  const sorted = list.filter(c => c.dur >= 0.1).map(c => ({t: c.t, end: c.t + c.dur})).sort((a, b) => a.t - b.t), out = [];
  for (const c of sorted) {
    const last = out[out.length - 1];
    if (last && c.t <= last.end + 0.05) last.end = Math.max(last.end, c.end); else out.push({...c});
  }
  return out.slice(0, 40).map(c => ({t: Number(c.t.toFixed(3)), dur: Number((c.end - c.t).toFixed(3))}));
}
function setCuts(list) {
  const next = normalizeCuts(list);
  if (ED.duration - next.reduce((n, c) => n + c.dur, 0) < 1) { toast("That would remove the whole clip"); return false; }
  ED.cuts = next; renderCuts(); renderEdMarkers(); markEdDirty();
  return true;
}
function renderCuts() {
  const total = ED.cuts.reduce((n, c) => n + c.dur, 0);
  updateTrimUI();
  $("#ed-cut-total").textContent = total ? `-${total.toFixed(1)} s` : "";
  $("#ed-cut-mark").textContent = ED.cutStart == null ? "Cut from here" : `End cut (from ${fmtT(ED.cutStart)})`;
  $("#ed-cut-list").innerHTML = ED.cuts.map((c, i) => `<div class="cut-row">
    <button type="button" class="btn small tnum" data-cut-jump="${c.t}">${fmtT(c.t)}</button>
    <span>${c.dur.toFixed(1)} s removed</span>
    <button type="button" class="btn small danger" data-cut-del="${i}" aria-label="Keep this part">✕</button>
  </div>`).join("");
}
/* Quiet gaps between words. A gap with a loud sound in it (a scream, an explosion) is a moment, so it stays. */
function findPauseCuts() {
  const words = ED.subLines.flatMap(l => l.words), bars = ED.waveBars || [], dur = Math.max(0.1, ED.duration), out = [];
  for (let i = 1; i < words.length; i++) {
    const a = words[i - 1].end + 0.16, b = words[i].start - 0.1;
    if (b - a < 0.35 || a < ED.trimStart || b > ED.trimEnd) continue;
    if (ED.peakRel != null && a < ED.peakRel + 1.5 && b > ED.peakRel - 1.5) continue;
    if (bars.length) {
      const part = bars.slice(Math.floor(a / dur * bars.length), Math.ceil(b / dur * bars.length) + 1);
      if (!part.length || Math.max(...part) > 0.32) continue;
    }
    out.push({t: Number(a.toFixed(3)), dur: Number((b - a).toFixed(3))});
  }
  return out;
}
/* Hits: short impact effects (screen shake, white flash). Same maths as render._hits_filter, for the live preview */
const HIT_NAMES = {shake: "Shake", flash: "Flash", shakeflash: "Shake + flash", glitch: "Glitch", rgb: "RGB split", blur: "Blur", vhs: "VHS",
  impact: "Impact", handheld: "Handheld"};
const HIT_DUR = {shake: 0.6, flash: 0.25, shakeflash: 0.6, glitch: 0.5, rgb: 1.0, blur: 1.0, vhs: 2.0, impact: 0.4, handheld: 3.0};
const hitOsc = (f, fn, t) => Array.isArray(f) ? 0.62 * fn(2 * Math.PI * f[0] * t) + 0.38 * fn(2 * Math.PI * f[1] * t + 1.3) : fn(2 * Math.PI * f * t);
function evalHitAt(t) {
  const r = {z: 0, dx: 0, dy: 0, flash: 0, blur: 0, rgb: false, vhs: false};
  // hovering a hit button plays it right here, from the playhead
  const hov = ED.hoverHit ? [{t: (edVid.currentTime || 0) - ((performance.now() - ED.hoverHit.t0) / 1000 % ((HIT_DUR[ED.hoverHit.kind] || 0.6) + 0.5)) + 0, kind: ED.hoverHit.kind, strength: 1, _hov: 1}] : [];
  for (const h of [...(ED.hits || []), ...hov]) {
    const a = Number(h.t) || 0, d = h._hov ? HIT_DUR[h.kind] || 0.6 : Number(h.dur) || HIT_DUR[h.kind] || 0.6, k = Number(h.strength) || 1;
    if (t < a || t > a + d) continue;
    const env = Math.pow(1 - (t - a) / d, 1.6);
    const shk = (e, zs, am, fx, fy) => { r.z += zs * k * e; r.dx += am * k * e * hitOsc(fx, Math.sin, t); r.dy += am * k * e * hitOsc(fy, Math.cos, t); };
    if (h.kind === "shake" || h.kind === "shakeflash") shk(env, 0.07, 0.022, 13, 11);
    if (h.kind === "impact") shk(Math.pow(1 - (t - a) / d, 2.4), 0.09, 0.034, 17, 13);
    if (h.kind === "handheld") shk(Math.min(1, Math.min(t - a, a + d - t) / 0.35), 0.045, 0.0075, [1.1, 1.7], [0.9, 1.45]);
    if (h.kind === "glitch") {
      shk(1, 0.03, 0.012, 23, 17);
      const on = Math.sin(2 * Math.PI * 9 * t) > -0.2;
      r.rgb = r.rgb || on;
      r.dx += (on ? 0.012 : -0.008) * k * Math.sign(Math.sin(2 * Math.PI * 23 * t));
    }
    if (h.kind === "rgb") r.rgb = true;
    if (h.kind === "blur") r.blur = Math.max(r.blur, 12 * k);
    if (h.kind === "vhs") r.vhs = true;
    if (h.kind === "flash" || h.kind === "shakeflash") {
      const fd = Math.min(d, 0.3);
      if (t <= a + fd) r.flash += 0.85 * k * Math.pow(1 - (t - a) / fd, 2);
    }
  }
  r.flash = Math.min(0.9, r.flash);
  return r;
}
function renderHitList() {
  const el = $("#ed-hit-list");
  if (!el) return;
  el.innerHTML = (ED.hits || []).map((h, idx) => `<div class="cue-card" data-hidx="${idx}">
    <div class="cue-head">
      <button type="button" class="btn small tnum" data-hjump="${idx}">${fmtT(h.t)}</button>
      <span style="font-weight:700;font-size:12.5px">${HIT_NAMES[h.kind] || "Hit"}</span>
      <span class="nudge-grp" style="margin-left:auto">
        <button type="button" class="btn small" data-hnudge="${idx}" data-delta="-0.1">-0.1s</button>
        <button type="button" class="btn small" data-hnudge="${idx}" data-delta="0.1">+0.1s</button>
      </span>
      <button type="button" class="btn small danger" data-hdel="${idx}" aria-label="Remove hit">✕</button>
    </div>
    <div class="cue-controls">
      <label>Strength <input type="range" min="0.4" max="1.5" step="0.1" value="${Number(h.strength) || 1}" data-hstr="${idx}" aria-label="Hit strength"></label>
    </div></div>`).join("");
  syncAllSliders(el);
  renderEdMarkers();
}
function addHitCue(kind) {
  if (ED.mode === "final") setEditorMode("preview", true);
  if ((ED.hits || []).length >= 24) { toast("Maximum 24 hits per clip"); return; }
  const t = Number(clamp(edVid.currentTime || 0, 0, Math.max(0, ED.duration - 0.1)).toFixed(2));
  pushUndo();
  ED.hits.push({t, kind, dur: HIT_DUR[kind], strength: 1});
  ED.hits.sort((a, b) => a.t - b.t);
  renderHitList(); markEdDirty(); applyLiveFrame(edVid.currentTime || 0);
}
$("#ed-hit-presets").addEventListener("click", e => {
  const b = e.target.closest("[data-hit]"); if (b) addHitCue(b.dataset.hit);
});
$("#ed-hit-list").addEventListener("click", e => {
  const b = e.target.closest("button"); if (!b) return;
  if (b.dataset.hjump != null) { seekTimeline(ED.hits[Number(b.dataset.hjump)]?.t || 0); return; }
  if (b.dataset.hnudge != null) {
    const h = ED.hits[Number(b.dataset.hnudge)]; if (!h) return;
    pushUndo();
    h.t = Number(clamp(h.t + Number(b.dataset.delta), 0, Math.max(0, ED.duration - 0.1)).toFixed(2));
    ED.hits.sort((a, b2) => a.t - b2.t);
    renderHitList(); markEdDirty(); seekTimeline(h.t);
    return;
  }
  if (b.dataset.hdel != null) { pushUndo(); ED.hits.splice(Number(b.dataset.hdel), 1); renderHitList(); markEdDirty(); }
});
$("#ed-hit-list").addEventListener("change", e => {
  const r = e.target.closest("[data-hstr]"); if (!r) return;
  const h = ED.hits[Number(r.dataset.hstr)]; if (!h) return;
  pushUndo(); h.strength = Number(r.value); markEdDirty();
});
/* Velocity: slow motion into the moment, then a fast burst out of it (two speed segments) */
function addVelocity() {
  if (ED.mode === "final") setEditorMode("preview", true);
  if (ED.speeds.length > 6) { toast("Velocity needs two free speed slots (8 per clip)"); return; }
  const t = Number(clamp(edVid.currentTime || 0, 0, Math.max(0, ED.duration - 1.6)).toFixed(2));
  const a = {t, dur: 0.8, rate: 0.5}, b = {t: Number((t + 0.8).toFixed(2)), dur: 0.8, rate: 2.0};
  if (ED.speeds.some(s => t < s.t + s.dur && t + 1.6 > s.t)) { toast("Speed segments cannot overlap"); return; }
  pushUndo();
  ED.speeds.push(a, b);
  ED.speeds.sort((x, y) => x.t - y.t);
  renderSpeedList(); markEdDirty();
}
/* Freeze frame: the picture holds still for a moment (render.add_freezes on Save) */
function renderFreezeList() {
  const el = $("#ed-frz-list");
  if (!el) return;
  el.innerHTML = (ED.freezes || []).map((f, idx) => `<div class="cue-card" data-fidx="${idx}">
    <div class="cue-head">
      <button type="button" class="btn small tnum" data-fjump="${idx}">${fmtT(f.t)}</button>
      <span style="font-weight:700;font-size:12.5px">Freeze (${Number(f.dur).toFixed(1)}s)</span>
      <span class="nudge-grp" style="margin-left:auto">
        <button type="button" class="btn small" data-fnudge="${idx}" data-delta="-0.1">-0.1s</button>
        <button type="button" class="btn small" data-fnudge="${idx}" data-delta="0.1">+0.1s</button>
      </span>
      <button type="button" class="btn small danger" data-fdel="${idx}" aria-label="Remove freeze">✕</button>
    </div>
    <div class="cue-controls">
      <label>Hold: <b>${Number(f.dur).toFixed(1)}s</b>
        <input type="range" min="0.3" max="5.0" step="0.1" value="${f.dur}" data-fdur="${idx}" aria-label="Freeze length">
      </label>
    </div></div>`).join("");
  syncAllSliders(el);
  renderEdMarkers();
}
function addFreeze() {
  if (ED.mode === "final") setEditorMode("preview", true);
  if ((ED.freezes || []).length >= 6) { toast("Maximum 6 freezes per clip"); return; }
  const t = Number(clamp(edVid.currentTime || 0, 0.05, Math.max(0.05, ED.duration - 0.1)).toFixed(2));
  if (ED.freezes.some(f => Math.abs(f.t - t) < 0.1)) { toast("There is already a freeze here"); return; }
  pushUndo();
  ED.freezes.push({t, dur: 1.0});
  ED.freezes.sort((a, b) => a.t - b.t);
  renderFreezeList(); markEdDirty();
}
// Preview: when playback crosses a freeze point, pause for its length, then carry on
function freezePreview(t) {
  if (edVid.paused || !(ED.freezes || []).length) { if (!edVid.paused) ED._frzAt = null; return; }
  if (ED._frzAt != null && t < ED._frzAt - 0.05) ED._frzAt = null;
  const f = ED.freezes.find(f => t >= f.t && t < f.t + 0.3 && f.t !== ED._frzAt);
  if (!f) return;
  ED._frzAt = f.t;
  edVid.pause();
  const name = ED.name;
  clearTimeout(ED._frzTimer);
  ED._frzTimer = setTimeout(() => { if (ED.name === name && edVid.paused && ED._frzAt === f.t) edVid.play().catch(() => {}); }, Number(f.dur) * 1000);
}
$("#ed-frz-list").addEventListener("click", e => {
  const b = e.target.closest("button"); if (!b) return;
  if (b.dataset.fjump != null) { seekTimeline(ED.freezes[Number(b.dataset.fjump)]?.t || 0); return; }
  if (b.dataset.fnudge != null) {
    const f = ED.freezes[Number(b.dataset.fnudge)]; if (!f) return;
    pushUndo();
    f.t = Number(clamp(f.t + Number(b.dataset.delta), 0.05, Math.max(0.05, ED.duration - 0.1)).toFixed(2));
    ED.freezes.sort((a, b2) => a.t - b2.t);
    renderFreezeList(); markEdDirty(); seekTimeline(f.t);
    return;
  }
  if (b.dataset.fdel != null) { pushUndo(); ED.freezes.splice(Number(b.dataset.fdel), 1); renderFreezeList(); markEdDirty(); }
});
$("#ed-frz-list").addEventListener("change", e => {
  const r = e.target.closest("[data-fdur]"); if (!r) return;
  const f = ED.freezes[Number(r.dataset.fdur)]; if (!f) return;
  pushUndo(); f.dur = Number(r.value); renderFreezeList(); markEdDirty();
});
function addSpeedCue(rate = 0.5, dur = 2.0) {
  if (ED.mode === "final") setEditorMode("preview", true);
  if (ED.speeds.length >= 8) { toast("Maximum 8 speed segments per clip"); return; }
  const t = Number(clamp(edVid.currentTime || 0, 0, Math.max(0, ED.duration - 0.35)).toFixed(2));
  const d = Number(clamp(dur, 0.5, Math.max(0.5, ED.duration - t)).toFixed(2));
  const overlap = ED.speeds.some(s => t < s.t + s.dur && t + d > s.t);
  if (overlap) { toast("Speed segments cannot overlap"); return; }
  pushUndo();
  ED.speeds.push({t, dur: d, rate: Number(rate)});
  ED.speeds.sort((a, b) => a.t - b.t);
  renderSpeedList(); markEdDirty();
}
const FRAME_MODE_TEXT = {
  split: "Camera on top, gameplay below", camb: "Gameplay on top, camera below", dualcam: "Two cameras, one above the other",
  gameplay: "Gameplay only", fullcam: "The whole Short follows the streamer", fit: "The whole frame, nothing cut off",
  fill: "The game fills the whole screen",
};
function placeBox(el, r) {
  el.style.left = `${(r.x * 100).toFixed(2)}%`;
  el.style.top = `${(r.y * 100).toFixed(2)}%`;
  el.style.width = `${(r.w * 100).toFixed(2)}%`;
  el.style.height = `${(r.h * 100).toFixed(2)}%`;
}
function framingMode() {
  if (ED.framing && ED.framing.mode) return ED.framing.mode;
  const eff = ED.layout === "auto" ? ED.detectedLayout : ED.layout;
  return eff || "gameplay";
}
$("#ed-frame-open").addEventListener("click", () => {
  const dlg = $("#ed-frame-dlg");
  if (!dlg || dlg.open) return;
  edVid.pause();
  if (typeof dlg.showModal === "function") dlg.showModal(); else dlg.setAttribute("open", "");
  updateCamCropUI();
});
$("#ed-frame-dlg").addEventListener("close", () => $("#ed-frame-open")?.focus({preventScroll: true}));
function updateCamCropUI() {
  const card = $("#ed-cam-card");
  if (!card) return;
  card.classList.toggle("hidden", !ED.hasRaw || !ED.rawFrameUrl);
  if (!ED.hasRaw || !ED.rawFrameUrl) return;
  const img = $("#ed-cam-img");
  const src = ED.frameT == null ? ED.rawFrameUrl : `${ED.rawFrameUrl}&t=${ED.frameT.toFixed(1)}`;
  if (img.getAttribute("src") !== src) img.src = src;
  const ft = $("#ed-frame-t");
  ft.max = Math.max(1, ED.duration).toFixed(1);
  if (document.activeElement !== ft) ft.value = (ED.frameT ?? ED.duration * 0.25).toFixed(1);
  const mode = framingMode();
  const usesCam = ["split", "camb", "dualcam"].includes(mode);
  const camBox = $("#ed-cam-box");
  camBox.classList.toggle("hidden", !usesCam);
  placeBox(camBox, ED.camOverride || ED.autoCamNorm || {x: 0.68, y: 0.04, w: 0.28, h: 0.34});
  const gb = $("#ed-game-box"), content = ED.framing && ED.framing.content;
  gb.classList.toggle("hidden", !content || mode === "fit");
  if (content) placeBox(gb, content);
  const movable = ["split", "camb", "gameplay", "fill"].includes(mode);
  gb.classList.toggle("locked", !movable);
  $("#ed-game-tag").textContent = mode === "fullcam" ? "Follows the streamer" : "Gameplay";
  const custom = !!ED.camOverride || ED.gameFocusX != null;
  $("#ed-cam-badge").textContent = custom ? "Custom" : "Auto";
  $("#ed-cam-status").textContent = FRAME_MODE_TEXT[mode] || "Automatic";
  $("#ed-cam-sum").textContent = $("#ed-cam-status").textContent;
  $("#ed-cam-reset").classList.toggle("hidden", !custom);
  $("#ed-nocam").classList.toggle("hidden", !usesCam);
  $("#ed-addcam").classList.toggle("hidden", usesCam || !!ED.splitBgVideo);
}
let _framingTimer = null, _framingSeq = 0;
function refreshFraming() {
  if (!ED.name || !ED.hasRaw) return;
  clearTimeout(_framingTimer);
  _framingTimer = setTimeout(async () => {
    const seq = ++_framingSeq, name = ED.name;
    try {
      const r = await api(`/api/review/${encodeURIComponent(name)}/framing`, {json: {
        layout: ED.layout, cam_override: ED.camOverride, game_focus_x: ED.gameFocusX, split_bg: !!ED.splitBgVideo}});
      if (seq !== _framingSeq || name !== ED.name) return;
      ED.framing = r;
    } catch { if (seq === _framingSeq) ED.framing = null; }
    updateCamCropUI();
  }, 120);
}
function setStageLoading(on, text = "Loading clip…") {
  const st = $("#ed-stage");
  if (!st) return;
  $("#ed-loading-text").textContent = text;
  st.classList.toggle("loading", !!on);
  clearTimeout(ED.loadingTimer);
  if (on) ED.loadingTimer = setTimeout(() => st.classList.remove("loading"), 20000);   // never leave it stuck
}
edVid.addEventListener("loadeddata", () => setStageLoading(false));
edVid.addEventListener("error", () => {
  if (!ED.name || !edVid.getAttribute("src")) return;
  setStageLoading(false);
  toast("Couldn't load this video. Try another clip.");
});
async function openEditor(name) {
  stopEditorPlayback();
  setStageLoading(true);
  try {
    await loadSfxCatalog();
    const d = await api(`/api/review/${encodeURIComponent(name)}/edit`);
    ED.name = name;
    ED.title = (d.title || name).replace(/#Shorts/gi, "").trim();
    ED.duration = Math.max(1, Number(d.duration) || 30);
    ED.trimStart = clamp(Number(d.trim_start) || 0, 0, Math.max(0, ED.duration - 1));
    ED.trimEnd = clamp(Number(d.trim_end) || ED.duration, ED.trimStart + 1, ED.duration);
    ED.peakRel = d.peak_rel != null ? Number(d.peak_rel) : null;
    ED.hypeKind = d.hype_kind || "";
    ED.features = d.features || {};
    ED.titleOptions = d.title_options || [];
    ED.hypeScore = d.hype_score != null ? Number(d.hype_score) : null;
    ED.videoUrl = d.video_url;
    ED.baseUrl = d.base_video_url;
    ED.rawFrameUrl = d.raw_frame_url || "";
    ED.hasRaw = !!d.has_raw;
    ED.detectedLayout = d.detected_layout || "gameplay";
    ED.availableLayouts = d.available_layouts || ["auto"];
    ED.layout = d.layout || "auto";
    ED.splitBgVideo = d.split_bg_video || "";
    ED.autoCamNorm = d.auto_cam_norm || null;
    ED.camOverride = d.cam_override || null;
    ED.gameFocusX = d.game_focus_x ?? null;
    ED.captionPos = capOffPx(d.caption_pos);
    ED.capY = d.caption_y || {}; ED.capBounds = d.caption_bounds || null;
    ED.language = d.language || "";
    ED.subShift = 0; ED.framing = null; ED.frameT = null;
    ED.cuts = (d.cuts || []).map(c => ({t: Number(c.t), dur: Number(c.dur)})); ED.cutStart = null;
    ED.captionStyle = d.caption_style || "classic";
    ED.captionsEnabled = d.captions_enabled !== false;
    ED.captionSize = capSizePx(d.caption_size);
    ED.captionLayout = ["word", "short", "line"].includes(d.caption_layout) ? d.caption_layout : "short";
    ED.captionKeywords = !!d.caption_keywords;
    ED.channel = chanName(d.channel); ED.recipe = null; ED.autoLast = null;
    ED.wordMode = false; ED.wordSel = new Set(); ED.wordAnchor = null; ED._selItem = null;
    hideCapSample(); ED.hoverAnim = ED.hoverHit = ED.hoverFilter = null;
    ED.hookText = d.hook_text || "";
    ED.zooms = (d.zooms || []).map(z => ({...z, target: "canvas"}));
    ED.sfx = (d.sfx || []).map(s => ({...s}));
    ED.texts = (d.text_overlays || []).map(x => ({...x}));
    ED.speeds = (d.speeds || []).map(s => ({...s}));
    ED.hits = (d.hits || []).map(h => ({...h}));
    ED.freezes = (d.freezes || []).map(f => ({t: Number(f.t), dur: Number(f.dur)})); ED._frzAt = null;
    ED.finish = {adjust: {...defaultFinish().adjust, ...(d.adjust || {})}, volume: d.volume ?? 1,
                 music: d.music ? {...d.music} : null, fade_in: Number(d.fade_in) || 0, fade_out: Number(d.fade_out) || 0,
                 clean_audio: d.clean_audio !== false};
    loadMusicLibrary(); loadTextPresets(); loadStickers();
    ED.words = d.words || [];
    ED.script = d.script || "latin";
    ED.subLines = buildSubLines(ED.words, ED.script);
    ED.wordsEdited = false; ED.forceBurnSubs = false;
    ED.crop = {fx: 0.5, fy: 0.42, zoom: 1.45, hold_s: 1.2, in_s: 0.35, out_s: 0.5, ease: "smooth"};
    ED.selZoom = ED.zooms.length ? 0 : -1;
    ED.previewStopAt = null;
    ED.dirty = false;
    ED.undoStack = []; ED.redoStack = []; syncUndoButtons();
    ED.selCue = null; ED.selMulti = []; ED.trimSnap = ""; ED.selText = -1;
    rememberSavedLook();

    $("#ed-title-input").value = ED.title;
    renderTitleOptions();
    $("#ed-meta").textContent = `${chanName(d.channel) ? chanName(d.channel) + " · " : ""}${fmtT(ED.duration)}`;
    $("#ed-download").href = `/api/review/${encodeURIComponent(name)}/download`;
    edScrub.max = ED.duration.toFixed(2);
    edScrub.value = ED.trimStart.toFixed(2);
    updateCropBoxUI();
    renderZoomList();
    renderSfxActive();
    renderSfxLibrary();
    renderTextList();
    renderSpeedList();
    renderHitList();
    renderFreezeList();
    renderCuts();
    renderFinishUI();
    renderSubEditor();
    updateCamCropUI();
    refreshFraming();
    updateEdStatus();
    renderStudioRail();
    syncStudioEmptyState();
    renderAutoStrip(); renderRecipeCards(); renderSelBar();
    const chanRcp = !d.edited && ED.channel ? chanRecipes()[ED.channel] : null;
    loadWaveform(name).then(() => {      // a channel's own recipe goes on new clips (after the sound is known)
      if (chanRcp && ED.name === name && !ED.dirty && RECIPES.some(r => r.id === chanRcp)) applyRecipe(chanRcp, {auto: true});
    });
    show("editor");
    setEditorMode("preview", false);
    if (!ED.rafId) ED.rafId = requestAnimationFrame(editorLoop);
  } catch (err) { setStageLoading(false); toast("Could not open this clip: " + err.message); }
}

const edTabs = [...document.querySelectorAll('.ed-tabs [role="tab"]')];
const edPanels = [...document.querySelectorAll('.ed-panels [role="tabpanel"]')];
function selectEdTab(tab, focusIt = false) {
  edTabs.forEach((t, idx) => {
    const on = t === tab;
    t.setAttribute("aria-selected", on ? "true" : "false");
    const p = document.querySelector(`.ed-panels [aria-labelledby="${t.id}"]`) || edPanels[idx];
    if (p) { if (on) p.removeAttribute("hidden"); else p.setAttribute("hidden", "until-found"); }
  });
  if (focusIt) tab.focus();
  ED.zoomFocus = false;
  if (ED.name) updateCropBoxUI();      // the zoom frame shows only while working on zooms
}
// Timeline lanes and cues open their controls: Text and Sound have tabs, Zoom and Speed sit inside Look
function openEdSection(kind, focusIt = false) {
  const tab = {text: "#ed-tab-fx", sfx: "#ed-tab-sfx", zoom: "#ed-tab-subs", speed: "#ed-tab-subs", hit: "#ed-tab-subs", freeze: "#ed-tab-subs"}[kind];
  if (kind === "freeze") kind = "speed";
  if (!tab) return;
  selectEdTab($(tab), focusIt);
  if (kind === "zoom" || kind === "speed" || kind === "hit") {
    ED.zoomFocus = kind === "zoom";
    document.querySelector(`[data-look="${kind}"]`)?.scrollIntoView({block: "nearest", behavior: "smooth"});
    if (ED.name) updateCropBoxUI();
  }
}
for (const ev of ["pointerdown", "focusin"]) {
  $("#ed-panel-subs").addEventListener(ev, e => {
    const z = !!e.target.closest('[data-look="zoom"]');
    if (z !== !!ED.zoomFocus) { ED.zoomFocus = z; if (ED.name) updateCropBoxUI(); }
  });
}
edTabs.forEach((tab, idx) => {
  tab.addEventListener("click", () => selectEdTab(tab));
  tab.addEventListener("keydown", e => {
    let n = null;
    if (e.key === "ArrowRight") n = (idx + 1) % edTabs.length;
    else if (e.key === "ArrowLeft") n = (idx - 1 + edTabs.length) % edTabs.length;
    if (n !== null) { e.preventDefault(); selectEdTab(edTabs[n], true); }
  });
});

/* Interactive 9:16 Zoom Crop Box & Draggable On-Stage Text */
let cropDrag = null;
let txtStageDrag = null;
function commitCropChange(fx, fy, zoom, autoCreate = true) {
  const c = autoCreate ? ensureActiveZoom(false) : activeCrop();
  const z = clamp(zoom, 1.10, 2.20);
  const w = 1 / z;
  const left = clamp(fx - w / 2, 0, 1 - w);
  const top = clamp(fy - w / 2, 0, 1 - w);
  c.zoom = Number(z.toFixed(2));
  c.fx = Number((left + w / 2).toFixed(4));
  c.fy = Number((top + w / 2).toFixed(4));
  updateCropBoxUI();
  if (ED.selZoom >= 0) { renderZoomList(); markEdDirty(); }
}
$("#ed-cropbox").addEventListener("keydown", e => {
  const step = 0.03;
  if (!["ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown"].includes(e.key)) return;
  e.preventDefault();
  e.stopPropagation();
  if (ED.mode === "final") setEditorMode("preview", true);
  pushUndo();
  const c = ensureActiveZoom(false);
  const r = cropRectNorm(c);
  const dx = e.key === "ArrowLeft" ? -step : e.key === "ArrowRight" ? step : 0;
  const dy = e.key === "ArrowUp" ? -step : e.key === "ArrowDown" ? step : 0;
  commitCropChange(r.fx + dx, r.fy + dy, r.z, true);
  const dir = e.key.replace("Arrow", "").toLowerCase();
  announceDrag(`Zoom frame moved ${dir}`);
});
$("#ed-stage").addEventListener("pointerdown", e => {
  if (e.button !== 0) return;
  if (e.target.closest("#ed-stage-play")) return;
  const txtEl = e.target.closest("[data-txt-idx]");
  if (txtEl) {
    if (ED.mode === "final") setEditorMode("preview", true);
    const tidx = Number(txtEl.dataset.txtIdx);
    if (ED.texts[tidx]) {
      pushUndo();
      const x0 = ED.texts[tidx], {px, py} = textXY(x0);
      const rect = $("#ed-stage").getBoundingClientRect();
      txtStageDrag = {idx: tidx, rect, pid: e.pointerId, el: txtEl, resize: !!e.target.closest("[data-txt-rs]"),
                      startX: e.clientX, startY: e.clientY, px, py, size: Number(x0.size) || 1,
                      w: txtEl.getBoundingClientRect().width || 60, moved: false, snap: false};
      txtEl.classList.add("dragging");
      edVid.pause();
      selectEdTab($("#ed-tab-fx"));
      selectText(tidx, true);
      try { $("#ed-stage").setPointerCapture(e.pointerId); } catch {}
    }
    return;
  }
  if (ED.mode === "final") { setEditorMode("preview", true); return; }
  if (!edVid.paused) { edVid.pause(); stopPreviewAudios(); updateCropBoxUI(); return; }
  // Outside the Zoom tab (or with the frame hidden) a click on the picture just plays it: it never adds a zoom by itself
  if (!edZoomTabOn() || !ED.showCropGuide) { toggleEditorPlay(); return; }
  const stage = $("#ed-stage");
  const rect = stage.getBoundingClientRect();
  const handleEl = e.target.closest("[data-handle]");
  const inBox = !!e.target.closest("#ed-cropbox");
  // Nothing changes until the pointer really moves: a plain click never creates a zoom
  cropDrag = {mode: handleEl ? handleEl.dataset.handle : "move", outside: !handleEl && !inBox, pending: true,
              rect, startX: e.clientX, startY: e.clientY, startR: null, pid: e.pointerId};
  try { stage.setPointerCapture(e.pointerId); } catch {}
});
function beginCropDrag(e) {
  const d = cropDrag;
  d.pending = false;
  pushUndo();
  const c = ensureActiveZoom(false);
  d.startR = cropRectNorm(c);
  if (d.outside) {
    // dragging on the picture outside the frame: bring the frame to where the drag started
    const px = clamp((d.startX - d.rect.left) / Math.max(1, d.rect.width), 0, 1);
    const py = clamp((d.startY - d.rect.top) / Math.max(1, d.rect.height), 0, 1);
    commitCropChange(px, py, d.startR.z, true);
    d.startR = cropRectNorm(activeCrop());
  }
  $("#ed-cropbox").classList.add("dragging");
}
$("#ed-stage").addEventListener("pointermove", e => {
  if (txtStageDrag) {
    const d = txtStageDrag, x = ED.texts[d.idx];
    if (!x) return;
    const dx = e.clientX - d.startX, dy = e.clientY - d.startY;
    if (!d.moved && Math.hypot(dx, dy) < 3) return;
    d.moved = true;
    // the finished video keeps the whole text inside the frame, so the preview does too
    const half = w => Math.min(0.5, w / 2 / Math.max(1, d.rect.width));
    if (d.resize) {
      x.size = Number(clamp(d.size * (1 + 2 * dx / Math.max(30, d.w)), 0.4, 2.6).toFixed(2));
      const hw = half(d.w * x.size / d.size);
      x.x = Number(clamp(textXY(x).px, hw, 1 - hw).toFixed(4));
      if (x.y == null) x.y = textXY(x).py;
    } else {
      const hw = half(d.w);
      let nx = clamp(d.px + dx / Math.max(1, d.rect.width), hw, 1 - hw);
      const ny = clamp(d.py + dy / Math.max(1, d.rect.height), 0.04, 0.96);
      d.snap = Math.abs(nx - 0.5) < 0.025;
      if (d.snap) nx = 0.5;
      x.x = Number(nx.toFixed(4)); x.y = Number(ny.toFixed(4));
    }
    markEdDirty();
    renderLiveTextLayer(edVid.currentTime || 0);
    return;
  }
  if (!cropDrag) return;
  if (cropDrag.pending) {
    if (Math.hypot(e.clientX - cropDrag.startX, e.clientY - cropDrag.startY) < 4) return;
    beginCropDrag(e);
  }
  const {mode, rect, startX, startY, startR} = cropDrag;
  const rw = Math.max(1, rect.width), rh = Math.max(1, rect.height);
  if (mode === "move") {
    const dx = (e.clientX - startX) / rw, dy = (e.clientY - startY) / rh;
    const nl = clamp(startR.left + dx, 0, 1 - startR.w);
    const nt = clamp(startR.top + dy, 0, 1 - startR.w);
    commitCropChange(nl + startR.w / 2, nt + startR.w / 2, startR.z, true);
    return;
  }
  const px = clamp((e.clientX - rect.left) / rw, 0, 1);
  const py = clamp((e.clientY - rect.top) / rh, 0, 1);
  const minW = 1 / 2.20, maxW = 1 / 1.10;
  const right = startR.left + startR.w, bottom = startR.top + startR.w;
  let nl = startR.left, nt = startR.top, nw = startR.w;
  if (mode === "se") {
    const cap = Math.min(maxW, 1 - startR.left, 1 - startR.top);
    nw = clamp(Math.max(px - startR.left, py - startR.top), minW, Math.max(minW, cap));
  } else if (mode === "nw") {
    const cap = Math.min(maxW, right, bottom);
    nw = clamp(Math.max(right - px, bottom - py), minW, Math.max(minW, cap));
    nl = right - nw; nt = bottom - nw;
  } else if (mode === "ne") {
    const cap = Math.min(maxW, 1 - startR.left, bottom);
    nw = clamp(Math.max(px - startR.left, bottom - py), minW, Math.max(minW, cap));
    nt = bottom - nw;
  } else if (mode === "sw") {
    const cap = Math.min(maxW, right, 1 - startR.top);
    nw = clamp(Math.max(right - px, py - startR.top), minW, Math.max(minW, cap));
    nl = right - nw;
  }
  commitCropChange(nl + nw / 2, nt + nw / 2, 1 / nw, true);
});
function clearStageDrags() {
  if (txtStageDrag) {
    const d = txtStageDrag;
    d.el?.classList.remove("dragging");
    txtStageDrag = null;
    if (!d.moved) { ED.undoStack.pop(); syncUndoButtons(); }
    else { renderTextList(); announceDrag(d.resize ? "Text resized" : "Text moved"); }
    renderLiveTextLayer(edVid.currentTime || 0);
  }
  if (cropDrag) {
    $("#ed-cropbox").classList.remove("dragging");
    cropDrag = null;
  }
}
$("#ed-stage").addEventListener("pointerup", () => {
  const pid = cropDrag?.pid ?? txtStageDrag?.pid;
  const clickedOutside = !!(cropDrag && cropDrag.pending && cropDrag.outside);
  if (pid != null) { try { $("#ed-stage").releasePointerCapture(pid); } catch {} }
  clearStageDrags();
  if (clickedOutside) toggleEditorPlay();
});
$("#ed-stage").addEventListener("lostpointercapture", clearStageDrags);
$("#ed-stage").addEventListener("pointercancel", clearStageDrags);
$("#ed-stage").addEventListener("wheel", e => {
  if (ED.mode === "final" || !edVid.paused || !edZoomTabOn() || !ED.showCropGuide) return;
  e.preventDefault();
  const c = ensureActiveZoom(true);
  const r = cropRectNorm(c);
  commitCropChange(r.fx, r.fy, r.z + (e.deltaY < 0 ? 0.08 : -0.08), true);
}, {passive: false});
$("#ed-new-zoom-mode").onclick = () => {
  ED.selZoom = -1;
  ED.crop = {fx: 0.5, fy: 0.42, zoom: 1.45, hold_s: 1.2, in_s: 0.35, out_s: 0.5, ease: "smooth"};
  renderZoomList(); renderEdMarkers(); updateCropBoxUI();
};

$("#ed-back").onclick = () => show("review");
$("#ed-mode-preview").onclick = () => setEditorMode("preview", true);
$("#ed-mode-final").onclick = () => setEditorMode("final", true);
function syncPlayIcon(playing) {
  const svgMarkup = playing
    ? `<path d="M6 5h4v14H6zm8 0h4v14h-4z"/>`
    : `<path d="M8 5v14l11-7z"/>`;
  const ic = $("#ed-play-icon");
  if (ic) ic.innerHTML = svgMarkup;
  const stIc = $("#ed-stage-play-icon");
  if (stIc) stIc.innerHTML = svgMarkup;
}
function toggleEditorPlay(keepShuttle = false) {
  ED.previewStopAt = null;
  if (!keepShuttle) { ED.shuttle = 0; stopReverse(); }
  if (edVid.paused) {
    if (ED.mode === "preview" && ((edVid.currentTime || 0) < ED.trimStart || (edVid.currentTime || 0) >= ED.trimEnd - 0.05)) {
      edVid.currentTime = ED.trimStart;
    }
    if (ED.loop) {
      const [a, b] = loopRange(), now = edVid.currentTime || 0;
      if (now < a - 0.05 || now >= b - 0.05) edVid.currentTime = a;
    }
    ED.lastPlayT = edVid.currentTime || 0;
    edVid.play().catch(() => {});
  } else { edVid.pause(); stopPreviewAudios(); }
}
$("#ed-play").onclick = () => toggleEditorPlay();
$("#ed-stage-play").onclick = e => { e.stopPropagation(); toggleEditorPlay(); };
edVid.addEventListener("play", () => { stopReverse(); if (ED.shuttle < 0) ED.shuttle = 0; syncPlayIcon(true); ED.lastPlayT = edVid.currentTime || 0; updateCropBoxUI(); if (!ED.rafId) ED.rafId = requestAnimationFrame(editorLoop); });
edVid.addEventListener("pause", () => { if (ED.shuttle > 0) ED.shuttle = 0; syncPlayIcon(false); ED.previewStopAt = null; stopPreviewAudios(); updateCropBoxUI(); applyLiveFrame(edVid.currentTime || 0); });
edVid.addEventListener("ended", () => {
  syncPlayIcon(false); ED.previewStopAt = null; stopPreviewAudios(); updateCropBoxUI();
  if (ED.loop) { const [a] = loopRange(); edVid.currentTime = a; ED.lastPlayT = a; edVid.play().catch(() => {}); }
});

/* ---------- Playback extras: J / K / L shuttle, loop, sound while scrubbing ---------- */
const SHUTTLE_STEPS = [1, 2, 4];
// forward speed on top of the clip's own speed changes (J / L); a negative ED.shuttle plays backwards
const shuttleFwd = () => (ED.shuttle > 0 ? ED.shuttle : 1);
function stopReverse() { if (ED._revRaf) cancelAnimationFrame(ED._revRaf); ED._revRaf = null; }
function shuttleStop() {
  ED.shuttle = 0; stopReverse();
  if (!edVid.paused) { edVid.pause(); stopPreviewAudios(); } else applyLiveFrame(edVid.currentTime || 0);
}
function shuttle(dir) {
  const cur = ED.shuttle || 0;
  const nextOf = c => SHUTTLE_STEPS[Math.min(SHUTTLE_STEPS.length - 1, SHUTTLE_STEPS.indexOf(Math.abs(c)) + 1)];
  if (dir > 0) {
    stopReverse();
    ED.shuttle = cur > 0 ? nextOf(cur) : 1;
    if (edVid.paused) toggleEditorPlay(true);
    flashLiveBadge(`Play ${ED.shuttle}x`);
  } else {
    ED.shuttle = cur < 0 ? -nextOf(cur) : -1;
    if (!edVid.paused) { edVid.pause(); stopPreviewAudios(); }
    if (!ED._revRaf) startReverse();
    flashLiveBadge(`Backwards ${-ED.shuttle}x`);
  }
}
// a video can't play backwards: step the picture back every frame (sound stays off)
function startReverse() {
  let last = performance.now(), want = edVid.currentTime || 0;
  const lo = () => (ED.mode === "final" ? 0 : ED.trimStart || 0);
  const tick = now => {
    if (!(ED.shuttle < 0) || !edVid.paused || !ED.name) { ED._revRaf = null; return; }
    const dt = Math.min(0.1, (now - last) / 1000); last = now;
    want = Math.max(lo(), want - dt * -ED.shuttle);
    if (!edVid.seeking) {
      edVid.currentTime = want; ED.lastPlayT = want;
      applyLiveFrame(want); followPlayhead(tlHeadTime(want));
      if (ED.mode === "preview") updateSubNow(want);
    }
    if (want <= lo() + 1e-3) { ED.shuttle = 0; ED._revRaf = null; return; }
    ED._revRaf = requestAnimationFrame(tick);
  };
  ED._revRaf = requestAnimationFrame(tick);
}
// what Loop repeats: the selected effect (when one is picked), otherwise the kept part of the clip
function loopRange() {
  if (ED.mode === "final") return [0, activePlayDur()];
  const sel = ED.selMulti?.length > 1 ? null
    : ED.selCue || (edZoomTabOn() && ED.selZoom >= 0 && ED.zooms[ED.selZoom] ? {kind: "zoom", item: ED.zooms[ED.selZoom]} : null);
  if (sel) {
    const a = Number(sel.item.t) || 0;
    return [a, Math.min(ED.duration || a + 1, a + Math.max(0.5, cueSpan(sel.kind, sel.item)))];
  }
  return [ED.trimStart || 0, ED.trimEnd || ED.duration || 1];
}
function setLoop(on) {
  ED.loop = !!on;
  $("#ed-loop").setAttribute("aria-pressed", ED.loop ? "true" : "false");
  try { localStorage.setItem("af-ed-loop", ED.loop ? "1" : "0"); } catch {}
  flashLiveBadge(ED.loop ? "Loop on" : "Loop off");
}
$("#ed-loop").onclick = () => setLoop(!ED.loop);
try { ED.loop = localStorage.getItem("af-ed-loop") === "1"; } catch {}
$("#ed-loop").setAttribute("aria-pressed", ED.loop ? "true" : "false");

// Sound while scrubbing: short bits of the clip's sound under the playhead as it is dragged (paused only)
const scrubAud = {ctx: null, key: "", buf: null, last: 0, lastT: -1};
try { ED.scrubSound = localStorage.getItem("af-ed-scrubsnd") !== "0"; } catch { ED.scrubSound = true; }
$("#ed-scrub-snd").setAttribute("aria-pressed", ED.scrubSound ? "true" : "false");
$("#ed-scrub-snd").onclick = () => {
  ED.scrubSound = !ED.scrubSound;
  $("#ed-scrub-snd").setAttribute("aria-pressed", ED.scrubSound ? "true" : "false");
  try { localStorage.setItem("af-ed-scrubsnd", ED.scrubSound ? "1" : "0"); } catch {}
  flashLiveBadge(ED.scrubSound ? "Scrub sound on" : "Scrub sound off");
};
const scrubKey = () => `${ED.name}|${ED.mode === "final" ? "final|" + ED.videoUrl : "base|" + ED.baseUrl}`;
async function loadScrubAudio() {
  const key = scrubKey();
  if (scrubAud.key === key || !ED.name) return;
  scrubAud.key = key; scrubAud.buf = null;
  try {
    scrubAud.ctx = scrubAud.ctx || new AudioContext();
    const src = ED.mode === "final" ? "final" : "base";
    const v = encodeURIComponent((src === "final" ? ED.videoUrl : ED.baseUrl) || "");
    const r = await fetch(`/api/review/${encodeURIComponent(ED.name)}/scrub_audio?src=${src}&v=${v}`);
    if (!r.ok) return;
    const buf = await scrubAud.ctx.decodeAudioData(await r.arrayBuffer());
    if (scrubAud.key === key) scrubAud.buf = buf;
  } catch {}
}
function scrubSound(t) {
  if (!ED.scrubSound || edVid.muted || !edVid.paused) return;
  if (scrubAud.key !== scrubKey()) { loadScrubAudio(); return; }
  const buf = scrubAud.buf, ctx = scrubAud.ctx, now = performance.now();
  if (!buf || !ctx || now - scrubAud.last < 45 || Math.abs(t - scrubAud.lastT) < 0.01) return;
  scrubAud.last = now; scrubAud.lastT = t;
  if (ctx.state === "suspended") ctx.resume().catch(() => {});
  const len = 0.09, vol = edVid.volume ?? 1, c0 = ctx.currentTime;
  const g = ctx.createGain(), src = ctx.createBufferSource();
  src.buffer = buf;
  g.gain.setValueAtTime(0, c0); g.gain.linearRampToValueAtTime(vol, c0 + 0.01);
  g.gain.setValueAtTime(vol, c0 + len - 0.02); g.gain.linearRampToValueAtTime(0, c0 + len);
  src.connect(g).connect(ctx.destination);
  src.start(0, clamp(t, 0, Math.max(0, buf.duration - len)), len);
}
$("#ed-back-step").onclick = () => seekEditor((edVid.currentTime || 0) - 0.5);
$("#ed-fwd-step").onclick = () => seekEditor((edVid.currentTime || 0) + 0.5);
// One-click polish: a punch-in zoom on the face/peak, a fitting sound and a big emoji at the moment it happens.
function polishPlan() {
  const f = ED.features || {}, kind = ED.hypeKind || "";
  const peak = ED.peakRel != null ? ED.peakRel : ED.trimStart + (ED.trimEnd - ED.trimStart) * 0.45;
  const t = Number(clamp(peak - 0.1, ED.trimStart, Math.max(ED.trimStart, ED.trimEnd - 1.0)).toFixed(2));
  const words = (f.ocr_words || []).map(w => String(w).toLowerCase());
  const has = re => words.some(w => re.test(w));
  const emo = f.face >= 0.5 ? (f.face_emotion || "") : "";
  let what = "hype";
  if (has(/victory|winner|champion|won|win|clutch|ace|flawless|record/)) what = "win";
  else if (has(/died|wasted|defeat|gameover|busted|game over/)) what = "death";
  else if (has(/elimin|kill|headshot|knocked|rampage/)) what = "kill";
  else if (emo === "happiness" || kind === "laugh") what = "laugh";
  else if (emo === "surprise") what = "shock";
  else if (emo === "fear" || kind === "scream") what = "scream";
  else if (emo === "anger") what = "rage";
  else if (kind === "action" || (f.motion || 0) >= 0.65) what = "action";
  const pick = {
    win: "level_up", death: "sad_slide", kill: "laser_zap", laugh: "vine_boom", shock: "record_scratch",
    scream: "sub_drop", rage: "sub_drop", action: "fast_whoosh", hype: "vine_boom",
  }[what];
  const lay = ED.layout && ED.layout !== "auto" ? ED.layout : ED.detectedLayout;
  const fy = {split: 0.25, camb: 0.75, dualcam: 0.25, fullcam: 0.38}[lay] ?? 0.42;
  const sid = ED.sfxCatalog.some(x => x.id === pick) ? pick : "vine_boom";
  return {t, sfx: sid, fy, what,
          zoom: {t, zoom: what === "laugh" || what === "shock" ? 1.45 : 1.3, in_s: 0.35, hold_s: 1.3, out_s: 0.55, ease: "smooth",
                 fx: 0.5, fy, target: "canvas"}};
}
function polishClip() {
  if (!ED.name) return;
  if (ED.mode === "final") setEditorMode("preview", true);
  const p = polishPlan();
  const near = (arr, w = 0.9) => arr.some(x => Math.abs(Number(x.t) - p.t) <= w);
  pushUndo();
  const added = [];
  if (!near(ED.zooms) && ED.zooms.length < 16) { ED.zooms.push(p.zoom); ED.zooms.sort((a, b) => a.t - b.t); added.push("zoom"); }
  if (!near(ED.sfx) && ED.sfx.length < 16) {
    ED.sfx.push({t: p.t, id: p.sfx, name: p.sfx, gain_db: -5.0}); ED.sfx.sort((a, b) => a.t - b.t);
    added.push(sfxLabel(p.sfx));
  }
  if (!added.length) { ED.undoStack.pop(); syncUndoButtons(); toast("This moment is already polished"); return; }
  ED.selZoom = ED.zooms.length ? ED.zooms.findIndex(z => Math.abs(z.t - p.t) <= 0.9) : -1;
  renderZoomList(); renderSfxActive(); markEdDirty(); updateCropBoxUI();
  seekTimeline(Math.max(ED.trimStart, p.t - 1.5));
  applyLiveFrame(edVid.currentTime || 0);
  toast(`Added ${added.join(" and ")} at ${fmtT(p.t)}`, true);
}
/* the Auto edit button is handled by the [data-auto-edit] click handler */
edScrub.addEventListener("input", () => seekEditor(edScrub.value));

/* Interactive Waveform Scrubbing + Draggable Trim Handles */
let waveDrag = null;
$("#ed-markers").addEventListener("pointerdown", e => {
  if (e.button !== 0) return;
  const box = $("#ed-markers");
  const rect = box.getBoundingClientRect();
  const trimEl = e.target.closest("[data-trim-handle]");
  const pk = e.target.closest("[data-jump]");
  if (trimEl) {
    pushUndo();
    const side = trimEl.dataset.trimHandle;
    trimEl.classList.add("dragging");
    waveDrag = {mode: "trim-" + side, rect, pid: e.pointerId, el: trimEl, points: edEditPoints(null, true)
      .filter(p => Math.abs(p - (side === "l" ? ED.trimStart : ED.trimEnd)) > 1e-6)};
    try { box.setPointerCapture(e.pointerId); } catch {}
    return;
  }
  if (pk) {
    seekTimeline(Number(pk.dataset.jump));
    flashLiveBadge(`Peak (${fmtT(ED.peakRel)})`);
    return;
  }
  e.preventDefault();
  startScrub(e, box);
});
function trimDragMove(e) {
  if (!waveDrag) return;
  const {mode} = waveDrag;
  const box = $("#ed-markers"), dur = Math.max(1, ED.duration || 1);
  const s = tlSnap(tlTimeAt(e.clientX, box, dur), e, box.getBoundingClientRect().width, waveDrag.points);
  const snapT = Number(s.t.toFixed(2)), snapped = !!s.snap;
  tlTip(e, snapT, s.snap);
  ED.trimSnap = snapped ? mode : "";   // renderEdMarkers() redraws the handle with a white ring
  if (mode === "trim-l") {
    ED.trimStart = clamp(snapT, 0, Math.max(0, (ED.trimEnd || dur) - 1.0));
    seekTimeline(ED.trimStart);
    markEdDirty();
  } else if (mode === "trim-r") {
    ED.trimEnd = clamp(snapT, ED.trimStart + 1.0, dur);
    seekTimeline(ED.trimEnd);
    markEdDirty();
  }
}
$("#ed-markers").addEventListener("pointermove", e => {
  if (!waveDrag) return;
  trimDragMove(e);
  tlEdgeScroll(e, trimDragMove);
});
function clearWaveDrag() {
  tlEdgeStop(); if (waveDrag) tlTip(null);
  if (waveDrag?.el) waveDrag.el.classList.remove("dragging");
  waveDrag = null;
  if (ED.trimSnap) { ED.trimSnap = ""; renderEdMarkers(); }
}
$("#ed-markers").addEventListener("pointerup", () => {
  if (waveDrag) {
    if (waveDrag.mode.startsWith("trim-")) announceDrag(`Trim set to ${fmtTP(ED.trimStart)} through ${fmtTP(ED.trimEnd)}`);
    try { $("#ed-markers").releasePointerCapture(waveDrag.pid); } catch {}
  }
  clearWaveDrag();
});
$("#ed-markers").addEventListener("lostpointercapture", clearWaveDrag);
$("#ed-markers").addEventListener("pointercancel", clearWaveDrag);
$("#ed-markers").addEventListener("keydown", e => {
  const th = e.target.closest("[data-trim-handle]");
  if (!th || (e.key !== "ArrowLeft" && e.key !== "ArrowRight")) return;
  e.preventDefault(); e.stopPropagation();
  const delta = (e.key === "ArrowRight" ? 1 : -1) * (e.shiftKey ? 0.05 : 0.25);
  const dur = Math.max(1, ED.duration || 1);
  pushUndo();
  if (th.dataset.trimHandle === "l") {
    ED.trimStart = Number(clamp(ED.trimStart + delta, 0, Math.max(0, (ED.trimEnd || dur) - 1.0)).toFixed(2));
    seekTimeline(ED.trimStart);
    announceDrag(`Trim start ${fmtTP(ED.trimStart)}`);
  } else {
    ED.trimEnd = Number(clamp((ED.trimEnd || dur) + delta, ED.trimStart + 1.0, dur).toFixed(2));
    seekTimeline(ED.trimEnd);
    announceDrag(`Trim end ${fmtTP(ED.trimEnd)}`);
  }
  markEdDirty();
});

/* Multi-Track Draggable Cue Pills */
let cueDrag = null;
const cueArr = kind => ({zoom: ED.zooms, sfx: ED.sfx, text: ED.texts, hit: ED.hits, freeze: ED.freezes}[kind] || ED.speeds);
const cueLen = (kind, item) => kind === "zoom" ? Number(item.hold_s) || 1.2 : Number(item.dur) || (kind === "text" ? 2.2 : 2.0);
/* Timeline snapping, shared by scrubbing, trim handles and effect drags (like other editors):
   - hold Ctrl: snap to whole seconds
   - otherwise effects and trim handles click onto nearby edit points (playhead, trim, peak, cuts, other effects'
     starts and ends) within a few pixels; hold Alt to drag freely */
const TL_SNAP_PX = 8;
function cueSpan(kind, item) {
  if (kind === "zoom") return (Number(item.in_s) || 0.18) + (Number(item.hold_s) || 1.2) + (Number(item.out_s) || 0.42);
  if (kind === "sfx") return Math.max(0.2, Number(ED.sfxCatalog.find(x => x.id === item.id)?.duration_s) || 1.0);
  return cueLen(kind, item);
}
function edEditPoints(skipItem = null, withPlayhead = true) {
  const dur = Math.max(0.1, ED.duration || 1);
  const pts = [0, dur, ED.trimStart || 0, ED.trimEnd || dur];
  if (ED.peakRel != null) pts.push(ED.peakRel);
  if (withPlayhead) pts.push(edVid.currentTime || 0);
  for (const c of ED.cuts) pts.push(c.t, c.t + c.dur);
  for (const kind of ["zoom", "sfx", "text", "speed", "hit", "freeze"]) {
    for (const it of cueArr(kind) || []) {
      if (skipItem instanceof Set ? skipItem.has(it) : it === skipItem) continue;
      const t = Number(it.t) || 0;
      pts.push(t);
      if (kind !== "sfx") pts.push(t + cueSpan(kind, it));
    }
  }
  return pts.filter(p => isFinite(p) && p >= 0 && p <= dur + 1e-6);
}
// -> {t, snap: "" | "sec" | "point"}; widthPx = the drawn width of the whole clip on screen
function tlSnap(t, e, widthPx, points = null) {
  const dur = Math.max(0.1, ED.duration || 1);
  if (e && (e.ctrlKey || e.metaKey)) return {t: clamp(Math.round(t), 0, dur), snap: "sec"};
  if (!points || (e && e.altKey)) return {t, snap: ""};
  const thr = TL_SNAP_PX / Math.max(1, widthPx) * dur;
  let best = null;
  for (const p of points) if (Math.abs(p - t) <= thr && (best == null || Math.abs(p - t) < Math.abs(best - t))) best = p;
  return best == null ? {t, snap: ""} : {t: best, snap: "point"};
}
// pointer x -> time on the timeline (the drawn width already includes the timeline zoom; rect is read fresh)
function tlTimeAt(clientX, el = $("#ed-markers"), dur = Math.max(0.1, ED.duration || 1)) {
  const r = el.getBoundingClientRect();
  return clamp((clientX - r.left) / Math.max(1, r.width), 0, 1) * dur;
}
// little time label that follows the pointer over the timeline (white when it snapped)
function tlTip(e, t, snap = "") {
  let tip = $("#ed-tl-tip");
  if (!tip) {
    tip = document.createElement("div");
    tip.id = "ed-tl-tip"; tip.className = "ed-tl-tip"; tip.setAttribute("aria-hidden", "true");
    document.body.append(tip);
  }
  if (e == null) { tip.classList.add("hidden"); return; }
  tip.textContent = fmtTP(t).replace(/^0(\d:)/, "$1") + (snap === "sec" ? " · 1 s" : "");
  tip.classList.toggle("snap", !!snap);
  tip.classList.remove("hidden");
  const box = $("#ed-markers").getBoundingClientRect();
  tip.style.left = `${clamp(e.clientX, 30, innerWidth - 30)}px`;
  tip.style.top = `${box.top - 26}px`;
}
// zoomed-in timeline: dragging near its left/right edge scrolls it (keeps going while the pointer stays there)
let tlEdge = null;
function tlEdgeScroll(e, onTick) {
  const sc = $("#ed-tl-scroll");
  if (!sc || (ED.tlZoom || 1) <= 1) return;
  const r = sc.getBoundingClientRect(), zone = 40;
  const dir = e.clientX < r.left + 34 + zone ? -1 : e.clientX > r.right - zone ? 1 : 0;
  if (tlEdge) { clearInterval(tlEdge.timer); tlEdge = null; }
  if (!dir) return;
  const last = {clientX: e.clientX, clientY: e.clientY, ctrlKey: e.ctrlKey, metaKey: e.metaKey, altKey: e.altKey, shiftKey: e.shiftKey};
  tlEdge = {timer: setInterval(() => { sc.scrollLeft += dir * 14; onTick(last); }, 30)};
}
function tlEdgeStop() { if (tlEdge) { clearInterval(tlEdge.timer); tlEdge = null; } }

/* Scrubbing: press and drag on the ruler, the waveform or an empty effect track (Ctrl: whole seconds) */
let scrubDrag = null;
function startScrub(e, el) {
  const move = ev => {
    const raw = tlTimeAt(ev.clientX, el);
    const s = tlSnap(raw, ev, el.getBoundingClientRect().width);
    seekTimeline(s.t);
    scrubSound(edVid.currentTime || 0);
    tlTip(ev, s.t, s.snap);
  };
  const end = () => {
    tlEdgeStop(); tlTip(null);
    document.removeEventListener("pointermove", onMove); document.removeEventListener("pointerup", end);
    document.removeEventListener("pointercancel", end);
    scrubDrag = null;
  };
  const onMove = ev => { move(ev); tlEdgeScroll(ev, move); };
  scrubDrag = {el};
  stopReverse(); if (ED.shuttle < 0) ED.shuttle = 0;
  loadScrubAudio();
  move(e);
  document.addEventListener("pointermove", onMove);
  document.addEventListener("pointerup", end);
  document.addEventListener("pointercancel", end);
}
$("#ed-ruler").removeAttribute("aria-hidden");
$("#ed-ruler").addEventListener("pointerdown", e => {
  if (e.button !== 0) return;
  e.preventDefault();
  startScrub(e, $("#ed-markers"));
});
// hovering the timeline shows the time under the pointer
$("#ed-tl-inner").addEventListener("pointermove", e => {
  if (scrubDrag || waveDrag || cueDrag) return;
  if (e.target.closest(".ed-track-lbl")) { tlTip(null); return; }
  tlTip(e, tlTimeAt(e.clientX), e.ctrlKey || e.metaKey ? "sec" : "");
});
$("#ed-tl-inner").addEventListener("pointerleave", () => { if (!scrubDrag && !waveDrag && !cueDrag) tlTip(null); });

// Keyboard (Enter / Space) on a track icon: same as clicking it
$("#ed-cue-lanes").addEventListener("click", e => {
  const add = e.detail === 0 && e.target.closest("[data-track-add]");
  if (!add) return;
  openEdSection(add.dataset.trackAdd, true);
});
$("#ed-cue-lanes").addEventListener("pointerdown", e => {
  if (e.button !== 0) return;
  const add = e.target.closest("[data-track-add]");
  if (add) {
    openEdSection(add.dataset.trackAdd, true);
    return;
  }
  const pill = e.target.closest("[data-cue-kind]");
  if (!pill) {
    const trk = e.target.closest(".ed-track");
    if (trk) { e.preventDefault(); startScrub(e, trk); }
    return;
  }
  const kind = pill.dataset.cueKind, idx = Number(pill.dataset.cueIdx);
  const arr = cueArr(kind);
  const item = arr[idx];
  if (!item) return;
  const track = pill.parentElement, dur0 = Math.max(1, ED.duration || 1);
  const t0 = tlTimeAt(e.clientX, track, dur0);
  const resizing = !!e.target.closest("[data-cue-rs]");
  const grp = !resizing && multiSel()?.some(g => g.item === item) ? multiSel().map(g => ({...g, t0: Number(g.item.t) || 0})) : null;
  cueDrag = {
    toggle: e.shiftKey || e.ctrlKey || e.metaKey, group: grp,
    kind, item, startX: e.clientX, startT: Number(item.t) || 0,
    resize: !!e.target.closest("[data-cue-rs]"), startLen: cueLen(kind, item),
    track, grab: t0 - (Number(item.t) || 0), grabEnd: t0 - ((Number(item.t) || 0) + cueSpan(kind, item)),
    points: edEditPoints(grp ? new Set(grp.map(g => g.item)) : item, true),
    moved: false, pid: e.pointerId, pill,
  };
  try { $("#ed-cue-lanes").setPointerCapture(e.pointerId); } catch {}
});
function cueDragMove(e) {
  if (!cueDrag) return;
  const dx = e.clientX - cueDrag.startX;
  if (!cueDrag.moved && Math.abs(dx) < 4) return;
  if (!cueDrag.moved) {
    cueDrag.moved = true;
    pushUndo();
    cueDrag.pill.classList.add("dragging");
  }
  const dur = Math.max(1, ED.duration || 1);
  const trackW = cueDrag.track.getBoundingClientRect().width;
  const pt = tlTimeAt(e.clientX, cueDrag.track, dur);
  if (cueDrag.resize) {
    const {kind, item} = cueDrag;
    const t = Number(item.t) || 0, extra = cueSpan(kind, item) - cueLen(kind, item);   // zoom: in + out around the hold
    const se = tlSnap(pt - cueDrag.grabEnd, e, trackW, cueDrag.points);
    tlTip(e, se.t, se.snap);
    let len = Number(clamp(se.t - t - extra, 0.3, Math.max(0.3, dur - t)).toFixed(2));
    if (kind === "freeze") len = Math.min(len, 5.0);
    if (kind === "hit") len = Math.min(len, 8.0);
    if (kind === "speed" && ED.speeds.some(o => o !== item && item.t < o.t + o.dur && item.t + len > o.t)) return;
    if (kind === "zoom") item.hold_s = len; else item.dur = len;
    const span = kind === "zoom" ? (Number(item.in_s) || 0.18) + len + (Number(item.out_s) || 0.42) : len;
    cueDrag.pill.style.width = `${clamp(span / dur * 100, 0, 100).toFixed(2)}%`;
    cueDrag.pill.title = `${len.toFixed(1)} s`;
    return;
  }
  const maxT = Math.max(0, dur - (cueDrag.kind === "sfx" ? 0.05 : 0.25));
  // the start snaps; if it didn't, the end may (an effect can end exactly where another starts)
  const span = cueSpan(cueDrag.kind, cueDrag.item);
  let s = tlSnap(pt - cueDrag.grab, e, trackW, cueDrag.points);
  if (!s.snap && cueDrag.kind !== "sfx") {
    const se = tlSnap(pt - cueDrag.grab + span, e, trackW, cueDrag.points);
    if (se.snap) s = {t: se.t - span, snap: se.snap};
  }
  const nt = Number(clamp(s.t, 0, maxT).toFixed(2));
  tlTip(e, nt, s.snap);
  if (cueDrag.group) {
    // the whole group moves by the same amount, and stops at the clip's edges
    const g = cueDrag.group;
    const lo = -Math.min(...g.map(x => x.t0)), hi = Math.min(...g.map(x => Math.max(0, dur - 0.25) - x.t0));
    const delta = clamp(nt - cueDrag.startT, lo, Math.max(lo, hi));
    const mine = new Set(g.map(x => x.item));
    const clash = g.some(x => x.kind === "speed" && ED.speeds.some(o => !mine.has(o) && x.t0 + delta < o.t + o.dur && x.t0 + delta + (Number(x.item.dur) || 2) > o.t));
    if (clash) return;
    for (const x of g) x.item.t = Number((x.t0 + delta).toFixed(2));
    renderEdMarkers();
    seekTimeline(cueDrag.startT + delta);
    scrubSound(edVid.currentTime || 0);
    return;
  }
  if (cueDrag.kind === "speed") {
    const sd = Number(cueDrag.item.dur) || 2.0;
    const overlap = ED.speeds.some(other => other !== cueDrag.item && nt < other.t + other.dur && nt + sd > other.t);
    if (overlap) return;
  }
  cueDrag.item.t = nt;
  cueDrag.pill.style.left = `${clamp(nt / dur * 100, 0, 100).toFixed(2)}%`;
  seekTimeline(nt);
  scrubSound(edVid.currentTime || 0);
}
$("#ed-cue-lanes").addEventListener("pointermove", e => {
  if (!cueDrag) return;
  cueDragMove(e);
  if (cueDrag?.moved) tlEdgeScroll(e, cueDragMove);
});
function finishCueDrag() {
  if (!cueDrag) return;
  tlEdgeStop(); tlTip(null);
  const {kind, item, moved, pill, toggle, group} = cueDrag;
  pill.classList.remove("dragging");
  cueDrag = null;
  if (!moved && toggle) { toggleInSelection(kind, item); return; }   // Shift / Ctrl + click: add to / take out of the group
  if (moved && group) {
    const kinds = new Set(group.map(g => g.kind));
    kinds.forEach(k => cueArr(k).sort((a, b) => a.t - b.t));
    kinds.forEach(k => refreshEffectKind(k));
    if (ED.selZoom >= 0) ED.selZoom = -1;
    renderEdMarkers();
    announceDrag(`Moved ${group.length} effects`);
    return;
  }
  ED.selMulti = [];
  if (ED.ui === "full" && moved) openEdSection(kind);
  if (moved) {
    const arr = cueArr(kind);
    arr.sort((a, b) => a.t - b.t);
    if (kind === "zoom") { ED.selZoom = ED.zooms.indexOf(item); renderZoomList(); updateCropBoxUI(); }
    else if (kind === "sfx") renderSfxActive();
    else if (kind === "text") renderTextList();
    else if (kind === "hit") renderHitList();
    else if (kind === "freeze") renderFreezeList();
    else renderSpeedList();
    markEdDirty();
    renderEdMarkers();
    announceDrag(`Changed the ${kind === "sfx" ? "sound" : kind} at ${fmtT(item.t)}`);
  } else {
    // a click selects the effect (Delete removes it) and jumps to it
    ED.selCue = kind === "zoom" ? null : {kind, item};
    if (kind === "zoom") selectZoom(ED.zooms.indexOf(item), true);
    else { seekTimeline(item.t); renderEdMarkers(); }
  }
}
$("#ed-cue-lanes").addEventListener("pointerup", () => {
  if (cueDrag) { try { $("#ed-cue-lanes").releasePointerCapture(cueDrag.pid); } catch {} }
  finishCueDrag();
});
$("#ed-cue-lanes").addEventListener("lostpointercapture", finishCueDrag);
$("#ed-cue-lanes").addEventListener("pointercancel", () => { tlEdgeStop(); tlTip(null); if (cueDrag) { cueDrag.pill.classList.remove("dragging"); cueDrag = null; } });

$("#ed-add-zoom").onclick = () => addZoomCue("custom");
$("#ed-add-boom").onclick = $("#insp-quick-boom").onclick = () => addSfxCue("vine_boom");
$("#ed-combo-boom").onclick = $("#ed-combo-boom2").onclick = () => addViralCombo("boom");
$("#ed-combo-prowler").onclick = () => addViralCombo("prowler");
$("#ed-sfx-pads").addEventListener("click", e => {
  const b = e.target.closest("button");
  if (!b) return;
  if (b.dataset.padCombo) { addViralCombo(b.dataset.padCombo); return; }
  if (b.dataset.padSfx) addSfxCue(b.dataset.padSfx);
});
$("#ed-trim-in").onclick = () => {
  const t = Number(clamp(edVid.currentTime || 0, 0, Math.max(0, ED.trimEnd - 1.0)).toFixed(2));
  pushUndo(); ED.trimStart = t; markEdDirty(); toast(`Clip now starts at ${fmtTP(t)}`, true);
};
$("#ed-trim-out").onclick = () => {
  const t = Number(clamp(edVid.currentTime || ED.duration, ED.trimStart + 1.0, ED.duration).toFixed(2));
  pushUndo(); ED.trimEnd = t; markEdDirty(); toast(`Clip now ends at ${fmtTP(t)}`, true);
};
$("#ed-trim-reset").onclick = () => {
  pushUndo(); ED.trimStart = 0; ED.trimEnd = ED.duration; markEdDirty(); toast("Trim reset to full clip", true);
};
$("#ed-undo").onclick = undoEd;
$("#ed-redo").onclick = redoEd;
$("#ed-center-target").onclick = () => {
  pushUndo();
  commitCropChange(0.5, 0.42, 1.45, ED.selZoom >= 0);
};
document.querySelectorAll("[data-zpreset]").forEach(b => b.onclick = () => {
  if (ED.mode === "final") setEditorMode("preview", true);
  pushUndo();
  const c = ensureActiveZoom(false);
  const spec = {
    smooth: {zoom: 1.30, in_s: 0.7, hold_s: 1.6, out_s: 0.8, ease: "smooth"},
    custom: {zoom: 1.50, in_s: 0.22, hold_s: 1.2, out_s: 0.45, ease: "snap"},
    dramatic: {zoom: 1.80, in_s: 0.4, hold_s: 1.4, out_s: 0.6, ease: "smooth"},
  }[b.dataset.zpreset] || {zoom: 1.45, in_s: 0.35, hold_s: 1.2, out_s: 0.5, ease: "smooth"};
  Object.assign(c, spec);
  ED.crop.ease = spec.ease;
  syncInspectorZoomSliders();
  renderZoomList(); markEdDirty(); updateCropBoxUI(); applyLiveFrame(edVid.currentTime || 0);
});

$("#ed-zoom-list").addEventListener("click", e => {
  const b = e.target.closest("button");
  if (!b) {
    const card = e.target.closest("[data-zidx]");
    if (card) selectZoom(Number(card.dataset.zidx), false);
    return;
  }
  if (b.dataset.zsel != null) { selectZoom(Number(b.dataset.zsel), true); return; }
  if (b.dataset.zprev != null) { previewZoomCue(Number(b.dataset.zprev)); return; }
  if (b.dataset.znudge != null) {
    const idx = Number(b.dataset.znudge), delta = Number(b.dataset.delta);
    const z = ED.zooms[idx];
    if (z) {
      pushUndo();
      z.t = Number(clamp(z.t + delta, 0, Math.max(0, ED.duration - 0.15)).toFixed(2));
      ED.zooms.sort((a, b2) => a.t - b2.t);
      ED.selZoom = ED.zooms.indexOf(z);
      renderZoomList(); markEdDirty(); seekTimeline(z.t);
    }
    return;
  }
  if (b.dataset.zdel != null) {
    const idx = Number(b.dataset.zdel);
    pushUndo();
    ED.zooms.splice(idx, 1);
    if (ED.selZoom === idx) ED.selZoom = ED.zooms.length ? Math.min(idx, ED.zooms.length - 1) : -1;
    else if (ED.selZoom > idx) ED.selZoom--;
    renderZoomList(); markEdDirty(); updateCropBoxUI(); applyLiveFrame(edVid.currentTime || 0);
  }
});

$("#ed-sfx-active").addEventListener("click", e => {
  const b = e.target.closest("button"); if (!b) return;
  if (b.dataset.sjump != null) seekTimeline(ED.sfx[Number(b.dataset.sjump)]?.t || 0);
  if (b.dataset.splay) playOneSfx(b.dataset.splay, Number(b.dataset.sgain ?? -4), true);
  if (b.dataset.snudge != null) {
    const s = ED.sfx[Number(b.dataset.snudge)];
    if (s) {
      pushUndo();
      s.t = Number(clamp(s.t + Number(b.dataset.delta), 0, Math.max(0, ED.duration - 0.05)).toFixed(2));
      ED.sfx.sort((a, b2) => a.t - b2.t);
      renderSfxActive(); markEdDirty(); seekTimeline(s.t);
    }
    return;
  }
  if (b.dataset.sdel != null) { pushUndo(); ED.sfx.splice(Number(b.dataset.sdel), 1); renderSfxActive(); markEdDirty(); }
});
$("#ed-sfx-active").addEventListener("input", e => {
  const row = e.target.closest("[data-sidx]"); if (!row) return;
  const s = ED.sfx[Number(row.dataset.sidx)]; if (!s) return;
  if (e.target.dataset.sfield === "gain_db") {
    s.gain_db = Number(e.target.value);
    syncRangeSlider(e.target, `${s.gain_db} dB`);
  }
  markEdDirty();
});
$("#ed-sfx-q").addEventListener("input", e => { ED.sfxQuery = e.target.value; renderSfxLibrary(); });
$("#ed-sfx-cats").addEventListener("click", e => {
  const b = e.target.closest("[data-scat]"); if (!b) return;
  ED.sfxCat = b.dataset.scat; ED.sfxQuery = ""; $("#ed-sfx-q").value = ""; renderSfxLibrary();
});
$("#ed-sfx-list").addEventListener("click", async e => {
  const b = e.target.closest("button"); if (!b) return;
  if (b.dataset.libPlay) playOneSfx(b.dataset.libPlay, -2, true);
  if (b.dataset.libAdd) addSfxCue(b.dataset.libAdd);
  if (b.dataset.libDel) {
    const ok = await askConfirm({
      title: "Delete custom sound effect?",
      body: "This removes the audio file from your Sound Library permanently.",
      confirmLabel: "Delete Sound",
      cancelLabel: "Cancel",
      danger: true,
    });
    if (!ok) return;
    try {
      await api(`/api/sfx/${encodeURIComponent(b.dataset.libDel)}`, {method: "DELETE"});
      await loadSfxCatalog(true); renderSfxLibrary(); toast("Custom sound deleted", true);
    } catch (err) { toast(err.message); }
  }
});
$("#ed-sfx-upload").onsubmit = async e => {
  e.preventDefault();
  const inp = $("#ed-sfx-file"), btn = $("#ed-sfx-upbtn");
  if (!inp.files || !inp.files.length) { toast("Choose an audio file or .zip pack first"); return; }
  btn.disabled = true; btn.innerHTML = `<span class="spin"></span>`;
  try {
    const fd = new FormData();
    for (const f of inp.files) fd.append("files", f);
    const res = await api("/api/sfx/upload", {method: "POST", body: fd});
    inp.value = "";
    await loadSfxCatalog(true);
    ED.sfxCat = "Custom"; ED.sfxQuery = ""; $("#ed-sfx-q").value = "";
    renderSfxLibrary();
    toast(`Imported ${res.count || 1} sound effect(s)`, true);
  } catch (err) { toast(err.message); }
  btn.disabled = false; btn.textContent = "Add your own";
};

$("#ed-caps-on").onchange = e => { pushUndo(); ED.captionsEnabled = e.target.checked; renderSubEditor(); markEdDirty(); };
$("#ed-cap-style").onchange = e => { pushUndo(); ED.captionStyle = e.target.value; renderSubEditor(); markEdDirty(); };
$("#ed-cap-style-grid").addEventListener("click", e => {
  const b = e.target.closest("[data-cstyle]");
  if (!b || b.disabled) return;
  if (b.dataset.cstyle === "mine") { applyMyStyle(); return; }
  pushUndo();
  ED.captionStyle = b.dataset.cstyle;
  renderSubEditor();
  markEdDirty();
});
/* Subtitle size (font px at 1080 wide = %) and height (px from the layout's own spot) - sliders with a live guide */
const CAP_SIZE_NAMES = {compact: 84, normal: 100, big: 116}, CAP_POS_NAMES = {higher: -190, normal: 0, lower: 190};
const capSizePx = v => typeof v === "string" && v in CAP_SIZE_NAMES ? CAP_SIZE_NAMES[v] : clamp(Number(v) || 100, 60, 160);
const capOffPx = v => typeof v === "string" && v in CAP_POS_NAMES ? CAP_POS_NAMES[v] : clamp(Number(v) || 0, -700, 500);
function showCapGuide() {
  const g = $("#ed-cap-guide"), st = $("#ed-stage");
  if (!g || !st) return;
  const lay = ED.layout && ED.layout !== "auto" ? ED.layout : "auto";
  const base = (ED.capY || {})[lay] ?? (ED.capY || {}).auto ?? 1450;
  const [lo, hi] = ED.capBounds || [400, 1500];
  const y = clamp(base + capOffPx(ED.captionPos), lo, hi);
  const k = (st.clientWidth || 310) / 1080;
  const line = (ED.subLines || []).find(ln => (edVid.currentTime || 0) <= ln.end) || ED.subLines?.[0];
  g.querySelector("span").textContent = line ? String(line.text || "").slice(0, 40) : "Subtitles";
  g.querySelector("span").style.fontSize = `${Math.max(8, capSizePx(ED.captionSize) * k * 0.95).toFixed(1)}px`;
  g.style.top = `${(y / 1920 * 100).toFixed(2)}%`;
  g.classList.remove("hidden");
  clearTimeout(ED._capGuideT);
  ED._capGuideT = setTimeout(() => g.classList.add("hidden"), 1800);
}
$("#ed-cap-size-rng").addEventListener("input", e => {
  if (!ED.name) return;
  ED.captionSize = Number(e.target.value);
  renderSubEditor(); markEdDirty(); showCapGuide();
});
$("#ed-cap-pos-rng").addEventListener("input", e => {
  if (!ED.name) return;
  ED.captionPos = -Number(e.target.value);
  renderSubEditor(); markEdDirty(); showCapGuide();
});
$("#ed-transcribe-btn").onclick = async () => {
  if (!ED.name) return;
  const btn = $("#ed-transcribe-btn");
  if (ED.wordsEdited && !(await askConfirm({title: "Redo the subtitles?", body: "Your changes to the subtitle text will be replaced by a fresh transcription.", confirmLabel: "Redo subtitles"}))) return;
  btn.disabled = true;
  btn.innerHTML = `<span class="spin"></span> Listening…`;
  try {
    const language = $("#ed-redo-lang").value;
    const english = $("#ed-redo-en").checked;
    const res = await api(`/api/review/${encodeURIComponent(ED.name)}/transcribe`, {json: {language, english}});
    if (english && res.translated === false) toast("Couldn't translate - the subtitles are in the spoken language");
    pushUndo();
    ED.words = res.words || [];
    ED.script = res.script || "latin";
    ED.language = res.language || language;
    ED.subLines = buildSubLines(ED.words, ED.script);
    ED.subShift = 0;
    ED.wordsEdited = true; ED.forceBurnSubs = true;  // the next save burns the new subtitles in
    markEdDirty();
    renderSubEditor();
    toast(ED.words.length ? "New subtitles ready" : "No speech found", !!ED.words.length);
  } catch (err) { toast(err.message); }
  btn.disabled = false;
  btn.textContent = "Redo subtitles";
};
$("#ed-layout").onchange = e => {
  pushUndo();
  ED.layout = e.target.value;
  const eff = ED.layout === "auto" ? ED.detectedLayout : ED.layout;
  $("#ed-hook-wrap").classList.toggle("hidden", !ED.hasRaw || eff !== "gameplay" || !!ED.splitBgVideo);
  markEdDirty();
  refreshFraming();
};
$("#ed-split-bg").onchange = e => {
  pushUndo();
  ED.splitBgVideo = e.target.value;
  const eff = ED.layout === "auto" ? ED.detectedLayout : ED.layout;
  $("#ed-hook-wrap").classList.toggle("hidden", !ED.hasRaw || eff !== "gameplay" || !!ED.splitBgVideo);
  markEdDirty();
  refreshFraming();
};
$("#ed-hook").oninput = e => { ED.hookText = e.target.value; markEdDirty(); };
$("#ed-sub-list").addEventListener("click", e => {
  const b = e.target.closest("[data-sub-jump]");
  if (b) { seekTimeline(Number(b.dataset.subJump)); edVid.play().catch(() => {}); return; }
  const del = e.target.closest("[data-sub-del]");
  if (del) {
    pushUndo();
    ED.subLines.splice(Number(del.dataset.subDel), 1);
    ED.wordsEdited = true; markEdDirty(); renderSubEditor();
  }
});
$("#ed-sub-list").addEventListener("input", e => {
  if (e.target.dataset.subIdx == null) return;
  const ln = ED.subLines[Number(e.target.dataset.subIdx)];
  if (ln) { ln.text = e.target.value.replace(/\s*\n\s*/g, " "); ED.wordsEdited = true; markEdDirty(); }
});
// Enter jumps to the next line (Shift+Enter to the one before); a subtitle line has no line breaks
$("#ed-sub-list").addEventListener("keydown", e => {
  if (e.key !== "Enter" || e.target.dataset.subIdx == null) return;
  e.preventDefault();
  const next = $(`#ed-sub-list [data-sub-idx="${Number(e.target.dataset.subIdx) + (e.shiftKey ? -1 : 1)}"]`);
  if (next) { next.focus(); next.setSelectionRange(next.value.length, next.value.length); } else e.target.blur();
});

$("#ed-txt-style-seg").addEventListener("click", e => {
  const b = e.target.closest("[data-tstyle-val]"); if (!b) return;
  $("#ed-txt-style").value = b.dataset.tstyleVal;
  $("#ed-txt-style-seg").querySelectorAll("button").forEach(x => x.classList.toggle("on", x === b));
});
$("#ed-txt-pos-seg").addEventListener("click", e => {
  const b = e.target.closest("[data-tpos-val]"); if (!b) return;
  $("#ed-txt-pos").value = b.dataset.tposVal;
  $("#ed-txt-pos-seg").querySelectorAll("button").forEach(x => x.classList.toggle("on", x === b));
});
function renderMyTextPresets() {
  $("#ed-txt-mine").innerHTML = (ED.textPresets || []).map((p, i) =>
    `<button type="button" class="pad-btn mine" data-tpreset="${esc(p.text)}" data-tstyle="${esc(p.style)}" data-tpos="${esc(p.pos)}" title="${esc(p.text)}"><span>${esc(p.text)}</span><i class="pad-x" data-tpreset-del="${i}" role="button" aria-label="Delete this preset" title="Delete this preset">✕</i></button>`).join("");
}
async function loadTextPresets() {
  try { ED.textPresets = (await api("/api/text-presets")).items || []; } catch { ED.textPresets = ED.textPresets || []; }
  renderMyTextPresets();
}
loadTextPresets();
$("#ed-txt-presets").addEventListener("click", async e => {
  const del = e.target.closest("[data-tpreset-del]");
  if (del) {
    e.stopPropagation();
    try {
      ED.textPresets = (await api(`/api/text-presets/${Number(del.dataset.tpresetDel)}`, {method: "DELETE"})).items || [];
      renderMyTextPresets(); toast("Preset deleted", true);
    } catch (err) { toast(err.message); }
    return;
  }
  if (e.target.closest("#ed-txt-preset-add")) {
    const inp = $("#ed-txt-in");
    if (!inp.value.trim()) { toast("Type the text in the box above, pick a style, then press +"); inp.focus(); return; }
    try {
      ED.textPresets = (await api("/api/text-presets", {json: {text: inp.value, style: $("#ed-txt-style").value, pos: $("#ed-txt-pos").value}})).items || [];
      renderMyTextPresets(); toast("Saved as a preset", true);
    } catch (err) { toast(err.message); }
    return;
  }
  const b = e.target.closest("[data-tpreset]"); if (!b) return;
  addTextCue(b.dataset.tpreset, b.dataset.tstyle || "impact", b.dataset.tpos || "top");
});
$("#ed-txt-add").onclick = () => {
  const inp = $("#ed-txt-in");
  if (!inp.value.trim()) { toast("Enter text first"); inp.focus(); return; }
  addTextCue(inp.value, $("#ed-txt-style").value, $("#ed-txt-pos").value);
  inp.value = "";
};
$("#ed-txt-in").addEventListener("keydown", e => { if (e.key === "Enter") { e.preventDefault(); $("#ed-txt-add").click(); } });
$("#ed-txt-list").addEventListener("click", e => {
  const card = e.target.closest("[data-tidx]");
  const b = e.target.closest("button");
  if (card && ED.selText !== Number(card.dataset.tidx)) selectText(Number(card.dataset.tidx));
  if (!b) return;
  const tx = card ? ED.texts[Number(card.dataset.tidx)] : null;
  const setTx = fn => { pushUndo(); fn(tx); renderTextList(); markEdDirty(); applyLiveFrame(edVid.currentTime || 0); };
  if (tx && b.dataset.tanim) { setTx(x => { if (b.dataset.tanim === "none") delete x.anim; else x.anim = b.dataset.tanim; }); return; }
  if (tx && b.dataset.tstyleSet) { setTx(x => { x.style = b.dataset.tstyleSet; }); return; }
  if (tx && b.dataset.tcolor != null) { setTx(x => { if (b.dataset.tcolor) x.color = b.dataset.tcolor; else delete x.color; }); return; }
  if (tx && b.dataset.tcenter != null) { setTx(x => { x.x = 0.5; if (x.y == null) x.y = textXY(x).py; }); return; }
  if (tx && b.dataset.tplace != null) { setTx(x => { x.pos = b.dataset.where; x.y = TEXT_POS_Y[b.dataset.where]; if (x.x == null) x.x = 0.5; }); return; }
  if (b.dataset.tjump != null) { seekTimeline(ED.texts[Number(b.dataset.tjump)]?.t || 0); return; }
  if (b.dataset.tnudge != null) {
    const x = ED.texts[Number(b.dataset.tnudge)];
    if (x) {
      pushUndo();
      x.t = Number(clamp(x.t + Number(b.dataset.delta), 0, Math.max(0, ED.duration - 0.2)).toFixed(2));
      ED.texts.sort((a, b2) => a.t - b2.t);
      renderTextList(); markEdDirty(); seekTimeline(x.t);
    }
    return;
  }
  if (b.dataset.tdel != null) {
    pushUndo(); ED.texts.splice(Number(b.dataset.tdel), 1);
    renderTextList(); markEdDirty(); applyLiveFrame(edVid.currentTime || 0);
  }
});
$("#ed-txt-list").addEventListener("input", e => {
  const card = e.target.closest("[data-tidx]"); if (!card) return;
  const x = ED.texts[Number(card.dataset.tidx)]; if (!x) return;
  const f = e.target.dataset.tfield;
  if (f === "text") x.text = e.target.value.slice(0, 80);
  else if (f === "dur") {
    x.dur = Number(e.target.value);
    e.target.previousElementSibling.textContent = `${x.dur.toFixed(1)}s`;
    syncRangeSlider(e.target, `${x.dur.toFixed(1)} seconds`);
  } else if (f === "size") {
    x.size = Number(e.target.value);
    e.target.previousElementSibling.textContent = `${Math.round(x.size * 100)}%`;
    syncRangeSlider(e.target, `${Math.round(x.size * 100)} percent`);
  } else if (f === "color") {
    x.color = e.target.value.toUpperCase();
    card.querySelectorAll("[data-tcolor]").forEach(b => b.classList.remove("on"));
  }
  markEdDirty(); applyLiveFrame(edVid.currentTime || 0);
});

$("#ed-spd-presets").addEventListener("click", e => {
  if (e.target.closest("[data-velocity]")) { addVelocity(); return; }
  if (e.target.closest("[data-freeze]")) { addFreeze(); return; }
  const b = e.target.closest("[data-spreset]"); if (!b) return;
  addSpeedCue(Number(b.dataset.spreset), Number(b.dataset.sdur || 2.0));
});
$("#ed-spd-list").addEventListener("click", e => {
  const b = e.target.closest("button"); if (!b) return;
  if (b.dataset.spjump != null) { seekTimeline(ED.speeds[Number(b.dataset.spjump)]?.t || 0); return; }
  if (b.dataset.spnudge != null) {
    const s = ED.speeds[Number(b.dataset.spnudge)];
    if (s) {
      const nt = Number(clamp(s.t + Number(b.dataset.delta), 0, Math.max(0, ED.duration - 0.35)).toFixed(2));
      const overlap = ED.speeds.some(other => other !== s && nt < other.t + other.dur && nt + s.dur > other.t);
      if (overlap) { toast("Speed segments cannot overlap"); return; }
      pushUndo();
      s.t = nt;
      ED.speeds.sort((a, b2) => a.t - b2.t);
      renderSpeedList(); markEdDirty(); seekTimeline(s.t);
    }
    return;
  }
  if (b.dataset.spdel != null) {
    pushUndo(); ED.speeds.splice(Number(b.dataset.spdel), 1);
    renderSpeedList(); markEdDirty(); applyLiveFrame(edVid.currentTime || 0);
  }
});
$("#ed-spd-list").addEventListener("input", e => {
  const card = e.target.closest("[data-spidx]"); if (!card) return;
  const idx = Number(card.dataset.spidx);
  const s = ED.speeds[idx]; if (!s) return;
  if (e.target.dataset.spfield === "dur") {
    const maxEnd = idx + 1 < ED.speeds.length ? ED.speeds[idx + 1].t : ED.duration;
    s.dur = Number(clamp(Number(e.target.value), 0.4, Math.max(0.4, maxEnd - s.t)).toFixed(2));
    e.target.value = s.dur;
    e.target.previousElementSibling.textContent = `${s.dur.toFixed(1)}s`;
    syncRangeSlider(e.target, `${s.dur.toFixed(1)} seconds`);
  }
  markEdDirty();
});

/* Manual Camera Crop Box */
let camDrag = null;
function setCamOverrideRect(x, y, w, h) {
  const cw = clamp(w, 0.08, 1.0), ch = clamp(h, 0.08, 1.0);
  const cx = clamp(x, 0, 1 - cw), cy = clamp(y, 0, 1 - ch);
  ED.camOverride = {x: Number(cx.toFixed(4)), y: Number(cy.toFixed(4)), w: Number(cw.toFixed(4)), h: Number(ch.toFixed(4))};
  if (ED.hasRaw && !ED.availableLayouts.includes("split")) {
    ED.availableLayouts.splice(1, 0, "split", "camb");
    renderSubEditor();
  }
  updateCamCropUI();
  markEdDirty();
}
$("#ed-cam-wrap").addEventListener("pointerdown", e => {
  if (!ED.hasRaw || e.button !== 0) return;
  const wrap = $("#ed-cam-wrap");
  const rect = wrap.getBoundingClientRect();
  const gEl = e.target.closest("#ed-game-box");
  const camShown = !$("#ed-cam-box").classList.contains("hidden");
  if ((gEl && !e.target.closest("#ed-cam-box")) || !camShown) {
    const c = ED.framing && ED.framing.content;
    if (!c || $("#ed-game-box").classList.contains("locked")) return;
    pushUndo();
    camDrag = {mode: "game", rect, startX: e.clientX, startR: {...c}, pid: e.pointerId};
    try { wrap.setPointerCapture(e.pointerId); } catch {}
    return;
  }
  const base = ED.camOverride || ED.autoCamNorm || {x: 0.68, y: 0.04, w: 0.28, h: 0.34};
  const hEl = e.target.closest("[data-cam-handle]");
  const inBox = !!e.target.closest("#ed-cam-box");
  pushUndo();
  if (hEl) {
    camDrag = {mode: hEl.dataset.camHandle, rect, startX: e.clientX, startY: e.clientY, startR: {...base}, pid: e.pointerId};
  } else if (inBox) {
    camDrag = {mode: "move", rect, startX: e.clientX, startY: e.clientY, startR: {...base}, pid: e.pointerId};
  } else {
    const px = clamp((e.clientX - rect.left) / Math.max(1, rect.width), 0, 1);
    const py = clamp((e.clientY - rect.top) / Math.max(1, rect.height), 0, 1);
    setCamOverrideRect(px - base.w / 2, py - base.h / 2, base.w, base.h);
    camDrag = {mode: "move", rect, startX: e.clientX, startY: e.clientY, startR: {...ED.camOverride}, pid: e.pointerId};
  }
  try { wrap.setPointerCapture(e.pointerId); } catch {}
});
$("#ed-cam-wrap").addEventListener("pointermove", e => {
  if (!camDrag) return;
  const {mode, rect, startX, startY, startR} = camDrag;
  const rw = Math.max(1, rect.width), rh = Math.max(1, rect.height);
  if (mode === "game") {
    const x = clamp(startR.x + (e.clientX - startX) / rw, 0, 1 - startR.w);
    ED.framing.content = {...startR, x};
    ED.gameFocusX = Number((x + startR.w / 2).toFixed(4));
    placeBox($("#ed-game-box"), ED.framing.content);
    markEdDirty();
    return;
  }
  if (mode === "move") {
    const dx = (e.clientX - startX) / rw, dy = (e.clientY - startY) / rh;
    setCamOverrideRect(startR.x + dx, startR.y + dy, startR.w, startR.h);
    return;
  }
  const px = clamp((e.clientX - rect.left) / rw, 0, 1);
  const py = clamp((e.clientY - rect.top) / rh, 0, 1);
  const right = startR.x + startR.w, bottom = startR.y + startR.h;
  let nx = startR.x, ny = startR.y, nw = startR.w, nh = startR.h;
  if (mode === "se") { nw = clamp(px - nx, 0.08, 1 - nx); nh = clamp(py - ny, 0.08, 1 - ny); }
  else if (mode === "nw") { nx = clamp(px, 0, right - 0.08); ny = clamp(py, 0, bottom - 0.08); nw = right - nx; nh = bottom - ny; }
  else if (mode === "ne") { nw = clamp(px - nx, 0.08, 1 - nx); ny = clamp(py, 0, bottom - 0.08); nh = bottom - ny; }
  else if (mode === "sw") { nx = clamp(px, 0, right - 0.08); nw = right - nx; nh = clamp(py - ny, 0.08, 1 - ny); }
  setCamOverrideRect(nx, ny, nw, nh);
});
$("#ed-cam-wrap").addEventListener("pointerup", () => {
  if (!camDrag) return;
  try { $("#ed-cam-wrap").releasePointerCapture(camDrag.pid); } catch {}
  camDrag = null;
  refreshFraming();
});
$("#ed-cam-wrap").addEventListener("lostpointercapture", () => { camDrag = null; });
$("#ed-cam-wrap").addEventListener("pointercancel", () => { camDrag = null; });
$("#ed-cam-reset").onclick = () => {
  if (!ED.camOverride && ED.gameFocusX == null) return;
  pushUndo(); ED.camOverride = null; ED.gameFocusX = null; updateCamCropUI(); markEdDirty(); refreshFraming();
  toast("Auto framing", true);
};
$("#ed-nocam").onclick = () => {
  pushUndo();
  ED.layout = "gameplay";
  $("#ed-layout").value = ED.availableLayouts.includes("gameplay") ? "gameplay" : ED.layout;
  $("#ed-hook-wrap").classList.toggle("hidden", !ED.hasRaw || !!ED.splitBgVideo);
  markEdDirty(); refreshFraming();
  toast("Gameplay only", true);
};
$("#ed-addcam").onclick = () => {
  pushUndo();
  const r = ED.camOverride || ED.autoCamNorm || {x: 0.02, y: 0.04, w: 0.26, h: 0.32};
  ED.layout = "split";
  setCamOverrideRect(r.x, r.y, r.w, r.h);           // also makes "camera on top / at bottom" selectable
  $("#ed-layout").value = "split";
  $("#ed-hook-wrap").classList.add("hidden");
  refreshFraming();
  toast("Drag the red box onto the camera", true);
};
let _frameTimer = null;
$("#ed-frame-t").addEventListener("input", e => {
  clearTimeout(_frameTimer);
  _frameTimer = setTimeout(() => { ED.frameT = Number(e.target.value); updateCamCropUI(); }, 120);
});

/* Cut parts out */
$("#ed-cut-pauses").onclick = () => {
  if (ED.mode === "final") setEditorMode("preview", true);
  if (!ED.subLines.length) { toast("This clip needs subtitles to find its pauses"); return; }
  const found = findPauseCuts();
  if (!found.length) { toast("No long quiet pauses in this clip", true); return; }
  pushUndo();
  const before = ED.cuts.reduce((n, c) => n + c.dur, 0);
  if (!setCuts([...ED.cuts, ...found])) return;
  const gained = ED.cuts.reduce((n, c) => n + c.dur, 0) - before;
  toast(`Removed ${gained.toFixed(1)} s of pauses`, true);
};
$("#ed-cut-mark").onclick = () => {
  if (ED.mode === "final") setEditorMode("preview", true);
  const t = Number((edVid.currentTime || 0).toFixed(2));
  if (ED.cutStart == null) {
    ED.cutStart = t; renderCuts();
    toast("Now move to the cut end", true);
    return;
  }
  const a = Math.min(ED.cutStart, t), b = Math.max(ED.cutStart, t);
  ED.cutStart = null;
  if (b - a < 0.1) { renderCuts(); toast("Move the playhead first, then end the cut"); return; }
  pushUndo();
  setCuts([...ED.cuts, {t: a, dur: b - a}]);
  renderCuts();
};
$("#ed-cut-list").addEventListener("click", e => {
  const j = e.target.closest("[data-cut-jump]");
  if (j) { seekTimeline(Math.max(0, Number(j.dataset.cutJump) - 1)); edVid.play().catch(() => {}); return; }
  const d = e.target.closest("[data-cut-del]");
  if (d) { pushUndo(); setCuts(ED.cuts.filter((_, i) => i !== Number(d.dataset.cutDel))); }
});

/* Subtitles: position, timing, find & replace, redo in a chosen language */
document.querySelectorAll("[data-sub-shift]").forEach(b => b.addEventListener("click", () => {
  if (!ED.subLines.length) return;
  pushUndo();
  const d = Number(b.dataset.subShift);
  const sh = w => { w.start = Number(Math.max(0, w.start + d).toFixed(3)); w.end = Number(Math.max(w.start + 0.04, w.end + d).toFixed(3)); };
  for (const ln of ED.subLines) { ln.words.forEach(sh); ln.start = ln.words[0].start; ln.end = ln.words[ln.words.length - 1].end; }
  ED.subShift = Number((ED.subShift + d).toFixed(1));
  ED.wordsEdited = true; markEdDirty(); renderSubEditor();
}));
$("#ed-repl-btn").onclick = async () => {
  const find = $("#ed-find").value.trim(), repl = $("#ed-repl").value.trim();
  if (!find) { toast("Type the word to find first"); $("#ed-find").focus(); return; }
  const esc_ = find.replace(/[.*+?^${}()|[\]\\]/g, "\\$&").replace(/\s+/g, "\\s+");
  // whole words only ("art" must not change "party"); Chinese/Japanese have no spaces, so they match anywhere
  const re = ED.script === "cjk" ? new RegExp(esc_, "giu") : new RegExp(`(?<![\\p{L}\\p{N}])${esc_}(?![\\p{L}\\p{N}])`, "giu");
  let n = 0;
  pushUndo();
  for (const ln of ED.subLines) {
    const t = ln.text.replace(re, () => { n++; return repl; });
    if (t !== ln.text) ln.text = t.replace(/\s+/g, " ").trim();
  }
  if (!n) ED.undoStack.pop(), syncUndoButtons();
  else { ED.wordsEdited = true; markEdDirty(); renderSubEditor(); }
  let saved = false;
  if ($("#ed-repl-save").checked && repl) {
    try {
      const r = await api("/api/caption-fixes", {json: {wrong: find, right: repl}});
      if (settings) settings.CAPTION_FIXES = r.CAPTION_FIXES;
      if ($("#s-CAPTION_FIXES")) $("#s-CAPTION_FIXES").value = r.CAPTION_FIXES;
      saved = true;
    } catch (err) { toast(err.message); }
  }
  if (!n && !saved) { toast(`"${find}" isn't in the subtitles`); return; }
  toast(`${n ? `Replaced ${n} time${n === 1 ? "" : "s"}` : "Nothing to replace here"}${saved ? ", and remembered for future clips" : ""}`, true);
};
$("#ed-find").addEventListener("keydown", e => { if (e.key === "Enter") { e.preventDefault(); $("#ed-repl").focus(); } });
$("#ed-repl").addEventListener("keydown", e => { if (e.key === "Enter") { e.preventDefault(); $("#ed-repl-btn").click(); } });
function updateSubNow(t) {
  const rows = document.querySelectorAll("#ed-sub-list .sub-row");
  if (!rows.length) return;
  const i = ED.subLines.findIndex(ln => t >= ln.start - 0.05 && t < ln.end + 0.15);
  rows.forEach((r, k) => r.classList.toggle("now", k === i));
  const list = $("#ed-sub-list");
  if (i >= 0 && !edVid.paused && !list.contains(document.activeElement)) {
    const rr = rows[i].getBoundingClientRect(), lr = list.getBoundingClientRect();
    if (rr.top < lr.top || rr.bottom > lr.bottom) list.scrollTop += rr.top - lr.top - 8;
  }
}

$("#ed-reset-fx").onclick = () => {
  if (!ED.zooms.length && !ED.sfx.length && !ED.texts.length && !ED.speeds.length && !ED.hits.length && !ED.freezes.length && !ED.cuts.length
      && !ED.splitBgVideo && !finishActive() && ED.trimStart <= 0.03 && ED.trimEnd >= ED.duration - 0.03) return;
  pushUndo();
  ED.zooms = []; ED.sfx = []; ED.texts = []; ED.speeds = []; ED.hits = []; ED.freezes = []; ED.cuts = []; ED.cutStart = null; ED.splitBgVideo = "";
  ED.trimStart = 0; ED.trimEnd = ED.duration; ED.selZoom = -1; ED.finish = defaultFinish(); renderFinishUI();
  renderZoomList(); renderSfxActive(); renderTextList(); renderSpeedList(); renderHitList(); renderFreezeList(); renderCuts(); renderSubEditor();
  updateCropBoxUI(); markEdDirty(); applyLiveFrame(edVid.currentTime || 0);
  toast("Effects cleared", true);
};
/* ---------- Finishing look: colour, fades, clip volume, background music (render.apply_finish on Save) ---------- */
function defaultFinish() {
  return {adjust: {brightness: 0, contrast: 0, saturation: 0, filter: "none"}, volume: 1, music: null, fade_in: 0, fade_out: 0, clean_audio: true};
}
function finishActive() {
  const f = ED.finish || defaultFinish(), a = f.adjust || {};
  return !!(a.brightness || a.contrast || a.saturation || (a.filter && a.filter !== "none") || Math.abs((f.volume ?? 1) - 1) > 0.01
            || f.music || f.fade_in || f.fade_out);
}
const FLT_CSS = {none: "", vivid: "saturate(1.35) contrast(1.06)", punchy: "contrast(1.18) saturate(1.15)",
                 warm: "sepia(.18) saturate(1.12)", cool: "hue-rotate(-10deg) saturate(.95) brightness(1.02)",
                 vintage: "sepia(.4) contrast(.92)", bw: "grayscale(1) contrast(1.12)"};
function finishPreview(t) {
  const f = ED.finish || defaultFinish(), a = f.adjust || {};
  const live = ED.mode === "preview";
  const aud = $("#ed-music-audio");
  if (!live) {
    edVid.style.filter = ""; edVid.volume = 1;
    if (aud && !aud.paused) aud.pause();
    return;
  }
  let k = 1;                                       // fades: picture (and sound) from / to black
  const t0 = ED.trimStart || 0, t1 = ED.trimEnd || ED.duration;
  if (f.fade_in > 0) k = Math.min(k, clamp((t - t0) / f.fade_in, 0, 1));
  if (f.fade_out > 0) k = Math.min(k, clamp((t1 - t) / f.fade_out, 0, 1));
  const parts = [];
  const br = (1 + 0.5 * (a.brightness || 0)) * k;
  if (Math.abs(br - 1) > 0.001) parts.push(`brightness(${br.toFixed(3)})`);
  if (a.contrast) parts.push(`contrast(${(1 + 0.5 * a.contrast).toFixed(3)})`);
  if (a.saturation) parts.push(`saturate(${(1 + a.saturation).toFixed(3)})`);
  const flt = ED.hoverFilter != null ? ED.hoverFilter : a.filter;
  if (FLT_CSS[flt]) parts.push(FLT_CSS[flt]);
  edVid.style.filter = parts.join(" ");
  edVid.volume = clamp((f.volume ?? 1) * k, 0, 1);
  if (!aud) return;
  const m = f.music;
  if (!m || edVid.paused) { if (!aud.paused) aud.pause(); return; }
  const want = `/api/music/${encodeURIComponent(m.id)}/audio`;
  if (aud.getAttribute("src") !== want) { aud.src = want; aud.load(); }
  const songT = (m.offset || 0) + Math.max(0, t - t0);
  aud.volume = clamp((m.volume ?? 0.35) * k * (m.duck === false ? 1 : 0.8), 0, 1);
  if (aud.readyState >= 1) {
    const len = isFinite(aud.duration) && aud.duration > 0 ? aud.duration : 0;
    const target = len ? songT % len : songT;
    if (Math.abs((aud.currentTime || 0) - target) > 0.35) { try { aud.currentTime = target; } catch {} }
  }
  if (aud.paused) aud.play().catch(() => {});
}
function renderFinishUI() {
  const f = ED.finish || (ED.finish = defaultFinish()), a = f.adjust;
  document.querySelectorAll("#ed-flt-grid [data-flt]").forEach(b => b.classList.toggle("on", b.dataset.flt === (a.filter || "none")));
  for (const k of ["brightness", "contrast", "saturation"]) {
    $(`#ed-adj-${k}`).value = a[k] || 0;
    $(`#ed-adj-${k}-val`).textContent = `${a[k] > 0 ? "+" : ""}${Math.round((a[k] || 0) * 100)}`;
  }
  $("#ed-clean-audio").checked = f.clean_audio !== false;
  $("#ed-fade-in").checked = f.fade_in > 0;
  $("#ed-fade-out").checked = f.fade_out > 0;
  $("#ed-clip-vol").value = f.volume ?? 1;
  $("#ed-clip-vol-val").textContent = `${Math.round((f.volume ?? 1) * 100)}%`;
  const m = f.music;
  const sel = $("#ed-music-sel");
  if (m && ![...sel.options].some(o => o.value === m.id)) sel.insertAdjacentHTML("beforeend", `<option value="${esc(m.id)}">${esc(m.id)}</option>`);
  sel.value = m ? m.id : "";
  $("#ed-music-opts").classList.toggle("hidden", !m);
  $("#ed-music-del").classList.toggle("hidden", !m);
  if (m) {
    $("#ed-music-vol").value = m.volume ?? 0.35;
    $("#ed-music-vol-val").textContent = `${Math.round((m.volume ?? 0.35) * 100)}%`;
    $("#ed-music-off").value = m.offset || 0;
    $("#ed-music-off-val").textContent = fmtT(m.offset || 0);
    $("#ed-music-duck").checked = m.duck !== false;
    renderBeatInfo();
  }
  if (ED.recipe && RECIPES.find(r => r.id === ED.recipe)?.filter !== (a.filter || "none")) { ED.recipe = null; renderRecipeCards(); }
  applyLiveFrame(edVid.currentTime || 0);
}
async function loadMusicLibrary() {
  try {
    const res = await api("/api/music");
    ED.musicLib = res.items || [];
  } catch { ED.musicLib = ED.musicLib || []; }
  const sel = $("#ed-music-sel");
  sel.innerHTML = `<option value="">No music</option>` + (ED.musicLib || []).map(i => `<option value="${esc(i.id)}">${esc(i.label)}</option>`).join("");
  if (ED.name) renderFinishUI();
}
function finishChanged() { markEdDirty(); renderFinishUI(); }
$("#ed-flt-grid").addEventListener("click", e => {
  const b = e.target.closest("[data-flt]");
  if (!b || !ED.name) return;
  pushUndo(); ED.finish.adjust.filter = b.dataset.flt; finishChanged();
});
document.querySelectorAll("#ed-color-card [data-adj]").forEach(inp => inp.addEventListener("input", () => {
  if (!ED.name) return;
  ED.finish.adjust[inp.dataset.adj] = Number(inp.value); finishChanged();
}));
$("#ed-color-reset").onclick = () => {
  if (!ED.name) return;
  pushUndo(); ED.finish.adjust = defaultFinish().adjust; finishChanged();
};
$("#ed-fade-in").onchange = e => { if (!ED.name) return; pushUndo(); ED.finish.fade_in = e.target.checked ? 0.5 : 0; finishChanged(); };
$("#ed-fade-out").onchange = e => { if (!ED.name) return; pushUndo(); ED.finish.fade_out = e.target.checked ? 0.8 : 0; finishChanged(); };
$("#ed-clip-vol").addEventListener("input", e => { if (!ED.name) return; ED.finish.volume = Number(e.target.value); finishChanged(); });
$("#ed-music-sel").onchange = e => {
  if (!ED.name) return;
  pushUndo();
  const id = e.target.value;
  ED.finish.music = id ? {volume: 0.35, offset: 0, duck: true, ...(ED.finish.music || {}), id} : null;
  finishChanged();
};
$("#ed-music-vol").addEventListener("input", e => { if (ED.finish.music) { ED.finish.music.volume = Number(e.target.value); finishChanged(); } });
$("#ed-music-off").addEventListener("input", e => { if (ED.finish.music) { ED.finish.music.offset = Number(e.target.value); finishChanged(); } });
$("#ed-music-duck").onchange = e => { if (ED.finish.music) { pushUndo(); ED.finish.music.duck = e.target.checked; finishChanged(); } };
$("#ed-music-audio").addEventListener("loadedmetadata", e => {
  const len = e.target.duration;
  if (isFinite(len) && len > 2) $("#ed-music-off").max = Math.max(0, Math.floor(len - 2));
});
$("#ed-music-upload").onsubmit = async e => {
  e.preventDefault();
  const inp = $("#ed-music-file"), btn = $("#ed-music-upbtn");
  if (!inp.files || !inp.files[0]) return;
  btn.disabled = true; btn.innerHTML = `<span class="spin"></span> Adding…`;
  try {
    const fd = new FormData(); fd.append("file", inp.files[0]);
    const res = await api("/api/music/upload", {method: "POST", body: fd});
    inp.value = "";
    ED.musicLib = res.items || [];
    await loadMusicLibrary();
    if (ED.name) { pushUndo(); ED.finish.music = {volume: 0.35, offset: 0, duck: true, id: res.item.id}; finishChanged(); }
    toast(`Added ${res.item.label}`, true);
  } catch (err) { toast(err.message); }
  btn.disabled = false; btn.textContent = "Add a song";
};
$("#ed-music-del").onclick = async () => {
  const m = ED.finish && ED.finish.music;
  if (!m) return;
  if (!(await askConfirm({title: "Delete this song?", body: `"${m.id}" leaves your music library. Clips already saved with it keep their sound.`, confirmLabel: "Delete", danger: true}))) return;
  try {
    await api(`/api/music/${encodeURIComponent(m.id)}`, {method: "DELETE"});
    pushUndo(); ED.finish.music = null;
    await loadMusicLibrary(); markEdDirty();
    toast("Song deleted", true);
  } catch (err) { toast(err.message); }
};

async function applyEditorChanges() {
  if (!ED.name || ED.rendering) return false;
  ED.rendering = true;
  const btn = $("#ed-apply");
  const savingName = ED.name, t0 = Date.now();
  const tick = () => {
    const s = Math.round((Date.now() - t0) / 1000);
    btn.innerHTML = `<span class="spin"></span> Saving… ${s} s`;
  };
  btn.disabled = true; tick();
  const tickTimer = setInterval(tick, 1000);
  let saved = false;
  try {
    const payload = {
      title: ED.title,
      zooms: ED.zooms, sfx: ED.sfx,
      text_overlays: ED.texts, speeds: ED.speeds, hits: ED.hits, freezes: ED.freezes, cam_override: ED.camOverride,
      trim_start: ED.trimStart, trim_end: ED.trimEnd,
      caption_style: ED.captionStyle, captions_enabled: ED.captionsEnabled,
      caption_size: ED.captionSize, layout: ED.layout, hook_text: ED.hookText,
      split_bg_video: ED.splitBgVideo, game_focus_x: ED.gameFocusX, caption_pos: ED.captionPos, cuts: ED.cuts,
      caption_layout: ED.captionLayout || "short", caption_keywords: !!ED.captionKeywords,
      ...ED.finish,
    };
    if (ED.wordsEdited) payload.words = rebuildWordsFromSubLines();
    if (ED.forceBurnSubs) payload.burn_extra_captions = true;
    const res = await api(`/api/review/${encodeURIComponent(ED.name)}/render`, {json: payload});
    if (ED.name !== savingName) { refresh(); toast("Saved your other clip", true); return false; }
    ED.videoUrl = res.video_url;
    ED.baseUrl = res.base_video_url || ED.baseUrl;
    if (res.title) { ED.title = res.title; $("#ed-title-input").value = res.title; }
    ED.dirty = false; ED.wordsEdited = false; ED.forceBurnSubs = false;
    rememberSavedLook();
    updateEdStatus();
    setEditorMode("final", false);
    edVid.play().catch(() => {});
    refresh();
    toast("Saved", true);
    if (res.warnings && res.warnings.length) toast(`Note: ${res.warnings[0]}`);
    saved = true;
  } catch (err) {
    toast(`Couldn't save: ${err.message}`);
  } finally {
    clearInterval(tickTimer);
    ED.rendering = false;
    btn.disabled = false;
    updateEdStatus();
  }
  return saved;
}
$("#ed-apply").onclick = () => applyEditorChanges();
$("#ed-download").addEventListener("click", async e => {
  e.preventDefault();
  if (!ED.name || ED.rendering) return;
  if (ED.dirty) {
    const ok = await applyEditorChanges();
    if (!ok || !ED.name) return;
  }
  await saveClipToDownloads(ED.name, {title: ED.title || "", btn: $("#ed-download")});
});

/* =====================================================================================================
   Live Studio plan (docs/STUDIO_PLAN.md, 2026-12-05): recipes, Auto edit, edit by words, caption upgrades,
   batch apply, motion presets, follow the face, clean voice, beats, Simple mode, selection card, hover
   previews, type what you want. Everything an automatic step adds is a normal effect, and one undo.
   ===================================================================================================== */
const r2 = v => Number((Number(v) || 0).toFixed(2));
// Key words: same rules as captions.keyword_index (the server's subtitle emphasis)
const KW_STOP = new Set(`a an the and or but so if then than that this these those to of in on at by for from with without into onto
up down out over under again is am are was were be been being do does did have has had will would can could should shall may
might must i me my mine you your yours he him his she her hers it its we us our they them their what which who whom whose when
where why how all any both each few more most other some such no nor not only own same too very just also as about like yeah
yes ok okay oh uh um hm gonna wanna gotta im i'm you're it's that's dont don't can't cant ben sen o biz siz onlar bu şu bir
ve ile de da mi mı mu mü ne için ama gibi çok daha en hem ya şey var yok el la los las un una y que en por con para es lo le
se su al del der die das und oder ein eine ist ich du er sie wir ihr nicht mit zu den dem les une et ou des du est je tu il
elle nous vous pas qui os as um uma e do da em com não`.split(/\s+/));
const KW_HYPE = new Set(`insane crazy wild way wow omg bro clutch win won winner dead died kill killed headshot ace gg ez lets let's
goal huge massive never always best worst impossible unbelievable perfect love hate scary help run stop wait boom fire money
free first last everyone nobody literally seriously real broken inanılmaz harika delilik efsane kazandık öldüm koş dur bekle
imkansız`.split(/\s+/));
const wordCore = s => String(s || "").toLowerCase().replace(/[^\p{L}\p{N}'’]+/gu, "");
function keywordIndex(texts, lang = "") {
  if (/^(zh|yue|ja|ko)/.test(lang || "")) return -1;
  let best = -1, bestS = 0;
  texts.forEach((raw, i) => {
    const c = wordCore(raw);
    if (!c || KW_STOP.has(c)) return;
    let sc = Math.min([...c].length, 9) * 0.6;
    if (/\d/.test(c)) sc += 4;
    if (KW_HYPE.has(c)) sc += 3.5;
    if ([...c].length <= 2) sc -= 2;
    if (sc > bestS) { best = i; bestS = sc; }
  });
  return bestS >= 3 ? best : -1;
}
const EMOJI_FOR = [[/^(lol|lmao|haha+|funny|joke|laugh\w*|güldüm|komik)$/, "😂"], [/^(dead|died|die|rip|killed|kill|öldüm)$/, "💀"],
  [/^(fire|lit|hot|heat)$/, "🔥"], [/^(win|won|winner|clutch|champion|victory|kazandık|kazandım)$/, "🏆"],
  [/^(money|cash|rich|paid|dollars?|para)$/, "💸"], [/^(love|heart|cute|aşk)$/, "❤️"],
  [/^(insane|crazy|wild|unbelievable|impossible|inanılmaz|imkansız)$/, "🤯"], [/^(scary|scared|scream\w*|horror|ghost|korku)$/, "😱"],
  [/^(what|wait|huh|bruh|why|ne|nasıl)$/, "😳"], [/^(cool|chill|easy|ez)$/, "😎"], [/^(sad|cry\w*|tears|üzgün)$/, "😭"],
  [/^(angry|mad|rage|hate)$/, "😡"], [/^(wow|omg|whoa|vay)$/, "😮"], [/^(goat|legend|king|efsane)$/, "🐐"],
  [/^(cap|lie|lying|fake|yalan)$/, "🧢"], [/^(gg|ggs)$/, "🎮"], [/^\d{3,}$/, "💯"]];
const FILLER_RE = /^(u+m+|u+h+m*|e+r+m+|h+m+|m{2,}|a+h+|e+h+|ı{2,}|ı+m+|e{3,}|ä+h+m*|ö+h+m*|e+u+h+|h+e+u+|e+h+m+|a+h+m+|hu+m+)$/;
const FILLER_CJK = /^[嗯啊呃喔哦欸唉噢恩]+$/;
const isFiller = (w, lang = "") => {
  const c = wordCore(w.text);
  return !!c && (FILLER_RE.test(c) || FILLER_CJK.test(c) || (/^en/.test(lang || "en") && c === "er"));
};

/* ---------- the clip as plain data: the open clip (ED) or one from the Clips list (batch) ---------- */
function edSrc() {
  return {duration: ED.duration, trimStart: ED.trimStart, trimEnd: ED.trimEnd, peakRel: ED.peakRel, features: ED.features || {},
    hypeKind: ED.hypeKind || "", words: ED.subLines.flatMap(l => l.words), bars: ED.waveBars || [],
    sfxIds: ED.sfxCatalog.map(x => x.id), layout: ED.layout, detectedLayout: ED.detectedLayout, capY: ED.capY || {},
    captionPos: ED.captionPos, zooms: ED.zooms, sfx: ED.sfx, speeds: ED.speeds, cuts: ED.cuts, freezes: ED.freezes,
    hits: ED.hits, texts: ED.texts, beats: clipBeats(), language: ED.language};
}
function srcFromInfo(d, bars) {
  const dur = Math.max(1, Number(d.duration) || 30);
  return {duration: dur, trimStart: Number(d.trim_start) || 0, trimEnd: Number(d.trim_end) || dur,
    peakRel: d.peak_rel != null ? Number(d.peak_rel) : null, features: d.features || {}, hypeKind: d.hype_kind || "",
    words: d.words || [], bars: bars || [], sfxIds: ED.sfxCatalog.map(x => x.id), layout: d.layout || "auto",
    detectedLayout: d.detected_layout || "gameplay", capY: d.caption_y || {}, captionPos: d.caption_pos || 0,
    zooms: d.zooms || [], sfx: d.sfx || [], speeds: d.speeds || [], cuts: d.cuts || [], freezes: d.freezes || [],
    hits: d.hits || [], texts: d.text_overlays || [], beats: [], language: d.language || ""};
}
/* What kind of moment the peak is (win, death, laugh...) and the sound that fits it (same as Polish) */
function momentKind(src) {
  const f = src.features || {}, kind = src.hypeKind || "";
  const words = (f.ocr_words || []).map(w => String(w).toLowerCase());
  const has = re => words.some(w => re.test(w));
  const emo = f.face >= 0.5 ? (f.face_emotion || "") : "";
  let what = "hype";
  if (has(/victory|winner|champion|won|win|clutch|ace|flawless|record/)) what = "win";
  else if (has(/died|wasted|defeat|gameover|busted|game over/)) what = "death";
  else if (has(/elimin|kill|headshot|knocked|rampage/)) what = "kill";
  else if (emo === "happiness" || kind === "laugh") what = "laugh";
  else if (emo === "surprise") what = "shock";
  else if (emo === "fear" || kind === "scream") what = "scream";
  else if (emo === "anger") what = "rage";
  else if (kind === "action" || (f.motion || 0) >= 0.65) what = "action";
  const sfx = {win: "level_up", death: "sad_slide", kill: "laser_zap", laugh: "vine_boom", shock: "record_scratch",
    scream: "sub_drop", rage: "sub_drop", action: "fast_whoosh", hype: "vine_boom"}[what];
  return {what, sfx};
}
/* Quiet gaps between words (a gap with a loud sound in it is a moment, so it stays) */
function pauseCutsFrom(src) {
  const words = src.words || [], bars = src.bars || [], dur = Math.max(0.1, src.duration), out = [];
  for (let i = 1; i < words.length; i++) {
    const a = words[i - 1].end + 0.16, b = words[i].start - 0.1;
    if (b - a < 0.35 || a < src.trimStart || b > src.trimEnd) continue;
    if (src.peakRel != null && a < src.peakRel + 1.5 && b > src.peakRel - 1.5) continue;
    if (bars.length) {
      const part = bars.slice(Math.floor(a / dur * bars.length), Math.ceil(b / dur * bars.length) + 1);
      if (!part.length || Math.max(...part) > 0.32) continue;
    }
    out.push({t: Number(a.toFixed(3)), dur: Number((b - a).toFixed(3))});
  }
  return out;
}
function emojiPlan(src, maxN = 4) {
  const out = [], ts = src.trimStart || 0, te = src.trimEnd || src.duration;
  const lay = src.layout && src.layout !== "auto" ? src.layout : "auto";
  const capY = ((src.capY || {})[lay] ?? (src.capY || {}).auto ?? 1450) + capOffPx(src.captionPos);
  const y = clamp((capY - 200) / 1920, 0.12, 0.85);
  const taken = (src.texts || []).filter(isSticker).map(x => Number(x.t));
  for (const w of src.words || []) {
    if (out.length >= maxN) break;
    if (w.start < ts || w.start > te - 0.6) continue;
    const hit = EMOJI_FOR.find(([re]) => re.test(wordCore(w.text)));
    if (!hit) continue;
    if ([...out.map(x => x.t), ...taken].some(t => Math.abs(t - w.start) < 3)) continue;
    out.push({t: r2(w.start), dur: 1.2, text: hit[1], pos: "center", style: "impact", anim: "pop", x: 0.5, y: r2(y), size: 1.6, auto: "emoji"});
  }
  return out;
}

/* ---------- Auto edit: goes over the whole clip with the signals we already have ---------- */
const AUTO_LEVELS = {calm: {gap: 6.0, max: 2, zoom: 1.18, hold: 1.4}, normal: {gap: 3.6, max: 5, zoom: 1.3, hold: 1.1},
  hype: {gap: 2.4, max: 8, zoom: 1.42, hold: 0.9}};
const AUTO_DEFAULT = {zooms: "normal", ease: "snap", sounds: "peak", speedup: true, freeze: false, hit: "none", emoji: false};
function planAutoEdit(src, opt = AUTO_DEFAULT) {
  const lv = AUTO_LEVELS[opt.zooms] || AUTO_LEVELS.normal;
  const dur = Math.max(1, src.duration), ts = src.trimStart || 0, te = src.trimEnd || dur;
  const bars = src.bars || [], words = (src.words || []).filter(w => w.end > ts && w.start < te);
  const inCut = t => (src.cuts || []).some(c => t >= c.t - 0.1 && t <= c.t + c.dur + 0.1);
  const out = {zooms: [], sfx: [], speeds: [], freezes: [], hits: [], texts: [], what: ""};
  const peak = src.peakRel != null && src.peakRel >= ts && src.peakRel <= te ? src.peakRel : null;
  // where it gets loud, where someone says a big word, and the moment the clip was made for
  const cand = [];
  if (bars.length > 2) {
    const sorted = [...bars].sort((a, b) => a - b), med = sorted[Math.floor(sorted.length / 2)], mx = sorted[sorted.length - 1];
    const thr = med + 0.45 * (mx - med);
    for (let i = 1; i < bars.length - 1; i++) {
      if (bars[i] >= thr && bars[i] >= bars[i - 1] && bars[i] >= bars[i + 1]) cand.push({t: (i + 0.5) / bars.length * dur, s: bars[i]});
    }
  }
  for (const ln of buildSubLines(words, "latin")) {
    const k = keywordIndex(ln.words.map(w => w.text), src.language);
    if (k >= 0) cand.push({t: ln.words[k].start, s: KW_HYPE.has(wordCore(ln.words[k].text)) ? 0.9 : 0.45});
  }
  if (peak != null) cand.push({t: peak, s: 3, peak: true});
  const usable = cand.filter(c => c.t >= ts + 0.8 && c.t <= te - 1.0 && !inCut(c.t)).sort((a, b) => b.s - a.s);
  const chosen = [], busy = (src.zooms || []).map(z => Number(z.t) + (Number(z.in_s) || 0.2));
  const maxN = Math.min(lv.max, Math.max(1, Math.floor((te - ts) / lv.gap)));
  for (const c of usable) {
    if (chosen.length >= maxN) break;
    if (chosen.some(x => Math.abs(x.t - c.t) < lv.gap) || busy.some(b => Math.abs(b - c.t) < 1.2)) continue;
    chosen.push(c);
  }
  chosen.sort((a, b) => a.t - b.t);
  const lay = src.layout && src.layout !== "auto" ? src.layout : src.detectedLayout;
  const fy = {split: 0.25, camb: 0.75, dualcam: 0.25, fullcam: 0.38}[lay] ?? 0.42;
  const ease = opt.ease || "snap", inS = ease === "smooth" ? 0.3 : 0.2;
  const beats = src.beats || [];
  if (opt.zooms !== "none") {
    for (const c of chosen) {
      let hitT = c.t;                      // the zoom is all the way in when the moment hits (on the beat if there is music)
      if (beats.length) {
        const b = beats.reduce((m, x) => Math.abs(x - c.t) < Math.abs(m - c.t) ? x : m, beats[0]);
        if (Math.abs(b - c.t) < 0.35) hitT = b;
      }
      out.zooms.push({t: r2(clamp(hitT - inS, ts, te - 1)), zoom: r2(c.peak ? lv.zoom + 0.1 : lv.zoom), in_s: inS,
        hold_s: lv.hold, out_s: 0.45, ease, fx: 0.5, fy, target: "canvas"});
    }
  }
  const mk = momentKind(src);
  out.what = mk.what;
  const sfxOk = id => (src.sfxIds || []).includes(id);
  const at = peak ?? (chosen.length ? chosen.reduce((m, c) => c.s > m.s ? c : m, chosen[0]).t : null);
  if (opt.sounds && opt.sounds !== "none" && at != null && !(src.sfx || []).some(s => Math.abs(s.t - at) < 0.9)) {
    const id = sfxOk(mk.sfx) ? mk.sfx : sfxOk("vine_boom") ? "vine_boom" : null;
    if (id) out.sfx.push({t: r2(at), id, name: id, gain_db: -5});
    if (opt.sounds === "more" && sfxOk("fast_whoosh")) {
      for (const c of chosen) {
        if (out.sfx.length >= 3) break;
        if (Math.abs(c.t - at) > 1.5 && !(src.sfx || []).some(s => Math.abs(s.t - c.t) < 0.9)) {
          out.sfx.push({t: r2(Math.max(ts, c.t - 0.35)), id: "fast_whoosh", name: "fast_whoosh", gain_db: -9});
        }
      }
    }
  }
  if (opt.speedup) {                       // long stretches with nobody talking and nothing loud: 1.5x
    const taken = [...(src.speeds || [])];
    let prevEnd = ts;
    for (const w of [...words, {start: te, end: te}]) {
      const a = prevEnd + 0.25, b = w.start - 0.25;
      prevEnd = Math.max(prevEnd, w.end);
      if (b - a < 2.2 || out.speeds.length >= 2 || taken.length + out.speeds.length >= 8) continue;
      if (peak != null && a < peak + 1.5 && b > peak - 1.5) continue;
      if (chosen.some(c => c.t > a - 0.5 && c.t < b + 0.5)) continue;
      if ([...taken, ...out.speeds].some(s => a < s.t + s.dur && b > s.t) || (src.cuts || []).some(c => a < c.t + c.dur && b > c.t)) continue;
      const part = bars.length ? bars.slice(Math.floor(a / dur * bars.length), Math.ceil(b / dur * bars.length) + 1) : [0];
      if (Math.max(...part) > 0.45) continue;
      out.speeds.push({t: r2(a), dur: r2(b - a), rate: 1.5});
    }
  }
  if (opt.freeze && peak != null && !(src.freezes || []).some(f => Math.abs(f.t - peak) < 1) && (src.freezes || []).length < 6) {
    out.freezes.push({t: r2(clamp(peak + 0.05, ts + 0.1, te - 0.2)), dur: 0.6});
  }
  if (opt.hit && opt.hit !== "none" && peak != null && !(src.hits || []).some(h => Math.abs(h.t - peak) < 0.8)) {
    out.hits.push({t: r2(peak), kind: opt.hit, dur: HIT_DUR[opt.hit] || 0.4, strength: 1});
  }
  if (opt.emoji) out.texts.push(...emojiPlan(src));
  return out;
}
const planCount = p => p.zooms.length + p.sfx.length + p.speeds.length + p.freezes.length + p.hits.length + p.texts.length;

/* ---------- recipes: one tap, the whole look (all of it normal effects you can change) ---------- */
const RECIPES = [
  {id: "hype", label: "Hype", note: "Gaming, big reactions", word: "INSANE", color: "#FF9500",
   cap: {style: "bold_fire", layout: "word", keywords: true}, filter: "punchy",
   auto: {zooms: "hype", ease: "bounce", sounds: "more", speedup: true, freeze: true, hit: "impact", emoji: false}},
  {id: "chatting", label: "Chatting", note: "Talking, stories", word: "NO WAY", color: "#39FF14",
   cap: {style: "viral_pop", layout: "short", keywords: true}, filter: "vivid",
   auto: {zooms: "normal", ease: "smooth", sounds: "peak", speedup: false, freeze: false, hit: "none", emoji: true}},
  {id: "podcast", label: "Podcast clean", note: "Calm, easy to read", word: "Right?", color: "#38BDF8", lower: true,
   cap: {style: "clean_minimal", layout: "line", keywords: false}, filter: "none", pauses: true,
   auto: {zooms: "calm", ease: "smooth", sounds: "none", speedup: false, freeze: false, hit: "none", emoji: false}},
  {id: "meme", label: "Meme", note: "Loud, fast, emoji", word: "BRO", color: "#FFE81F",
   cap: {style: "classic", layout: "word", keywords: true}, filter: "vivid",
   auto: {zooms: "hype", ease: "snap", sounds: "more", speedup: true, freeze: true, hit: "impact", emoji: true}},
  {id: "minimal", label: "Minimal", note: "Only clean subtitles", word: "clean", color: "#FFFFFF", lower: true,
   cap: {style: "clean_minimal", layout: "short", keywords: false}, filter: "none",
   auto: {zooms: "none", sounds: "none", speedup: false, freeze: false, hit: "none", emoji: false}},
];
const CSTYLE_COLOR = {classic: "#FFE81F", viral_pop: "#39FF14", bold_fire: "#FF9500", clean_minimal: "#38BDF8"};
const CSTYLE_NAME = {classic: "Classic", viral_pop: "Pop", bold_fire: "Fire", clean_minimal: "Minimal"};
const CLAYOUT_NAME = {word: "1 word", short: "2-3 words", line: "full line"};
function recipeCardsHtml(sel, extra = "") {
  return RECIPES.map(r => `<button type="button" class="rcp-card${sel === r.id ? " on" : ""}" data-rcp="${r.id}" title="${esc(r.note)}">
    <span class="rcp-prev" style="--rc:${r.color}${r.filter === "punchy" ? ";filter:contrast(1.18) saturate(1.15)" : r.filter === "vivid" ? ";filter:saturate(1.35)" : ""}"><i>${r.lower ? esc(r.word) : r.word.includes(" ") ? `${esc(r.word.split(" ")[0])} <em>${esc(r.word.split(" ").slice(-1)[0])}</em>` : `<em>${esc(r.word)}</em>`}</i></span>
    <b>${esc(r.label)}</b><small>${esc(r.note)}</small></button>`).join("") + extra;
}
function renderRecipeCards() {
  document.querySelectorAll("[data-rcp-grid]").forEach(g => { g.innerHTML = recipeCardsHtml(ED.recipe); });
  const ch = ED.channel || "", map = chanRecipes();
  document.querySelectorAll(".rcp-chan").forEach(l => l.classList.toggle("hidden", !ch || !ED.recipe));
  document.querySelectorAll("[data-rcp-chan]").forEach(c => { c.checked = !!ch && map[ch] === ED.recipe && !!ED.recipe; });
  const nm = chanName(ch) || "this channel", r = RECIPES.find(x => x.id === ED.recipe);
  document.querySelectorAll("[data-rcp-chan-lbl]").forEach(s => { s.textContent = `Use ${r ? r.label : "it"} for every new clip from ${nm}`; });
}
function chanRecipes() { try { return JSON.parse(localStorage.getItem("fc-chan-recipe") || "{}") || {}; } catch { return {}; } }
function setChanRecipe(ch, id) {
  const m = chanRecipes();
  if (id) m[ch] = id; else delete m[ch];
  try { localStorage.setItem("fc-chan-recipe", JSON.stringify(m)); } catch {}
}
function captionLook() {
  return {captionStyle: ED.captionStyle, captionLayout: ED.captionLayout, captionKeywords: ED.captionKeywords,
    filter: ED.finish?.adjust?.filter || "none"};
}
function applyRecipe(id, how = {}) {
  const r = RECIPES.find(x => x.id === id);
  if (!r || !ED.name) return;
  if (ED.mode === "final") setEditorMode("preview", true);
  pushUndo();
  if (ED.autoLast) removeAutoItems(ED.autoLast);           // a new recipe replaces what the last one added
  const look = captionLook();
  ED.captionStyle = r.cap.style; ED.captionLayout = r.cap.layout; ED.captionKeywords = r.cap.keywords;
  ED.finish.adjust.filter = r.filter;
  let cuts = [];
  if (r.pauses && ED.subLines.length) {
    const found = findPauseCuts();
    if (found.length && setCuts([...ED.cuts, ...found])) cuts = found;
  }
  const plan = planAutoEdit(edSrc(), r.auto);
  ED.recipe = id;
  commitAutoPlan(plan, {look, cuts, label: r.label});
  renderSubEditor(); renderFinishUI(); renderRecipeCards();
  toast(how.auto ? `Used your ${r.label} recipe for ${chanName(ED.channel) || "this channel"}` : `${r.label} look: ${autoSummary(ED.autoLast)}`, true);
}
function autoEdit() {
  if (!ED.name) return;
  if (ED.mode === "final") setEditorMode("preview", true);
  const r = RECIPES.find(x => x.id === ED.recipe);
  const opt = r && r.auto.zooms !== "none" ? r.auto : AUTO_DEFAULT;
  pushUndo();
  const last = ED.autoLast;
  if (last) removeAutoItems(last, true);                  // Auto edit again: re-plan instead of piling up
  const plan = planAutoEdit(edSrc(), opt);
  if (!planCount(plan) && !last) { ED.undoStack.pop(); syncUndoButtons(); toast("This clip already has its zooms and sounds"); return; }
  commitAutoPlan(plan, {look: last?.look || null, cuts: last?.cuts || [], label: "Auto edit"});
  toast(`Auto edit: ${autoSummary(ED.autoLast)}`, true);
}
function commitAutoPlan(plan, meta) {
  const add = (arr, items) => { arr.push(...items); arr.sort((a, b) => a.t - b.t); };
  add(ED.zooms, plan.zooms); add(ED.sfx, plan.sfx); add(ED.speeds, plan.speeds); add(ED.freezes, plan.freezes);
  add(ED.hits, plan.hits); add(ED.texts, plan.texts);
  ED.selZoom = -1; ED.selCue = null; ED.selMulti = [];
  ED.autoLast = {items: {zooms: plan.zooms, sfx: plan.sfx, speeds: plan.speeds, freezes: plan.freezes, hits: plan.hits,
    texts: plan.texts}, look: meta.look || null, cuts: meta.cuts || [], label: meta.label};
  renderZoomList(); renderSfxActive(); renderTextList(); renderSpeedList(); renderHitList(); renderFreezeList(); renderCuts();
  updateCropBoxUI(); markEdDirty(); renderAutoStrip(); applyLiveFrame(edVid.currentTime || 0);
}
function subtractCut(cuts, a, b) {
  const out = [];
  for (const c of cuts) {
    const ca = c.t, cb = c.t + c.dur;
    if (cb <= a || ca >= b) { out.push({...c}); continue; }
    if (ca < a - 0.05) out.push({t: ca, dur: a - ca});
    if (cb > b + 0.05) out.push({t: b, dur: cb - b});
  }
  return out;
}
const AUTO_KIND = {zooms: "zoom", sfx: "sfx", speeds: "speed", freezes: "freeze", hits: "hit", texts: "text"};
const AUTO_ARR = {zooms: () => ED.zooms, sfx: () => ED.sfx, speeds: () => ED.speeds, freezes: () => ED.freezes,
  hits: () => ED.hits, texts: () => ED.texts};
function removeAutoPart(last, part) {
  if (part === "look") {
    if (!last.look) return;
    ED.captionStyle = last.look.captionStyle; ED.captionLayout = last.look.captionLayout;
    ED.captionKeywords = last.look.captionKeywords; ED.finish.adjust.filter = last.look.filter;
    last.look = null; ED.recipe = null;
    return;
  }
  if (part === "cuts") {
    let cuts = ED.cuts;
    for (const c of last.cuts || []) cuts = subtractCut(cuts, c.t, c.t + c.dur);
    ED.cuts = normalizeCuts(cuts); last.cuts = [];
    return;
  }
  const mine = new Set(last.items[part] || []);
  const arr = AUTO_ARR[part]();
  for (let i = arr.length - 1; i >= 0; i--) if (mine.has(arr[i])) arr.splice(i, 1);
  last.items[part] = [];
}
function removeAutoItems(last, keepLook = false) {
  Object.keys(last.items).forEach(k => removeAutoPart(last, k));
  if (!keepLook) { removeAutoPart(last, "look"); removeAutoPart(last, "cuts"); }
}
function autoParts(last) {
  if (!last) return [];
  const it = last.items, parts = [];
  if (last.look) parts.push(["look", `${CSTYLE_NAME[ED.captionStyle] || "Subtitles"} · ${CLAYOUT_NAME[ED.captionLayout] || ""}${ED.finish?.adjust?.filter && ED.finish.adjust.filter !== "none" ? " · " + ED.finish.adjust.filter : ""}`]);
  const n = (k, one, many) => it[k]?.length ? parts.push([k, it[k].length === 1 ? one : `${it[k].length} ${many}`]) : 0;
  n("zooms", "1 zoom", "zooms"); n("sfx", "1 sound", "sounds");
  if (it.speeds?.length) parts.push(["speeds", `sped up ${it.speeds.reduce((s, x) => s + x.dur, 0).toFixed(1)} s`]);
  n("freezes", "1 freeze", "freezes"); n("hits", "1 shake", "shakes"); n("texts", "1 emoji", "emoji");
  if (last.cuts?.length) parts.push(["cuts", `cut ${last.cuts.reduce((s, c) => s + c.dur, 0).toFixed(1)} s of pauses`]);
  return parts;
}
const autoSummary = last => autoParts(last).map(p => p[1]).join(", ") || "nothing to add";
function renderAutoStrip() {
  const el = $("#ed-auto-strip");
  if (!el) return;
  const parts = autoParts(ED.autoLast);
  if (!parts.length) { el.classList.add("hidden"); el.innerHTML = ""; if (ED.autoLast) ED.autoLast = null; return; }
  el.innerHTML = `<b>${esc(ED.autoLast.label)}:</b>` + parts.map(([k, l]) => `<span class="auto-chip">${esc(l)}<button type="button" data-auto-x="${k}" aria-label="Remove ${esc(l)}" title="Take this out">✕</button></span>`).join("")
    + `<button type="button" class="ed-link-btn" data-auto-x="all" title="Take out everything it added">Undo all</button>`;
  el.classList.remove("hidden");
}
$("#ed-auto-strip").addEventListener("click", e => {
  const b = e.target.closest("[data-auto-x]");
  if (!b || !ED.autoLast) return;
  pushUndo();
  if (b.dataset.autoX === "all") removeAutoItems(ED.autoLast); else removeAutoPart(ED.autoLast, b.dataset.autoX);
  renderZoomList(); renderSfxActive(); renderTextList(); renderSpeedList(); renderHitList(); renderFreezeList(); renderCuts();
  renderSubEditor(); renderFinishUI(); renderRecipeCards(); updateCropBoxUI(); markEdDirty(); renderAutoStrip();
  applyLiveFrame(edVid.currentTime || 0);
});
document.addEventListener("click", e => {
  const auto = e.target.closest?.("[data-auto-edit]");
  if (auto) { autoEdit(); return; }
  const rc = e.target.closest?.("[data-rcp-grid] [data-rcp]");
  if (rc) { applyRecipe(rc.dataset.rcp); return; }
});
document.addEventListener("change", e => {
  const c = e.target.closest?.("[data-rcp-chan]");
  if (!c || !ED.channel) return;
  if (c.checked && !ED.recipe) { c.checked = false; toast("Pick a recipe first"); return; }
  setChanRecipe(ED.channel, c.checked ? ED.recipe : null);
  renderRecipeCards();
  toast(c.checked ? `New clips from ${chanName(ED.channel) || "this channel"} open with this look` : "Turned off for this channel", true);
});

/* ---------- caption upgrades: words at a time, key words, emoji, my style ---------- */
function myCapStyle() { try { return JSON.parse(localStorage.getItem("fc-my-capstyle") || "null"); } catch { return null; } }
function isMyStyle(m = myCapStyle()) {
  return !!m && m.style === ED.captionStyle && m.layout === ED.captionLayout && !!m.keywords === !!ED.captionKeywords
    && capSizePx(m.size) === capSizePx(ED.captionSize) && capOffPx(m.pos) === capOffPx(ED.captionPos);
}
function applyMyStyle() {
  const m = myCapStyle();
  if (!m) return;
  pushUndo();
  ED.captionStyle = m.style || "classic"; ED.captionLayout = m.layout || "short"; ED.captionKeywords = !!m.keywords;
  ED.captionSize = capSizePx(m.size); ED.captionPos = capOffPx(m.pos); ED.captionsEnabled = true;
  renderSubEditor(); markEdDirty();
}
function capStyleCards(disabled) {
  const mine = myCapStyle(), on = isMyStyle(mine);
  return Object.keys(CSTYLE_COLOR).map(k => `<button type="button" class="style-card${!on && ED.captionStyle === k ? " on" : ""}" data-cstyle="${k}"${disabled ? " disabled" : ""}><span class="swatch" style="background:${CSTYLE_COLOR[k]}"></span>${CSTYLE_NAME[k]}</button>`).join("")
    + (mine ? `<button type="button" class="style-card${on ? " on" : ""}" data-cstyle="mine"${disabled ? " disabled" : ""}><span class="swatch" style="background:conic-gradient(#FFE600,#39FF14,#38BDF8,#FF6B00,#FFE600)"></span>My style</button>` : "");
}
function renderCapExtras() {
  const canStyle = ED.hasRaw || ED.words.length > 0, off = !canStyle || !ED.captionsEnabled;
  document.querySelectorAll(".ed-clayout-seg [data-clayout]").forEach(b => {
    b.classList.toggle("on", b.dataset.clayout === (ED.captionLayout || "short")); b.disabled = off;
  });
  const kw = $("#ed-cap-kw"); kw.checked = !!ED.captionKeywords; kw.disabled = off;
  const em = $("#ed-cap-emoji"); em.checked = ED.texts.some(x => x.auto === "emoji"); em.disabled = !ED.words.length;
  const mine = myCapStyle(), mc = document.querySelector('#ed-cap-style-grid [data-cstyle="mine"]');
  if (mc) {
    mc.classList.toggle("hidden", !mine); mc.disabled = off;
    if (isMyStyle(mine)) document.querySelectorAll("#ed-cap-style-grid [data-cstyle]").forEach(b => b.classList.toggle("on", b === mc));
  }
  $("#ed-cap-mine-save").disabled = off;
  const sg = document.querySelector("[data-cstyle-grid]");
  if (sg) sg.innerHTML = capStyleCards(off);
  const sc = $("#ed-s-caps-on"); if (sc) { sc.checked = !!ED.captionsEnabled; sc.disabled = !canStyle; }
  // counts before applying
  const fill = edWordList().filter(w => isFiller(w, ED.language) && !wordIsCut(w)).length;
  const fb = $("#ed-cut-fillers");
  fb.textContent = fill ? `Remove ${fill} filler word${fill === 1 ? "" : "s"}` : "No filler words";
  fb.disabled = !fill;
  const pz = ED.subLines.length ? findPauseCuts() : [];
  const pb = $("#ed-cut-pauses2");
  pb.textContent = pz.length ? `Remove ${pz.length} pause${pz.length === 1 ? "" : "s"} (${pz.reduce((s, c) => s + c.dur, 0).toFixed(1)} s)` : "No long pauses";
  pb.disabled = !pz.length;
  renderWordBar();
}
document.addEventListener("click", e => {
  const lb = e.target.closest?.(".ed-clayout-seg [data-clayout]");
  if (lb && ED.name && !lb.disabled) {
    pushUndo(); ED.captionLayout = lb.dataset.clayout; renderSubEditor(); markEdDirty(); showCapSample(); return;
  }
  const sb = e.target.closest?.("[data-cstyle-grid] [data-cstyle]");
  if (sb && ED.name && !sb.disabled) {
    if (sb.dataset.cstyle === "mine") { applyMyStyle(); return; }
    pushUndo(); ED.captionStyle = sb.dataset.cstyle; renderSubEditor(); markEdDirty();
  }
});
$("#ed-s-caps-on").onchange = e => { if (!ED.name) return; pushUndo(); ED.captionsEnabled = e.target.checked; renderSubEditor(); markEdDirty(); };
$("#ed-cap-kw").onchange = e => { if (!ED.name) return; pushUndo(); ED.captionKeywords = e.target.checked; renderSubEditor(); markEdDirty(); };
$("#ed-cap-emoji").onchange = e => {
  if (!ED.name) return;
  if (e.target.checked) {
    const add = emojiPlan(edSrc(), 6);
    if (!add.length) { e.target.checked = false; toast("No words in this clip that fit an emoji"); return; }
    pushUndo(); ED.texts.push(...add); ED.texts.sort((a, b) => a.t - b.t);
    toast(`Added ${add.length} emoji`, true);
  } else {
    pushUndo(); ED.texts = ED.texts.filter(x => x.auto !== "emoji");
  }
  renderTextList(); renderSubEditor(); markEdDirty(); applyLiveFrame(edVid.currentTime || 0);
};
$("#ed-cap-mine-save").onclick = () => {
  try {
    localStorage.setItem("fc-my-capstyle", JSON.stringify({style: ED.captionStyle, layout: ED.captionLayout || "short",
      keywords: !!ED.captionKeywords, size: capSizePx(ED.captionSize), pos: capOffPx(ED.captionPos)}));
  } catch {}
  renderSubEditor();
  toast("Saved as My style. It's in the style list on every clip.", true);
};

/* ---------- edit by the words: click words to cut them; filler words; pauses ---------- */
const edWordList = () => ED.subLines.flatMap(l => l.words);
const wordIsCut = w => { const m = (w.start + w.end) / 2; return ED.cuts.some(c => m >= c.t && m <= c.t + c.dur); };
function wordRuns(idx) {
  const s = [...idx].sort((a, b) => a - b), runs = [];
  for (const i of s) { const r = runs[runs.length - 1]; if (r && i === r[1] + 1) r[1] = i; else runs.push([i, i]); }
  return runs;
}
function wordSpan(words, i, j) {
  const a = Math.max(i > 0 ? words[i - 1].end : 0, words[i].start - 0.06);
  const b = Math.min(j + 1 < words.length ? words[j + 1].start : ED.duration, words[j].end + 0.06);
  return [Math.max(0, a), Math.min(ED.duration, Math.max(a + 0.1, b))];
}
function cutWords(idx, label = "") {
  const words = edWordList();
  const ranges = wordRuns(idx).map(([i, j]) => { const [a, b] = wordSpan(words, i, j); return {t: r2(a), dur: Number((b - a).toFixed(3))}; });
  if (!ranges.length) return 0;
  if (ED.mode === "final") setEditorMode("preview", true);
  pushUndo();
  const before = ED.cuts.reduce((n, c) => n + c.dur, 0);
  if (!setCuts([...ED.cuts, ...ranges])) { ED.undoStack.pop(); syncUndoButtons(); return 0; }
  const gained = ED.cuts.reduce((n, c) => n + c.dur, 0) - before;
  ED.wordSel = new Set();
  renderSubEditor();
  toast(`${label || "Cut"} (${gained.toFixed(1)} s)`, true);
  return gained;
}
function keepWords(idx) {
  const words = edWordList();
  if (!idx.size) return;
  pushUndo();
  let cuts = ED.cuts;
  for (const [i, j] of wordRuns(idx)) { const [a, b] = wordSpan(words, i, j); cuts = subtractCut(cuts, a, b); }
  ED.cuts = normalizeCuts(cuts); renderCuts(); renderEdMarkers(); markEdDirty();
  ED.wordSel = new Set(); renderSubEditor();
  toast("Brought those words back", true);
}
function renderWordList(list) {
  const words = edWordList(), sel = ED.wordSel || new Set();
  let k = 0;
  list.innerHTML = ED.subLines.map(ln => `<div class="wline"><button type="button" class="btn small tnum" data-sub-jump="${ln.start}">${fmtT(ln.start)}</button><div class="wwords">${ln.words.map(w => {
    const i = k++;
    return `<span class="wchip${sel.has(i) ? " sel" : ""}${wordIsCut(w) ? " cut" : ""}${isFiller(w, ED.language) ? " fill" : ""}" data-wi="${i}" role="button" tabindex="-1">${esc(String(w.text).trim())}</span>`;
  }).join("")}</div></div>`).join("") || `<div class="meta">No subtitles</div>`;
  void words;
}
function renderWordBar() {
  const on = !!ED.wordMode;
  $("#ed-word-mode").setAttribute("aria-pressed", on ? "true" : "false");
  $("#ed-word-mode").textContent = on ? "Done cutting" : "Cut by words";
  $("#ed-word-bar").classList.toggle("hidden", !on);
  if (!on) return;
  const words = edWordList(), sel = [...(ED.wordSel || [])].filter(i => words[i]);
  const secs = sel.reduce((s, i) => s + (words[i].end - words[i].start), 0);
  $("#ed-word-sel").textContent = sel.length ? `${sel.length} word${sel.length === 1 ? "" : "s"} picked (${secs.toFixed(1)} s)` : "Click a word, Shift + click to pick a stretch";
  $("#ed-word-cut").disabled = !sel.some(i => !wordIsCut(words[i]));
  $("#ed-word-keep").disabled = !sel.some(i => wordIsCut(words[i]));
}
$("#ed-word-mode").onclick = () => {
  if (!ED.name) return;
  if (!ED.subLines.length) { toast("This clip has no subtitles to cut by"); return; }
  ED.wordMode = !ED.wordMode; ED.wordSel = new Set(); ED.wordAnchor = null;
  if (ED.wordMode && ED.wordsEdited) ED.subLines = buildSubLines(rebuildWordsFromSubLines(), ED.script);
  renderSubEditor();
};
$("#ed-word-cut").onclick = () => { const s = new Set([...(ED.wordSel || [])].filter(i => !wordIsCut(edWordList()[i]))); cutWords(s, `Cut ${s.size} word${s.size === 1 ? "" : "s"}`); };
$("#ed-word-keep").onclick = () => keepWords(ED.wordSel || new Set());
$("#ed-cut-fillers").onclick = () => {
  const words = edWordList();
  const idx = new Set(words.map((w, i) => isFiller(w, ED.language) && !wordIsCut(w) ? i : -1).filter(i => i >= 0));
  if (!idx.size) { toast("No filler words in this clip", true); return; }
  cutWords(idx, `Removed ${idx.size} filler word${idx.size === 1 ? "" : "s"}`);
};
$("#ed-cut-pauses2").onclick = () => $("#ed-cut-pauses").click();
$("#ed-sub-list").addEventListener("click", e => {
  const c = e.target.closest(".wchip");
  if (!c || !ED.wordMode) return;
  const i = Number(c.dataset.wi), w = edWordList()[i];
  if (!w) return;
  const sel = ED.wordSel || (ED.wordSel = new Set());
  if (e.shiftKey && ED.wordAnchor != null) {
    sel.clear();
    for (let k = Math.min(i, ED.wordAnchor); k <= Math.max(i, ED.wordAnchor); k++) sel.add(k);
  } else if (e.ctrlKey || e.metaKey) {
    if (sel.has(i)) sel.delete(i); else sel.add(i);
    ED.wordAnchor = i;
  } else {
    const only = sel.size === 1 && sel.has(i);
    sel.clear(); if (!only) sel.add(i);
    ED.wordAnchor = i;
  }
  if (!edVid.paused) { edVid.pause(); stopPreviewAudios(); }
  seekTimeline(w.start);
  renderWordList($("#ed-sub-list")); renderWordBar();
});

/* ---------- speed ramps: Montage / Hero / Bullet around the playhead ---------- */
const RAMPS = {
  montage: [[-3.0, -0.6, 1.6], [0.9, 3.5, 1.6]],
  hero: [[-1.6, -0.4, 1.5], [-0.4, 1.0, 0.5], [1.0, 2.2, 1.5]],
  bullet: [[-1.0, -0.2, 2.0], [-0.2, 1.4, 0.5], [1.4, 2.4, 2.0]],
};
function addRamp(kind) {
  if (!ED.name || !RAMPS[kind]) return;
  if (ED.mode === "final") setEditorMode("preview", true);
  const ts = ED.trimStart || 0, te = ED.trimEnd || ED.duration;
  let c = edVid.currentTime || 0;
  if (c <= ts + 0.05 && ED.peakRel != null) c = ED.peakRel;      // playhead at the start: use the big moment
  const segs = RAMPS[kind].map(([a, b, rate]) => ({t: r2(clamp(c + a, ts, te)), end: clamp(c + b, ts, te), rate}))
    .map(s => ({t: s.t, dur: r2(s.end - s.t), rate: s.rate})).filter(s => s.dur >= 0.3);
  if (!segs.length) { toast("Not enough room here for a ramp"); return; }
  const a = segs[0].t, b = segs[segs.length - 1].t + segs[segs.length - 1].dur;
  const keep = ED.speeds.filter(s => s.t + s.dur <= a || s.t >= b);
  if (keep.length + segs.length > 8) { toast("A clip can have 8 speed changes. Remove one first."); return; }
  pushUndo();
  ED.speeds = [...keep, ...segs].sort((x, y) => x.t - y.t);
  renderSpeedList(); markEdDirty(); renderEdMarkers();
  toast(`${kind[0].toUpperCase() + kind.slice(1)} ramp around ${fmtT(c)}`, true);
}
$("#ed-spd-presets").addEventListener("click", e => { const b = e.target.closest("[data-ramp]"); if (b) addRamp(b.dataset.ramp); });

/* ---------- follow the face: stickers and texts that stick to the streamer's face ---------- */
async function loadFacePath() {
  if (!ED.name) return [];
  if (ED.facePath && ED.facePath.name === ED.name) return ED.facePath.points;
  const name = ED.name;
  try {
    const r = await api(`/api/review/${encodeURIComponent(name)}/face_path`);
    if (ED.name === name) ED.facePath = {name, points: r.points || []};
    return r.points || [];
  } catch { return []; }
}
function faceAt(t) {
  const p = ED.facePath && ED.facePath.name === ED.name ? ED.facePath.points : null;
  if (!p || !p.length) return null;
  if (t <= p[0][0]) return [p[0][1], p[0][2]];
  let lo = 0, hi = p.length - 1;
  if (t >= p[hi][0]) return [p[hi][1], p[hi][2]];
  while (hi - lo > 1) { const m = (lo + hi) >> 1; if (p[m][0] <= t) lo = m; else hi = m; }
  const u = (t - p[lo][0]) / Math.max(1e-6, p[hi][0] - p[lo][0]);
  return [p[lo][1] + (p[hi][1] - p[lo][1]) * u, p[lo][2] + (p[hi][2] - p[lo][2]) * u];
}
/* how far a following text has moved with the face since its start */
function faceShift(x, t) {
  if (!x.follow || t == null) return [0, 0];
  const a = faceAt(Number(x.t) || 0), b = faceAt(clamp(t, Number(x.t) || 0, (Number(x.t) || 0) + (Number(x.dur) || 2.2)));
  return a && b ? [b[0] - a[0], b[1] - a[1]] : [0, 0];
}
async function toggleFollow(idx) {
  const x = ED.texts[idx];
  if (!x) return;
  if (x.follow) { pushUndo(); delete x.follow; renderTextList(); markEdDirty(); applyLiveFrame(edVid.currentTime || 0); return; }
  toast("Finding the face…", true);
  const pts = await loadFacePath();
  if (!pts.length) { toast("No face found in this clip"); return; }
  pushUndo();
  const {px, py} = textXY(x);
  x.follow = true; x.x = r2(px); x.y = r2(py);
  if (x.x == null) x.x = 0.5;
  renderTextList(); markEdDirty(); applyLiveFrame(edVid.currentTime || 0);
  toast("It now moves with the face", true);
}
$("#ed-txt-list").addEventListener("click", e => {
  const b = e.target.closest("[data-tfollow]");
  if (b) { e.stopPropagation(); toggleFollow(Number(b.dataset.tfollow)); }
}, true);

/* ---------- clean voice + beats ---------- */
$("#ed-clean-audio").onchange = e => { if (!ED.name) return; pushUndo(); ED.finish.clean_audio = e.target.checked; finishChanged(); };
ED.beatCache = {};
async function loadBeats(id) {
  if (!id) return null;
  if (ED.beatCache[id]) return ED.beatCache[id];
  try { const r = await api(`/api/music/${encodeURIComponent(id)}/beats`); ED.beatCache[id] = r; return r; } catch { return null; }
}
function clipBeats() {
  const m = ED.finish?.music, b = m && ED.beatCache[m.id];
  if (!b || !b.beats?.length) return [];
  const o = Number(m.offset) || 0, ts = ED.trimStart || 0, te = ED.trimEnd || ED.duration;
  const len = Number(b.duration) || 0, out = [];
  // the song repeats when the clip is longer than it (in the preview and in the saved video)
  for (let k = 0; k < 60; k++) {
    const shift = k * len - o + ts;
    if (k && (!len || shift > te)) break;
    for (const x of b.beats) { const t = x + shift; if (t >= ts && t <= te) out.push(t); }
  }
  return out;
}
function renderBeatInfo() {
  const m = ED.finish?.music, info = $("#ed-beat-info"), btn = $("#ed-beat-snap");
  if (!info || !m) return;
  const b = ED.beatCache[m.id];
  if (!b) {
    info.textContent = "Finding the beat…"; btn.disabled = true;
    loadBeats(m.id).then(() => { if (ED.finish?.music?.id === m.id) renderBeatInfo(); });
    return;
  }
  info.textContent = b.bpm ? `Beat: ${Math.round(b.bpm)} BPM` : "No steady beat in this song";
  btn.disabled = !b.bpm || !ED.zooms.length;
}
$("#ed-beat-snap").onclick = () => {
  const beats = clipBeats();
  if (!beats.length || !ED.zooms.length) return;
  pushUndo();
  let n = 0;
  for (const z of ED.zooms) {
    const inS = Number(z.in_s) || 0.2, hit = Number(z.t) + inS;
    const b = beats.reduce((m, x) => Math.abs(x - hit) < Math.abs(m - hit) ? x : m, beats[0]);
    if (Math.abs(b - hit) < 0.6 && Math.abs(b - hit) > 0.01) { z.t = r2(Math.max(0, b - inS)); n++; }
  }
  ED.zooms.sort((a, b) => a.t - b.t);
  renderZoomList(); markEdDirty(); renderEdMarkers();
  toast(n ? `${n} zoom${n === 1 ? "" : "s"} now land${n === 1 ? "s" : ""} on the beat` : "The zooms are already on the beat", true);
};

/* ---------- Simple / All tools ---------- */
function studioUiDefault() {
  try {
    const v = localStorage.getItem("fc-studio-ui");
    if (v === "simple" || v === "full") return v;
    // someone who already used the Studio keeps all the tools; a new user starts simple
    const used = ["af-ed-loop", "af-safe-zones", "fc-save-ok", "af-ed-scrubsnd", "fc-chan-list"].some(k => localStorage.getItem(k) != null);
    return used ? "full" : "simple";
  } catch { return "full"; }
}
function setStudioUi(mode, save = true) {
  ED.ui = mode === "simple" ? "simple" : "full";
  $(".studio-inspector").classList.toggle("simple", ED.ui === "simple");
  $("#ed-simple").classList.toggle("hidden", ED.ui !== "simple");
  document.querySelectorAll(".ed-ui-seg [data-ui]").forEach(b => b.classList.toggle("on", b.dataset.ui === ED.ui));
  if (save) try { localStorage.setItem("fc-studio-ui", ED.ui); } catch {}
  if (ED.name) { renderRecipeCards(); renderCapExtras(); }
}
document.addEventListener("click", e => { const b = e.target.closest?.("[data-ui]"); if (b) setStudioUi(b.dataset.ui); });
setStudioUi(studioUiDefault(), false);

/* ---------- selection card: the picked effect's own few settings, under the video ---------- */
const SEL_KIND_NAME = {zoom: "Zoom", sfx: "Sound", text: "Text", speed: "Speed", hit: "Hit", freeze: "Freeze"};
function renderSelBar() {
  const el = $("#ed-selbar");
  if (!el) return;
  let sel = ED.mode === "preview" ? selectedEffect() : null;
  if (sel && !cueArr(sel.kind).includes(sel.item)) { sel = null; ED.selCue = null; }   // it was deleted
  if (!sel) { el.classList.add("hidden"); el.innerHTML = ""; el._h = ""; ED._selItem = null; return; }
  const {kind, item} = sel;
  if (ED._selItem === item && el.contains(document.activeElement) && document.activeElement.tagName === "INPUT") return;
  ED._selItem = item;
  const name = kind === "text" ? (isSticker(item) ? "Sticker" : "Text") : kind === "hit" ? (HIT_NAMES[item.kind] || "Hit")
    : kind === "sfx" ? sfxLabel(item.id) : SEL_KIND_NAME[kind];
  const len = kind === "zoom" ? Number(item.hold_s) || 1.2 : kind === "sfx" ? null : Number(item.dur) || 0;
  let own = "";
  if (kind === "zoom") own = `<button type="button" class="btn small" data-sb="zoom" data-d="-0.05" aria-label="Less close">−</button><span class="sel-val">${Number(item.zoom).toFixed(2)}x</span><button type="button" class="btn small" data-sb="zoom" data-d="0.05" aria-label="Closer">+</button>`;
  else if (kind === "sfx") own = `<button type="button" class="btn small" data-sb="gain" data-d="-2" aria-label="Quieter">−</button><span class="sel-val">${Math.round(Number(item.gain_db) || -4)} dB</span><button type="button" class="btn small" data-sb="gain" data-d="2" aria-label="Louder">+</button>`;
  else if (kind === "speed") own = `<button type="button" class="btn small" data-sb="rate" data-d="-0.1" aria-label="Slower">−</button><span class="sel-val">${Number(item.rate).toFixed(2).replace(/0$/, "")}x</span><button type="button" class="btn small" data-sb="rate" data-d="0.1" aria-label="Faster">+</button>`;
  else if (kind === "hit") own = `<button type="button" class="btn small" data-sb="str" data-d="-0.2" aria-label="Weaker">−</button><span class="sel-val">${Math.round((Number(item.strength) || 1) * 100)}%</span><button type="button" class="btn small" data-sb="str" data-d="0.2" aria-label="Stronger">+</button>`;
  else if (kind === "text" && !isSticker(item)) own = `<input type="text" maxlength="80" value="${esc(item.text || "")}" data-sb-text aria-label="Text">`;
  const html = `<span class="sel-name">${esc(name)} · <span class="tnum">${fmtTP(item.t)}</span></span>
    <button type="button" class="btn small" data-sb="t" data-d="-0.1" title="0.1 s earlier" aria-label="Earlier">◀</button><button type="button" class="btn small" data-sb="t" data-d="0.1" title="0.1 s later" aria-label="Later">▶</button>
    ${len != null ? `<span class="sel-sep"></span><button type="button" class="btn small" data-sb="len" data-d="-0.2" aria-label="Shorter">−</button><span class="sel-val">${len.toFixed(1)}s</span><button type="button" class="btn small" data-sb="len" data-d="0.2" aria-label="Longer">+</button>` : ""}
    ${own ? `<span class="sel-sep"></span>${own}` : ""}
    <span class="sel-sep"></span>
    <button type="button" class="btn small" data-sb="loop" aria-pressed="${ED.loop ? "true" : "false"}" title="Play it again and again">${ED.loop ? "Looping" : "Loop"}</button>
    <button type="button" class="btn small" data-sb="dup" title="Copy it right after itself (Ctrl+D)">Copy</button>
    <button type="button" class="btn small danger" data-sb="del" title="Remove (Delete)">Delete</button>
    <button type="button" class="ed-link-btn" data-sb="more" title="All its settings">More</button>`;
  if (el._h !== html) { el.innerHTML = html; el._h = html; }
  el.classList.remove("hidden");
}
$("#ed-selbar").addEventListener("click", e => {
  const b = e.target.closest("[data-sb]");
  const sel = selectedEffect();
  if (!b || !sel) return;
  const {kind, item} = sel, d = Number(b.dataset.d) || 0, act = b.dataset.sb;
  if (act === "del") { deleteSelectedEffect(); renderSelBar(); return; }
  if (act === "dup") { duplicateEffect(); renderSelBar(); return; }
  if (act === "loop") { setLoop(!ED.loop); ED._selItem = null; renderSelBar(); return; }
  if (act === "more") { openEdSection(kind, true); if (ED.ui === "simple") setStudioUi("full"); return; }
  if (ED.mode === "final") setEditorMode("preview", true);
  const dur = Math.max(1, ED.duration);
  const before = JSON.stringify(item);
  pushUndo();
  if (act === "t") {
    const nt = r2(clamp((Number(item.t) || 0) + d, 0, Math.max(0, dur - 0.25)));
    if (kind === "speed" && ED.speeds.some(o => o !== item && nt < o.t + o.dur && nt + item.dur > o.t)) { ED.undoStack.pop(); syncUndoButtons(); toast("Speed changes can't overlap"); return; }
    item.t = nt; cueArr(kind).sort((a, b2) => a.t - b2.t);
    seekTimeline(item.t);
  } else if (act === "len") {
    if (kind === "zoom") item.hold_s = r2(clamp((Number(item.hold_s) || 1.2) + d, 0.2, 5));
    else {
      const max = kind === "freeze" ? 5 : kind === "hit" ? 8 : kind === "text" ? 6 : 15;
      const nd = r2(clamp((Number(item.dur) || 1) + d, 0.3, max));
      if (kind === "speed" && ED.speeds.some(o => o !== item && item.t < o.t + o.dur && item.t + nd > o.t)) { ED.undoStack.pop(); syncUndoButtons(); toast("Speed changes can't overlap"); return; }
      item.dur = nd;
    }
  } else if (act === "zoom") item.zoom = r2(clamp((Number(item.zoom) || 1.3) + d, 1.1, 2.2));
  else if (act === "gain") item.gain_db = clamp(Math.round((Number(item.gain_db) || -4) + d), -24, 6);
  else if (act === "rate") { let r = r2(clamp((Number(item.rate) || 1) + d, 0.5, 2.0)); if (Math.abs(r - 1) < 0.04) r = d > 0 ? 1.1 : 0.9; item.rate = r; }
  else if (act === "str") item.strength = r2(clamp((Number(item.strength) || 1) + d, 0.3, 1.5));
  if (JSON.stringify(item) === before) { ED.undoStack.pop(); syncUndoButtons(); }
  ED._selItem = null;
  refreshEffectKind(kind);
});
$("#ed-selbar").addEventListener("input", e => {
  const inp = e.target.closest("[data-sb-text]"), sel = selectedEffect();
  if (!inp || !sel || sel.kind !== "text") return;
  if (!ED._selTyping) { pushUndo(); ED._selTyping = true; }
  sel.item.text = inp.value.slice(0, 80);
  markEdDirty(); renderLiveTextLayer(edVid.currentTime || 0);
});
$("#ed-selbar").addEventListener("focusout", () => { if (ED._selTyping) { ED._selTyping = false; renderTextList(); } });

/* ---------- live previews: hover a subtitle style, recipe, text animation or hit to see it on the clip ---------- */
function showCapSample(cfg = null) {
  const el = $("#ed-cap-sample"), st = $("#ed-stage");
  if (!el || !st || !ED.name || ED.mode === "final") return;
  const c = cfg || {style: ED.captionStyle, layout: ED.captionLayout, keywords: ED.captionKeywords};
  const t = edVid.currentTime || 0;
  const all = edWordList(), next = all.filter(w => w.end >= t);
  let ws = (next.length >= 3 ? next : all).slice(0, 8).map(w => String(w.text).trim()).filter(Boolean);
  if (ws.length < 3) ws = ["THIS", "IS", "INSANE"];
  const n = c.layout === "word" ? 1 : c.layout === "line" ? 6 : 3;
  ws = ws.slice(0, Math.max(n, Math.min(ws.length, n)));
  const kw = c.keywords ? keywordIndex(ws, ED.language) : -1;
  const lay = ED.layout && ED.layout !== "auto" ? ED.layout : "auto";
  const base = (ED.capY || {})[lay] ?? (ED.capY || {}).auto ?? 1450;
  const [lo, hi] = ED.capBounds || [400, 1500];
  const k = (st.clientWidth || 310) / 1080;
  const scale = c.layout === "word" ? 1.12 : c.layout === "line" ? 0.74 : 1;
  const fs = capSizePx(ED.captionSize) * k * 0.95 * scale * (c.style === "clean_minimal" ? 0.88 : 1);
  el.style.top = `${(clamp(base + capOffPx(ED.captionPos), lo, hi) / 1920 * 100).toFixed(2)}%`;
  el.style.fontSize = `${Math.max(8, fs).toFixed(1)}px`;
  el.style.setProperty("--hl", CSTYLE_COLOR[c.style] || "#FFE81F");
  el.classList.toggle("lower", c.style === "clean_minimal");
  let i = 0;
  const paint = () => {
    const shown = c.layout === "word" ? [ws[i % ws.length]] : ws.slice(0, n);
    const cur = c.layout === "word" ? 0 : i % shown.length;
    el.innerHTML = shown.map((w, j) => `<span class="${j === cur ? "on" : ""}${(c.layout === "word" ? (i % ws.length) === kw : j === kw) ? " kw" : ""}">${esc(w)}</span>`).join("");
    i++;
  };
  clearInterval(ED._capSampleT);
  paint();
  if (!c.layout || c.layout !== "word") ws = ws.slice(0, n);
  ED._capSampleT = setInterval(paint, 380);
  el.classList.remove("hidden");
  $("#ed-cap-guide")?.classList.add("hidden");
}
function hideCapSample() {
  clearInterval(ED._capSampleT);
  $("#ed-cap-sample")?.classList.add("hidden");
}
document.addEventListener("pointerover", e => {
  if (!ED.name || e.pointerType === "touch") return;
  const t = e.target;
  const cs = t.closest?.("[data-cstyle]");
  if (cs && !cs.disabled) {
    const m = cs.dataset.cstyle === "mine" ? myCapStyle() : null;
    showCapSample(m ? {style: m.style, layout: m.layout, keywords: m.keywords}
      : {style: cs.dataset.cstyle, layout: ED.captionLayout, keywords: ED.captionKeywords});
    return;
  }
  const cl = t.closest?.(".ed-clayout-seg [data-clayout]");
  if (cl) { showCapSample({style: ED.captionStyle, layout: cl.dataset.clayout, keywords: ED.captionKeywords}); return; }
  if (t.closest?.('label:has(#ed-cap-kw)')) { showCapSample({style: ED.captionStyle, layout: ED.captionLayout, keywords: true}); return; }
  const rc = t.closest?.("[data-rcp-grid] [data-rcp]");
  if (rc) {
    const r = RECIPES.find(x => x.id === rc.dataset.rcp);
    if (r) { showCapSample({style: r.cap.style, layout: r.cap.layout, keywords: r.cap.keywords}); ED.hoverFilter = r.filter; }
    return;
  }
  const ta = t.closest?.("#ed-txt-list [data-tanim]");
  if (ta) { ED.hoverAnim = {idx: Number(ta.closest("[data-tidx]")?.dataset.tidx), anim: ta.dataset.tanim, t0: performance.now()}; return; }
  const hp = t.closest?.("#ed-hit-presets [data-hit]");
  if (hp) { ED.hoverHit = {kind: hp.dataset.hit, t0: performance.now()}; return; }
});
document.addEventListener("pointerout", e => {
  const t = e.target, to = e.relatedTarget;
  const left = sel => t.closest?.(sel) && !(to && to.closest?.(sel) === t.closest(sel));
  if (left("[data-cstyle]") || left(".ed-clayout-seg [data-clayout]") || left('label:has(#ed-cap-kw)') || left("[data-rcp-grid] [data-rcp]")) {
    hideCapSample(); ED.hoverFilter = null;
  }
  if (left("#ed-txt-list [data-tanim]")) ED.hoverAnim = null;
  if (left("#ed-hit-presets [data-hit]")) ED.hoverHit = null;
});

/* ---------- type what you want: simple commands, by rules (English and Turkish) ---------- */
const CMD_HELP = "Try: shorter, more zooms, no music, bigger subtitles, one word, remove filler words, hype, black and white";
function runCommand(raw) {
  const text = String(raw || "").trim().toLocaleLowerCase("tr").replace(/[.!?]+$/, "");
  if (!text || !ED.name) return;
  if (/^(undo|geri al)$/.test(text)) { undoEd(); return; }
  if (ED.mode === "final") setEditorMode("preview", true);
  const n0 = ED.undoStack.length;
  pushUndo();
  const done = [];
  const parts = text.replace(/black and white|siyah ve beyaz/g, "b&w").replace(/fade in and out/g, "fade")
    .split(/\s*(?:,|;|\band\b|\bthen\b|(?<!\p{L})ve(?!\p{L})|(?<!\p{L})sonra(?!\p{L})|(?<!\p{L})ayrıca(?!\p{L}))\s*/u).filter(Boolean);
  let save = false;
  const neg = p => /(?<!\p{L})(no|without|remove|off|less|fewer|stop|none)(?!\p{L})|(?<!\p{L})(kaldır|kapat|sil|yok|olmasın|istemiyorum|azalt|gizle)/u.test(p);
  for (const p of parts) {
    const r = RECIPES.find(x => new RegExp(`\\b(${{hype: "hype|heyecan", chatting: "chat|chatting|sohbet|konuşma", podcast: "podcast", meme: "meme|mim", minimal: "minimal|sade"}[x.id]})\\b`).test(p));
    if (/\b(save|kaydet)\b/.test(p)) { save = true; continue; }
    if (r && !/zoom/.test(p)) { applyRecipe(r.id); done.push(`${r.label} look`); continue; }
    if (/(auto ?edit|otomatik|polish|düzenle)/.test(p)) { autoEdit(); done.push("auto edit"); continue; }
    if (/(remove|clear|kaldır|temizle|sil).*(effect|efekt)/.test(p)) { $("#ed-reset-fx").click(); done.push("removed the effects"); continue; }
    if (/(zoom|yakınlaş)/.test(p)) {
      if (/(less|fewer|azalt|daha az)/.test(p)) { const k = ED.zooms.length; ED.zooms = ED.zooms.filter((_, i) => i % 2 === 0); done.push(k ? `${k - ED.zooms.length} fewer zoom${k - ED.zooms.length === 1 ? "" : "s"}` : "no zooms to remove"); }
      else if (neg(p)) { done.push(ED.zooms.length ? `removed ${ED.zooms.length} zoom${ED.zooms.length === 1 ? "" : "s"}` : "no zooms to remove"); ED.zooms = []; }
      else if (/(beat|ritm|vuruş)/.test(p)) { $("#ed-beat-snap").click(); done.push("zooms on the beat"); }
      else { const pl = planAutoEdit(edSrc(), {zooms: "hype", ease: "snap", sounds: "none"}); ED.zooms.push(...pl.zooms); ED.zooms.sort((a, b) => a.t - b.t); done.push(pl.zooms.length ? `${pl.zooms.length} more zooms` : "no room for more zooms"); }
      renderZoomList(); updateCropBoxUI(); continue;
    }
    if (/(music|müzik|şarkı|song)/.test(p)) {
      if (neg(p)) { ED.finish.music = null; done.push("no music"); }
      else if (ED.musicLib?.length) { ED.finish.music = {volume: 0.35, offset: 0, duck: true, ...(ED.finish.music || {}), id: (ED.finish.music?.id || ED.musicLib[0].id)}; done.push(`music: ${ED.musicLib.find(m => m.id === ED.finish.music.id)?.label || "on"}`); }
      else done.push("add a song in Sound first");
      renderFinishUI(); continue;
    }
    if (/(filler|dolgu|ııı|eee|\bum+\b|\buh+\b)/.test(p)) { $("#ed-cut-fillers").disabled ? done.push("no filler words") : ($("#ed-cut-fillers").click(), done.push("removed filler words")); continue; }
    if (/(pause|silence|quiet part|\bgaps?\b|boşluk|sessiz|duraklama)/.test(p)) { const f = findPauseCuts(); if (f.length) { setCuts([...ED.cuts, ...f]); done.push(`cut ${f.length} pause${f.length === 1 ? "" : "s"}`); } else done.push("no long pauses"); continue; }
    if (/(key ?word|anahtar|vurgu|highlight)/.test(p)) { ED.captionKeywords = !neg(p); done.push(ED.captionKeywords ? "key words highlighted" : "no key word highlight"); continue; }
    if (/emoji/.test(p)) {
      if (neg(p)) { ED.texts = ED.texts.filter(x => x.auto !== "emoji"); done.push("no emoji"); }
      else { const add = emojiPlan(edSrc(), 6); ED.texts.push(...add); ED.texts.sort((a, b) => a.t - b.t); done.push(add.length ? `${add.length} emoji` : "no words for emoji"); }
      renderTextList(); continue;
    }
    if (/(one|1|single|tek) ?(word|kelime)/.test(p)) { ED.captionLayout = "word"; done.push("one word at a time"); continue; }
    if (/(full|whole|tam|uzun|tüm) ?(line|satır|cümle)/.test(p)) { ED.captionLayout = "line"; done.push("full line subtitles"); continue; }
    if (/(2-3|two|three|iki|üç) ?(word|kelime)/.test(p)) { ED.captionLayout = "short"; done.push("2-3 words at a time"); continue; }
    if (/(caption|subtitle|altyazı)/.test(p) || /(bigger|larger|smaller|büyük|küçük|büyüt|küçült)/.test(p)) {
      if (/(bigger|larger|büyük|büyüt)/.test(p)) { ED.captionSize = clamp(capSizePx(ED.captionSize) + 16, 60, 160); done.push("bigger subtitles"); }
      else if (/(smaller|küçük|küçült)/.test(p)) { ED.captionSize = clamp(capSizePx(ED.captionSize) - 16, 60, 160); done.push("smaller subtitles"); }
      else if (/(higher|up|yukarı)/.test(p)) { ED.captionPos = clamp(capOffPx(ED.captionPos) - 120, -700, 500); done.push("subtitles higher"); }
      else if (/(lower|down|aşağı)/.test(p)) { ED.captionPos = clamp(capOffPx(ED.captionPos) + 120, -700, 500); done.push("subtitles lower"); }
      else { ED.captionsEnabled = !neg(p); done.push(ED.captionsEnabled ? "subtitles on" : "subtitles off"); }
      continue;
    }
    if (/(slow ?mo|slow motion|yavaş|ağır çekim)/.test(p)) { addRamp("hero"); done.push("slow motion at the moment"); continue; }
    if (/(faster|speed up|hızlı|hızlandır)/.test(p)) { const pl = planAutoEdit(edSrc(), {zooms: "none", sounds: "none", speedup: true}); ED.speeds.push(...pl.speeds); ED.speeds.sort((a, b) => a.t - b.t); renderSpeedList(); done.push(pl.speeds.length ? "sped up the quiet parts" : "no quiet parts to speed up"); continue; }
    if (/(short|kısa|kısalt)/.test(p)) {
      const f = findPauseCuts(); if (f.length) setCuts([...ED.cuts, ...f]);
      const kept = () => (ED.trimEnd - ED.trimStart) - ED.cuts.reduce((n, c) => n + Math.max(0, Math.min(ED.trimEnd, c.t + c.dur) - Math.max(ED.trimStart, c.t)), 0);
      if (kept() > 32) {
        const mid = ED.peakRel ?? (ED.trimStart + ED.trimEnd) / 2;
        const a = clamp(mid - 18, ED.trimStart, Math.max(ED.trimStart, ED.trimEnd - 30));
        ED.trimStart = r2(a); ED.trimEnd = r2(Math.min(ED.trimEnd, a + 30));
      }
      done.push(`now ${kept().toFixed(1)} s`); updateTrimUI(); continue;
    }
    if (/(longer|uzun|uzat|whole clip|tamamı)/.test(p)) { ED.trimStart = 0; ED.trimEnd = ED.duration; done.push("whole clip"); updateTrimUI(); continue; }
    const flt = [[/(black and white|b&w|siyah beyaz|siyah-beyaz)/, "bw"], [/(vivid|canlı|renkli)/, "vivid"], [/(warm|sıcak)/, "warm"],
      [/(cool|cold|soğuk)/, "cool"], [/(vintage|retro|eski)/, "vintage"], [/(punchy|contrast|kontrast|sert)/, "punchy"],
      [/(no filter|original|orijinal|filtresiz)/, "none"]].find(([re]) => re.test(p));
    if (flt) { ED.finish.adjust.filter = flt[1]; done.push(flt[1] === "none" ? "original colours" : `${flt[1]} colours`); renderFinishUI(); continue; }
    if (/(louder|sesi aç|sesi yükselt|sesi artır)/.test(p)) { ED.finish.volume = Math.min(2, r2((ED.finish.volume ?? 1) + 0.25)); done.push(`sound ${Math.round(ED.finish.volume * 100)}%`); renderFinishUI(); continue; }
    if (/(quieter|sesi kıs|sesi azalt|daha alçak)/.test(p)) { ED.finish.volume = Math.max(0, r2((ED.finish.volume ?? 1) - 0.25)); done.push(`sound ${Math.round(ED.finish.volume * 100)}%`); renderFinishUI(); continue; }
    if (/(clean|temiz|noise|gürültü)/.test(p)) { ED.finish.clean_audio = /(noise|gürültü)/.test(p) ? true : !neg(p); done.push(ED.finish.clean_audio ? "clean voice on" : "clean voice off"); renderFinishUI(); continue; }
    if (/(shake|sars|salla|impact|darbe|titre)/.test(p)) { const at = ED.peakRel ?? (edVid.currentTime || 0); ED.hits.push({t: r2(at), kind: "impact", dur: 0.4, strength: 1}); ED.hits.sort((a, b) => a.t - b.t); renderHitList(); done.push(`impact at ${fmtT(at)}`); continue; }
    if (/(flash|flaş|parla)/.test(p)) { const at = ED.peakRel ?? (edVid.currentTime || 0); ED.hits.push({t: r2(at), kind: "flash", dur: 0.25, strength: 1}); ED.hits.sort((a, b) => a.t - b.t); renderHitList(); done.push(`flash at ${fmtT(at)}`); continue; }
    if (/(fade|kararma|karart)/.test(p)) { ED.finish.fade_in = neg(p) ? 0 : 0.5; ED.finish.fade_out = neg(p) ? 0 : 0.8; done.push(neg(p) ? "no fades" : "fade in and out"); renderFinishUI(); continue; }
    if (/(beat|ritm|vuruş)/.test(p)) { $("#ed-beat-snap").click(); done.push("zooms on the beat"); continue; }
    done.push(`? "${p}"`);
  }
  // one undo step for the whole command
  ED.undoStack.splice(n0 + 1); syncUndoButtons();
  const ok = done.filter(d => !d.startsWith("?"));
  if (!ok.length) { ED.undoStack.splice(n0); syncUndoButtons(); toast(`I didn't get that. ${CMD_HELP}`); return; }
  renderSubEditor(); renderFinishUI(); renderCuts(); updateCropBoxUI(); markEdDirty(); applyLiveFrame(edVid.currentTime || 0);
  const miss = done.filter(d => d.startsWith("?"));
  toast(`Done: ${ok.join(", ")}${miss.length ? `. Didn't get ${miss.map(m => m.slice(2)).join(", ")}` : ""}`, true);
  if (save && !ED.rendering) $("#ed-apply").click();
}
$("#ed-cmd-form").addEventListener("submit", e => {
  e.preventDefault();
  const inp = $("#ed-cmd");
  runCommand(inp.value);
  inp.value = "";
});
$("#ed-cmd").addEventListener("keydown", e => { if (e.key === "Escape") { e.target.value = ""; e.target.blur(); } });

/* ---------- batch: one recipe / Auto edit / subtitle style for many clips, saved one after another ---------- */
let batchBusy = false;
function openBatchDlg() {
  if (batchBusy || !selectedClips.size) return;
  const dlg = $("#batch-dlg");
  dlg._rcp = dlg._rcp || "";
  $("#batch-rcp").innerHTML = recipeCardsHtml(dlg._rcp, `<button type="button" class="rcp-card${!dlg._rcp ? " on" : ""}" data-rcp=""><span class="rcp-prev"><i>—</i></span><b>No recipe</b><small>Keep each clip's look</small></button>`);
  $("#batch-title").textContent = `Edit ${selectedClips.size} clip${selectedClips.size === 1 ? "" : "s"}`;
  $("#batch-progress").textContent = "";
  $("#batch-go").disabled = false;
  if (typeof dlg.showModal === "function") dlg.showModal(); else dlg.setAttribute("open", "");
}
$("#r-bulk-apply").onclick = openBatchDlg;
$("#batch-rcp").addEventListener("click", e => {
  const b = e.target.closest("[data-rcp]");
  if (!b) return;
  $("#batch-dlg")._rcp = b.dataset.rcp;
  $("#batch-rcp").querySelectorAll("[data-rcp]").forEach(x => x.classList.toggle("on", x === b));
  const r = RECIPES.find(x => x.id === b.dataset.rcp);
  if (r) { $("#batch-auto").checked = r.auto.zooms !== "none"; $("#batch-style").value = ""; }
});
$("#batch-cancel").onclick = () => { if (!batchBusy) $("#batch-dlg").close(); else batchBusy = "stop"; };
async function batchEditOne(name, cfg) {
  const enc = encodeURIComponent(name);
  const d = await api(`/api/review/${enc}/edit`);
  let bars = [];
  try { bars = (await api(`/api/review/${enc}/waveform`)).bars || []; } catch {}
  const src = srcFromInfo(d, bars);
  const r = RECIPES.find(x => x.id === cfg.recipe);
  const payload = {};
  if (r) {
    payload.caption_style = r.cap.style; payload.caption_layout = r.cap.layout; payload.caption_keywords = r.cap.keywords;
    payload.adjust = {...(d.adjust || {}), filter: r.filter};
    if (r.pauses) {
      const found = pauseCutsFrom(src);
      if (found.length) { src.cuts = normalizeCuts([...src.cuts, ...found]); payload.cuts = src.cuts; }
    }
  }
  if (cfg.style) payload.caption_style = cfg.style;
  if (cfg.auto || (r && r.auto.zooms !== "none")) {
    const plan = planAutoEdit(src, r ? r.auto : AUTO_DEFAULT);
    const join = (a, b) => [...a, ...b].sort((x, y) => x.t - y.t);
    payload.zooms = join(src.zooms, plan.zooms); payload.sfx = join(src.sfx, plan.sfx); payload.speeds = join(src.speeds, plan.speeds);
    payload.freezes = join(src.freezes, plan.freezes); payload.hits = join(src.hits, plan.hits);
    payload.text_overlays = join(src.texts, plan.texts);
  }
  if (!Object.keys(payload).length) return false;
  await api(`/api/review/${enc}/render`, {json: payload});
  return true;
}
$("#batch-form").addEventListener("submit", async e => {
  e.preventDefault();
  if (batchBusy) return;
  const cfg = {recipe: $("#batch-dlg")._rcp || "", auto: $("#batch-auto").checked, style: $("#batch-style").value};
  if (!cfg.recipe && !cfg.auto && !cfg.style) { $("#batch-progress").textContent = "Pick a recipe, Auto edit or a subtitle style."; return; }
  const names = [...selectedClips];
  batchBusy = true;
  $("#batch-go").disabled = true; $("#batch-cancel").textContent = "Stop";
  await loadSfxCatalog();
  let ok = 0;
  const failed = [];
  for (let i = 0; i < names.length; i++) {
    if (batchBusy === "stop") break;
    $("#batch-progress").textContent = `Saving ${i + 1} of ${names.length}…`;
    try { if (await batchEditOne(names[i], cfg)) ok++; } catch (err) { failed.push(err.message); }
  }
  const stopped = batchBusy === "stop";
  batchBusy = false;
  $("#batch-go").disabled = false; $("#batch-cancel").textContent = "Close";
  $("#batch-progress").textContent = `${ok} saved${failed.length ? `, ${failed.length} failed (${failed[0]})` : ""}${stopped ? ", stopped" : ""}.`;
  toast(`Saved ${ok} clip${ok === 1 ? "" : "s"}${failed.length ? `, ${failed.length} failed` : ""}`, !failed.length);
  refresh();
});

function renderSubEditor() {
  renderSubEditorCore();
  if (ED.wordMode && ED.subLines.length) renderWordList($("#ed-sub-list"));
  renderCapExtras();
}

window.addEventListener("beforeunload", e => {
  if (ED.name && ED.dirty) { e.preventDefault(); e.returnValue = ""; }
});

/* Delete key: remove the effect picked on the timeline (or the selected zoom) */
function deleteSelectedEffect() {
  if (deleteSelectionGroup()) return true;
  const sc = ED.selCue;
  if (sc) {
    const arr = {sfx: ED.sfx, text: ED.texts, speed: ED.speeds, hit: ED.hits, freeze: ED.freezes}[sc.kind];
    const i = arr ? arr.indexOf(sc.item) : -1;
    ED.selCue = null;
    if (i < 0) { renderEdMarkers(); return false; }
    pushUndo();
    arr.splice(i, 1);
    if (sc.kind === "sfx") renderSfxActive(); else if (sc.kind === "text") renderTextList();
    else if (sc.kind === "hit") renderHitList(); else if (sc.kind === "freeze") renderFreezeList(); else renderSpeedList();
    markEdDirty(); applyLiveFrame(edVid.currentTime || 0);
    toast({sfx: "Sound removed", text: "Text removed", speed: "Speed change removed", hit: "Hit removed", freeze: "Freeze removed"}[sc.kind], true);
    return true;
  }
  if (edZoomTabOn() && ED.selZoom >= 0 && ED.selZoom < ED.zooms.length) {   // the selection is only visible on the Zoom tab
    pushUndo();
    ED.zooms.splice(ED.selZoom, 1);
    ED.selZoom = -1;
    renderZoomList(); markEdDirty(); updateCropBoxUI(); applyLiveFrame(edVid.currentTime || 0);
    toast("Zoom removed", true);
    return true;
  }
  return false;
}

/* Copy / paste / duplicate the selected effect (Ctrl+C, Ctrl+V at the playhead, Ctrl+D right after itself) */
/* Several effects at once: Shift / Ctrl + click adds or removes one, Ctrl+A takes all. Then Delete, drag, copy and
   duplicate work on the whole group. ED.selMulti holds {kind, item} (2 or more; otherwise the normal selection). */
const multiSel = () => (ED.selMulti?.length > 1 ? ED.selMulti : null);
function pillSel(kind, item, idx = -1) {
  const m = multiSel();
  if (m) return m.some(x => x.item === item);
  return kind === "zoom" ? idx === ED.selZoom : ED.selCue?.item === item;
}
function currentSelection() {
  if (multiSel()) return [...ED.selMulti];
  if (ED.selCue) return [ED.selCue];
  if (ED.selZoom >= 0 && ED.zooms[ED.selZoom]) return [{kind: "zoom", item: ED.zooms[ED.selZoom]}];
  return [];
}
function setSelection(list) {
  ED.selMulti = list.length > 1 ? list : [];
  if (list.length === 1) {
    const one = list[0];
    if (one.kind === "zoom") { ED.selCue = null; selectZoom(ED.zooms.indexOf(one.item), false); }
    else { ED.selCue = one; if (ED.selZoom >= 0) selectZoom(-1, false); }
  } else {
    ED.selCue = null;
    if (ED.selZoom >= 0) selectZoom(-1, false);
  }
  renderEdMarkers();
  if (list.length > 1) announceDrag(`${list.length} effects selected`);
}
function toggleInSelection(kind, item) {
  const cur = currentSelection();
  const i = cur.findIndex(x => x.item === item);
  if (i >= 0) cur.splice(i, 1); else cur.push({kind, item});
  setSelection(cur);
}
function selectAllEffects() {
  const all = [];
  for (const kind of ["zoom", "sfx", "text", "speed", "hit", "freeze"]) for (const item of cueArr(kind)) all.push({kind, item});
  if (!all.length) return;
  setSelection(all);
  toast(`${all.length} effect${all.length === 1 ? "" : "s"} selected`, true);
}
function deleteSelectionGroup() {
  const m = multiSel();
  if (!m) return false;
  pushUndo();
  const kinds = new Set();
  for (const {kind, item} of m) {
    const arr = cueArr(kind), i = arr.indexOf(item);
    if (i >= 0) { arr.splice(i, 1); kinds.add(kind); }
  }
  ED.selMulti = []; ED.selCue = null; ED.selZoom = -1;
  kinds.forEach(k => refreshEffectKind(k));
  toast(`${m.length} effects removed`, true);
  return true;
}
// put copies of a group of effects down, the earliest one at time t (keeps their spacing)
function placeGroupCopy(group, t) {
  const dur = Math.max(1, ED.duration || 1);
  const base = Math.min(...group.map(g => Number(g.item.t) || 0));
  pushUndo();
  const added = [], kinds = new Set();
  let skipped = 0;
  for (const g of group) {
    const item = JSON.parse(JSON.stringify(g.item));
    item.t = Number(clamp(t + (Number(g.item.t) || 0) - base, 0, Math.max(0, dur - 0.25)).toFixed(2));
    if (g.kind === "speed" && ED.speeds.some(o => item.t < o.t + o.dur && item.t + (Number(item.dur) || 2) > o.t)) { skipped++; continue; }
    const arr = cueArr(g.kind);
    arr.push(item); arr.sort((a, b) => a.t - b.t);
    added.push({kind: g.kind, item}); kinds.add(g.kind);
  }
  if (!added.length) { ED.undoStack.pop(); syncUndoButtons(); toast("No room there for these effects"); return false; }
  kinds.forEach(k => refreshEffectKind(k));
  setSelection(added);
  toast(`${added.length} effects added${skipped ? ` (${skipped} speed change${skipped === 1 ? "" : "s"} skipped: no room)` : ""}`, true);
  return true;
}
/* S (or Ctrl+B): split the text or speed change under the playhead into two at the playhead */
function splitAtPlayhead() {
  const p = tlHeadTime();
  const inside = (kind, x) => p > (Number(x.t) || 0) + 0.3 && p < (Number(x.t) || 0) + cueLen(kind, x) - 0.3;
  let sel = ED.selCue && (ED.selCue.kind === "text" || ED.selCue.kind === "speed") && inside(ED.selCue.kind, ED.selCue.item) ? ED.selCue : null;
  if (!sel) for (const kind of ["text", "speed"]) {
    const it = cueArr(kind).find(x => inside(kind, x));
    if (it) { sel = {kind, item: it}; break; }
  }
  if (!sel) { toast("Put the playhead inside a text or speed change to split it"); return false; }
  if (ED.mode === "final") setEditorMode("preview", true);
  const {kind, item} = sel, a = Number(item.t) || 0, end = a + cueLen(kind, item);
  pushUndo();
  const b = JSON.parse(JSON.stringify(item));
  item.dur = Number((p - a).toFixed(2));
  b.t = Number(p.toFixed(2)); b.dur = Number((end - b.t).toFixed(2));
  if (kind === "text") b.anim = "none";            // the second half just carries on, it doesn't pop in again
  const arr = cueArr(kind);
  arr.push(b); arr.sort((x, y) => x.t - y.t);
  ED.selMulti = []; ED.selCue = {kind, item: b};
  refreshEffectKind(kind);
  toast(`${EFFECT_NAME[kind]} split in two`, true);
  return true;
}
function selectedEffect() {
  if (multiSel()) return null;
  if (ED.selCue) return ED.selCue;
  if (ED.selZoom >= 0 && ED.zooms[ED.selZoom]) return {kind: "zoom", item: ED.zooms[ED.selZoom]};
  return null;
}
function refreshEffectKind(kind) {
  if (kind === "zoom") { renderZoomList(); updateCropBoxUI(); }
  else if (kind === "sfx") renderSfxActive();
  else if (kind === "text") renderTextList();
  else if (kind === "hit") renderHitList();
  else if (kind === "freeze") renderFreezeList();
  else renderSpeedList();
  markEdDirty(); renderEdMarkers(); applyLiveFrame(edVid.currentTime || 0);
}
const EFFECT_NAME = {zoom: "Zoom", sfx: "Sound", text: "Text", speed: "Speed change", hit: "Hit", freeze: "Freeze"};
function placeEffectCopy(kind, src, t) {
  const dur = Math.max(1, ED.duration || 1);
  const item = JSON.parse(JSON.stringify(src));
  item.t = Number(clamp(t, 0, Math.max(0, dur - 0.25)).toFixed(2));
  if (kind === "speed" && ED.speeds.some(o => item.t < o.t + o.dur && item.t + (Number(item.dur) || 2) > o.t)) {
    toast("There's already a speed change there. Move the playhead to a free spot."); return false;
  }
  pushUndo();
  const arr = cueArr(kind);
  arr.push(item); arr.sort((a, b) => a.t - b.t);
  if (kind === "zoom") { ED.selCue = null; ED.selZoom = ED.zooms.indexOf(item); }
  else ED.selCue = {kind, item};
  refreshEffectKind(kind);
  announceDrag(`${EFFECT_NAME[kind]} added at ${fmtT(item.t)}`);
  return true;
}
function copyEffect() {
  const m = multiSel();
  if (m) {
    ED.clipboard = {group: m.map(g => ({kind: g.kind, item: JSON.parse(JSON.stringify(g.item))}))};
    toast(`${m.length} effects copied. Ctrl+V puts them at the playhead.`, true);
    return true;
  }
  const sel = selectedEffect();
  if (!sel) return false;
  ED.clipboard = {kind: sel.kind, item: JSON.parse(JSON.stringify(sel.item))};
  toast(`${EFFECT_NAME[sel.kind]} copied. Ctrl+V puts it at the playhead.`, true);
  return true;
}
function pasteEffect() {
  if (!ED.clipboard) return false;
  if (ED.mode === "final") setEditorMode("preview", true);
  if (ED.clipboard.group) return placeGroupCopy(ED.clipboard.group, edVid.currentTime || 0);
  return placeEffectCopy(ED.clipboard.kind, ED.clipboard.item, edVid.currentTime || 0);
}
function duplicateEffect() {
  const m = multiSel();
  if (m) {
    const end = Math.max(...m.map(g => (Number(g.item.t) || 0) + cueSpan(g.kind, g.item)));
    return placeGroupCopy(m, end);
  }
  const sel = selectedEffect();
  if (!sel) return false;
  return placeEffectCopy(sel.kind, sel.item, (Number(sel.item.t) || 0) + cueSpan(sel.kind, sel.item));
}
// Up / Down: jump to the previous / next edit point (an effect's start or end, the trim, a cut, the big moment)
function jumpEditPoint(dir) {
  const t = tlHeadTime();
  const pts = [...new Set(edEditPoints(null, false).map(p => Number(p.toFixed(2))))].sort((a, b) => a - b);
  const next = dir > 0 ? pts.find(p => p > t + 0.02) : [...pts].reverse().find(p => p < t - 0.02);
  if (next == null) return;
  if (!edVid.paused) { edVid.pause(); stopPreviewAudios(); }
  seekTimeline(next);
  followPlayhead(next, true);
}

/* "?" or the "All shortcuts" link: list every Studio key */
function openKeysDialog() {
  const dlg = $("#ed-keys-dlg");
  if (!dlg || dlg.open) return;
  if (typeof dlg.showModal === "function") dlg.showModal(); else dlg.setAttribute("open", "");
}
$("#ed-keys-open")?.addEventListener("click", e => { e.stopPropagation(); openKeysDialog(); });
$("#ed-keys-dlg")?.addEventListener("close", () => $("#ed-keys-open")?.focus({preventScroll: true}));

document.addEventListener("keydown", e => {
  if (e.defaultPrevented || confirmDlg?.open || $("#ed-keys-dlg")?.open || $("#ed-frame-dlg")?.open || !ED.name || document.querySelector('section[data-view="editor"]').classList.contains("hidden")) return;
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "s") {
    e.preventDefault();
    if (!ED.rendering) $("#ed-apply").click();
    return;
  }
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "z" && !(e.target && /^(INPUT|TEXTAREA)$/.test(e.target.tagName))) {
    e.preventDefault(); if (e.shiftKey) redoEd(); else undoEd(); return;
  }
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "y" && !(e.target && /^(INPUT|TEXTAREA)$/.test(e.target.tagName))) {
    e.preventDefault(); redoEd(); return;
  }
  if (e.key === "Escape" && (ED.selZoom >= 0 || ED.selCue || ED.selMulti?.length) && !(e.target && /^(INPUT|TEXTAREA|SELECT)$/.test(e.target.tagName))) {
    ED.selCue = null; ED.selMulti = []; selectZoom(-1, false); renderEdMarkers(); return;
  }
  if (e.target && /^(INPUT|TEXTAREA|SELECT)$/.test(e.target.tagName)) return;
  if (e.target?.closest?.('[role="tablist"]')) return;
  if ((e.ctrlKey || e.metaKey) && !e.altKey && !e.shiftKey) {
    const ck = e.key.toLowerCase();
    if (ck === "c" && !String(window.getSelection?.() || "") && copyEffect()) { e.preventDefault(); return; }
    if (ck === "v" && ED.clipboard) { e.preventDefault(); pasteEffect(); return; }
    if (ck === "d") { e.preventDefault(); duplicateEffect(); return; }
    if (ck === "a") { e.preventDefault(); selectAllEffects(); return; }
    if (ck === "b") { e.preventDefault(); splitAtPlayhead(); return; }
  }
  if (e.ctrlKey || e.metaKey || e.altKey) return;
  const k = e.key, kl = k.length === 1 ? k.toLowerCase() : k;
  const pausePlay = () => { if (!edVid.paused) { edVid.pause(); stopPreviewAudios(); } };
  const step = d => { shuttleStop(); seekEditor((edVid.currentTime || 0) + d); };
  if (e.code === "Space" && e.target?.tagName !== "BUTTON" && e.target?.tagName !== "A") { e.preventDefault(); $("#ed-play").click(); }
  else if (k === "?") { e.preventDefault(); openKeysDialog(); }
  else if (k === "ArrowLeft") { e.preventDefault(); seekEditor((edVid.currentTime || 0) - (e.shiftKey ? 0.1 : 0.5)); }
  else if (k === "ArrowRight") { e.preventDefault(); seekEditor((edVid.currentTime || 0) + (e.shiftKey ? 0.1 : 0.5)); }
  else if (k === "ArrowUp") { e.preventDefault(); jumpEditPoint(-1); }
  else if (k === "ArrowDown") { e.preventDefault(); jumpEditPoint(1); }
  else if (k === "," || k === "<") { e.preventDefault(); step(-ED_FRAME); }
  else if (k === "." || k === ">") { e.preventDefault(); step(ED_FRAME); }
  else if (k === "Home") { e.preventDefault(); pausePlay(); seekEditor(ED.mode === "final" ? 0 : ED.trimStart); }
  else if (k === "End") { e.preventDefault(); pausePlay(); seekEditor(ED.mode === "final" ? activePlayDur() : (ED.trimEnd || ED.duration)); }
  else if (kl === "k") { e.preventDefault(); shuttleStop(); }
  else if (kl === "l" && e.shiftKey) { e.preventDefault(); setLoop(!ED.loop); }
  else if (kl === "l") { e.preventDefault(); shuttle(1); }
  else if (kl === "j") { e.preventDefault(); shuttle(-1); }
  else if (kl === "s") { e.preventDefault(); splitAtPlayhead(); }
  else if ((k === "Delete" || k === "Backspace") && ED.wordMode && ED.wordSel?.size) { e.preventDefault(); $("#ed-word-cut").disabled ? $("#ed-word-keep").click() : $("#ed-word-cut").click(); }
  else if (k === "Delete" || k === "Backspace") { if (deleteSelectedEffect()) e.preventDefault(); }
  else if (e.key.toLowerCase() === "z" && !e.ctrlKey && !e.metaKey) { e.preventDefault(); addZoomCue("custom"); }
  else if (e.key.toLowerCase() === "b" && !e.ctrlKey && !e.metaKey) { e.preventDefault(); addSfxCue("vine_boom"); }
  else if (e.key.toLowerCase() === "i" && !e.ctrlKey && !e.metaKey) { e.preventDefault(); $("#ed-trim-in").click(); }
  else if (e.key.toLowerCase() === "o" && !e.ctrlKey && !e.metaKey) { e.preventDefault(); $("#ed-trim-out").click(); }
  else if (kl === "p") { e.preventDefault(); autoEdit(); }
  else if (k === "/") { e.preventDefault(); $("#ed-cmd").focus(); }
});

/* Studio safe-zone overlay (remembered per viewer) */
(() => {
  const btn = $("#ed-safe-btn"), layer = $("#ed-safe");
  if (!btn || !layer) return;
  const set = on => {
    layer.classList.toggle("hidden", !on);
    btn.setAttribute("aria-pressed", on ? "true" : "false");
    try { localStorage.setItem("af-safe-zones", on ? "1" : "0"); } catch {}
  };
  let saved = false;
  try { saved = localStorage.getItem("af-safe-zones") === "1"; } catch {}
  set(saved);
  btn.addEventListener("click", e => { e.stopPropagation(); set(layer.classList.contains("hidden")); });
  btn.addEventListener("pointerdown", e => e.stopPropagation());     // not a crop-frame drag
})();
