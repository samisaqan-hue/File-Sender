"use strict";

/* image-drop front-end. No dependencies, no innerHTML with user data. */

const $ = (id) => document.getElementById(id);

const state = {
  me: null,
  devices: [],
  incoming: [],
  outgoing: [],
  history: [],
  room: null,
  serverOffset: 0, // seconds: server_now - client_now
  selectedFiles: [],
  sending: false,
  failures: 0,
  signatures: {},
  pollTimer: null,
  countdownTimer: null,
  lastStore: {},
  unpicked: new Set(), // batch files the person has unticked
};

class AuthError extends Error {}

/* -- tiny DOM helpers ---------------------------------------------------- */

function el(tag, props = {}, children = []) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (key === "class") node.className = value;
    else if (key === "text") node.textContent = value;
    else if (key.startsWith("on") && typeof value === "function") {
      node.addEventListener(key.slice(2), value);
    } else if (value !== null && value !== undefined) {
      node.setAttribute(key, value);
    }
  }
  for (const child of [].concat(children)) {
    if (child === null || child === undefined) continue;
    node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return node;
}

function clear(node) {
  while (node.firstChild) node.removeChild(node.firstChild);
}

function toast(message, kind = "") {
  const box = el("div", { class: `toast ${kind}`.trim(), text: message });
  $("toasts").append(box);
  setTimeout(() => box.remove(), 3600);
}

/* -- formatting ---------------------------------------------------------- */

function fmtBytes(bytes) {
  const n = Number(bytes) || 0;
  if (n < 1024) return `${n} B`;
  const units = ["KB", "MB", "GB", "TB"];
  let value = n / 1024;
  let i = 0;
  while (value >= 1024 && i < units.length - 1) { value /= 1024; i += 1; }
  return `${value >= 100 ? value.toFixed(0) : value.toFixed(1)} ${units[i]}`;
}

function serverNow() {
  return Date.now() / 1000 + state.serverOffset;
}

function timeLeft(expiresAt) {
  const seconds = Math.max(0, Math.round(Number(expiresAt) - serverNow()));
  const m = Math.floor(seconds / 60);
  const s = seconds % 60;
  return `${m}:${String(s).padStart(2, "0")}`;
}

