// opened as a plain file (a file preview): the page only works when the app serves it
if (location.protocol === "file:") location.replace("http://127.0.0.1:8765/" + location.hash);
document.querySelector('meta[name="color-scheme"]').content =
  localStorage.getItem("color-scheme") ?? "light dark";

var $ = globalThis.$ || (s => document.querySelector(s));
// Uploaded files are stored with the channel "Local Video"; the app never shows that label.
const chanName = c => (c && c !== "Local Video") ? c : "";
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
let S = null;

// log lines from the bot carry emoji markers; the UI shows plain text
const plainText = t => String(t ?? "").replace(/[\u{1F300}-\u{1FAFF}\u{2600}-\u{27BF}\u{FE0F}]/gu, "").replace(/\s{2,}/g, " ").trim();
function setHTML(sel, html) {
  const el = typeof sel === "string" ? $(sel) : sel;
  if (!el || el._h === html) return false;
  el.innerHTML = html;
  el._h = html;
  return true;
}

/* ---------- Color Scheme Toggle (Modern Web Guidance compliant) ---------- */
const schemeMeta = document.querySelector('meta[name="color-scheme"]');
const darkMQ = matchMedia("(prefers-color-scheme: dark)");
function currentRenderedScheme() {
  const c = schemeMeta.content;
  if (c === "dark" || c === "light") return c;
  return darkMQ.matches ? "dark" : "light";
}
function syncThemeIcon() {
  const isDark = currentRenderedScheme() === "dark";
  const svg = $("#theme-icon");
  if (!svg) return;
  svg.innerHTML = isDark
    ? `<circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.93 4.93l1.41 1.41M17.66 17.66l1.41 1.41M2 12h2M20 12h2M4.93 19.07l1.41-1.41M17.66 6.34l1.41-1.41"/>`
    : `<path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"/>`;
}
$("#theme-toggle").addEventListener("click", () => {
  const sys = darkMQ.matches ? "dark" : "light";
  const next = currentRenderedScheme() === "dark" ? "light" : "dark";
  if (next === sys) {
    schemeMeta.content = "light dark";
    localStorage.removeItem("color-scheme");
  } else {
    schemeMeta.content = next;
    localStorage.setItem("color-scheme", next);
  }
  syncThemeIcon();
  syncTitleBar();
});
/* desktop window: paint the Windows title bar in the same theme as the page */
function syncTitleBar() {
  const meta = document.getElementById("theme-color");
  if (meta) meta.content = currentRenderedScheme() === "dark" ? "#000000" : "#EDEDED";   /* --d-bg / --l-bg */
  fetch("/api/app/titlebar", {method: "POST", headers: {"Content-Type": "application/json"},
    body: JSON.stringify({dark: currentRenderedScheme() === "dark"})}).catch(() => {});
}
darkMQ.addEventListener("change", syncTitleBar);
syncThemeIcon();
syncTitleBar();

async function api(path, opts = {}) {
  const o = {...opts};
  if (o.json !== undefined) {
    o.method = o.method || "POST";
    o.body = JSON.stringify(o.json);
    o.headers = {"Content-Type": "application/json"};
    delete o.json;
  }
  const limit = o.timeoutMs;
  delete o.timeoutMs;
  const ctl = limit ? new AbortController() : null;
  if (ctl) o.signal = ctl.signal;
  const timer = ctl ? setTimeout(() => ctl.abort(), limit) : null;
  let r;
  try {
    r = await fetch(path, o);
  } catch (e) {
    throw new Error(e.name === "AbortError" ? "Flickcut is taking too long to answer. Try again." : "Can't reach Flickcut. Check that the app is still running.");
  } finally {
    if (timer) clearTimeout(timer);
  }
  let d = {};
  try { d = await r.json(); } catch {}
  if (!r.ok) throw new Error(d.error || `Error ${r.status}`);
  return d;
}

/* ---------- Top-Layer Dialog Confirmation & Dismissible Stackable Toasts ---------- */
let _supportsDisplayTransition;
function canTransitionDisplay() {
  if (_supportsDisplayTransition !== undefined) return _supportsDisplayTransition;
  if (!window.CSS?.supports?.("transition-behavior", "allow-discrete") || !document.body) return false;
  const probe = document.createElement("div");
  probe.style.cssText = "transition: display 1s allow-discrete !important; display: block;";
  document.body.appendChild(probe);
  getComputedStyle(probe).display;
  probe.style.display = "none";
  _supportsDisplayTransition = getComputedStyle(probe).display === "block";
  probe.remove();
  return _supportsDisplayTransition;
}
function supportsTopLayerExit() {
  return Boolean(window.CSS?.supports?.("overlay", "auto") && canTransitionDisplay());
}
async function closeTopLayerDialog(dlg, returnVal = "") {
  if (!dlg || !dlg.open) return;
  if (!supportsTopLayerExit()) {
    dlg.setAttribute("data-closing", "");
    const anims = dlg.getAnimations ? dlg.getAnimations({subtree: true}) : [];
    if (anims.length) {
      await Promise.race([
        Promise.allSettled(anims.map(a => a.finished)),
        new Promise(r => setTimeout(r, 400)),
      ]);
    }
    if (!dlg.hasAttribute("data-closing")) return;
    dlg.removeAttribute("data-closing");
  }
  dlg.close(returnVal);
}

const confirmDlg = $("#confirm-dialog");
let _confirmResolver = null;
const _deferredToasts = [];
if (confirmDlg) {
  confirmDlg.addEventListener("cancel", e => {
    if (!supportsTopLayerExit()) {
      e.preventDefault();
      closeTopLayerDialog(confirmDlg, "cancel");
    }
  });
  confirmDlg.querySelector("form")?.addEventListener("submit", e => {
    if (!supportsTopLayerExit()) {
      e.preventDefault();
      const val = e.submitter?.value || "cancel";
      closeTopLayerDialog(confirmDlg, val);
    }
  });
  confirmDlg.addEventListener("close", () => {
    const val = confirmDlg.returnValue;
    confirmDlg.returnValue = "";
    const res = _confirmResolver;
    _confirmResolver = null;
    if (res) res(val === "confirm");
    while (_deferredToasts.length) {
      const next = _deferredToasts.shift();
      toast(next.msg, next.ok);
    }
  });
  // Progressive light-dismiss fallback when <dialog closedby="any"> is unsupported (e.g. Safari)
  if (!("closedBy" in HTMLDialogElement.prototype)) {
    const isOutside = (e, dlg) => {
      const r = dlg.getBoundingClientRect();
      return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
    };
    let pressedOutside = false;
    confirmDlg.addEventListener("pointerdown", e => { pressedOutside = isOutside(e, confirmDlg); });
    confirmDlg.addEventListener("pointerup", e => {
      if (pressedOutside && isOutside(e, confirmDlg)) closeTopLayerDialog(confirmDlg, "cancel");
    });
  }
}

function askConfirm({title = "Confirm Action", body = "", confirmLabel = "Confirm", cancelLabel = "Cancel", danger = false} = {}) {
  if (!confirmDlg || typeof confirmDlg.showModal !== "function") {
    return Promise.resolve(window.confirm(body || title));
  }
  if (confirmDlg.open) {
    return Promise.resolve(false);
  }
  $("#confirm-title").textContent = title;
  $("#confirm-body").textContent = body;
  const okBtn = $("#confirm-ok");
  const cancelBtn = $("#confirm-cancel");
  okBtn.textContent = confirmLabel;
  cancelBtn.textContent = cancelLabel;
  okBtn.className = "btn small " + (danger ? "danger-solid" : "primary");
  confirmDlg.returnValue = "";
  return new Promise(resolve => {
    _confirmResolver = resolve;
    confirmDlg.showModal();
    // Safe action gets initial focus on destructive confirmations
    if (danger) cancelBtn.focus(); else okBtn.focus();
  });
}

function announceToast(msg) {
  if (typeof document.ariaNotify === "function") {
    try { document.ariaNotify(msg); return; } catch {}
  }
  const live = $("#toast-announcer");
  if (!live) return;
  live.textContent = "";
  requestAnimationFrame(() => { live.textContent = msg; });
}

function toast(msg, ok = false, action = null) {
  const text = String(msg ?? "").trim();
  if (!text) return;
  document.getElementById("toasts")?.classList.toggle("studio", location.hash === "#editor");   // keep Save and Download uncovered
  // Don't surface background toasts while a modal <dialog> is open (inert page); deliver right after close
  if (confirmDlg?.open) {
    _deferredToasts.push({msg: text, ok});
    return;
  }
  const host = $("#toasts");
  if (!host) return;
  const isErr = !ok && /error|fail|could not|invalid|limit|cannot|disconnect|denied|missing/i.test(text);
  const t = document.createElement("div");
  t.className = "toast" + (ok ? " ok" : isErr ? " err" : "");
  const span = document.createElement("span");
  span.className = "toast-msg";
  span.textContent = text;
  const closeBtn = document.createElement("button");
  closeBtn.type = "button";
  closeBtn.className = "toast-close";
  closeBtn.setAttribute("aria-label", "Dismiss notification");
  closeBtn.textContent = "×";
  if (action) {
    const act = document.createElement("button");
    act.type = "button";
    act.className = "toast-act";
    act.textContent = action.label;
    act.addEventListener("click", () => { try { action.onClick(); } finally { closeBtn.click(); } });
    t.append(span, act, closeBtn);
  } else {
    t.append(span, closeBtn);
  }

  let timer = null;
  let remaining = action ? 9000 : ok ? 4200 : 5600;      // a notice with a button stays long enough to use it
  let started = Date.now();
  const removeToast = (fromManual = false) => {
    clearTimeout(timer);
    if (t.classList.contains("leaving")) return;
    const hadFocus = t.contains(document.activeElement);
    const nextFocus = hadFocus ? (t.nextElementSibling?.querySelector(".toast-close") || t.previousElementSibling?.querySelector(".toast-close")) : null;
    t.classList.add("leaving");
    const finish = () => {
      t.remove();
      if (fromManual && hadFocus && nextFocus) nextFocus.focus();
    };
    const anims = t.getAnimations ? t.getAnimations() : [];
    if (anims.length) Promise.allSettled(anims.map(a => a.finished)).then(finish);
    else setTimeout(finish, 180);
  };
  const arm = () => {
    clearTimeout(timer);
    started = Date.now();
    timer = setTimeout(() => {
      if (t.contains(document.activeElement) || t.matches(":hover")) return;
      removeToast(false);
    }, Math.max(800, remaining));
  };
  const pause = () => {
    clearTimeout(timer);
    remaining = Math.max(900, remaining - (Date.now() - started));
  };
  t.addEventListener("mouseenter", pause);
  t.addEventListener("mouseleave", arm);
  t.addEventListener("focusin", pause);
  t.addEventListener("focusout", arm);
  closeBtn.addEventListener("click", () => removeToast(true));

  while (host.children.length >= 4) host.firstElementChild?.remove();
  host.append(t);
  announceToast(text);
  arm();
}

function ago(t) {
  const s = Math.round(Date.now() / 1000 - t);
  if (s < 60) return "just now";
  if (s < 3600) return `${Math.floor(s / 60)}m ago`;
  if (s < 86400) return `${Math.floor(s / 3600)}h ago`;
  return `${Math.floor(s / 86400)}d ago`;
}

function fmtExpiry(expTs) {
  if (!expTs) return "";
  const rem = Math.max(0, Math.round(expTs - Date.now() / 1000));
  if (rem <= 0) return "Expiring…";
  if (rem < 3600) return `${Math.ceil(rem / 60)}m left`;
  if (rem < 86400) return `${(rem / 3600).toFixed(1)}h left`;
  return `${Math.ceil(rem / 86400)}d left`;
}

const running = id => S && S.jobs.some(j => j.video_id === id && j.status === "running");
const liveJob = id => S && S.jobs.some(j => j.video_id === id && j.status === "running" && j.live);

/* ---------- Navigation ---------- */
function syncStudioEmptyState() {
  const emptyEl = $("#ed-empty-overlay");
  const shellEl = $("#ed-studio-shell");
  if (!emptyEl || !shellEl) return;
  const hasClip = !!ED.name;
  emptyEl.classList.toggle("hidden", hasClip || !S);   // don't claim "no clips" before the list has loaded
  shellEl.classList.toggle("hidden", !hasClip);
}

async function show(view) {
  view = view || "home";
  if (!document.querySelector(`section[data-view="${CSS.escape(view)}"]`)) view = "home";   // unknown address -> Home
  const curSection = document.querySelector("section[data-view]:not(.hidden)");
  if (curSection?.dataset.view === "editor" && view !== "editor" && ED.dirty) {
    const leave = await askConfirm({
      title: "Leave Live Studio?",
      body: "This clip has changes you haven't saved. If you leave now, they'll be lost.",
      confirmLabel: "Leave without saving",
      cancelLabel: "Stay in Live Studio",
      danger: true,
    });
    if (!leave) {
      if (location.hash !== "#editor") history.replaceState(null, "", "#editor");
      return;
    }
  }
  if (view === "editor" && !ED.name) {
    if (S && S.review && S.review.length) {
      openEditor(S.review[0].name);
      return;
    }
  }
  if (view !== "editor") stopEditorPlayback();
  document.querySelectorAll("section[data-view]").forEach(s => s.classList.toggle("hidden", s.dataset.view !== view));
  if (view === "home" && curSection?.dataset.view === "home") closeChannel();   // Streams again: back to Discover
  layoutOrbit(view);
  document.querySelectorAll(".nav-item").forEach(n => {
    const active = n.dataset.view === view;
    n.classList.toggle("active", active);
    if (active) n.setAttribute("aria-current", "page");
    else n.removeAttribute("aria-current");
  });
  const pop = $("#site-menu");
  try { if (pop?.matches(":popover-open")) pop.hidePopover(); } catch {}
  pop?.classList.remove(":popover-open");
  if (location.hash !== "#" + view) history.replaceState(null, "", "#" + view);
  if (view === "settings") loadSettings();
  if (view === "bots") document.querySelectorAll("pre.log:not(.hidden)").forEach(p => loadLog(p.dataset.vid));
  if (view === "editor") { renderStudioRail(); syncStudioEmptyState(); if (ED.name && !ED.rafId) ED.rafId = requestAnimationFrame(editorLoop); }
  window.scrollTo({top: 0, behavior: "instant"});
}
document.querySelectorAll(".nav-item").forEach(n => n.addEventListener("click", () => show(n.dataset.view)));
/* Main pages ride a small 3D ring: the open one in front, the other two further back on the sides.
   The ring turns the short way round, so the words travel along the arc (text stays upright). */