function fmtAgo(epochSeconds) {
  const seconds = Math.max(0, Math.round(serverNow() - Number(epochSeconds)));
  if (seconds < 60) return `${seconds}s ago`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m ago`;
  if (seconds < 86400) return `${Math.floor(seconds / 3600)}h ago`;
  return `${Math.floor(seconds / 86400)}d ago`;
}

const STATUS_LABEL = {
  pending: "Waiting for acceptance",
  accepted: "Accepted",
  declined: "Declined",
  downloaded: "Downloaded",
  expired: "Expired",
  failed: "Failed",
  canceled: "Canceled",
};

function statusChip(status) {
  return el("span", { class: `status-chip ${status}`, text: STATUS_LABEL[status] || status });
}

const INLINE_IMAGES = new Set([
  "image/jpeg", "image/png", "image/gif", "image/webp", "image/avif", "image/bmp",
]);

function isPreviewableImage(mime) {
  return INLINE_IMAGES.has((mime || "").toLowerCase());
}

function isPreviewableVideo(mime) {
  return (mime || "").toLowerCase().startsWith("video/");
}

function fileKind(mime, name) {
  const m = (mime || "").toLowerCase();
  if (isPreviewableImage(m)) return "image";
  if (isPreviewableVideo(m)) return "video";
  if (m.startsWith("audio/")) return "audio";
  const ext = (name || "").split(".").pop().slice(0, 4).toUpperCase();
  return ext && ext !== name.toUpperCase() ? ext : "FILE";
}

function isPlayable(mime) {
  const m = (mime || "").toLowerCase();
  return INLINE_IMAGES.has(m) || m.startsWith("video/") || m.startsWith("audio/");
}

function downloadUrl(transferId, inline = false) {
  return `/api/transfers/${encodeURIComponent(transferId)}/download${inline ? "?inline=1" : ""}`;
}

/* -- saving to the iPhone Photos app --------------------------------------

   A web page cannot write to Photos. It can hand files to the iPhone's share
   sheet, whose "Save Image" / "Save Video" goes straight to Photos, but only
   on an HTTPS page and only right after a tap. */

function isIPhone(nav) {
  return /iPhone|iPad|iPod/.test(nav.userAgent || "")
    || (/Macintosh/.test(nav.userAgent || "") && nav.maxTouchPoints > 1); // iPad
}

function isPhotoOrVideo(item) {
  const mime = (item.file.mime || "").toLowerCase();
  return /^(image|video)\//.test(mime) && mime !== "image/svg+xml";
}

const isPhoto = (item) => isPhotoOrVideo(item) && /^image\//i.test(item.file.mime);

/* The share sheet takes photos and videos. Without the secure page, photos can
   still be saved by touching and holding them. */
function isSavable(item) {
  if (canSavePhotos()) return isPhotoOrVideo(item);
  return isIPhone(navigator) && isPhoto(item);
}

function canSavePhotos() {
  return isIPhone(navigator) && window.isSecureContext && typeof navigator.canShare === "function";
}

const photos = { run: 0, files: [], ids: [], urls: [] };

async function saveToPhotos(items) {
  const run = ++photos.run;
  photos.files = [];
  photos.ids = [];
  const status = $("photos-status");
  $("photos-save").hidden = $("photos-done").hidden = true;
  clear($("photos-view"));
  status.textContent = "Getting ready…";
  if (!$("photos-dialog").open) $("photos-dialog").showModal();
  try {
    const pending = items.filter((item) => item.status === "pending").map((item) => item.id);
    if (pending.length) await postJSON("/api/transfers/bulk", { action: "accept", ids: pending });
    if (!canSavePhotos()) {
      await showForHolding(items, run);
      return;
    }
    for (const [index, item] of items.entries()) {
      if (run !== photos.run) return;
      status.textContent = `Getting ${index + 1} of ${items.length} from the host PC…`;
      // keep=1: the PC keeps its copy until the share sheet has finished.
      const response = await fetch(`${downloadUrl(item.id)}?keep=1`, { credentials: "same-origin" });
      if (!response.ok) continue; // canceled or expired meanwhile
      const blob = await response.blob();
      if (run !== photos.run) return;
      photos.files.push(new File([blob], item.file.name, { type: item.file.mime }));
      photos.ids.push(item.id);
    }
    if (!photos.files.length) {
      status.textContent = "These files are no longer available.";
    } else if (!navigator.canShare({ files: photos.files })) {
      status.textContent = "This phone cannot save these to Photos. Close this and use Download instead.";
    } else {
      await sharePhotos();
    }
  } catch (error) {
    if (run !== photos.run) return;
    if (error instanceof AuthError) closePhotos();
    else status.textContent = "Could not get the files. Close this and try again.";
  }
}

async function showForHolding(items, run) {
  const view = $("photos-view");
  for (const item of items) {
    let src = downloadUrl(item.id, true);
    if (!isPreviewableImage(item.file.mime)) { // such as HEIC
      const response = await fetch(`${downloadUrl(item.id)}?keep=1`, { credentials: "same-origin" });
      if (run !== photos.run) return;
      if (!response.ok) continue;
      src = URL.createObjectURL(await response.blob());
      photos.urls.push(src);
    }
    if (run !== photos.run) return;
    view.append(el("img", { src, alt: item.file.name }));
    photos.ids.push(item.id);
  }
  const many = photos.ids.length > 1;
  $("photos-status").textContent = photos.ids.length
    ? `Not saved yet. Press and hold ${many ? "each photo" : "the photo"} below until a menu appears, then tap "Save to Photos".`
    : "These files are no longer available.";
  $("photos-done").hidden = !photos.ids.length;
}

async function finishHolding() {
  if (!window.confirm(
    "Did you see it in your Photos app? The copy on the host PC will be deleted now.")) return;
  const ids = photos.ids;
  closePhotos();
  try {
    await postJSON("/api/transfers/bulk", { action: "saved", ids });
  } catch (error) { console.warn(error); }
  refreshNow();
}

async function sharePhotos() {
  const run = photos.run;
  const { files, ids } = photos;
  try {
    await navigator.share({ files });
  } catch (_) {
    // The tap was too long ago (large files), or the sheet was dismissed.
    if (run !== photos.run) return;
    const choice = files.length > 1 ? `"Save ${files.length} Items"` : '"Save Image" or "Save Video"';
    $("photos-status").textContent = `Ready. Tap the button, then choose ${choice}.`;
    $("photos-save").hidden = false;
    return;
  }
  if (run === photos.run) closePhotos();
  try {
    await postJSON("/api/transfers/bulk", { action: "saved", ids });
  } catch (error) { console.warn(error); } // the PC's copy then simply expires
  refreshNow();
}

function closePhotos() {
  photos.run += 1; // stops a download that is still going
  clear($("photos-view"));
  photos.urls.forEach((url) => URL.revokeObjectURL(url));
  photos.urls = [];
  photos.files = [];
  photos.ids = [];
  if ($("photos-dialog").open) $("photos-dialog").close();
}

const HTTPS_COOKIE = "imagedrop_https=1";

/* Offer the secure page to iPhones. Once it has worked, go there directly.
   Cookies are shared between both addresses, so this also keeps the session. */
function setUpPhotos(data) {
  if (!isIPhone(navigator)) return;
  if (window.isSecureContext) {
    document.cookie = `${HTTPS_COOKIE}; max-age=31536000; path=/; samesite=lax`;
    return;
  }
  $("photos-setup").hidden = !data.https_port;
  if (!data.https_port) return;
  const link = $("photos-link");
  link.href = `https://${location.hostname}:${data.https_port}/`;
  let tried = true;
  try {
    tried = sessionStorage.getItem("imagedrop.https") === "1";
    sessionStorage.setItem("imagedrop.https", "1");
  } catch (_) { /* without storage, never redirect: it could loop */ }
  if (!tried && document.cookie.includes(HTTPS_COOKIE)) location.replace(link.href);
}

/* -- API ----------------------------------------------------------------- */

async function api(path, options = {}, allowAuthRedirect = true) {
  let response;
  try {
    response = await fetch(path, { credentials: "same-origin", ...options });
  } catch (error) {
    throw new Error("Cannot reach the server. Is the host PC awake?");
  }
  if (response.status === 401) {
    if (allowAuthRedirect) {
      showJoin("The server was restarted or your session ended. Enter the PIN shown on the host PC now.");
    }
    throw new AuthError("Not joined");
  }
  let body = null;
  const type = response.headers.get("content-type") || "";
  if (type.includes("application/json")) body = await response.json().catch(() => null);
  if (!response.ok) {
    throw new Error(body && body.detail ? body.detail : `Request failed (${response.status})`);
  }
  return body;
}

async function postJSON(path, payload) {
  return api(path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
}

/* -- screens ------------------------------------------------------------- */

function showJoin(message = "") {
  clearInterval(state.pollTimer);
  state.pollTimer = null;
  $("app-view").hidden = true;
  $("join-view").hidden = false;
  document.title = "image-drop";
  alerts.knownDevices = null; // whoever is there on rejoining is not news
  const err = $("join-error");
  if (message) { err.textContent = message; err.hidden = false; }
  else err.hidden = true;
  const nameInput = $("join-name");
  if (!nameInput.value) nameInput.value = storedName();
  if (nameInput.value) $("join-pin").focus();
  else nameInput.focus();
}

function showApp() {
  $("join-view").hidden = true;
  $("app-view").hidden = false;
}

function startApp(data) {
  showApp();
  setUpPhotos(data);
  applyState(data);
  if (!state.pollTimer) {
    state.pollTimer = setInterval(poll, 2000);
  }
  if (!state.countdownTimer) {
    state.countdownTimer = setInterval(updateCountdowns, 1000);
  }
}

/* -- naming -------------------------------------------------------------- */

function detectBaseName() {
  const ua = navigator.userAgent || "";
  let base = "Device";
  if (/iPhone/i.test(ua)) base = "iPhone";
  else if (/iPad/i.test(ua)) base = "iPad";
  else if (/Android/i.test(ua)) base = /Tablet|SM-T|Nexus 7|Nexus 9/i.test(ua) ? "Android tablet" : "Android phone";
  else if (/Windows/i.test(ua)) base = "Windows PC";
  else if (/Macintosh|Mac OS X/i.test(ua)) base = "Mac";
  else if (/Linux/i.test(ua)) base = "Linux device";
  return base;
}

function randomCode() {
  const chars = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789";
  let out = "";
  const values = new Uint32Array(2);
  (crypto.getRandomValues ? crypto.getRandomValues(values) : values.fill(Math.random() * 1e9));
  for (const value of values) out += chars[value % chars.length];
  return out;
}

function storedName() {
  try {
    const saved = localStorage.getItem("imagedrop.name");
    if (saved && saved.trim()) return saved.trim();
  } catch (_) { /* storage unavailable */ }
  return `${detectBaseName()} ${randomCode()}`;
}

function rememberName(name) {
  try { localStorage.setItem("imagedrop.name", name); } catch (_) { /* ignore */ }
}

/* -- state --------------------------------------------------------------- */

function applyState(data) {
  if (state.stopped) return; // a late answer from before the stop
  if (pageIsOutdated(data.version)) { location.reload(); return; }
  state.me = data.me;
  state.devices = data.devices || [];
  state.incoming = data.incoming || [];
  state.outgoing = data.outgoing || [];
  state.history = data.history || [];
  state.room = data.room || null;
  state.serverOffset = Number(data.server_now) - Date.now() / 1000;

  $("my-name").textContent = state.me.name;
  $("rename-btn").title = `Rename "${state.me.name}"`;

  const onlineCount = state.devices.filter((d) => d.online).length;
  $("online-pill").textContent = `${onlineCount} online`;
  $("online-pill").classList.remove("bad");

  renderHostPanel();
  renderRecipients();
  renderIncoming();
  renderOutgoing();
  renderHistory();
  updateCountdowns();
  updateSendState();
  notifyRoom();
}

/* True once the server has a newer page than this tab, unless the person is in
   the middle of something a reload would lose. */
function pageIsOutdated(version) {
  if (!version) return false;
  if (!state.version) state.version = document.documentElement.dataset.version || version;
  return state.version !== version && !state.sending && !state.selectedFiles.length
    && !document.querySelector("dialog[open]");
}

async function poll() {
  // Keep polling in background tabs, or this device would look offline.
  try {
    const data = await api("/api/state");
    state.failures = 0;
    applyState(data);
  } catch (error) {
    if (error instanceof AuthError) return;
    state.failures += 1;
    if (state.failures >= 2) {
      $("online-pill").textContent = "connection lost";
      $("online-pill").classList.add("bad");
    }
  }
}

/* -- incoming alerts ------------------------------------------------------ */

const alerts = {
  audio: null,
  muted: false,
  known: null, // ids of incoming transfers already seen; null until first load
  knownDevices: null, // same for devices in the room
};

/* [frequency, start, length] per note. A soft falling ding-dong for someone
   joining, a bright rising pair, played twice, for a file to answer. */
const CHIMES = {
  join: { wave: "triangle", volume: 0.3, length: 0.8, notes: [[523, 0, 0.5], [392, 0.2, 0.7]] },
  file: {
    wave: "sine", volume: 0.35, length: 1.0,
    notes: [[660, 0, 0.3], [880, 0.15, 0.4], [660, 0.55, 0.3], [880, 0.7, 0.4]],
  },
};

/* Devices that joined since the last look. Someone whose phone slept and came
   back is still known, so only a real join counts. */
function newDevices(known, devices) {
  if (known === null) return [];
  return devices.filter((device) => !device.is_self && !known.has(device.id));
}

/* Pending transfers not seen before. The first load never counts as new, so
   reloading the page does not replay the sound. */
function newArrivals(known, incoming) {
  if (known === null) return [];
  return incoming.filter((item) => item.status === "pending" && !known.has(item.id));
}

function pageTitle(incoming) {
  const waiting = incoming.filter((item) => item.status === "pending").length;
  return waiting ? `(${waiting}) image-drop` : "image-drop";
}

function notifyRoom() {
  const joined = newDevices(alerts.knownDevices, state.devices);
  if (alerts.knownDevices === null) alerts.knownDevices = new Set();
  for (const device of state.devices) alerts.knownDevices.add(device.id);
  for (const device of joined) toast(`${device.name} joined`, "good");
  const fileArrived = notifyIncoming();

  // A sound problem must never look like a connection problem to poll().
  try {
    if (joined.length) playChime("join");
    if (fileArrived) playChime("file", joined.length ? CHIMES.join.length : 0);
  } catch (error) { console.warn(error); }
}

/* Updates the tab title; true when a new file is waiting for an answer. */
function notifyIncoming() {
  document.title = pageTitle(state.incoming);
  const fresh = newArrivals(alerts.known, state.incoming);
  if (alerts.known === null) alerts.known = new Set();
  for (const item of state.incoming) alerts.known.add(item.id);
  return fresh.length > 0;
}

function soundReady() {
  return Boolean(alerts.audio && alerts.audio.state === "running");
}

/* Browsers keep audio suspended until the person interacts with the page. */
function unlockSound() {
  if (alerts.muted) return;
  const AudioContextClass = window.AudioContext || window.webkitAudioContext;
  if (!AudioContextClass) return;
  if (!alerts.audio) {
    // Without this, an iPhone treats the alert as a ringtone and the silent
    // switch mutes it.
    if (navigator.audioSession) navigator.audioSession.type = "playback";
    alerts.audio = new AudioContextClass();
  }
  if (soundReady()) return;
  alerts.audio.resume().catch(() => {});
  // Some iPhones only unlock once something has actually played during a tap.
  const silence = alerts.audio.createBufferSource();
  silence.buffer = alerts.audio.createBuffer(1, 1, 22050);
  silence.connect(alerts.audio.destination);
  silence.start();
}

function playChime(kind, delay = 0) {
  if (alerts.muted) return;
  if (!soundReady() && state.room && state.room.can_chime) {
    // This is the host PC: it can play the sound itself, no click needed.
    setTimeout(() => postJSON("/api/admin/chime", { kind }).catch(() => {}), delay * 1000);
    return;
  }
  unlockSound();
  if (!alerts.audio) return;
  if (soundReady()) { scheduleChime(alerts.audio, kind, delay); return; }
  // resume() may stay pending until a much later tap; do not chime then.
  const asked = Date.now();
  alerts.audio.resume().then(() => {
    if (!alerts.muted && Date.now() - asked < 1500) scheduleChime(alerts.audio, kind, delay);
  }).catch(() => {});
}

function scheduleChime(audio, kind, delay) {
  const chime = CHIMES[kind];
  chime.notes.forEach(([frequency, offset, length]) => {
    const start = audio.currentTime + delay + offset;
    const tone = audio.createOscillator();
    const volume = audio.createGain();
    tone.type = chime.wave;
    tone.frequency.value = frequency;
    volume.gain.setValueAtTime(0.0001, start);
    volume.gain.exponentialRampToValueAtTime(chime.volume, start + 0.02);
    volume.gain.exponentialRampToValueAtTime(0.0001, start + length);
    tone.connect(volume).connect(audio.destination);
    tone.start(start);
    tone.stop(start + length + 0.02);
  });
}

function renderSound() {
  const button = $("sound-btn");
  const label = alerts.muted ? "Sound alerts are off" : "Sound alerts are on";
  button.textContent = alerts.muted ? "🔕" : "🔔";
  button.title = label;
  button.setAttribute("aria-label", label);
  button.setAttribute("aria-pressed", String(!alerts.muted));
}

function toggleSound() {
  alerts.muted = !alerts.muted;
  try { localStorage.setItem("imagedrop.muted", alerts.muted ? "1" : "0"); } catch (_) { /* ignore */ }
  renderSound();
  if (!alerts.muted) playChime("file"); // let the person hear what it sounds like
}

function initSound() {
  try { alerts.muted = localStorage.getItem("imagedrop.muted") === "1"; } catch (_) { /* ignore */ }
  $("sound-btn").addEventListener("click", toggleSound);
  for (const type of ["click", "keydown", "touchend", "pointerup"]) {
    document.addEventListener(type, unlockSound, { capture: true, passive: true });
  }
  renderSound();
}

/* -- host panel ---------------------------------------------------------- */

function renderHostPanel() {
  const panel = $("host-panel");
  if (!state.room) { panel.hidden = true; return; }
  panel.hidden = false;
  $("stop-server").hidden = !state.room.can_stop;
  const sig = `${state.room.pin}|${state.room.url}`;
  if (state.signatures.host !== sig) {
    state.signatures.host = sig;
    $("host-pin").textContent = state.room.pin;
    $("host-url").textContent = state.room.url;
    const qrSrc = state.room.qr || "/api/qr";
    $("host-qr-img").src = `${qrSrc}?pin=${encodeURIComponent(state.room.pin)}`;
  }
}

async function stopServer() {
  if (!window.confirm(
    "Stop the server? Everyone is disconnected and unfinished transfers are canceled.")) return;
  const button = $("stop-server");
  button.disabled = true;
  try {
    await postJSON("/api/admin/stop", {});
    clearInterval(state.pollTimer);
    clearInterval(state.countdownTimer);
    state.stopped = true;
    document.title = "Server stopped";
    $("app-view").hidden = true;
    $("stopped-view").hidden = false;
  } catch (error) {
    if (!(error instanceof AuthError)) toast(error.message, "bad");
    button.disabled = false;
  }
}

/* -- recipients ---------------------------------------------------------- */

function renderRecipients() {
  const others = state.devices
    .filter((d) => d.online && !d.is_self)
    .sort((a, b) => (b.is_host - a.is_host) || a.name.localeCompare(b.name));
  const sig = JSON.stringify(others.map((d) => [d.id, d.name, d.is_host]));
  if (state.signatures.recipients === sig) return;
  state.signatures.recipients = sig;

  const list = $("recipient-list");
  const checked = new Set(
    Array.from(list.querySelectorAll("input:checked")).map((input) => input.value)
  );
  clear(list);

  $("recipients-hint").textContent = others.length ? "" : "No other devices online yet";

  for (const device of others) {
    const input = el("input", { type: "checkbox", value: device.id });
    input.checked = checked.has(device.id);
    input.addEventListener("change", updateSendState);
    const label = el("label", {}, [
      input,
      el("span", { class: "device-icon", text: device.is_host ? "▣" : "•" }),
      el("span", { class: "rname", text: device.name, title: device.name }),
      device.is_host ? el("span", { class: "host-tag", text: "host" }) : null,
    ]);
    list.append(el("li", {}, [label]));
  }
  updateSendState();
}

function chosenRecipients() {
  return Array.from($("recipient-list").querySelectorAll("input:checked"))
    .map((input) => input.value);
}

/* -- incoming ------------------------------------------------------------ */

function renderIncoming() {
  const sig = JSON.stringify(state.incoming);
  const list = $("incoming-list");
  const empty = $("incoming-empty");
  const count = $("incoming-count");

  count.textContent = String(state.incoming.length);
  count.hidden = state.incoming.length === 0;
  empty.hidden = state.incoming.length > 0;
  if (state.signatures.incoming === sig) return;
  state.signatures.incoming = sig;
  // Rebuilding the list must not throw keyboard users back to the page top.
  const focused = list.contains(document.activeElement) ? document.activeElement : null;
  const focusKey = focused && focused.getAttribute("data-key");
  const focusBatch = focused && focused.closest("[data-batch]");
  const batchKey = focusBatch && `all:${focusBatch.getAttribute("data-batch")}`;
  clear(list);

  for (const batch of groupBatches(state.incoming)) {
    list.append(batch.length > 1 ? batchCard(batch) : incomingCard(batch[0]));
  }
  if (focused) {
    const nodes = Array.from(list.querySelectorAll("[data-key]"));
    const find = (key) => nodes.find((node) => !node.hidden && node.getAttribute("data-key") === key);
    const target = find(focusKey) || find(batchKey);
    if (target) target.focus({ preventScroll: true });
  }
}

/* -- batches: pick some files, accept or download them together ----------- */

function groupBatches(items) {
  const groups = new Map();
  for (const item of items) {
    if (!groups.has(item.batch_id)) groups.set(item.batch_id, []);
    groups.get(item.batch_id).push(item);
  }
  return Array.from(groups.values());
}

function pickedIn(batch, unpicked) {
  const picked = batch.filter((item) => !unpicked.has(item.id));
  return {
    picked,
    all: picked.length === batch.length,
    some: picked.length > 0,
    pending: picked.filter((item) => item.status === "pending").map((item) => item.id),
    accepted: picked.filter((item) => item.status === "accepted").map((item) => item.id),
  };
}

function zipUrl(batchId, ids) {
  return `/api/batches/${encodeURIComponent(batchId)}/zip?ids=${ids.join(",")}`;
}

function batchCard(batch) {
  const size = batch.reduce((sum, item) => sum + item.file.size, 0);
  const id = batch[0].batch_id;
  const selectAll = el("input", {
    type: "checkbox", "data-key": `all:${id}`,
    "aria-label": `Select all ${batch.length} files from ${batch[0].peer.name}`,
  });
  const accept = el("button", { class: "btn primary small", type: "button", "data-key": `accept:${id}` });
  const decline = el("button", { class: "btn danger small", type: "button", "data-key": `decline:${id}` });
  const zip = el("a", { class: "btn primary small", target: "_blank", rel: "noopener", "data-key": `zip:${id}` });
  const photosOf = () => pickedIn(batch, state.unpicked).picked.filter(isSavable);
  // Photos that can go to Photos are accepted by that button instead.
  const toAccept = () => pickedIn(batch, state.unpicked).picked
    .filter((item) => item.status === "pending" && !isSavable(item))
    .map((item) => item.id);
  const save = el("button", {
    class: "btn primary small", type: "button", "data-key": `photos:${id}`,
    onclick: () => saveToPhotos(photosOf()),
  });
  const hint = el("span", { class: "muted small", text: "Tick the files you want." });
  const boxes = [];

  const refresh = () => {
    const picked = pickedIn(batch, state.unpicked);
    selectAll.checked = picked.all;
    selectAll.indeterminate = picked.some && !picked.all;
    const savable = photosOf().length;
    save.hidden = savable === 0;
    save.textContent = `Save ${savable} to Photos`;
    const others = toAccept().length;
    accept.hidden = others === 0;
    decline.hidden = picked.pending.length === 0;
    accept.textContent = others === picked.pending.length
      ? `Accept selected (${others})` : `Accept other files (${others})`;
    decline.textContent = `Decline selected (${picked.pending.length})`;
    // One file has its own Download button already.
    zip.hidden = picked.accepted.length < 2;
    zip.textContent = `Download ${picked.accepted.length} as zip`;
    zip.setAttribute("href", zipUrl(id, picked.accepted));
    hint.hidden = picked.some;
  };
  const pick = (fileId, on) => {
    if (on) state.unpicked.delete(fileId);
    else state.unpicked.add(fileId);
  };

  // A double click would ask for files the first download already used up.
  let lastZip = 0;
  zip.addEventListener("click", (event) => {
    if (Date.now() - lastZip < 3000) { event.preventDefault(); return; }
    lastZip = Date.now();
    toast("Preparing your zip…");
  });

  selectAll.addEventListener("change", () => {
    const on = selectAll.checked;
    batch.forEach((item, index) => { pick(item.id, on); boxes[index].checked = on; });
    refresh();
  });
  accept.addEventListener("click", () =>
    actBulk(accept, "accept", toAccept()));
  decline.addEventListener("click", () =>
    actBulk(decline, "decline", pickedIn(batch, state.unpicked).pending));

  const files = batch.map((item) => {
    const box = el("input", {
      type: "checkbox", class: "pick", "data-key": `pick:${item.id}`, "aria-label": `Select ${item.file.name}`,
    });
    box.checked = !state.unpicked.has(item.id);
    box.addEventListener("change", () => { pick(item.id, box.checked); refresh(); });
    boxes.push(box);
    return incomingCard(item, box);
  });

  refresh();
  return el("li", { class: "batch", "data-batch": id }, [
    el("div", { class: "batch-bar" }, [
      el("label", { class: "batch-all" }, [
        selectAll,
        el("span", { text: `${batch.length} files from ${batch[0].peer.name} · ${fmtBytes(size)}` }),
      ]),
      el("div", { class: "transfer-actions" }, [save, accept, decline, zip, hint]),
    ]),
    el("ul", { class: "transfer-list" }, files),
  ]);
}

async function actBulk(button, action, ids) {
  const files = `${ids.length} file${ids.length === 1 ? "" : "s"}`;
  if (action === "decline" && !window.confirm(
    `Decline ${files}? The sender will be told and the files will be deleted.`)) return;
  button.disabled = true;
  try {
    const result = await postJSON("/api/transfers/bulk", { action, ids });
    const verb = action === "accept" ? "Accepted" : "Declined";
    const skipped = result.skipped ? `, ${result.skipped} no longer available` : "";
    toast(`${verb} ${result.done}${skipped}`, result.done ? "good" : "bad");
    await refreshNow();
  } catch (error) {
    if (!(error instanceof AuthError)) toast(error.message, "bad");
  }
  button.disabled = false;
}

function incomingCard(item, pickBox = null) {
  const file = item.file;
  const kind = fileKind(file.mime, file.name);
  const card = el("li", { class: "transfer" });

  let thumb;
  if (item.status !== "expired" && state.me) {
    if (kind === "image") {
      thumb = el("img", {
        class: "thumb", loading: "lazy", alt: "",
        src: downloadUrl(item.id, true),
      });
    } else if (kind === "video") {
      thumb = el("video", {
        class: "thumb", muted: "", playsinline: "", preload: "metadata",
        src: `${downloadUrl(item.id, true)}#t=0.1`,
      });
    } else {
      thumb = el("div", { class: "thumb" }, [el("span", { class: "filetype", text: kind })]);
    }
  } else {
    thumb = el("div", { class: "thumb" }, [el("span", { class: "filetype", text: kind })]);
  }
  const meta = el("span", { class: "meta" }, [
    "from ", item.peer.name, " · ", fmtBytes(file.size), " · ",
    "expires in ", el("span", { "data-expires": String(item.expires_at), text: timeLeft(item.expires_at) }),
  ]);

  const head = el("div", { class: "transfer-head" }, [
    pickBox,
    thumb,
    el("div", { class: "transfer-title" }, [
      el("span", { class: "name", text: file.name, title: file.name }),
      meta,
    ]),
    statusChip(item.status),
  ]);

  card.append(head);

  if (item.message) card.append(el("div", { class: "transfer-msg", text: item.message }));

  const actions = el("div", { class: "transfer-actions" });
  if (isSavable(item)) {
    actions.append(el("button", {
      class: "btn primary small", type: "button", text: "Save to Photos", "data-key": `photos:${item.id}`,
      onclick: () => saveToPhotos([item]),
    }));
  }
  if (item.status === "pending") {
    const acceptBtn = el("button", { class: "btn primary small", type: "button", text: "Accept", "data-key": `accept:${item.id}` });
    acceptBtn.addEventListener("click", () => act(acceptBtn, `/api/transfers/${item.id}/accept`, "Accepted"));
    const declineBtn = el("button", { class: "btn danger small", type: "button", text: "Decline", "data-key": `decline:${item.id}` });
    declineBtn.addEventListener("click", () =>
      act(declineBtn, `/api/transfers/${item.id}/decline`, "Declined",
        "Decline this transfer? The sender will be told and the file will be deleted.")
    );
    // Where a photo can go to Photos, that button accepts it too.
    if (!isSavable(item)) actions.append(acceptBtn);
    actions.append(declineBtn);
  } else if (item.status === "accepted") {
    actions.append(el("a", {
      class: "btn primary small", href: downloadUrl(item.id),
      target: "_blank", rel: "noopener", text: isIPhone(navigator) ? "Save to Files" : "Download",
    }));
  }

  if (isPlayable(file.mime) && item.status !== "expired") {
    actions.append(el("a", {
      class: "btn ghost small", href: downloadUrl(item.id, true),
      target: "_blank", rel: "noopener", text: "Preview",
    }));
  }

  if (actions.childNodes.length) card.append(actions);
  return card;
}

async function act(button, path, successMessage, confirmMessage = "") {
  if (confirmMessage && !window.confirm(confirmMessage)) return;
  button.disabled = true;
  try {
    await postJSON(path, {});
    toast(successMessage, "good");
    await refreshNow();
  } catch (error) {
    if (!(error instanceof AuthError)) toast(error.message, "bad");
    button.disabled = false;
  }
}

/* -- outgoing ------------------------------------------------------------ */

function renderOutgoing() {
  const sig = JSON.stringify(state.outgoing);
  const list = $("outgoing-list");
  const empty = $("outgoing-empty");
  const count = $("outgoing-count");

  count.textContent = String(state.outgoing.length);
  count.hidden = state.outgoing.length === 0;
  empty.hidden = state.outgoing.length > 0;
  if (state.signatures.outgoing === sig) return;
  state.signatures.outgoing = sig;
  clear(list);

  for (const item of state.outgoing) list.append(outgoingCard(item));
}

function outgoingCard(item) {
  const file = item.file;
  const card = el("li", { class: "transfer" });
  const head = el("div", { class: "transfer-head" }, [
    el("div", { class: "thumb" }, [el("span", { class: "filetype", text: fileKind(file.mime, file.name) })]),
    el("div", { class: "transfer-title" }, [
      el("span", { class: "name", text: file.name, title: file.name }),
      el("span", { class: "meta" }, ["to ", item.peer.name, " · ", fmtBytes(file.size), " · ", "expires in ", el("span", { "data-expires": String(item.expires_at), text: timeLeft(item.expires_at) })]),
    ]),
    statusChip(item.status),
  ]);
  card.append(head);
  if (item.message) card.append(el("div", { class: "transfer-msg", text: item.message }));

  if (item.status === "pending" || item.status === "accepted") {
    const cancelBtn = el("button", { class: "btn danger small", type: "button", text: "Cancel" });
    cancelBtn.addEventListener("click", () =>
      act(cancelBtn, `/api/transfers/${item.id}/cancel`, "Canceled",
        "Cancel this send? The staged file will be deleted.")
    );
    card.append(el("div", { class: "transfer-actions" }, [cancelBtn]));
  }
  return card;
}

/* -- history ------------------------------------------------------------- */

function renderHistory() {
  const sig = JSON.stringify(state.history);
  const list = $("history-list");
  const empty = $("history-empty");
  empty.hidden = state.history.length > 0;
  if (state.signatures.history === sig) return;
  state.signatures.history = sig;
  clear(list);

  const recent = state.history.slice(0, 30);
  for (const item of recent) {
    const arrow = item.direction === "in" ? "↓" : "↑";
    const peer = item.direction === "in" ? `from ${item.peer.name}` : `to ${item.peer.name}`;
    const row = [
      el("span", { class: "hname", text: `${arrow} ${item.file.name}` }),
      el("span", { class: "muted small", text: `${peer} · ${STATUS_LABEL[item.status] || item.status}` }),
      el("span", { class: "htime", text: fmtAgo(item.resolved_at || item.created_at) }),
    ];
    list.append(el("li", {}, row));
  }
}

/* -- countdowns ---------------------------------------------------------- */

function updateCountdowns() {
  for (const node of document.querySelectorAll("[data-expires]")) {
    const expires = Number(node.getAttribute("data-expires"));
    const text = timeLeft(expires);
    if (node.textContent !== text) node.textContent = text;
  }
}

/* -- file selection ------------------------------------------------------ */

function addFiles(fileList) {
  for (const file of Array.from(fileList || [])) {
    if (!file) continue;
    const duplicate = state.selectedFiles.some(
      (entry) => entry.file.name === file.name && entry.file.size === file.size && entry.file.lastModified === file.lastModified
    );
    if (!duplicate) state.selectedFiles.push({ file });
  }
  renderSelectedFiles();
}

function renderSelectedFiles() {
  const list = $("selected-files");
  clear(list);
  list.hidden = state.selectedFiles.length === 0;

  state.selectedFiles.forEach((entry, index) => {
    const remove = el("button", {
      class: "icon-btn", type: "button", title: "Remove", "aria-label": `Remove ${entry.file.name}`,
      text: "✕",
    });
    remove.addEventListener("click", () => {
      state.selectedFiles.splice(index, 1);
      renderSelectedFiles();
    });
    list.append(el("li", {}, [
      el("span", { class: "fname", text: entry.file.name, title: entry.file.name }),
      el("span", { class: "fsize", text: fmtBytes(entry.file.size) }),
      remove,
    ]));
  });
  updateSendState();
}

function updateSendState() {
  const hasFiles = state.selectedFiles.length > 0;
  const hasRecipients = chosenRecipients().length > 0;
  const button = $("send-btn");
  button.disabled = state.sending || !hasFiles || !hasRecipients;
  if (state.sending) button.textContent = "Sending…";
  else if (hasFiles) {
    const count = state.selectedFiles.length;
    button.textContent = `Send ${count} file${count === 1 ? "" : "s"}`;
  } else button.textContent = "Send";
}

/* -- sending ------------------------------------------------------------- */

let activeUpload = null;

function setUploading(active) {
  state.sending = active;
  $("upload-progress").hidden = !active;
  $("cancel-upload").hidden = !active;
  if (!active) $("upload-progress-bar").style.width = "0%";
  updateSendState();
}

function sendFiles() {
  if (state.sending) return;
  if (!state.selectedFiles.length) { toast("Pick at least one file", "bad"); return; }

  const online = new Set(
    state.devices.filter((d) => d.online && !d.is_self).map((d) => d.id)
  );
  const recipients = chosenRecipients().filter((id) => online.has(id));
  if (!recipients.length) {
    toast("Those devices are offline now — pick another", "bad");
    return;
  }

  const form = new FormData();
  for (const entry of state.selectedFiles) form.append("files", entry.file, entry.file.name);
  form.append("recipients", JSON.stringify(recipients));
  form.append("message", $("message").value.trim());

  const bar = $("upload-progress-bar");
  bar.style.width = "0%";
  setUploading(true);

  const xhr = new XMLHttpRequest();
  activeUpload = xhr;
  xhr.open("POST", "/api/send");
  xhr.upload.onprogress = (event) => {
    if (event.lengthComputable) {
      bar.style.width = `${Math.round((event.loaded / event.total) * 100)}%`;
    }
  };
  const finish = () => {
    if (activeUpload !== xhr) return false;
    activeUpload = null;
    setUploading(false);
    return true;
  };
  xhr.onload = () => {
    if (!finish()) return;
    let body = null;
    try { body = JSON.parse(xhr.responseText); } catch (_) { /* not JSON */ }
    if (xhr.status === 200 && body) {
      const targetCount = recipients.length;
      toast(`Sent ${body.files.length} file${body.files.length === 1 ? "" : "s"} to ${targetCount} device${targetCount === 1 ? "" : "s"}`, "good");
      state.selectedFiles = [];
      $("message").value = "";
      $("input-files").value = "";
      $("input-camera").value = "";
      renderSelectedFiles();
      refreshNow();
    } else if (xhr.status === 401) {
      showJoin("Your session expired — enter the PIN to rejoin.");
    } else {
      toast((body && body.detail) || `Upload failed (${xhr.status})`, "bad");
    }
  };
  xhr.onerror = () => {
    if (!finish()) return;
    toast("Upload failed — connection lost", "bad");
  };
  xhr.onabort = () => {
    if (!finish()) return;
    toast("Upload canceled");
  };
  xhr.ontimeout = () => {
    if (!finish()) return;
    toast("Upload timed out", "bad");
  };
  xhr.send(form);
}

async function refreshNow() {
  try {
    const data = await api("/api/state");
    applyState(data);
  } catch (error) {
    if (!(error instanceof AuthError)) console.warn(error);
  }
}

/* -- rename dialog ------------------------------------------------------- */

function openRename() {
  const dialog = $("rename-dialog");
  $("rename-input").value = state.me ? state.me.name : storedName();
  if (typeof dialog.showModal === "function") dialog.showModal();
  else {
    const name = prompt("Rename this device", $("rename-input").value);
    if (name) doRename(name);
  }
  $("rename-input").focus();
  $("rename-input").select();
}

async function doRename(rawName) {
  const name = (rawName || "").trim();
  if (!name || !state.me) return;
  try {
    await postJSON("/api/device/rename", { name });
    state.me.name = name;
    $("my-name").textContent = name;
    rememberName(name);
    toast("Device renamed", "good");
    refreshNow();
  } catch (error) {
    if (!(error instanceof AuthError)) toast(error.message, "bad");
  }
}

/* -- boot ---------------------------------------------------------------- */

async function boot() {
  initSound(); // before joining, so the tap on "Join" also unlocks audio
  $("join-name").value = storedName();

  $("join-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const name = $("join-name").value.trim() || storedName();
    const pin = $("join-pin").value.trim();
    const button = $("join-submit");
    $("join-error").hidden = true;
    button.disabled = true;
    button.textContent = "Joining…";
    try {
      const response = await fetch("/api/join", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ pin, name }),
      });
      const body = await response.json().catch(() => null);
      if (!response.ok) throw new Error((body && body.detail) || "Could not join");
      rememberName(name);
      $("join-pin").value = "";
      const data = await api("/api/state");
      startApp(data);
    } catch (error) {
      const err = $("join-error");
      err.textContent = error.message;
      err.hidden = false;
      $("join-pin").select();
    } finally {
      button.disabled = false;
      button.textContent = "Join the room";
    }
  });

  // Host one-time link: /?host=TOKEN
  const params = new URLSearchParams(location.search);
  const hostToken = params.get("host");
  let joinMessage = "";
  if (hostToken) {
    try {
      const response = await fetch("/api/join-host", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ token: hostToken }),
      });
      if (response.ok) {
        history.replaceState(null, "", location.pathname);
      } else {
        joinMessage = "That host link is no longer valid — use the room PIN instead.";
      }
    } catch (_) {
      joinMessage = "Could not reach the host PC.";
    }
  }

  // Existing session?
  try {
    const data = await api("/api/state", {}, false);
    startApp(data);
  } catch (error) {
    showJoin(error instanceof AuthError ? joinMessage : error.message);
  }

  // Wire up UI
  $("rename-btn").addEventListener("click", openRename);
  $("rename-cancel").addEventListener("click", () => $("rename-dialog").close());
  $("rename-form").addEventListener("submit", (event) => {
    event.preventDefault();
    doRename($("rename-input").value);
    $("rename-dialog").close();
  });

  const dropzone = $("dropzone");
  dropzone.addEventListener("click", () => $("input-files").click());
  dropzone.addEventListener("keydown", (event) => {
    if (event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      $("input-files").click();
    }
  });
  for (const type of ["dragenter", "dragover"]) {
    dropzone.addEventListener(type, (event) => {
      event.preventDefault();
      dropzone.classList.add("drag");
    });
  }
  for (const type of ["dragleave", "drop"]) {
    dropzone.addEventListener(type, (event) => {
      event.preventDefault();
      dropzone.classList.remove("drag");
    });
  }
  dropzone.addEventListener("drop", (event) => {
    if (event.dataTransfer && event.dataTransfer.files) addFiles(event.dataTransfer.files);
  });

  $("pick-files").addEventListener("click", () => $("input-files").click());
  $("pick-camera").addEventListener("click", () => $("input-camera").click());
  $("input-files").addEventListener("change", (event) => {
    addFiles(event.target.files);
    event.target.value = "";
  });
  $("input-camera").addEventListener("change", (event) => {
    addFiles(event.target.files);
    event.target.value = "";
  });

  $("stop-server").addEventListener("click", stopServer);
  $("photos-save").addEventListener("click", sharePhotos);
  $("photos-done").addEventListener("click", finishHolding);
  $("photos-cancel").addEventListener("click", closePhotos);
  $("photos-dialog").addEventListener("cancel", closePhotos); // Escape key

  $("send-btn").addEventListener("click", sendFiles);
  $("cancel-upload").addEventListener("click", () => {
    if (activeUpload) activeUpload.abort();
  });

  // Dropping a file anywhere outside the zone must not navigate the page.
  for (const type of ["dragover", "drop"]) {
    document.addEventListener(type, (event) => event.preventDefault());
  }

  $("history-toggle").addEventListener("click", () => {
    const button = $("history-toggle");
    const open = button.getAttribute("aria-expanded") === "true";
    button.setAttribute("aria-expanded", open ? "false" : "true");
    $("history-body").hidden = open;
  });

  document.addEventListener("visibilitychange", () => {
    // Not on the join screen: a 401 there would wipe its message and focus.
    if (document.hidden) return;
    // iPhones pause audio when the screen locks; pick it up again.
    if (alerts.audio && !soundReady()) alerts.audio.resume().catch(() => {});
    if (!$("app-view").hidden) refreshNow();
  });

}

document.addEventListener("DOMContentLoaded", boot);