let orbitTurn = 0, orbitAt = -1;
function layoutOrbit(view) {
  const items = [...document.querySelectorAll(".nav-links .nav-item")];
  const N = items.length;
  if (!N) return;
  const v = view;
  const idx = items.map(n => n.dataset.view).indexOf(v);
  const ul = document.querySelector(".nav-links");
  ul.classList.toggle("orbit-idle", idx < 0);
  if (idx >= 0 && idx !== orbitAt) {
    if (orbitAt < 0) orbitTurn = idx;
    else {
      let d = (idx - orbitAt) % N;
      if (d > N / 2) d -= N;
      if (d < -N / 2) d += N;
      orbitTurn += d;
    }
    orbitAt = idx;
  }
  if (orbitAt < 0) { orbitAt = 0; orbitTurn = 0; }
  items.forEach((n, i) => {
    let k = i - orbitTurn;                                  // steps away from the front, unwrapped
    k = k - N * Math.round(k / N);
    const li = n.parentElement;
    const prev = Number(li.dataset.ang || 0);
    let ang = k * (360 / N);
    while (ang - prev > 180) ang -= 360;                     // keep each word moving the short way
    while (ang - prev < -180) ang += 360;
    li.dataset.ang = ang;
    li.style.setProperty("--ang", `${ang}deg`);
    li.classList.toggle("orbit-mid", i === orbitAt);
  });
}
layoutOrbit((location.hash || "#home").slice(1));
requestAnimationFrame(() => requestAnimationFrame(() => document.querySelector(".nav-links")?.classList.add("orbit-ready")));
// Older app-window engines have no native popover: open/close the Menu list with a class instead.
if (!("popover" in HTMLElement.prototype)) {
  const pop = $("#site-menu"), btn = document.querySelector(".menu-toggle");
  btn?.addEventListener("click", e => { e.stopPropagation(); pop.classList.toggle(":popover-open"); });
  document.addEventListener("click", e => { if (!e.target.closest("#site-menu")) pop.classList.remove(":popover-open"); });
  document.addEventListener("keydown", e => { if (e.key === "Escape") pop.classList.remove(":popover-open"); });
}
document.addEventListener("click", e => {
  const navBtn = e.target.closest("[data-nav]");
  if (navBtn) show(navBtn.dataset.nav);
});
window.onhashchange = () => show(location.hash.slice(1));

/* ---------- Left Studio Rail (Concept 2 Mockup Clip Queue with cached JPEG posters) ---------- */
function renderStudioRail() {
  const rail = $("#ed-rail-list");
  if (!rail || !S) return;
  const items = S.review || [];
  if (!items.length) {
    if (ED.name) { ED.name = null; ED.dirty = false; stopEditorPlayback(); }
    syncStudioEmptyState();
    setHTML(rail, `<div class="empty" style="padding:18px">No clips yet.<br><br><button type="button" class="btn small primary" data-nav="home">Generate</button></div>`);
    return;
  }
  // If user is sitting on empty Live Studio and a clip just arrived, open it automatically!
  const onEditor = !document.querySelector('section[data-view="editor"]')?.classList.contains("hidden");
  if (onEditor && !ED.name && items.length) {
    openEditor(items[0].name);
    return;
  }
  setHTML(rail, items.map(i => {
    const active = i.name === ED.name;
    const durSec = (i.start != null && i.end != null) ? Math.max(1, Math.round(i.end - i.start)) : 30;
    const mm = Math.floor(durSec / 60), ss = String(durSec % 60).padStart(2, "0");
    const cleanTitle = (i.title || i.name).replace(/#Shorts/gi, "").trim();
    const ver = Math.round((i.edited_at || i.created || 0) * 1000);
    return `<button type="button" class="rail-card ${active ? "active" : ""}" data-rail-clip="${esc(i.name)}">
      <div class="rail-thumb">
        <img src="/api/review/${encodeURIComponent(i.name)}/poster?v=${ver}" alt="" loading="lazy">
      </div>
      <div class="rail-info">
        <div>
          <div class="rail-title">${esc(cleanTitle)}</div>
          <div class="rail-sub">${[chanName(i.channel), i.expires_at ? fmtExpiry(i.expires_at) : ""].filter(Boolean).map(esc).join(" · ")}</div>
        </div>
        <div class="rail-pills">
          <span class="dark-pill">${mm}:${ss}</span>
        </div>
      </div>
    </button>`;
  }).join(""));
}
$("#ed-rail-list").addEventListener("click", async e => {
  const card = e.target.closest("[data-rail-clip]");
  if (!card) return;
  const name = card.dataset.railClip;
  if (!name || name === ED.name) return;
  if (ED.dirty) {
    const ok = await askConfirm({
      title: "Switch clips?",
      body: "This clip has changes you haven't saved. If you switch now, they'll be lost.",
      confirmLabel: "Switch Clip",
      cancelLabel: "Stay Here",
      danger: true,
    });
    if (!ok) return;
  }
  openEditor(name);
});

document.addEventListener("click", async e => {
  const st = e.target.closest("[data-start]");
  if (st) {
    st.disabled = true;
    try {
      const payload = {video: st.dataset.start, title: st.dataset.title, channel: st.dataset.channel};
      if (st.dataset.clipStart !== undefined && st.dataset.clipStart !== "") payload.clip_start = Number(st.dataset.clipStart);
      if (st.dataset.clipEnd !== undefined && st.dataset.clipEnd !== "") payload.clip_end = Number(st.dataset.clipEnd);
      await api("/api/jobs", {json: payload});
      toast("Job started", true);
      await refresh();
    } catch (err) { toast(err.message); st.disabled = false; }
  }
});


const fmtHMS = s => { s = Math.max(0, Math.round(Number(s) || 0)); const h = Math.floor(s / 3600), m = Math.floor(s % 3600 / 60), r = s % 60; return (h ? `${h}:${String(m).padStart(2, "0")}` : `${m}`) + `:${String(r).padStart(2, "0")}`; };

/* ---------- Streams: your channels (left) + Discover (search Twitch / Kick, or paste a link) ---------- */
const PLAT_NAME = {twitch: "Twitch", kick: "Kick", tiktok: "TikTok", x: "X"};
const SEARCHABLE = ["twitch", "kick"];
const NO_TIKTOK = "TikTok doesn't let apps search its videos. Paste a TikTok video link to clip it.";
const LINK_RE = /^(?:https?:\/\/)?(?:[\w-]+\.)*(?:youtube\.com|youtu\.be|twitch\.tv|kick\.com|tiktok\.com|x\.com|twitter\.com)(?:[\/?#]|$)/i;
const DISC = {q: "", plats: new Set(), lastPlats: [...SEARCHABLE], items: [], notes: [], isLink: false, shown: false,
              busy: false, err: "", seq: 0, autoRange: null,
              chan: null, chanItems: null, chanBusy: false, chanErr: "", chanSeq: 0};
const fmtCount = n => n == null ? "" : n >= 1e6 ? `${(n / 1e6).toFixed(n >= 1e7 ? 0 : 1).replace(/\.0$/, "")}M`
  : n >= 1e3 ? `${(n / 1e3).toFixed(n >= 1e4 ? 0 : 1).replace(/\.0$/, "")}K` : String(n);
const platOf = id => String(id || "").startsWith("twitch:") ? "twitch" : String(id || "").startsWith("kick:") ? "kick" : "";
const letterOf = name => esc((String(name || "").trim().match(/\p{L}|\p{N}/u) || ["?"])[0].toUpperCase());
const discImg = src => src ? `<img src="${esc(src)}" alt="" loading="lazy" referrerpolicy="no-referrer">` : "";
const itemOf = ref => (String(ref)[0] === "c" ? DISC.chanItems : DISC.items)?.[Number(String(ref).slice(1))];
const isLinkText = q => LINK_RE.test(q) && !/\s/.test(q);
function chanUrl(id) {
  const p = platOf(id), slug = String(id).split(":")[1];
  return p === "twitch" ? `https://www.twitch.tv/${slug}` : `https://kick.com/${slug}`;
}
function feedItem(i, kind) {                                              // a followed channel's stream -> a result row
  const platform = i.platform || platOf(i.channel_id);
  return {...i, kind, platform, is_clip: !!i.is_clip};
}
// A link with a time in it (Twitch ?t=1h2m3s) opens "Timestamp" with From filled in.
function linkTime(q) {
  const m = /[?&#]t=((?:\d+h)?(?:\d+m)?\d+s?)/i.exec(q);
  if (!m) return null;
  const p = /(?:(\d+)h)?(?:(\d+)m)?(\d+)s?/i.exec(m[1]);
  return (+p[1] || 0) * 3600 + (+p[2] || 0) * 60 + (+p[3] || 0) || null;
}

function discActs(it, ref) {
  if (it.video_id && running(it.video_id)) {
    return (liveJob(it.video_id) ? `<button type="button" class="btn small primary" data-clipnow="${esc(it.video_id)}" data-secs="60" title="Clip the last 60 seconds">Clip 60s</button>` : "")
      + `<button type="button" class="btn small" data-nav="bots">View job</button>`;
  }
  if (it.kind === "channel") {
    return (it.live ? `<button type="button" class="btn small primary" data-dact="clip" data-ref="${ref}" title="Find and clip the best moments while it's live">Clip auto</button>` : "")
      + `<button type="button" class="btn small" data-dact="chan" data-ref="${ref}">Videos</button>`
      + (it.followed ? `<span class="dr-following">Following</span>`
        : `<button type="button" class="btn small" data-dact="follow" data-ref="${ref}">Follow</button>`);
  }
  if (it.is_clip) {
    return `<button type="button" class="btn small primary" data-dact="clip" data-ref="${ref}" title="Auto-edit this clip into a vertical Short with subtitles, framing and zooms">Auto edit</button>`;
  }
  let h = `<button type="button" class="btn small primary" data-dact="clip" data-ref="${ref}" title="${it.kind === "live" ? "Find and clip the best moments while it's live" : "Find and clip the best moments"}">Clip auto</button>`;
  if (it.kind === "video") {
    h += `<button type="button" class="btn small" data-dact="range" data-ref="${ref}" title="Clip a time range you choose">Timestamp</button>`;
  }
  return h;
}

function discRow(it, ref) {
  const chan = it.kind === "channel", live = it.kind === "live";
  const url = it.url;
  const plat = PLAT_NAME[it.platform] || "";
  const media = chan
    ? `<div class="dr-av${it.live ? " is-live" : ""}">${discImg(it.avatar) || letterOf(it.channel)}</div>`
    : `<a class="dr-thumb" href="${esc(url)}" target="_blank" rel="noopener noreferrer" tabindex="-1" aria-hidden="true">${discImg(it.thumb)}${
        live ? `<span class="pill live">Live</span>`
          : it.duration ? `<span class="dr-dur">${esc(fmtHMS(it.duration))}</span>` : ""}</a>`;
  const bits = [];
  if (chan) {
    bits.push(esc(plat));
    if (it.followers != null) bits.push(`${esc(fmtCount(it.followers))} followers`);
    if (it.live) bits.push(`<span class="dr-live">Live now</span>`);
    else if (it.game) bits.push(esc(it.game));
  } else {
    if (it.channel) bits.push(it.channel_id ? `<button type="button" class="dr-ch" data-dact="chan" data-ref="${ref}" title="See this channel">${esc(it.channel)}</button>` : esc(it.channel));
    bits.push(esc(plat));
    if (live) {
      bits.push(`<span class="dr-live">${it.viewers != null ? `${esc(Number(it.viewers).toLocaleString())} watching` : "Live now"}</span>`);
      if (it.game) bits.push(esc(it.game));
    } else if (it.views != null) bits.push(`${esc(fmtCount(it.views))} views`);
  }
  const title = chan
    ? `<button type="button" class="dr-title dr-title-btn" data-dact="chan" data-ref="${ref}">${esc(it.channel)}</button>`
    : `<a class="dr-title" href="${esc(url)}" target="_blank" rel="noopener noreferrer" title="Watch on ${esc(plat)}">${esc(it.title || url)}</a>`;
  const range = it.kind !== "video" ? "" : `<form class="dr-range hidden" data-ref="${ref}" autocomplete="off">
      <label>From <input type="text" name="from" placeholder="1:23:10" aria-label="Clip from (time in the video)"></label>
      <label>To <input type="text" name="to" placeholder="1:23:40" aria-label="Clip to (time in the video)"></label>
      <button type="submit" class="btn small primary">Clip</button><span class="meta">Up to 3 min.</span></form>`;
  return `<div class="dr${chan ? " is-chan" : ""}">${media}<div class="dr-body">${title}<div class="dr-meta">${bits.join(" · ")}</div></div>`
    + `<div class="dr-acts" data-acts="${ref}">${discActs(it, ref)}</div>${range}</div>`;
}

function rowsInto(box, html) {                                            // rows + remember each action cell's markup
  box.innerHTML = html;
  box.querySelectorAll("[data-acts]").forEach(el => { const it = itemOf(el.dataset.acts); if (it) el._h = discActs(it, el.dataset.acts); });
}
function updateActs() {
  document.querySelectorAll("#disc [data-acts]").forEach(el => {
    const it = itemOf(el.dataset.acts);
    if (it) setHTML(el, discActs(it, el.dataset.acts));
  });
}
function wanted() {
  const s = SEARCHABLE.filter(p => DISC.plats.has(p));
  return DISC.plats.size ? s : [...SEARCHABLE];
}
function waitLabel() {
  if (DISC.isLink) return "Opening the link…";
  const n = DISC.lastPlats.map(p => PLAT_NAME[p]);
  return `Searching ${n.length > 1 ? `${n.slice(0, -1).join(", ")} and ${n[n.length - 1]}` : n[0]}…`;
}
function syncPlatBtns() {
  document.querySelectorAll("#disc-plats [data-plat]").forEach(b => b.setAttribute("aria-pressed", String(DISC.plats.has(b.dataset.plat))));
}
function syncClear() { $("#disc-clear").classList.toggle("hidden", !$("#disc-q").value); }

function discRender() {
  const res = $("#disc-res");
  $("#disc").classList.toggle("searched", DISC.shown);
  if (!DISC.shown) { res.innerHTML = ""; $("#disc-status").textContent = ""; return; }
  if (DISC.busy) { res.innerHTML = `<div class="dr-wait"><span class="spin"></span>${esc(waitLabel())}</div>`; return; }
  if (DISC.err) { res.innerHTML = `<div class="dr-empty">${esc(DISC.err)}</div>`; $("#disc-status").textContent = DISC.err; return; }
  const sel = DISC.plats;
  const vis = DISC.items.map((it, i) => [it, i]).filter(([it]) => DISC.isLink || !sel.size || sel.has(it.platform));
  const notes = DISC.isLink ? [] : DISC.notes.filter(n => sel.size ? sel.has(n.platform) : n.platform !== "tiktok");
  if (!DISC.isLink && sel.has("tiktok") && !notes.some(n => n.platform === "tiktok")) notes.push({platform: "tiktok", text: NO_TIKTOK});
  let h = "";
  if (vis.length) {
    h += `<div class="dr-head">${DISC.isLink ? "Your link" : `${vis.length} result${vis.length === 1 ? "" : "s"} for “${esc(DISC.q)}”`}</div>`
      + vis.map(([it, i]) => discRow(it, "s" + i)).join("");
  } else if (!notes.length) {
    h += `<div class="dr-empty">Nothing found for “${esc(DISC.q)}”. Try another word or a streamer's name.</div>`;
  }
  h += notes.map(n => `<div class="dr-note">${esc(n.text)}</div>`).join("");
  rowsInto(res, h);
  $("#disc-status").textContent = vis.length ? `${vis.length} result${vis.length === 1 ? "" : "s"}` : "No results";
  if (DISC.autoRange) {
    const {ref, from, to} = DISC.autoRange;
    DISC.autoRange = null;
    const f = res.querySelector(`.dr-range[data-ref="${ref}"]`);
    if (f) { f.elements.from.value = fmtHMS(from); f.elements.to.value = fmtHMS(to); f.classList.remove("hidden"); }
  }
}

async function discSearch() {
  const q = $("#disc-q").value.trim();
  if (!q) { discClear(); return; }
  const seq = ++DISC.seq;
  const link = isLinkText(q), want = wanted();
  Object.assign(DISC, {q, shown: true, busy: true, err: "", items: [], notes: [], isLink: link});
  if (!link) DISC.lastPlats = want;
  if (!link && !want.length) { DISC.busy = false; discRender(); return; }   // only TikTok picked: nothing to ask
  discRender();
  try {
    const d = await api(`/api/discover?q=${encodeURIComponent(q)}${link ? "" : `&p=${want.join(",")}`}`, {timeoutMs: 60000});
    if (seq !== DISC.seq) return;
    if (d.channel) {                                                      // a channel link: open the channel
      Object.assign(DISC, {shown: false, busy: false});
      discRender();
      openChannel(d.channel);
      return;
    }
    DISC.items = d.results || [];
    DISC.notes = d.notes || [];
    const t = link ? linkTime(q) : null;
    if (t != null && DISC.items[0]?.kind === "video") DISC.autoRange = {ref: "s0", from: t, to: t + 30};
  } catch (err) {
    if (seq !== DISC.seq) return;
    DISC.err = err.message;
  }
  DISC.busy = false;
  discRender();
  const res = $("#disc-res");
  res.classList.remove("fresh"); void res.offsetWidth; res.classList.add("fresh");
}
function discClear() {
  DISC.seq++;
  Object.assign(DISC, {q: "", shown: false, busy: false, err: "", items: [], notes: [], isLink: false, autoRange: null});
  $("#disc-q").value = "";
  syncClear();
  discRender();
}

$("#disc-form").addEventListener("submit", e => { e.preventDefault(); discSearch(); });
$("#disc-q").addEventListener("input", syncClear);
$("#disc-q").addEventListener("keydown", e => {
  if (e.key !== "Escape") return;
  if (e.target.value || DISC.shown) { e.preventDefault(); discClear(); }
  else e.target.blur();
});
$("#disc-q").addEventListener("paste", () => setTimeout(() => { if (isLinkText($("#disc-q").value.trim())) discSearch(); }, 0));
$("#disc-clear").addEventListener("click", () => { discClear(); $("#disc-q").focus(); });
$("#disc-plats").addEventListener("click", e => {
  const b = e.target.closest("[data-plat]");
  if (!b) return;
  const p = b.dataset.plat;
  if (DISC.plats.has(p)) DISC.plats.delete(p); else DISC.plats.add(p);
  syncPlatBtns();
  if (!DISC.shown || DISC.isLink) return;
  if (DISC.busy || !wanted().every(x => DISC.lastPlats.includes(x))) discSearch();   // a site the last search skipped
  else discRender();                                                                  // narrower: filter what we have
});

async function discClip(it, b) {
  b.disabled = true;
  try {
    await api("/api/jobs", {json: {video: it.url || it.video_id, title: it.kind === "channel" ? "" : (it.title || ""), channel: it.channel || ""}});
    toast(it.kind === "video" ? "Clipping started. New clips land in Clips." : "Clipping the live stream. New clips land in Clips.",
      true, {label: "View job", onClick: () => show("bots")});
    await refresh();
  } catch (err) { toast(err.message); b.disabled = false; return; }
  updateActs();
}
function toggleRange(ref) {
  const f = document.querySelector(`#disc .dr-range[data-ref="${ref}"]`);
  if (!f) return;
  const open = f.classList.toggle("hidden") === false;
  if (open) f.elements.from.focus();
}
async function discRange(f) {
  const it = itemOf(f.dataset.ref);
  if (!it) return;
  const from = f.elements.from.value.trim(), to = f.elements.to.value.trim();
  if (!from) { toast("Type where the clip starts, e.g. 1:23:10"); f.elements.from.focus(); return; }
  const b = f.querySelector("button[type=submit]");
  b.disabled = true;
  try {
    const res = await api("/api/jobs/clip", {json: {video: it.url || it.video_id, start: from, end: to, title: it.title || "", channel: it.channel || ""}});
    toast(`Clipping ${fmtHMS(res.start)}–${fmtHMS(res.end)}`, true, {label: "View job", onClick: () => show("bots")});
    f.reset();
    f.classList.add("hidden");
    await refresh();
    updateActs();
  } catch (err) { toast(err.message); }
  b.disabled = false;
}
async function discFollow(it, b) {
  b.disabled = true;
  try {
    const c = await api("/api/channels", {json: {query: it.channel_id}});
    toast(`Following ${c.name}`, true);
    await refresh();
  } catch (err) { toast(err.message); b.disabled = false; }
}

$("#disc").addEventListener("click", e => {
  const b = e.target.closest("[data-dact]");
  if (!b) return;
  const it = itemOf(b.dataset.ref);
  if (!it) return;
  const act = b.dataset.dact;
  if (act === "chan") {
    if (it.channel_id) openChannel({id: it.channel_id, name: it.channel, avatar: it.avatar, followers: it.followers,
                                   url: it.kind === "channel" ? it.url : ""});
  } else if (act === "range") toggleRange(b.dataset.ref);
  else if (act === "clip") discClip(it, b);
  else if (act === "follow") discFollow(it, b);
});
$("#disc").addEventListener("submit", e => {
  const f = e.target.closest(".dr-range");
  if (!f) return;
  e.preventDefault();
  discRange(f);
});
$("#disc").addEventListener("error", e => { if (e.target.tagName === "IMG") e.target.remove(); }, true);

/* one channel (from the list on the left, or a channel name in the results) */
async function openChannel(ch) {
  if (!ch?.id) return;
  const known = (S?.channels || []).find(c => c.id === ch.id);
  DISC.chan = {...ch, ...(known || {}), platform: platOf(ch.id)};
  DISC.chan.url = DISC.chan.url || chanUrl(ch.id);
  const f = S?.feed || {};
  const mine = [...(f.live || []).map(i => feedItem(i, "live")),
                ...(f.recent || []).map(i => feedItem(i, "video"))].filter(i => i.channel_id === ch.id);
  Object.assign(DISC, {chanItems: mine.length ? mine : null, chanBusy: true, chanErr: ""});
  const seq = ++DISC.chanSeq;
  $("#disc").classList.add("chan-open");
  $("#cv").innerHTML = "";
  renderChanView(true);
  renderChanSide();
  window.scrollTo({top: 0, behavior: "instant"});
  try {
    const d = await api(`/api/channel/videos?id=${encodeURIComponent(ch.id)}`, {timeoutMs: 60000});
    if (seq !== DISC.chanSeq) return;
    const vrows = [...(d.live || []).map(i => feedItem(i, "live")),
                   ...(d.recent || []).map(i => feedItem(i, "video"))];
    const crows = (d.clips || []).map(i => feedItem({...i, is_clip: true}, "video"));
    DISC.chanItems = ch.open_clips ? [...crows, ...vrows] : [...vrows, ...crows];
  } catch (err) {
    if (seq !== DISC.chanSeq) return;
    DISC.chanErr = err.message;
  }
  DISC.chanBusy = false;
  renderChanView(true);
}
function closeChannel() {
  if (!DISC.chan) return;
  DISC.chanSeq++;
  Object.assign(DISC, {chan: null, chanItems: null, chanBusy: false, chanErr: ""});
  $("#disc").classList.remove("chan-open");
  $("#cv").innerHTML = "";
  renderChanSide();
}
function renderChanView(rows = false) {
  const ch = DISC.chan;
  if (!ch) return;
  const known = (S?.channels || []).find(c => c.id === ch.id);
  const name = known?.name || ch.name || ch.id, avatar = known?.avatar || ch.avatar;
  const followers = known?.followers ?? ch.followers;
  const liveNow = (S?.feed?.live || []).some(i => i.channel_id === ch.id) || (DISC.chanItems || []).some(i => i.kind === "live");
  const plat = PLAT_NAME[ch.platform] || "";
  const meta = [esc(plat), followers != null ? `${esc(fmtCount(followers))} followers` : "", liveNow ? `<span class="dr-live">Live now</span>` : "",
                `<a href="${esc(ch.url)}" target="_blank" rel="noopener noreferrer">Open on ${esc(plat)} ↗</a>`].filter(Boolean).join(" · ");
  const tools = known
    ? `<label class="toggle"><span>Live alert</span><input type="checkbox" data-cvk="notify"${known.notify ? " checked" : ""}><span class="sw"></span></label>
       <label class="toggle"><span>Auto-clip when live</span><input type="checkbox" data-cvk="auto_clip"${known.auto_clip ? " checked" : ""}><span class="sw"></span></label>
       <button type="button" class="btn small danger" id="cv-unfollow">Unfollow</button>`
    : `<button type="button" class="btn small primary" id="cv-follow">Follow</button>`;
  if (!$("#cv-top")) $("#cv").innerHTML = `<div id="cv-top"></div><div class="disc-res" id="cv-res"></div>`;
  setHTML("#cv-top", `<button type="button" class="cv-back" id="cv-back"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M15 6l-6 6 6 6"/></svg>Discover</button>
    <div class="cv-head"><div class="cv-av${liveNow ? " is-live" : ""}">${discImg(avatar) || letterOf(name)}</div>
      <div class="cv-id"><h2 class="cv-name">${esc(name)}</h2><div class="cv-meta">${meta}</div></div>
      <div class="cv-tools">${tools}</div></div>`);
  if (!rows) return;
  const items = DISC.chanItems;
  let h;
  if (!items) h = DISC.chanErr ? `<div class="dr-empty">${esc(DISC.chanErr)}</div>` : `<div class="dr-wait"><span class="spin"></span>Loading videos…</div>`;
  else if (!items.length) h = DISC.chanBusy ? `<div class="dr-wait"><span class="spin"></span>Loading videos…</div>`
    : `<div class="dr-empty">${esc(DISC.chanErr || "No videos yet.")}</div>`;
  else {
    const indexed = items.map((it, i) => [it, "c" + i]);
    const vids = indexed.filter(([it]) => !it.is_clip);
    const clips = indexed.filter(([it]) => it.is_clip);
    const clipsSec = clips.length ? `<div class="dr-head">${DISC.chanBusy && !vids.length ? `<span class="spin"></span>` : ""}Popular clips</div>`
      + clips.map(([it, ref]) => discRow(it, ref)).join("") : "";
    const vidsSec = vids.length ? `<div class="dr-head">${DISC.chanBusy ? `<span class="spin"></span>` : ""}Videos</div>`
      + vids.map(([it, ref]) => discRow(it, ref)).join("") : "";
    h = ch.open_clips ? (clipsSec + vidsSec) : (vidsSec + clipsSec);
  }
  rowsInto($("#cv-res"), h);
}
$("#cv").addEventListener("change", async e => {
  const t = e.target, k = t.dataset.cvk;
  if (!k || !DISC.chan) return;
  try {
    await api(`/api/channels/${encodeURIComponent(DISC.chan.id)}`, {method: "PATCH", json: {[k]: t.checked}});
    if (k === "auto_clip" && t.checked) toast("Auto-clip on", true);
  } catch (err) {
    t.checked = !t.checked;
    toast(err.message);
  }
  refresh();
});
$("#cv").addEventListener("click", async e => {
  if (e.target.closest("#cv-back")) { closeChannel(); return; }
  const fol = e.target.closest("#cv-follow"), un = e.target.closest("#cv-unfollow");
  if (!DISC.chan || (!fol && !un)) return;
  const ch = DISC.chan, name = (S?.channels || []).find(c => c.id === ch.id)?.name || ch.name || ch.id;
  if (un) {
    const ok = await askConfirm({title: `Unfollow ${name}?`, body: "Flickcut will stop checking this channel for new live streams and VODs.",
                                 confirmLabel: "Unfollow", cancelLabel: "Keep following", danger: true});
    if (!ok) return;
  }
  const b = fol || un;
  b.disabled = true;
  try {
    if (fol) { const c = await api("/api/channels", {json: {query: ch.id}}); toast(`Following ${c.name}`, true); }
    else { await api(`/api/channels/${encodeURIComponent(ch.id)}`, {method: "DELETE"}); toast(`Unfollowed ${name}`, true); }
    await refresh();
  } catch (err) { toast(err.message); b.disabled = false; }
});

/* the channel list on the left: live first; drag its edge to resize, fold it to pictures only */
function renderChanSide() {
  const chs = S?.channels || [], feedLive = S?.feed?.live || [];
  const live = new Map();
  for (const i of feedLive) { const o = live.get(i.channel_id); if (!o || (i.viewers || 0) > (o.viewers || 0)) live.set(i.channel_id, i); }
  const rows = chs.map(c => ({c, l: live.get(c.id)}))
    .sort((a, b) => (!!b.l - !!a.l) || ((b.l?.viewers || 0) - (a.l?.viewers || 0)) || String(a.c.name).localeCompare(String(b.c.name)));
  setHTML("#cs-list", rows.length ? rows.map(({c, l}) => {
    const on = DISC.chan?.id === c.id;
    return `<button type="button" class="cs-row${l ? " is-live" : ""}${on ? " on" : ""}" data-cs="${esc(c.id)}" title="${esc(c.name)}${l ? " · live now" : ""}"${on ? ' aria-current="true"' : ""}>`
      + `<span class="cs-av">${discImg(c.avatar) || letterOf(c.name)}</span><span class="cs-name">${esc(c.name)}</span>`
      + `${l ? `<span class="cs-live">${l.viewers != null ? esc(fmtCount(l.viewers)) : "Live"}</span>` : ""}</button>`;
  }).join("") : (S ? `<p class="cs-empty">Follow channels to see here when they go live.</p>` : ""));
  $("#b-live").textContent = feedLive.length;
  $("#b-live").classList.toggle("hidden", !feedLive.length);
}
function renderStreams() {
  renderChanSide();
  const fl = new Set((S?.channels || []).map(c => c.id));
  for (const it of DISC.items) it.followed = !!it.channel_id && fl.has(it.channel_id);
  if (DISC.chan) renderChanView(false);
  updateActs();
}
async function checkChannelsNow(btn) {
  if (btn) btn.disabled = true;
  try {
    await api("/api/refresh", {method: "POST"});
    toast("Checking your channels…", true);
    setTimeout(refresh, 3500);
  } catch (err) { toast(err.message); }
  if (btn) setTimeout(() => { btn.disabled = false; }, 1200);
}
$("#cs-list").addEventListener("click", e => {
  const r = e.target.closest("[data-cs]");
  const c = r && (S?.channels || []).find(x => x.id === r.dataset.cs);
  if (c) openChannel({id: c.id, name: c.name, avatar: c.avatar, url: c.url, followers: c.followers});
});
$("#cs-list").addEventListener("error", e => { if (e.target.tagName === "IMG") e.target.remove(); }, true);
$("#cs-refresh").addEventListener("click", e => checkChannelsNow(e.currentTarget));
function csFormOpen(open) {
  $("#cs-form").classList.toggle("hidden", !open);
  $("#cs-add").setAttribute("aria-expanded", String(open));
  if (open) $("#cs-q").focus();
}
$("#cs-add").addEventListener("click", () => {
  if (CS.folded) { CS.folded = false; csApply(); csSave(); }
  csFormOpen($("#cs-form").classList.contains("hidden"));
});
$("#cs-q").addEventListener("keydown", e => { if (e.key === "Escape") { csFormOpen(false); $("#cs-add").focus(); } });
$("#cs-form").addEventListener("submit", async e => {
  e.preventDefault();
  const q = $("#cs-q").value.trim();
  if (!q) { $("#cs-q").focus(); return; }
  const b = $("#cs-follow");
  b.disabled = true; b.innerHTML = `<span class="spin"></span> Adding…`;
  try {
    const c = await api("/api/channels", {json: {query: q}});
    $("#cs-q").value = "";
    csFormOpen(false);
    toast(`Following ${c.name}`, true);
    await refresh();
  } catch (err) { toast(err.message); }
  b.disabled = false; b.textContent = "Follow";
});

const CS = {w: 248, min: 200, max: 420, fold: 68, snap: 150, folded: false};
function csApply() {
  const side = $("#chan-side"), t = $("#cs-toggle"), g = $("#cs-grip");
  side.style.setProperty("--cs-w", `${CS.w}px`);
  side.classList.toggle("collapsed", CS.folded);
  t.setAttribute("aria-expanded", String(!CS.folded));
  t.title = CS.folded ? "Widen the list" : "Narrow the list";
  t.setAttribute("aria-label", CS.folded ? "Widen the channel list" : "Narrow the channel list");
  g.setAttribute("aria-valuemin", String(CS.fold));
  g.setAttribute("aria-valuemax", String(CS.max));
  g.setAttribute("aria-valuenow", String(CS.folded ? CS.fold : CS.w));
}
function csSave() {
  try { localStorage.setItem("fc-chan-list", JSON.stringify({w: CS.w, folded: CS.folded})); } catch {}
}
try {
  const saved = JSON.parse(localStorage.getItem("fc-chan-list") || "{}");
  if (Number(saved.w)) CS.w = Math.min(CS.max, Math.max(CS.min, Math.round(Number(saved.w))));
  CS.folded = saved.folded === true;
} catch {}
csApply();
$("#cs-toggle").addEventListener("click", () => { CS.folded = !CS.folded; csApply(); csSave(); });
(() => {
  const g = $("#cs-grip");
  let x0 = 0, w0 = 0, moved = false;
  g.addEventListener("pointerdown", e => {
    if (e.button !== 0) return;
    e.preventDefault();
    g.setPointerCapture(e.pointerId);
    x0 = e.clientX; w0 = CS.folded ? CS.fold : CS.w; moved = false;
    document.body.classList.add("cs-drag");
  });
  g.addEventListener("pointermove", e => {
    if (!g.hasPointerCapture(e.pointerId)) return;
    const w = w0 + e.clientX - x0;
    moved = true;
    if (w < CS.snap) CS.folded = true;
    else { CS.folded = false; CS.w = Math.min(CS.max, Math.max(CS.min, Math.round(w))); }
    csApply();
  });
  const end = e => {
    if (!g.hasPointerCapture(e.pointerId)) return;
    g.releasePointerCapture(e.pointerId);
    document.body.classList.remove("cs-drag");
    if (moved) csSave();
  };
  g.addEventListener("pointerup", end);
  g.addEventListener("pointercancel", end);
  g.addEventListener("dblclick", () => { CS.folded = false; CS.w = 248; csApply(); csSave(); });
  g.addEventListener("keydown", e => {
    const step = e.shiftKey ? 48 : 16;
    if (e.key === "ArrowLeft") { if (CS.w - step < CS.min) CS.folded = true; else CS.w -= step; }
    else if (e.key === "ArrowRight") { if (CS.folded) CS.folded = false; else CS.w = Math.min(CS.max, CS.w + step); }
    else if (e.key === "Home") CS.folded = true;
    else if (e.key === "End") { CS.folded = false; CS.w = CS.max; }
    else if (e.key === "Enter") CS.folded = !CS.folded;
    else return;
    e.preventDefault();
    csApply();
    csSave();
  });
})();


const JOB_STAGES = [["download", "Download"], ["listen", "Listen"], ["look", "Look closer"], ["clips", "Make clips"]];
function jobProgressHtml(p) {
  const stages = p.local ? JOB_STAGES.slice(1) : JOB_STAGES;
  const cur = stages.findIndex(s => s[0] === p.stage);
  const pct = Math.max(2, Math.min(100, Number(p.pct) || 0));
  return `<div class="jprog" role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${Math.round(pct)}">
    <div class="jprog-bar"><div class="jprog-fill" style="width:${pct.toFixed(1)}%"></div></div>
    <div class="jprog-steps">${stages.map((s, k) =>
      `<span class="${k < cur ? "done" : k === cur ? "on" : ""}">${esc(s[1])}</span>`).join("")}
      <span class="jprog-pct tnum">${Math.round(pct)}%</span></div></div>`;
}
/* The Jobs list is updated in place: rebuilding every card each poll re-made the thumbnail and reset the open
   log to "Loading…", so the whole page jumped while the bar moved. A card is rebuilt only when what it shows
   changes (status, title, buttons); the bar, counts, time and activity line are just updated. */
function jobSig(j) {
  return JSON.stringify([j.status, j.title, j.video_id, j.channel, j.thumb, j.source_type, j.auto, j.live, !!j.progress,
    !!j.progress?.local, j.source_ref, j.clip_start, j.clip_end]);
}
function updateJobCard(card, j) {
  const c = j.counts || {}, found = Object.values(c).reduce((a, b) => a + b, 0);
  const setT = (el, v) => { if (el && el.textContent !== String(v)) el.textContent = v; };
  setT(card.querySelector("[data-jago]"), ago(j.started));
  setT(card.querySelector('[data-jst="found"]'), found);
  setT(card.querySelector('[data-jst="rendering"]'), (c.queued || 0) + (c.processing || 0));
  setT(card.querySelector('[data-jst="ready"]'), c.review || 0);
  const act = card.querySelector(".activity"), at = plainText(j.activity);
  setT(act, at || "Starting…");
  if (act && act.title !== at) act.title = at;
  const p = j.progress, bar = card.querySelector(".jprog");
  if (p && bar) {
    const stages = p.local ? JOB_STAGES.slice(1) : JOB_STAGES;
    const cur = stages.findIndex(s => s[0] === p.stage);
    const pct = Math.max(2, Math.min(100, Number(p.pct) || 0));
    bar.setAttribute("aria-valuenow", String(Math.round(pct)));
    const fill = bar.querySelector(".jprog-fill"), w = `${pct.toFixed(1)}%`;
    if (fill.style.width !== w) fill.style.width = w;
    setT(bar.querySelector(".jprog-pct"), `${Math.round(pct)}%`);
    bar.querySelectorAll(".jprog-steps > span:not(.jprog-pct)").forEach((el, k) => {
      const cls = k < cur ? "done" : k === cur ? "on" : "";
      if (el.className !== cls) el.className = cls;
    });
  }
}
function jobCardHtml(j) {
    const c = j.counts, found = Object.values(c).reduce((a, b) => a + b, 0);
    const label = {running: "Running", finished: "Completed", stopped: "Stopped", error: "Error"}[j.status] || j.status;
    const srcLabel = {youtube: "YouTube", twitch: "Twitch", kick: "Kick", tiktok: "TikTok", x: "X", local: "Local File", url: "Stream"}[j.source_type || "youtube"] || "Video";
    const thumbHtml = j.thumb
      ? `<div class="thumb"><img class="thumb-img" src="${esc(j.thumb)}" alt="" loading="lazy" referrerpolicy="no-referrer"></div>`
      : `<div class="thumb placeholder">${esc(srcLabel)}</div>`;
    return `<div class="card"><div class="job">
      ${thumbHtml}
      <div style="min-width:0">
        <div class="row">
          <span class="status ${esc(j.status)}">${j.status === "running" ? '<span class="pulse"></span> ' : ""}${esc(label)}</span>
          ${j.thumb ? `<span class="src-tag">${esc(srcLabel)}</span>` : ""}
          ${j.auto ? '<span class="meta">Auto-live</span>' : ""}
          <span class="meta tnum" data-jago>${ago(j.started)}</span>
        </div>
        <div class="stitle" style="margin-top:5px">${esc(plainText(j.title) || j.video_id)}</div>
        ${j.source_type === "local" ? "" : `<div class="meta">${esc(j.channel || "")}</div>`}
        ${j.status !== "running" ? "" : `<div class="stats" style="margin-top:8px">
          <div class="stat"><b data-jst="found">${found}</b><span class="meta">moments</span></div>
          <div class="stat"><b data-jst="rendering">${(c.queued || 0) + (c.processing || 0)}</b><span class="meta">rendering</span></div>
          <div class="stat"><b data-jst="ready">${c.review || 0}</b><span class="meta">ready clips</span></div>
        </div>`}
        ${j.progress ? jobProgressHtml(j.progress) : ""}
        <div class="activity" title="${esc(plainText(j.activity))}">${esc(plainText(j.activity) || "Starting…")}</div>
      </div>
      <div style="display:flex;flex-direction:column;gap:6px">
        ${j.status === "running"
          ? (j.live ? `<div class="row" style="gap:6px;flex-wrap:nowrap">
               <button type="button" class="btn small primary" data-clipnow="${esc(j.video_id)}" data-secs="30" title="Clip the last 30 seconds">Clip 30s</button>
               <button type="button" class="btn small primary" data-clipnow="${esc(j.video_id)}" data-secs="60" title="Clip the last 60 seconds">Clip 60s</button></div>` : "")
            + `<button type="button" class="btn small danger" data-stop="${esc(j.video_id)}">Stop</button>`
          : `${j.source_type === "local" ? "" : `<button type="button" class="btn small" data-start="${esc(j.source_ref || j.video_id)}" data-title="${esc(j.title)}" data-channel="${esc(j.channel)}" data-clip-start="${j.clip_start != null ? esc(j.clip_start) : ""}" data-clip-end="${j.clip_end != null ? esc(j.clip_end) : ""}">Run again</button>`}
             ${j.clip_start == null ? `<button type="button" class="btn small" data-start-over="${esc(j.video_id)}" title="Forget what was found and look at the whole video again">Start over</button>` : ""}
             <button type="button" class="btn small" data-remove="${esc(j.video_id)}">Remove</button>`}
        <button type="button" class="btn small" data-log="${esc(j.video_id)}">Log</button>
      </div></div>
      <pre class="log hidden" data-vid="${esc(j.video_id)}">Loading…</pre></div>`;
}
function renderJobs() {
  const n = S.jobs.filter(j => j.status === "running").length;
  $("#b-bots").textContent = n;
  $("#b-bots").classList.toggle("hidden", !n);
  const host = $("#jobs");
  if (!S.jobs.length) {
    setHTML("#jobs", `<div class="empty">No jobs yet.</div>`);
    return;
  }
  [...host.children].forEach(el => { if (!el.matches(".card[data-job]")) el.remove(); });
  const keep = new Set();
  S.jobs.forEach((j, idx) => {
    keep.add(j.video_id);
    const sig = jobSig(j);
    let card = [...host.children].find(el => el.dataset.job === j.video_id);
    if (!card || card.dataset.sig !== sig) {
      const tmp = document.createElement("div");
      tmp.innerHTML = jobCardHtml(j);
      const fresh = tmp.firstElementChild;
      fresh.dataset.job = j.video_id; fresh.dataset.sig = sig;
      const oldPre = card?.querySelector("pre.log"), pre = fresh.querySelector("pre.log");
      if (oldPre && pre) {                 // keep the open log and its text, no "Loading…" flash
        pre.textContent = oldPre.textContent;
        pre.classList.toggle("hidden", oldPre.classList.contains("hidden"));
      }
      if (card) card.replaceWith(fresh); else host.appendChild(fresh);
      card = fresh;
    }
    if (host.children[idx] !== card) host.insertBefore(card, host.children[idx] || null);
    updateJobCard(card, j);
  });
  [...host.children].forEach(el => { if (!keep.has(el.dataset.job)) el.remove(); });
  if (!document.querySelector('section[data-view="bots"]').classList.contains("hidden")) {
    host.querySelectorAll("pre.log:not(.hidden)").forEach(p => loadLog(p.dataset.vid));
  }
}

async function loadLog(vid) {
  const p = document.querySelector(`pre.log[data-vid="${CSS.escape(vid)}"]`);
  if (!p) return;
  try {
    const d = await api(`/api/jobs/${encodeURIComponent(vid)}/log`);
    const txt = d.lines.join("\n") || "(empty)";
    if (p.textContent === txt) return;
    const atEnd = p.textContent === "Loading…" || p.scrollHeight - p.scrollTop - p.clientHeight < 24;
    p.textContent = txt;
    if (atEnd) p.scrollTop = p.scrollHeight;
  } catch {}
}

$("#jobs").addEventListener("click", async e => {
  const b = e.target.closest("button");
  if (!b) return;
  if (b.dataset.stop) {
    const ok = await askConfirm({
      title: "Stop clipping job?",
      body: "The active scan will stop immediately. Any clips already generated will remain in Ready Clips.",
      confirmLabel: "Stop Job",
      cancelLabel: "Keep Running",
      danger: true,
    });
    if (!ok) return;
    b.disabled = true;
    try {
      await api(`/api/jobs/${encodeURIComponent(b.dataset.stop)}/stop`, {method: "POST"});
      toast("Job stopped", true);
      refresh();
    } catch (err) { toast(err.message); b.disabled = false; }
  }
  if (b.dataset.startOver) {
    const ok = await askConfirm({
      title: "Start over?",
      body: "Flickcut forgets what it found in this video and looks at the whole thing again from the beginning. Clips you already have stay in Clips, and the new run picks other moments. Clips that failed or weren't finished are cleared.",
      confirmLabel: "Start over",
      cancelLabel: "Cancel",
    });
    if (!ok) return;
    b.disabled = true;
    try {
      await api(`/api/jobs/${encodeURIComponent(b.dataset.startOver)}/start-over`, {method: "POST"});
      toast("Started over", true);
      refresh();
    } catch (err) { toast(err.message); b.disabled = false; }
  }
  if (b.dataset.remove) {
    b.disabled = true;
    try {
      await api(`/api/jobs/${encodeURIComponent(b.dataset.remove)}`, {method: "DELETE"});
      refresh();
    } catch (err) { toast(err.message); b.disabled = false; }
  }
  if (b.dataset.log) {
    const p = document.querySelector(`pre.log[data-vid="${CSS.escape(b.dataset.log)}"]`);
    if (p) {
      p.classList.toggle("hidden");
      if (!p.classList.contains("hidden")) loadLog(b.dataset.log);
    }
  }
});

function reviewMetaHtml(i) {
  const qual = esc(i.output_quality || "1080p60");
  const origLink = i.source_type !== "local" && i.source_url
    ? `<a href="${esc(i.source_url)}" target="_blank" rel="noopener noreferrer">Open the source video</a>` : "";
  const extra = [i.watermark ? "Free watermark" : "", origLink].filter(Boolean).join("<br>");
  return `<span class="tnum" title="${qual} · ${esc(String(i.size_mb))} MB">${[chanName(i.channel), ago(i.created)].filter(Boolean).map(esc).join(" · ")}</span>${extra ? "<br>" + extra : ""}`;
}
function whyHtml(i) {
  return (i.why || []).map(w => `<span class="why-chip">${esc(w.text)}</span>`).join("");
}
function botHms(sec) {
  sec = Math.max(0, Math.floor(Number(sec) || 0));
  const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = sec % 60;
  return h > 0 ? `${h}:${String(m).padStart(2,"0")}:${String(s).padStart(2,"0")}` : `${m}:${String(s).padStart(2,"0")}`;
}

let reviewFilter = "all", reviewSort = "newest", reviewChan = "";
const selectedClips = new Set();
let visibleReviewNames = [];

function updateBulkBar(totalCount) {
  $("#rbulk").classList.toggle("hidden", totalCount < 1);
  const n = selectedClips.size;
  $("#r-sel-cnt").textContent = n ? `${n} clip${n === 1 ? "" : "s"} selected` : "";
  $("#r-sel-clear").classList.toggle("hidden", n === 0);
  $("#r-bulk-dl").disabled = n === 0;
  $("#r-bulk-rej").disabled = n === 0;
  $("#r-bulk-merge").disabled = n < 2;
  $("#r-bulk-apply").disabled = n === 0;
  $("#r-sel-all").textContent = (visibleReviewNames.length && visibleReviewNames.every(k => selectedClips.has(k))) ? "Clear selection" : "Select all";
}

function copyText(text, btn, msg = "Copied title & hashtags to clipboard") {
  const done = () => {
    if (msg) toast(msg, true);
    if (btn) { const old = btn.textContent; btn.textContent = "Copied"; setTimeout(() => { btn.textContent = old; }, 1600); }
  };
  const fallback = () => {
    const ta = document.createElement("textarea"); ta.value = text; document.body.appendChild(ta); ta.select();
    try { if (document.execCommand("copy")) done(); } catch {} finally { ta.remove(); }
  };
  if (navigator.clipboard?.writeText) {
    navigator.clipboard.writeText(text).then(done).catch(fallback);
  } else {
    fallback();
  }
}

function renderReview() {
  const allItems = S.review;
  const allNames = new Set(allItems.map(i => i.name));
  for (const k of [...selectedClips]) { if (!allNames.has(k)) selectedClips.delete(k); }
  $("#b-review").textContent = allItems.length;
  $("#b-review").classList.toggle("hidden", !allItems.length);

  $("#rbar").classList.toggle("hidden", allItems.length < 2);
  const chans = [...new Set(allItems.map(i => chanName(i.channel)).filter(Boolean))].sort((a, b) => a.localeCompare(b));
  if (reviewChan && !chans.includes(reviewChan)) reviewChan = "";
  const chanSel = $("#r-chan");
  const chanHtml = `<option value="">All streamers</option>` + chans.map(c => `<option value="${esc(c)}">${esc(c)}</option>`).join("");
  if (chanSel._h !== chanHtml) { chanSel.innerHTML = chanHtml; chanSel._h = chanHtml; }
  chanSel.value = reviewChan;
  chanSel.classList.toggle("hidden", chans.length < 2);
  let items = allItems.filter(i => {
    const isEd = !!(i.edited_at || i.zoom_count > 0 || (i.sfx_names && i.sfx_names.length) || i.text_count > 0 || i.speed_count > 0);
    if (reviewChan && (i.channel || "") !== reviewChan) return false;
    if (reviewFilter === "edited") return isEd;
    if (reviewFilter === "clean") return !isEd;
    return true;
  });
  if (reviewSort === "score") items = items.slice().sort((a, b) => (Number(b.best ?? b.score) || 0) - (Number(a.best ?? a.score) || 0));
  visibleReviewNames = items.map(i => i.name);
  $("#r-count").textContent = (items.length === allItems.length ? `${items.length} clip${items.length === 1 ? "" : "s"}` : `${items.length} of ${allItems.length}`);
  updateBulkBar(allItems.length);
  queueMicrotask(syncReviewFocus);

  const grid = $("#rgrid"), names = new Set(visibleReviewNames);
  grid.querySelectorAll(".rcard").forEach(c => { if (!names.has(c.dataset.name)) c.remove(); });
  if (!items.length) {
    const busy = (S?.jobs || []).filter(j => j.status === "running").length;
    const msg = allItems.length ? "No clips match this filter."
      : busy ? `${busy} job${busy === 1 ? " is" : "s are"} making clips. They show up here as soon as each one is ready.`
      : "No clips yet. Search for a stream or paste a link on Streams, or upload a recording.";
    const cta = allItems.length ? "" : busy ? `<br><br><button type="button" class="btn small" data-nav="bots">See progress</button>`
      : `<br><br><button type="button" class="btn small primary" data-nav="home">Make clips</button>`;
    if (!grid.querySelector(".empty") || grid.querySelector(".empty").dataset.msg !== msg)
      grid.innerHTML = `<div class="empty" style="grid-column:1/-1" data-msg="${esc(msg)}">${esc(msg)}${cta}</div>`;
  } else {
    grid.querySelector(".empty")?.remove();
  }

  const ordered = [];
  items.forEach(i => {
    const ver = String(Math.round((i.edited_at || i.created || 0) * 1000));
    const safeName = encodeURIComponent(i.name);
    let c = grid.querySelector(`.rcard[data-name="${CSS.escape(i.name)}"]`);
    const ttlText = fmtExpiry(i.expires_at);
    const isSoon = i.expires_at && (i.expires_at - Date.now() / 1000) < 14400;
    const durSec = (i.start != null && i.end != null) ? Math.max(1, Math.round(i.end - i.start)) : 30;
    const mm = Math.floor(durSec / 60), ss = String(durSec % 60).padStart(2, "0");
    if (!c) {
      c = document.createElement("div");
      c.className = "rcard";
      c.dataset.name = i.name;
      c.dataset.ver = ver;
      c.innerHTML = `<div class="r-sel-row">
          <label class="r-sel-lbl"><input type="checkbox" class="r-sel"> Select</label>
          <div class="row" style="gap:5px">
            <span class="dark-pill r-dur">${mm}:${ss}</span>
            <span class="ttl-badge ${isSoon ? "soon" : ""}" data-ttl>${esc(ttlText)}</span>
          </div>
        </div>
        <video src="/api/review/${safeName}/video?v=${ver}" poster="/api/review/${safeName}/poster?v=${ver}" controls preload="none"></video>
        <div class="r-why" title="Why this moment was picked">${whyHtml(i)}</div>
        <div class="meta r-meta">${reviewMetaHtml(i)}</div>
        <div><label>Title</label><input type="text" class="r-title" aria-label="Title" maxlength="100" value="${esc(i.title)}"></div>
        <details><summary>Description</summary><div style="display:grid;gap:8px;margin-top:8px">
          <textarea class="r-desc" rows="5">${esc(i.description)}</textarea></div></details>
        <div class="row">
          <a class="btn small primary r-dl" href="/api/review/${safeName}/download" download style="flex:1" title="Download (D)">Download</a>
          <button type="button" class="btn small r-edit" style="flex:1" title="Edit in Live Studio (E)">Edit in Live Studio</button>
          <details class="r-more">
            <summary class="btn small" aria-label="More actions" title="More actions">More</summary>
            <div class="r-more-menu" role="menu">
              <button type="button" role="menuitem" class="r-copy">Copy title and hashtags<kbd>C</kbd></button>
              <button type="button" role="menuitem" class="r-widen">Add 8 s before and after<kbd>W</kbd></button>
              <button type="button" role="menuitem" class="r-folder">Show in folder</button>
              <button type="button" role="menuitem" class="r-no danger-txt">Delete<kbd>X</kbd></button>
            </div>
          </details>
        </div>`;
    } else {
      if (c.dataset.ver !== ver) {
        c.dataset.ver = ver;
        const v = c.querySelector("video");
        if (v) { v.poster = `/api/review/${safeName}/poster?v=${ver}`; v.src = `/api/review/${safeName}/video?v=${ver}`; v.load(); }
        const rt = c.querySelector(".r-title");
        if (rt && document.activeElement !== rt) rt.value = i.title || "";
        const rm = c.querySelector(".r-meta");
        if (rm) rm.innerHTML = reviewMetaHtml(i);
        const rd = c.querySelector(".r-dur");
        if (rd) rd.textContent = `${mm}:${ss}`;
      }
      const ttlEl = c.querySelector("[data-ttl]");
      if (ttlEl) {
        ttlEl.textContent = ttlText;
        ttlEl.className = "ttl-badge" + (isSoon ? " soon" : "");
      }
    }
    const isSel = selectedClips.has(i.name);
    c.classList.toggle("selected", isSel);
    c.classList.toggle("kfocus", i.name === reviewFocus);
    const cb = c.querySelector(".r-sel");
    if (cb) cb.checked = isSel;
    ordered.push(c);
  });
  ordered.forEach((c, idx) => {
    if (grid.children[idx] !== c) grid.insertBefore(c, grid.children[idx] || null);
  });

  renderStudioRail();
}

$("#r-filters").addEventListener("click", e => {
  const b = e.target.closest("[data-rfilt]");
  if (!b) return;
  reviewFilter = b.dataset.rfilt;
  $("#r-filters").querySelectorAll("[data-rfilt]").forEach(x => x.classList.toggle("on", x === b));
  if (S) renderReview();
});
$("#r-sort").addEventListener("change", e => { reviewSort = e.target.value; if (S) renderReview(); });
$("#r-chan").addEventListener("change", e => { reviewChan = e.target.value; if (S) renderReview(); });
$("#r-sel-all").onclick = () => {
  const allPicked = visibleReviewNames.length && visibleReviewNames.every(k => selectedClips.has(k));
  if (allPicked) visibleReviewNames.forEach(k => selectedClips.delete(k));
  else visibleReviewNames.forEach(k => selectedClips.add(k));
  if (S) renderReview();
};
$("#r-sel-clear").onclick = () => { selectedClips.clear(); if (S) renderReview(); };
function revealSavedDownload(filename) {
  api("/api/review/reveal-download", {json: {filename}}).catch(err => toast(err.message));
}
async function saveClipToDownloads(name, {title = "", btn = null} = {}) {
  if (!name || btn?.dataset.dlBusy === "1") return;
  if (btn) btn.dataset.dlBusy = "1";
  try {
    const res = await api(`/api/review/${encodeURIComponent(name)}/save-download`, {json: title ? {title} : {}});
    toast(`Saved ${res.filename} to Downloads`, true, {label: "Show", onClick: () => revealSavedDownload(res.filename)});
  } catch (err) {
    toast(err.message);
  } finally {
    if (btn) delete btn.dataset.dlBusy;
  }
}

$("#r-bulk-dl").onclick = async () => {
  const names = [...selectedClips];
  if (!names.length) return;
  const btn = $("#r-bulk-dl");
  btn.disabled = true;
  btn.innerHTML = `<span class="spin"></span> Zipping…`;
  try {
    const res = await api("/api/review/bulk-save-download", {json: {names}});
    toast(`Saved ${res.filename} to Downloads`, true, {label: "Show", onClick: () => revealSavedDownload(res.filename)});
  } catch (err) { toast(err.message); }
  btn.textContent = "Download ZIP";
  updateBulkBar(S ? S.review.length : 0);
};
$("#r-bulk-rej").onclick = async () => {
  const names = [...selectedClips];
  if (!names.length) return;
  const ok = await askConfirm({
    title: `Delete ${names.length} clip${names.length === 1 ? "" : "s"}?`,
    body: "This permanently removes the selected Shorts and their edit bundles from disk.",
    confirmLabel: "Delete Permanently",
    cancelLabel: "Cancel",
    danger: true,
  });
  if (!ok) return;
  const btn = $("#r-bulk-rej");
  btn.disabled = true;
  try {
    const res = await api("/api/review/bulk-reject", {json: {names}});
    (res.removed || []).forEach(n => selectedClips.delete(n));
    toast(`Deleted ${(res.removed || []).length} clip${(res.removed || []).length === 1 ? "" : "s"}`, true);
    refresh();
  } catch (err) { toast(err.message); }
  updateBulkBar(S ? S.review.length : 0);
};
/* Merge: join the selected clips (in the order they were picked) into one new clip, with a transition per change */
const MERGE_TR = [["auto", "Auto (mixed)"], ["cut", "Cut"], ["flash", "Flash"], ["whip", "Whip"], ["zoom", "Zoom"],
  ["pixel", "Pixelate"], ["fade", "Fade to black"]];
const MERGE_AUTO = ["flash", "whip", "zoom", "pixel"];
let mergeOrder = [], mergeJoins = [], mergeBusy = false, mergeLabels = {};
const mergeRanking = () => $("#merge-layout").value === "ranking";
// short default label for a ranking entry: the clip title without hashtags, first few words
const rankLabel = t => {
  const clean = String(t || "").replace(/#\S+/g, "").replace(/\s+/g, " ").trim();
  if ([...clean].length <= 26) return clean;
  const emo = (clean.match(/\p{Extended_Pictographic}️?$/u) || [""])[0];
  let out = "";
  for (const w of clean.replace(emo, "").trim().split(" ")) { if ((out + " " + w).trim().length > 22) break; out = (out + " " + w).trim(); }
  return (out || clean.slice(0, 18)) + (emo ? " " + emo : "");
};
const mergeOpts = (v, withAuto) => MERGE_TR.filter(([k]) => withAuto || k !== "auto")
  .map(([k, l]) => `<option value="${k}"${k === v ? " selected" : ""}>${l}</option>`).join("");
function renderMergeList() {
  const byName = new Map((S?.review || []).map(i => [i.name, i]));
  const rows = [];
  mergeOrder.forEach((n, i) => {
    const it = byName.get(n) || {};
    const rk = mergeRanking();
    if (rk && mergeLabels[n] === undefined) mergeLabels[n] = it.label || rankLabel(it.title);
    rows.push(`<div class="merge-row" data-i="${i}"><span class="mr-n">${rk ? "#" + (mergeOrder.length - i) : i + 1}</span>
      <img src="/api/review/${encodeURIComponent(n)}/poster" alt="" loading="lazy">
      ${rk ? `<input type="text" class="mr-lab" data-lab="${esc(n)}" maxlength="40" value="${esc(mergeLabels[n])}" placeholder="Label" aria-label="Label for #${mergeOrder.length - i}" title="${esc(it.title || n)}">`
           : `<span class="mr-t" title="${esc(it.title || n)}">${esc((it.title || n).replace(/#Shorts/gi, "").trim())}</span>`}
      <button type="button" class="btn small" data-mv="-1" aria-label="Move up"${i === 0 ? " disabled" : ""}>↑</button>
      <button type="button" class="btn small" data-mv="1" aria-label="Move down"${i === mergeOrder.length - 1 ? " disabled" : ""}>↓</button>
      <button type="button" class="btn small" data-rm aria-label="Remove from merge"${mergeOrder.length <= 2 ? " disabled" : ""}>×</button></div>`);
    if (i < mergeOrder.length - 1)
      rows.push(`<div class="merge-join"><label for="mj-${i}">Change</label><select id="mj-${i}" data-j="${i}">${mergeOpts(mergeJoins[i], false)}</select></div>`);
  });
  $("#merge-list").innerHTML = rows.join("");
}
function setAllJoins(v) {
  mergeJoins = mergeOrder.slice(1).map((_, i) => v === "auto" ? MERGE_AUTO[i % MERGE_AUTO.length] : v);
}
function openMerge() {
  if (selectedClips.size < 2 || mergeBusy) return;
  mergeOrder = [...selectedClips].slice(0, 10);
  mergeLabels = {};
  $("#merge-layout").value = "plain";
  $("#merge-rank").classList.add("hidden");
  $("#merge-head").value = ""; $("#merge-hook").value = "";
  if (selectedClips.size > 10) toast("Merging the first 10 picked clips");
  $("#merge-all").innerHTML = mergeOpts("auto", true);
  setAllJoins("auto");
  const first = (S?.review || []).find(i => i.name === mergeOrder[0]);
  $("#merge-name").value = "";
  $("#merge-name").placeholder = first?.title ? `Title (e.g. ${first.title.replace(/#Shorts/gi, "").trim().slice(0, 40)})` : "Title of the new clip";
  renderMergeList();
  const dlg = $("#merge-dlg");
  if (typeof dlg.showModal === "function") dlg.showModal(); else dlg.setAttribute("open", "");
}
$("#r-bulk-merge").addEventListener("click", openMerge);
$("#merge-cancel").addEventListener("click", () => $("#merge-dlg").close());
$("#merge-all").addEventListener("change", e => { setAllJoins(e.target.value); renderMergeList(); });
$("#merge-layout").addEventListener("change", () => {
  const rk = mergeRanking();
  $("#merge-rank").classList.toggle("hidden", !rk);
  if (rk && !$("#merge-head").value) $("#merge-head").placeholder = `Headline on the video, e.g. TOP ${mergeOrder.length} FUNNIEST MOMENTS`;
  if (rk && !$("#merge-hook").value) $("#merge-hook").value = "WAIT FOR #1";
  renderMergeList();
});
$("#merge-best").addEventListener("click", () => {
  const sc = new Map((S?.review || []).map(i => [i.name, Number(i.score) || 0]));
  mergeOrder.sort((a, b) => sc.get(a) - sc.get(b));
  renderMergeList();
});
$("#merge-list").addEventListener("input", e => {
  const inp = e.target.closest("input[data-lab]");
  if (inp) mergeLabels[inp.dataset.lab] = inp.value;
});
$("#merge-list").addEventListener("change", e => {
  const sel = e.target.closest("select[data-j]");
  if (sel) { mergeJoins[+sel.dataset.j] = sel.value; $("#merge-all").value = ""; }
});
$("#merge-list").addEventListener("click", e => {
  const b = e.target.closest("button");
  const row = b?.closest(".merge-row");
  if (!row) return;
  const i = +row.dataset.i;
  if (b.dataset.mv) {
    const j = i + +b.dataset.mv;
    if (j < 0 || j >= mergeOrder.length) return;
    [mergeOrder[i], mergeOrder[j]] = [mergeOrder[j], mergeOrder[i]];
  } else if (b.hasAttribute("data-rm") && mergeOrder.length > 2) {
    mergeOrder.splice(i, 1);
    mergeJoins.splice(Math.min(i, mergeJoins.length - 1), 1);
  }
  renderMergeList();
});
$("#merge-form").addEventListener("submit", async e => {
  e.preventDefault();
  const btn = $("#merge-go");
  if (mergeBusy) return;
  mergeBusy = true; btn.disabled = true; btn.textContent = "Merging…";
  try {
    const rk = mergeRanking();
    const head = $("#merge-head").value.trim() || `TOP ${mergeOrder.length} MOMENTS`;
    const title = $("#merge-name").value.trim() || (rk ? head : ((S?.review || []).find(i => i.name === mergeOrder[0])?.title || ""));
    const ranking = rk ? {headline: head, hook: $("#merge-hook").value.trim(), labels: mergeOrder.map(n => mergeLabels[n] || "")} : null;
    const r = await api("/api/review/merge", {json: {names: mergeOrder, transitions: mergeJoins,
      whoosh: $("#merge-whoosh").checked, title, ranking}});
    $("#merge-dlg").close();
    toast(`Merging ${mergeOrder.length} clips. It shows up in Clips when it's ready.`, true);
    let st = {state: "running"};
    for (let k = 0; k < 900 && st.state === "running"; k++) {
      await new Promise(res => setTimeout(res, 2000));
      try { st = await api(`/api/review/merge/${r.id}`); } catch { /* server busy; keep waiting */ }
    }
    if (st.state === "done") {
      selectedClips.clear();
      refresh();
      toast("Merged clip is ready", true, {label: "Open", onClick: () => openEditor(st.name)});
    } else if (st.state === "error") toast(st.error || "Merging the clips failed");
  } catch (err) { toast(err.message); }
  finally { mergeBusy = false; btn.disabled = false; btn.textContent = "Merge"; }
});
$("#rgrid").addEventListener("change", e => {
  const cb = e.target.closest(".r-sel");
  if (!cb) return;
  const c = cb.closest(".rcard");
  if (!c) return;
  if (cb.checked) selectedClips.add(c.dataset.name); else selectedClips.delete(c.dataset.name);
  c.classList.toggle("selected", cb.checked);
  updateBulkBar(S ? S.review.length : 0);
});
$("#rgrid").addEventListener("click", async e => {
  if (e.target.closest(".r-sel-lbl")) return;
  const c = e.target.closest(".rcard");
  if (!c) return;
  const name = c.dataset.name;
  const dl = e.target.closest(".r-dl");
  if (dl) {
    e.preventDefault();
    const title = c.querySelector(".r-title")?.value?.trim() || "";
    saveClipToDownloads(name, {title, btn: dl});
    return;
  }
  if (e.target.closest(".r-edit")) {
    c.querySelector("video")?.pause();
    openEditor(name);
    return;
  }
  if (e.target.closest(".r-folder")) {
    api("/api/review/open-folder", {json: {name}}).catch(err => toast(err.message));
    return;
  }
  const wb = e.target.closest(".r-widen");
  if (wb) {
    wb.disabled = true;
    try {
      await api(`/api/review/${encodeURIComponent(name)}/widen`, {json: {before: 8, after: 8}});
      toast("Widening clip", true);
    } catch (err) { toast(err.message); }
    setTimeout(() => { wb.disabled = false; }, 2000);
    return;
  }
  const cp = e.target.closest(".r-copy");
  if (cp) {
    const title = c.querySelector(".r-title")?.value || "";
    const desc = c.querySelector(".r-desc")?.value || "";
    copyText((title + "\n\n" + desc).trim(), null);
    return;
  }
  if (e.target.closest(".r-no")) {
    const ok = await askConfirm({
      title: "Delete this clip?",
      body: "This permanently removes the Short and its Live Studio edit files.",
      confirmLabel: "Delete Clip",
      cancelLabel: "Cancel",
      danger: true,
    });
    if (!ok) return;
    try {
      await api(`/api/review/${encodeURIComponent(name)}/reject`, {method: "POST"});
      selectedClips.delete(name);
      if (ED.name === name) { ED.name = null; ED.dirty = false; stopEditorPlayback(); syncStudioEmptyState(); }
      c.remove();
      toast("Clip deleted", true);
      refresh();
    } catch (err) { toast(err.message); }
  }
});

document.addEventListener("click", async e => {
  const b = e.target.closest?.("[data-clipnow]");
  if (!b) return;
  e.preventDefault();
  b.disabled = true;
  try {
    const r = await api(`/api/jobs/${encodeURIComponent(b.dataset.clipnow)}/clip-now`, {json: {seconds: Number(b.dataset.secs) || 60}});
    toast(`Clipping the last ${r.seconds} seconds`, true);
  } catch (err) { toast(err.message); }
  setTimeout(() => { b.disabled = false; }, 1500);
});

/* ---------- Clips: keyboard review (arrows/J/K move, Space play, E edit, D download, C copy, S select, X delete) ---------- */
let reviewFocus = null, reviewFocusIdx = -1;
function reviewCards() { return [...document.querySelectorAll("#rgrid .rcard")]; }
function syncReviewFocus() {          // the focused clip was deleted: carry on with the one now in its place
  const cards = reviewCards();
  if (!reviewFocus || !cards.length || cards.some(c => c.dataset.name === reviewFocus)) return;
  const c = cards[Math.min(reviewFocusIdx, cards.length - 1)];
  c.classList.add("kfocus");
  reviewFocus = c.dataset.name;
}
function focusReviewCard(card) {
  const cards = reviewCards();
  cards.forEach(c => c.classList.toggle("kfocus", c === card));
  reviewFocus = card ? card.dataset.name : null;
  reviewFocusIdx = card ? cards.indexOf(card) : -1;
  if (!card) return;
  card.scrollIntoView({block: "nearest", behavior: "smooth"});
  document.querySelectorAll("#rgrid video").forEach(v => { if (!card.contains(v) && !v.paused) v.pause(); });
}
document.addEventListener("keydown", e => {
  if (e.defaultPrevented || e.ctrlKey || e.metaKey || e.altKey || confirmDlg?.open) return;
  if (document.querySelector('section[data-view="review"]')?.classList.contains("hidden")) return;
  if (e.target && (/^(INPUT|TEXTAREA|SELECT)$/.test(e.target.tagName) || e.target.isContentEditable)) return;
  const cards = reviewCards();
  if (!cards.length) return;
  syncReviewFocus();
  let i = cards.findIndex(c => c.dataset.name === reviewFocus);
  if (i < 0 && reviewFocus) i = Math.min(reviewFocusIdx, cards.length - 1);
  const k = e.key;
  if (["ArrowRight", "ArrowDown", "j", "J", "ArrowLeft", "ArrowUp", "k", "K"].includes(k)) {
    e.preventDefault();
    const fwd = ["ArrowRight", "ArrowDown", "j", "J"].includes(k);
    i = i < 0 ? 0 : Math.max(0, Math.min(cards.length - 1, i + (fwd ? 1 : -1)));
    focusReviewCard(cards[i]);
    return;
  }
  if (i < 0) return;
  const card = cards[i];
  const click = sel => { const b = card.querySelector(sel); if (b && !b.disabled) { e.preventDefault(); b.click(); } };
  if (k === " " && e.target?.tagName !== "BUTTON" && e.target?.tagName !== "A") {
    e.preventDefault();
    const v = card.querySelector("video");
    if (v) { if (v.paused) v.play().catch(() => {}); else v.pause(); }
  } else if (k === "e" || k === "E") click(".r-edit");
  else if (k === "d" || k === "D") click(".r-dl");
  else if (k === "c" || k === "C") click(".r-copy");
  else if (k === "s" || k === "S") click(".r-sel");
  else if (k === "w" || k === "W") click(".r-widen");
  else if (k === "x" || k === "X" || k === "Delete") click(".r-no");      // asks first; focus moves on once deleted
});
document.addEventListener("click", e => {
  document.querySelectorAll("#rgrid .r-more[open]").forEach(d => {
    if (!d.contains(e.target) || e.target.closest(".r-more-menu button")) d.open = false;
  });
});
document.addEventListener("keydown", e => {
  if (e.key === "Escape") document.querySelectorAll("#rgrid .r-more[open]").forEach(d => { d.open = false; });
});
document.addEventListener("click", e => {
  const card = e.target.closest?.("#rgrid .rcard");
  if (card) focusReviewCard(card);
});

$("#jform").onsubmit = async e => {
  e.preventDefault();
  const b = $("#jbtn"); b.disabled = true;
  try {
    const scan_from = $("#jfrom").value.trim(), scan_to = $("#jto").value.trim();
    await api("/api/jobs", {json: {video: $("#jurl").value, ...(scan_from ? {scan_from} : {}), ...(scan_to ? {scan_to} : {})}});
    $("#jurl").value = ""; $("#jfrom").value = ""; $("#jto").value = "";
    toast(scan_from || scan_to ? "Auto-clipper started on that part" : "Auto-clipper started", true); refresh();
  } catch (err) { toast(err.message); }
  b.disabled = false;
};
function syncPickedUploadFile() {
  const inp = $("#ufile"), lbl = $("#ufile-picked");
  if (!inp || !lbl) return;
  const f = inp.files?.[0];
  if (!f) { lbl.classList.add("hidden"); lbl.textContent = ""; return; }
  const mb = (f.size / (1024 * 1024)).toFixed(1);
  lbl.textContent = `Selected: ${f.name} (${mb} MB)`;
  lbl.classList.remove("hidden");
}
$("#ufile")?.addEventListener("change", syncPickedUploadFile);
const uformEl = $("#uform");
if (uformEl) {
  ["dragenter", "dragover"].forEach(ev => uformEl.addEventListener(ev, e => {
    e.preventDefault();
    uformEl.classList.add("drag-over");
  }));
  ["dragleave", "drop"].forEach(ev => uformEl.addEventListener(ev, e => {
    e.preventDefault();
    uformEl.classList.remove("drag-over");
  }));
  uformEl.addEventListener("drop", e => {
    const f = e.dataTransfer?.files?.[0];
    if (!f) return;
    try {
      const dt = new DataTransfer();
      dt.items.add(f);
      $("#ufile").files = dt.files;
      syncPickedUploadFile();
    } catch {}
  });
}
$("#uform").onsubmit = async e => {
  e.preventDefault();
  const inp = $("#ufile"), b = $("#ubtn");
  if (!inp.files || !inp.files[0]) { toast("Choose a video file first"); inp.focus(); return; }
  b.disabled = true; b.innerHTML = `<span class="spin"></span> Uploading…`;
  try {
    const fd = new FormData(); fd.append("file", inp.files[0]);
    const res = await api("/api/jobs/upload", {method: "POST", body: fd});
    inp.value = ""; syncPickedUploadFile(); toast(`Started processing: ${res.title}`, true); refresh();
  } catch (err) { toast(err.message); }
  b.disabled = false; b.textContent = "Upload";
};
$("#mform").onsubmit = async e => {
  e.preventDefault();
  const b = $("#mbtn"); b.disabled = true; b.innerHTML = `<span class="spin"></span> Clipping…`;
  try {
    const res = await api("/api/jobs/clip", {json: {video: $("#murl").value, start: $("#mstart").value, end: $("#mend").value}});
    $("#mstart").value = ""; $("#mend").value = "";
    toast(`Clipping ${fmtT(res.start)}–${fmtT(res.end)}`, true);
    refresh();
  } catch (err) { toast(err.message); }
  b.disabled = false; b.textContent = "Clip";
};

/* ---------- Split Background Upload ---------- */
$("#bg-upload-form").onsubmit = async e => {
  e.preventDefault();
  const inp = $("#bg-file"), btn = $("#bg-upbtn");
  if (!inp.files || !inp.files[0]) return;
  btn.disabled = true; btn.innerHTML = `<span class="spin"></span> Uploading…`;
  try {
    const fd = new FormData(); fd.append("file", inp.files[0]);
    const res = await api("/api/backgrounds/upload", {method: "POST", body: fd});
    inp.value = "";
    if (S) S.backgrounds = res.items || [];
    populateBgSelects();
    toast(`Uploaded background loop: ${res.item.label}`, true);
  } catch (err) { toast(err.message); }
  btn.disabled = false; btn.textContent = "Upload";
};
$("#bg-list").addEventListener("click", async e => {
  const b = e.target.closest("[data-bg-del]");
  if (!b) return;
  try {
    const res = await api(`/api/backgrounds/${encodeURIComponent(b.dataset.bgDel)}`, {method: "DELETE"});
    if (S) S.backgrounds = res.items || [];
    populateBgSelects();
    toast("Background video deleted", true);
  } catch (err) { toast(err.message); }
});

let settings = null;
function fmtAgo(t) {
  if (!t) return "not yet";
  const m = Math.round((Date.now() / 1000 - t) / 60);
  return m < 1 ? "just now" : m < 60 ? `${m} min ago` : m < 1440 ? `${Math.round(m / 60)} h ago` : `${Math.round(m / 1440)} d ago`;
}
function renderUpdates(u) {
  const a = u.app || {};
  const yt = u.ytdlp || {};
  const avail = u.store
    ? `<div><strong>Flickcut ${esc(u.app_version)}</strong><div class="muted">The Microsoft Store keeps it up to date.</div></div>`
    : !u.repo
    ? `<div><strong>Flickcut ${esc(u.app_version)}</strong></div>`
    : a.available
    ? `<div class="row" style="justify-content:space-between;gap:12px">
         <div><strong>Version ${esc(a.version)} is available</strong><div class="muted">${a.size ? Math.round(a.size / 1048576) + " MB" : ""}</div></div>
         <button class="btn small primary" id="upd-install">${u.platform === "windows" ? "Install update" : "Download"}</button>
       </div>`
    : `<div class="row" style="justify-content:space-between;gap:12px">
         <div><strong>Flickcut ${esc(u.app_version)}</strong><div class="muted">${!a.checked ? "Checking for updates shortly" : a.error ? (/No published/.test(a.error) ? "No updates published yet · " : "Couldn't reach the update server · ") + fmtAgo(a.checked) : "You're up to date · checked " + fmtAgo(a.checked)}</div></div>
         <button class="btn small" id="upd-check">Check now</button>
       </div>`;
  const ytLine = `<div class="muted">Video downloader ${esc(yt.version || "")}${yt.auto ? " · updates itself automatically" : ""}</div>`;
  const card = $("#updcard");
  card.innerHTML = `<div style="display:grid;gap:10px;max-width:780px">${avail}${ytLine}</div>`;
  $("#upd-h").classList.remove("hidden"); $("#updcard").classList.remove("hidden");
  const c = $("#upd-check");
  if (c) c.onclick = async () => {
    c.disabled = true; c.textContent = "Checking…";
    try { renderUpdates(await api("/api/updates/check", {method: "POST"})); } catch (err) { toast(err.message); c.disabled = false; c.textContent = "Check now"; }
  };
  const i = $("#upd-install");
  if (i) i.onclick = async () => {
    if (u.platform === "windows") {
      const ok = await askConfirm({
        title: `Install Flickcut ${a.version}?`,
        body: "Flickcut will download the update, close, and reopen when it's done. Any clipping job in progress will stop; finished Shorts stay saved.",
        confirmLabel: "Install & restart", cancelLabel: "Later",
      });
      if (!ok) return;
    }
    i.disabled = true; i.textContent = u.platform === "windows" ? "Downloading…" : "Opening…";
    try {
      const r = await api("/api/updates/install", {method: "POST"});
      if (r.ok === false) throw new Error(r.error || "Update failed");
      if (r.action === "open" && r.url) window.open(r.url, "_blank");
      if (r.action === "installing") document.body.innerHTML = `<div class="empty" style="margin:40px">Installing the update. Flickcut will reopen in a moment.</div>`;
      else { i.disabled = false; i.textContent = u.platform === "windows" ? "Install update" : "Download"; }
    } catch (err) { toast(err.message); i.disabled = false; i.textContent = "Try again"; }
  };
}
let _gpuTimer = null;
function renderGpu(g) {
  if (!g || !g.supported) return;
  $("#gpu-h").classList.remove("hidden"); $("#gpucard").classList.remove("hidden");
  const gpu = esc(g.gpu || "your NVIDIA graphics card");
  let body;
  if (g.running) {
    const pct = g.total_bytes ? Math.min(100, 100 * g.have_bytes / g.total_bytes) : 0;
    body = `<div><strong>Setting up ${gpu}</strong>
        <div class="muted">${esc(g.step || "")}${g.total_bytes ? ` · ${fmtBytes(g.have_bytes)} of ${fmtBytes(g.total_bytes)}` : ""}</div></div>
      <div class="setup-bar" style="margin-top:10px"><i style="width:${pct.toFixed(1)}%"></i></div>`;
  } else if (g.installed) {
    body = `<div class="row" style="justify-content:space-between;gap:12px">
        <div><strong>Faster subtitles are on</strong><div class="muted">They run on ${gpu}${g.speedup ? `, about ${esc(g.speedup)}× faster` : ""}.</div></div>
        <button class="btn small" id="gpu-off">Turn off</button></div>`;
  } else {
    body = `<div class="row" style="justify-content:space-between;gap:12px">
        <div><strong>Use ${gpu}</strong><div class="muted">Makes subtitles several times faster. One-time download of about ${Math.round((g.size_hint_mb || 1200) / 100) / 10} GB.</div>
        ${g.error ? `<div class="muted" style="color:var(--red);margin-top:4px">${esc(g.error)}</div>` : ""}</div>
        <button class="btn small primary" id="gpu-on">${g.error ? "Try again" : "Download & turn on"}</button></div>`;
  }
  $("#gpucard").innerHTML = `<div style="max-width:780px">${body}</div>`;
  const on = $("#gpu-on");
  if (on) on.onclick = async () => {
    on.disabled = true;
    try { renderGpu(await api("/api/gpu/install", {method: "POST"})); pollGpu(); } catch (err) { toast(err.message); on.disabled = false; }
  };
  const off = $("#gpu-off");
  if (off) off.onclick = async () => {
    const ok = await askConfirm({title: "Turn off faster subtitles?", body: "Subtitles go back to using the processor, and the 1.2 GB of graphics card files are deleted. You can turn it on again any time.", confirmLabel: "Turn off", cancelLabel: "Keep on"});
    if (!ok) return;
    try { renderGpu(await api("/api/gpu/remove", {method: "POST"})); } catch (err) { toast(err.message); }
  };
}
function pollGpu() {
  clearTimeout(_gpuTimer);
  _gpuTimer = setTimeout(async () => {
    try { const g = await api("/api/gpu"); renderGpu(g); if (g.running) pollGpu(); else if (g.installed) toast("Faster subtitles are on", true); } catch {}
  }, 1500);
}
async function loadGpu() {
  try { const g = await api("/api/gpu"); renderGpu(g); if (g.running) pollGpu(); } catch { /* web version */ }
}
async function loadUpdates() {
  try { renderUpdates(await api("/api/updates")); } catch { /* web version: no updates card */ }
}
async function loadClipKey() {
  try {
    const k = await api("/api/clip-that");
    const unavailable = k.error === "not available on this system";
    $("#f-clipkey").classList.toggle("hidden", unavailable);
    $("#clipkey-note").textContent = !unavailable && k.error ? k.error : "";
    $("#clipkey-note").classList.toggle("hidden", unavailable || !k.error);
  } catch { $("#f-clipkey").classList.add("hidden"); }
}
$("#diag-copy").addEventListener("click", async e => {
  try {
    const d = await api("/api/diagnostics");
    await copyText(d.text, e.currentTarget, null);
    toast("Diagnostics copied. Paste them into your email.", true);
  } catch (err) { toast(err.message); }
});
// Donation page, opened in the browser. Never give anything in return: the Store then requires its own purchase system.
const SUPPORT_URL = "";                                                  // empty = the row stays hidden
if (SUPPORT_URL) { $("#support-link").href = SUPPORT_URL; $("#support-row").classList.remove("hidden"); }
$("#logs-open").addEventListener("click", () => api("/api/open-logs", {method: "POST"}).catch(err => toast(err.message)));
async function loadAutostart() {
  try {
    const a = await api("/api/autostart");
    $("#autostart-row").classList.toggle("hidden", !a.supported || !!a.store);
    $("#autostart-store-row").classList.toggle("hidden", !a.store);
    $("#autostart-on").checked = !!a.enabled;
  } catch { $("#autostart-row").classList.add("hidden"); }
}
$("#autostart-on").addEventListener("change", async e => {
  savedBadge("Saving…");
  try {
    const a = await api("/api/autostart", {json: {enabled: e.target.checked}});
    e.target.checked = !!a.enabled;
    savedBadge("Saved", "ok");
  } catch (err) { e.target.checked = !e.target.checked; savedBadge("Not saved", "err"); toast(err.message); }
});
$("#autostart-store").addEventListener("click", () => api("/api/autostart", {json: {}}).catch(err => toast(err.message)));
async function loadTaste() {
  const note = $("#taste-note"), btn = $("#taste-reset");
  if (!note) return;
  let t;
  try { t = await api("/api/taste"); } catch { return; }
  const base = "Clips you download, post or edit count as a yes. Clips you delete without downloading count as a no.";
  if (!t.choices) { note.textContent = base; btn.hidden = true; return; }
  const what = t.taste ? ` Picking ${t.taste}.` : "";
  note.textContent = t.learning
    ? `Learned from ${t.choices} clips (${t.kept} kept, ${t.discarded} deleted).${what}`
    : `${t.choices} of ${t.min_choices} clips so far - it starts adjusting after ${t.min_choices}. ` + base;
  btn.hidden = false;
}
$("#taste-reset")?.addEventListener("click", async () => {
  if (!confirm("Forget what Flickcut learned from your kept and deleted clips?")) return;
  try { await api("/api/taste/reset", {json: {}}); toast("Forgot your clip choices"); loadTaste(); }
  catch (err) { toast(err.message); }
});
async function loadSettings() {
  Promise.allSettled([loadUpdates(), loadGpu(), loadClipKey(), loadAutostart(), loadTaste()]).then(() => setTimeout(syncSetNav, 50));
  settings = await api("/api/settings");
  populateBgSelects();
  for (const [k, v] of Object.entries(settings)) {
    const el = $("#s-" + k); if (!el) continue;
    if (el.type === "checkbox") el.checked = !!v;
    else if (Array.isArray(v)) el.value = v.join("\n");
    else {
      const sv = String(v ?? "");
      if (el.tagName === "SELECT" && ![...el.options].some(o => o.value === sv)) {
        const opt = document.createElement("option");
        opt.value = sv; opt.textContent = sv || "None";
        el.appendChild(opt);
      }
      el.value = sv;
    }
  }
}
let _saveTimer = null, _savedTimer = null;
function savedBadge(text, cls = "") {
  const el = $("#set-saved");
  if (!el) return;
  el.textContent = text;
  el.className = "set-saved " + cls;
  clearTimeout(_savedTimer);
  if (cls === "ok") _savedTimer = setTimeout(() => { el.className = "set-saved fade"; }, 1800);
}
async function saveSettings() {
  if (!settings) settings = await api("/api/settings");
  savedBadge("Saving…");
  const d = {};
  for (const k of Object.keys(settings)) {
    const el = $("#s-" + k); if (!el) continue;
    if (["COOLDOWN_SECONDS", "HYPE_MIN_SCORE", "MAX_CLIPS_PER_HOUR", "MAX_LIVE_JOBS"].includes(k)) {
      if (el.value === "") continue;
      d[k] = Number(el.value);
    } else {
      d[k] = el.type === "checkbox" ? el.checked : Array.isArray(settings[k]) ? el.value.split("\n") : el.value;
    }
  }
  try { settings = await api("/api/settings", {json: d}); savedBadge("Saved", "ok"); refresh(); }
  catch (err) { savedBadge("Not saved", "err"); toast(err.message); }
}
// settings save themselves: right away for choices and switches, shortly after you stop typing in text boxes
$("#sform").addEventListener("change", e => {
  if (!e.target.id || !e.target.id.startsWith("s-")) return;
  clearTimeout(_saveTimer);
  saveSettings();
});
$("#sform").addEventListener("input", e => {
  if (!e.target.id || !e.target.id.startsWith("s-") || !/^(INPUT|TEXTAREA)$/.test(e.target.tagName) || e.target.type === "checkbox") return;
  clearTimeout(_saveTimer);
  savedBadge("Editing…");
  _saveTimer = setTimeout(saveSettings, 900);
});
// side menu: jump to a section, highlight the one in view, hide sections that don't apply on this computer
function syncSetNav() {
  document.querySelectorAll("#set-nav [data-sec]").forEach(b => {
    const sec = document.getElementById(b.dataset.sec);
    const shown = sec && !sec.classList.contains("hidden") && [...sec.children].some(c => !c.classList.contains("hidden") && c.offsetParent !== null);
    b.classList.toggle("hidden", !shown);
  });
}
$("#set-nav").addEventListener("click", e => {
  const b = e.target.closest("[data-sec]");
  if (!b) return;
  const sec = document.getElementById(b.dataset.sec);
  sec?.scrollIntoView({behavior: "smooth", block: "start"});
  // in the wide-screen columns most sections are already in view: mark the button and briefly outline the section
  document.querySelectorAll("#set-nav [data-sec]").forEach(x => x.classList.toggle("on", x === b));
  if (sec) { sec.classList.add("flash"); setTimeout(() => sec.classList.remove("flash"), 900); }
});
if ("IntersectionObserver" in window) {
  const io = new IntersectionObserver(entries => {
    if (matchMedia("(min-width: 1800px)").matches) return;      // columns: several sections are in view at once
    entries.forEach(en => {
      if (!en.isIntersecting) return;
      document.querySelectorAll("#set-nav [data-sec]").forEach(b => b.classList.toggle("on", b.dataset.sec === en.target.id));
    });
  }, {rootMargin: "-20% 0px -70% 0px"});
  document.querySelectorAll(".set-sec").forEach(sec => io.observe(sec));
}
$("#testn").onclick = () => api("/api/test-notification", {method: "POST"}).then(() => toast("Test notification sent", true)).catch(err => toast(err.message));
$("#quit").onclick = async () => {
  const ok = await askConfirm({
    title: "Stop & quit Flickcut?",
    body: "Any running clipping jobs will stop cleanly. Finished Shorts remain saved on disk.",
    confirmLabel: "Quit Flickcut",
    cancelLabel: "Keep Running",
    danger: true,
  });
  if (!ok) return;
  await api("/api/quit", {method: "POST"}).catch(() => {});
  document.body.innerHTML = `<div class="empty" style="margin:40px">Flickcut has stopped. You can close this tab.</div>`;
};

/* ---------- Poll Loop (visibility-aware, non-overlapping, smooth reconnect backoff) ---------- */
let _refreshInFlight = false;
let _refreshTimer = null;
let _refreshFails = 0;
function scheduleRefresh(delayMs = null) {
  if (_refreshTimer) { clearTimeout(_refreshTimer); _refreshTimer = null; }
  if (document.hidden) return;
  const wait = delayMs ?? (_refreshFails >= 3 ? 10000 : _refreshFails === 2 ? 6000 : _refreshFails === 1 ? 2200 : 4000);
  _refreshTimer = setTimeout(refresh, wait);
}
function flashBrand() {
  const b = document.querySelector(".brand");
  if (!b) return;
  b.classList.remove("flash"); void b.offsetWidth; b.classList.add("flash");
  setTimeout(() => b.classList.remove("flash"), 2000);
}
let _knownClips = null;
function announceNewClips(review) {
  const names = new Set(review.map(i => i.name));
  if (_knownClips === null) { _knownClips = names; return; }      // first load: nothing is "new"
  const fresh = review.filter(i => !_knownClips.has(i.name));
  _knownClips = names;
  if (!fresh.length) return;
  flashBrand();
  const first = fresh[0];
  const label = fresh.length > 1 ? `${fresh.length} new clips` : `New clip: ${first.title || "ready"}`;
  toast(label, true, {label: "Open", onClick: () => {
    reviewFocus = first.name;
    location.hash = "review";
    setTimeout(() => { const c = document.querySelector(`#rgrid .rcard[data-name="${CSS.escape(first.name)}"]`); if (c) focusReviewCard(c); }, 350);
  }});
}

function renderFooter(hwDetail) {
  const f = S.feed || {};
  $("#foot").innerHTML = f.polling ? `<span class="spin"></span> Checking your channels…`
    : f.updated ? `<span class="foot-dot"></span>Channels checked ${ago(f.updated)}` : `<span class="foot-dot"></span>Ready`;
  if (S.tools && !S.tools.ffmpeg) $("#foot").innerHTML = `<span class="errline">Video tool missing: reinstall Flickcut</span>`;
  const running = (S.jobs || []).filter(j => j.status === "running");
  const live = running.filter(j => j.live).length, other = running.length - live;
  const toReview = (S.review || []).length;
  const bits = [];
  if (live) bits.push(`Clipping ${live} live stream${live === 1 ? "" : "s"}`);
  else if (other) bits.push(`${other} job${other === 1 ? "" : "s"} running`);
  if (toReview) bits.push(`${toReview} clip${toReview === 1 ? "" : "s"} to review`);
  const act = $("#foot-activity");
  act.classList.toggle("hidden", !bits.length);
  act.innerHTML = bits.length ? `${running.length ? '<span class="foot-dot live"></span>' : ""}${esc(bits.join(" · "))}` : "";
  act.dataset.go = running.length ? "bots" : "review";
  const gpu = /cuda/i.test((S.tools || {}).whisper_device || "");
  $("#foot-hw").innerHTML = gpu ? "Graphics card" : "Processor";
  $("#foot-hw").title = `Speed settings (${hwDetail})`;
}
$("#foot").addEventListener("click", () => {
  if (_refreshFails >= 2) { _refreshFails = 0; refresh(); return; }       // offline: retry the connection
  checkChannelsNow();                                                        // online: check channels now
});
$("#foot-activity").addEventListener("click", e => { location.hash = e.currentTarget.dataset.go || "bots"; });
$("#foot-hw").addEventListener("click", () => {
  location.hash = "settings";
  setTimeout(() => document.getElementById("set-speed")?.scrollIntoView({behavior: "smooth", block: "start"}), 250);
});

async function refresh() {
  if (_refreshInFlight) return;
  _refreshInFlight = true;
  if (_refreshTimer) { clearTimeout(_refreshTimer); _refreshTimer = null; }
  try {
    const [st, cfg] = await Promise.all([api("/api/state", {timeoutMs: 20000}), settings ? Promise.resolve(settings) : api("/api/settings", {timeoutMs: 20000})]);
    const wasDown = _refreshFails >= 2;
    _refreshFails = 0;
    settings = settings || cfg;
    S = st;
    announceNewClips(st.review || []);
    document.body.classList.toggle("live-on", (st.jobs || []).some(j => j.status === "running" && j.live));
    requestAnimationFrame(() => document.body.classList.add("state-ready"));   // footer shows once the page has its content
    S.settings_promo = cfg.PROMO_TEXT && !cfg.PROMO_TEXT.includes("<your promo text");
    if (typeof syncSetNav === "function") syncSetNav();
    renderStreams(); renderJobs(); renderReview();
    populateBgSelects();
    const hw = S.tools ? (S.tools.nvenc ? "GPU" : "CPU") : "Ready";
    renderFooter(hw);
    if (wasDown) toast("Reconnected to Flickcut server", true);
  } catch (e) {
    if (!/reach Flickcut|too long/.test(e.message || "")) console.error("Screen update failed:", e);
    _refreshFails++;
    if (_refreshFails >= 2) {
      $("#foot").innerHTML = `<span class="errline">Reconnecting to Flickcut…</span> <span class="foot-retry">Try now</span>`;
    }
  } finally {
    _refreshInFlight = false;
    scheduleRefresh();
  }
}
document.addEventListener("visibilitychange", () => {
  if (document.hidden) {
    if (_refreshTimer) { clearTimeout(_refreshTimer); _refreshTimer = null; }
  } else {
    refresh();
  }
});
/* ---------- first run: Getting ready ---------- */
const fmtBytes = b => b >= 1e9 ? `${(b / 1e9).toFixed(1)} GB` : `${Math.max(1, Math.round(b / 1e6))} MB`;
const SETUP = {samples: []};
function renderSetup(st) {
  const pct = st.total_bytes ? Math.min(100, 100 * st.have_bytes / st.total_bytes) : 0;
  $("#setup-total-bar").style.width = `${pct.toFixed(1)}%`;
  $("#setup-total-txt").textContent = st.ready ? "Done" : `${fmtBytes(st.have_bytes)} of ${fmtBytes(st.total_bytes)}`;
  const now = Date.now();
  SETUP.samples.push([now, st.have_bytes]);
  SETUP.samples = SETUP.samples.filter(x => now - x[0] < 15000);
  const [t0, b0] = SETUP.samples[0];
  const rate = (st.have_bytes - b0) / Math.max(1, (now - t0) / 1000);
  const left = st.total_bytes - st.have_bytes;
  $("#setup-eta").textContent = st.note ? st.note : st.running && rate > 50000 && left > 0
    ? `${fmtBytes(rate)}/s · about ${Math.max(1, Math.round(left / rate / 60))} min left` : "";
  setHTML("#setup-list", st.items.map(i => {
    const ip = i.size ? Math.min(100, 100 * i.have / i.size) : 0;
    const cls = i.ready ? "done" : i.active ? "active" : "";
    return `<li><span class="setup-ico ${cls}" aria-hidden="true"></span><span>${esc(i.label)}</span>
      <span class="setup-size tnum">${i.ready ? "Ready" : fmtBytes(i.size)}</span>
      ${i.ready ? "" : `<div class="setup-bar"><i style="width:${ip.toFixed(1)}%"></i></div>`}</li>`;
  }).join(""));
  $("#setup-err").textContent = st.error || "";
  $("#setup-err").classList.toggle("hidden", !st.error);
  $("#setup-retry").classList.toggle("hidden", !st.error || st.running);
}
$("#setup-retry").addEventListener("click", async () => {
  SETUP.samples = [];
  try { await api("/api/setup/start", {json: {}}); } catch (e) { toast(e.message); }
});
async function setupGate() {
  let st;
  try { st = await api("/api/setup"); } catch { return true; }   // older server or offline API: don't block
  if (st.ready) {   // optional extras (clip-understanding model) still missing: fetch them quietly in the background
    if (!st.running && !st.error && (st.items || []).some(i => !i.ready)) api("/api/setup/start", {json: {}}).catch(() => {});
    return true;
  }
  $("#setup-gate").classList.remove("hidden");
  renderSetup(st);
  if (!st.running && !st.error) { try { await api("/api/setup/start", {json: {}}); } catch {} }
  return new Promise(resolve => {
    const tick = async () => {
      try { st = await api("/api/setup"); } catch { setTimeout(tick, 2000); return; }
      renderSetup(st);
      if (st.ready) {
        setTimeout(() => { $("#setup-gate").classList.add("hidden"); resolve(true); }, 600);
        return;
      }
      setTimeout(tick, 1000);
    };
    setTimeout(tick, 800);
  });
}

let _appStarted = false;
function startApp() {
  if (_appStarted) { refresh(); return; }
  _appStarted = true;
  show(location.hash.slice(1));
  refresh();
  if (typeof tourBoot === "function") tourBoot();
}
async function termsGate() {
  let t;
  try { t = await api("/api/terms"); } catch { return true; }   // older server: don't block
  if (t.accepted) return true;
  $("#terms-gate").classList.remove("hidden");
  $("#terms-ok").onchange = () => { $("#terms-continue").disabled = !$("#terms-ok").checked; };
  return new Promise(resolve => {
    $("#terms-form").onsubmit = async e => {
      e.preventDefault();
      $("#terms-continue").disabled = true;
      try {
        await api("/api/terms/accept", {json: {version: t.version}});
        $("#terms-gate").classList.add("hidden");
        resolve(true);
      } catch (err) {
        $("#terms-err").textContent = err.message; $("#terms-err").classList.remove("hidden");
        $("#terms-continue").disabled = false;
      }
    };
  });
}
termsGate().then(async ok => { if (ok && await setupGate()) startApp(); });

/* ===== First-run tour ===== */
(() => {
  // Writes the performance setting added by the "keep the PC usable" work (bot.USER_SETTINGS "PERFORMANCE_MODE").
  const PERF_KEY = "PERFORMANCE_MODE", PERF_DEFAULT = "balanced";
  const root = $("#tour"), steps = [...root.querySelectorAll(".tour-step")];
  let at = 0, lastFocus = null;
  $("#tour-dots").innerHTML = steps.map(() => "<i></i>").join("");
  const dots = [...$("#tour-dots").children];

  function go(i) {
    const dir = i >= at ? 1 : -1;
    at = Math.max(0, Math.min(steps.length - 1, i));
    root.style.setProperty("--tour-dx", `${dir * 12}px`);
    steps.forEach((s, k) => s.classList.toggle("on", k === at));
    dots.forEach((d, k) => d.classList.toggle("on", k === at));
    const last = at === steps.length - 1;
    $("#tour-back").style.visibility = at ? "visible" : "hidden";
    $("#tour-next").textContent = last ? "Start" : "Next";
    $("#tour-skip").style.visibility = last ? "hidden" : "visible";
    $("#tour-next").focus({preventScroll: true});
  }
  async function loadPerf() {
    let v = PERF_DEFAULT;
    try { v = (await api("/api/settings"))[PERF_KEY] || PERF_DEFAULT; } catch {}
    const r = root.querySelector(`input[name="tour-perf"][value="${v}"]`) || root.querySelector(`input[value="${PERF_DEFAULT}"]`);
    r.checked = true;
  }
  root.querySelector("#tour-perf").addEventListener("change", async e => {
    try { await api("/api/settings", {json: {[PERF_KEY]: e.target.value}}); } catch (err) { toast(err.message); }
    const sel = document.getElementById(`s-${PERF_KEY}`);   // keep the Settings control in sync if it is on the page
    if (sel) sel.value = e.target.value;
  });
  function open() {
    lastFocus = document.activeElement;
    loadPerf();
    root.classList.remove("hidden");
    go(0);
  }
  async function close(toStreams) {
    root.classList.add("hidden");
    try { await api("/api/tour/seen", {json: {}}); } catch {}
    if (toStreams) { await show("home"); $("#disc-q")?.focus(); }
    else lastFocus?.focus?.();
  }
  $("#tour-next").addEventListener("click", () => at === steps.length - 1 ? close(true) : go(at + 1));
  $("#tour-back").addEventListener("click", () => go(at - 1));
  $("#tour-skip").addEventListener("click", () => close(false));
  root.addEventListener("keydown", e => {
    if (e.key === "Escape") { e.preventDefault(); close(false); }
    else if (e.key === "ArrowRight" && e.target.type !== "radio") go(at + 1);
    else if (e.key === "ArrowLeft" && e.target.type !== "radio") go(at - 1);
    else if (e.key === "Tab") {   // keep focus inside the tour
      const f = [...root.querySelectorAll("button, input")].filter(el => el.offsetParent && el.style.visibility !== "hidden"
        && !(el.type === "radio" && !el.checked));
      if (!f.length) return;
      const i = f.indexOf(document.activeElement);
      if (e.shiftKey && i <= 0) { e.preventDefault(); f[f.length - 1].focus(); }
      else if (!e.shiftKey && i === f.length - 1) { e.preventDefault(); f[0].focus(); }
    }
  });
  let sx = null;   // swipe left / right
  $("#tour-card").addEventListener("pointerdown", e => { if (!e.target.closest("button, label")) sx = e.clientX; });
  window.addEventListener("pointerup", e => {
    if (sx === null) return;
    const dx = e.clientX - sx; sx = null;
    if (Math.abs(dx) > 50) go(at + (dx < 0 ? 1 : -1));
  });

  // Settings -> App: "Show the tour again"
  const appCard = $("#desktop-app-controls .set-card");
  if (appCard) {
    const row = document.createElement("div");
    row.className = "set-row";
    row.innerHTML = `<div class="set-txt"><span class="set-lbl">Quick tour</span><p>The first-run walkthrough.</p></div>
      <div class="set-ctl"><button type="button" class="btn small" id="tour-again">Show again</button></div>`;
    appCard.insertBefore(row, appCard.querySelector(".set-row:not(#autostart-row)") || null);
    $("#tour-again").addEventListener("click", open);
  }

  // Called once from startApp() after the Terms -> Getting ready gates.
  window.tourBoot = async () => {
    let t;
    try { t = await api("/api/tour"); } catch { return; }   // older server: skip
    if (t.seen || document.querySelector(".auth-gate:not(.hidden)")) return;
    open();
  };
  window.openTour = open;
})();
