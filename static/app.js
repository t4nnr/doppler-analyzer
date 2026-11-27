"use strict";
// Doppler Analyzer front end. Plain JS, no build step.

const $ = (id) => document.getElementById(id);
const S = { res: null, jobId: null, sel: 0, view: null, img: null, adsb: null, adsbSel: null, seed: null, config: {} };

// ------------------------------------------------------------------ helpers
const show = (el, on = true) => el.classList.toggle("hidden", !on);
function busy(on, text) { show($("busy"), on); if (text) $("busy-text").textContent = text; }
function err(msg) { $("error").textContent = msg || ""; show($("error"), !!msg); }
async function api(path, opts) {
  const r = await fetch(path, opts);
  let j = null;
  try { j = await r.json(); } catch { /* not json */ }
  if (!r.ok) throw new Error((j && (j.detail?.[0]?.msg || j.detail)) || `Request failed (${r.status})`);
  return j;
}
const num = (id) => { const v = $(id).value; return v === "" ? null : Number(v); };
function settings() {
  return { fmin: num("fmin") ?? 60, fmax: num("fmax") ?? 4000, temp_c: num("temp"),
           suppress_steady: $("steady").checked, max_slope_hz_s: num("slope") ?? 600 };
}
const SPEED = { kt: [1 / 0.514444, "kt"], kmh: [3.6, "km/h"], mph: [2.236936, "mph"], ms: [1, "m/s"] };
const DIST = { m: [1, "m"], ft: [3.28084, "ft"] };
function fmtSpeed(ms, dp = 0) { const [k, u] = SPEED[$("u-speed").value]; return `${(ms * k).toFixed(dp)} ${u}`; }
function fmtDist(m) { const [k, u] = DIST[$("u-dist").value]; const v = m * k; return v >= 10000 ? `${(v / (u === "m" ? 1000 : 5280)).toFixed(2)} ${u === "m" ? "km" : "mi"}` : `${Math.round(v)} ${u}`; }
function fmtT(s) { if (s == null || isNaN(s)) return "–"; const m = Math.floor(s / 60); const r = s - m * 60; return m ? `${m}:${r.toFixed(1).padStart(4, "0")}` : `${r.toFixed(2)} s`; }
const esc = (x) => String(x ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
const pm = (x, f) => (x == null || !isFinite(x) ? "" : `± ${f(x)}`);

// ------------------------------------------------------------------ tabs + inputs
document.querySelectorAll(".tab").forEach((b) => b.addEventListener("click", () => {
  document.querySelectorAll(".tab").forEach((x) => x.classList.toggle("active", x === b));
  ["file", "link", "mic"].forEach((t) => show($("tab-" + t), b.dataset.tab === t));
}));

const drop = $("drop");
["dragenter", "dragover"].forEach((e) => drop.addEventListener(e, (ev) => { ev.preventDefault(); drop.classList.add("over"); }));
["dragleave", "drop"].forEach((e) => drop.addEventListener(e, (ev) => { ev.preventDefault(); drop.classList.remove("over"); }));
drop.addEventListener("drop", (ev) => { if (ev.dataTransfer.files[0]) uploadFile(ev.dataTransfer.files[0]); });
$("file").addEventListener("change", (ev) => { if (ev.target.files[0]) uploadFile(ev.target.files[0]); });

async function uploadFile(file, extra = {}) {
  err(); busy(true, `Analyzing ${file.name || "recording"}…`);
  try {
    const fd = new FormData();
    fd.append("file", file, file.name || "recording.webm");
    const st = settings();
    for (const [k, v] of Object.entries({ ...st, ...extra })) if (v != null) fd.append(k, v);
    setResult(await api("/api/analyze", { method: "POST", body: fd }));
  } catch (e) { err(e.message); } finally { busy(false); }
}

$("fetch").addEventListener("click", async () => {
  const url = $("url").value.trim();
  if (!url) return err("Paste a link first.");
  err(); busy(true, "Downloading the audio and analyzing it. Long videos can take a minute…");
  try {
    setResult(await api("/api/fetch", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ url, ...settings() }) }));
  } catch (e) { err(e.message); } finally { busy(false); }
});

async function reanalyze(seed) {
  if (!S.jobId) return;
  err(); busy(true, seed ? "Following the line you picked…" : "Re-analyzing…");
  try {
    const body = { job_id: S.jobId, ...settings() };
    if (seed) { body.seed_t = seed[0]; body.seed_f = seed[1]; }
    S.seed = seed || null;
    setResult(await api("/api/reanalyze", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) }), true);
  } catch (e) { err(e.message); } finally { busy(false); }
}
["fmin", "fmax", "temp", "slope", "steady"].forEach((id) => $(id).addEventListener("change", () => S.jobId && reanalyze(S.seed)));

// ------------------------------------------------------------------ live microphone
let mic = null;
$("mic-start").addEventListener("click", async () => {
  err();
  try {
    const stream = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: false, noiseSuppression: false, autoGainControl: false } });
    const ctx = new AudioContext();
    const src = ctx.createMediaStreamSource(stream);
    const an = ctx.createAnalyser(); an.fftSize = 8192; an.smoothingTimeConstant = 0;
    src.connect(an);
    const rec = new MediaRecorder(stream);
    const chunks = [];
    rec.ondataavailable = (e) => e.data.size && chunks.push(e.data);
    mic = { stream, ctx, an, rec, chunks, start: null, raf: 0 };
    rec.onstart = () => { mic.start = Date.now(); };
    mic.rows = []; mic.poll = setInterval(pollLive, 5000); setTimeout(pollLive, 1500);
    rec.start(1000);
    navigator.geolocation?.getCurrentPosition((p) => setLocation(p.coords), () => {}, { enableHighAccuracy: true, timeout: 15000 });
    $("mic-start").disabled = true; $("mic-stop").disabled = false;
    drawLive();
  } catch (e) { err("Could not open the microphone: " + e.message); }
});
$("mic-stop").addEventListener("click", () => {
  if (!mic) return;
  const m = mic; mic = null;
  cancelAnimationFrame(m.raf); clearInterval(m.poll);
  pollLive(m);
  m.rec.onstop = () => {
    m.stream.getTracks().forEach((t) => t.stop()); m.ctx.close();
    const blob = new Blob(m.chunks, { type: m.rec.mimeType || "audio/webm" });
    const ext = (m.rec.mimeType || "").includes("mp4") ? "m4a" : (m.rec.mimeType || "").includes("ogg") ? "ogg" : "webm";
    const file = new File([blob], `microphone.${ext}`, { type: blob.type });
    S.pendingRows = m.rows;
    uploadFile(file, { source: "mic", start_time_unix: m.start / 1000 });
  };
  m.rec.stop();
  $("mic-start").disabled = false; $("mic-stop").disabled = true; $("mic-status").textContent = "";
});
const LIVE = ["adsbfi", "adsblol"];
async function pollLive(m = mic) {
  // Collect real positions of nearby aircraft while recording, so matching uses actual tracks.
  if (!m) return;
  const lat = num("lat"), lon = num("lon"), src = LIVE.includes($("src").value) ? $("src").value : "adsbfi";
  if (lat == null || lon == null) return;
  try {
    const j = await api(`/api/adsb/snapshot?source=${src}&lat=${lat}&lon=${lon}&radius_km=${num("radius") ?? 25}`);
    m.rows.push(...j.rows); m.liveErr = null;
  } catch (e) { m.liveErr = e.message; }
}
function drawLive() {
  if (!mic) return;
  const c = $("live"), g = c.getContext("2d");
  if (c.width !== c.clientWidth) { c.width = c.clientWidth; g.fillStyle = "#000"; g.fillRect(0, 0, c.width, c.height); }
  const an = mic.an, bins = new Float32Array(an.frequencyBinCount);
  an.getFloatFrequencyData(bins);
  const fmax = settings().fmax * 1.2, nyq = mic.ctx.sampleRate / 2;
  const nb = Math.min(bins.length, Math.floor(bins.length * fmax / nyq));
  g.drawImage(c, -2, 0);
  for (let y = 0; y < c.height; y++) {
    const b = Math.floor((1 - y / c.height) * nb);
    const v = Math.max(0, Math.min(1, (bins[b] + 110) / 80));
    g.fillStyle = cmapCss(v); g.fillRect(c.width - 2, y, 2, 1);
  }
  if (mic.start) {
    const n = new Set(mic.rows.map((r) => r.hex)).size;
    $("mic-status").textContent = `Recording ${((Date.now() - mic.start) / 1000).toFixed(0)} s · ` +
      (mic.liveErr ? `ADS-B: ${mic.liveErr}` : num("lat") == null ? "waiting for your location for ADS-B" : `${n} aircraft seen nearby`);
  }
  mic.raf = requestAnimationFrame(drawLive);
}

// ------------------------------------------------------------------ colour map (dark blue → magenta → orange → pale yellow)
const STOPS = [[0, 0, 4], [40, 11, 84], [101, 21, 110], [159, 42, 99], [212, 72, 66], [245, 125, 21], [250, 193, 39], [252, 255, 164]];
const LUT = new Uint8ClampedArray(256 * 3);
for (let i = 0; i < 256; i++) {
  const x = (i / 255) * (STOPS.length - 1), k = Math.min(STOPS.length - 2, Math.floor(x)), f = x - k;
  for (let c = 0; c < 3; c++) LUT[i * 3 + c] = STOPS[k][c] + (STOPS[k + 1][c] - STOPS[k][c]) * f;
}
const cmapCss = (v) => { const i = Math.round(v * 255) * 3; return `rgb(${LUT[i]},${LUT[i + 1]},${LUT[i + 2]})`; };

// ------------------------------------------------------------------ results
function setResult(res, keepView = false) {
  const first = res.job_id !== S.jobId;
  S.res = res; S.jobId = res.job_id; S.sel = res.best ?? 0;
  if (first) {
    S.adsb = null; S.adsbSel = null; $("adsb-results").innerHTML = "";
    S.liveRows = S.pendingRows?.length ? S.pendingRows : null; S.pendingRows = null;
  }
  const sp = res.spectrogram;
  const raw = Uint8Array.from(atob(sp.data), (c) => c.charCodeAt(0));
  const off = document.createElement("canvas"); off.width = sp.width; off.height = sp.height;
  const id = off.getContext("2d").createImageData(sp.width, sp.height);
  for (let t = 0; t < sp.width; t++) for (let f = 0; f < sp.height; f++) {
    const v = raw[t * sp.height + f], p = ((sp.height - 1 - f) * sp.width + t) * 4;
    id.data[p] = LUT[v * 3]; id.data[p + 1] = LUT[v * 3 + 1]; id.data[p + 2] = LUT[v * 3 + 2]; id.data[p + 3] = 255;
  }
  off.getContext("2d").putImageData(id, 0, 0);
  S.img = { canvas: off, ...sp };
  if (!keepView || !S.view) zoomTone();
  show($("result-card")); show($("numbers-card")); show($("adsb-card"));
  const m = res.meta || {};
  $("rec-title").textContent = m.name || (m.source === "mic" ? "Microphone recording" : "Recording");
  $("rec-title").title = m.webpage_url || m.name || "";
  if (first) {
    $("player").src = `/api/audio/${res.job_id}`;
    prefillAdsb(m); srcNote();
  }
  renderChips(); renderStats(); draw();
}

function renderChips() {
  const box = $("track-chips"); box.innerHTML = "";
  S.res.tracks.forEach((tk, i) => {
    const b = document.createElement("button");
    b.className = "chip" + (i === S.sel ? " active" : "");
    b.textContent = tk.fit ? `Tone ${i + 1} · ${Math.round(tk.fit.f0)} Hz` : `Tone ${i + 1}`;
    b.title = "Show this tone line" + (i === S.res.best ? " (best Doppler fit)" : "");
    b.onclick = () => { S.sel = i; S.adsbSel = null; renderChips(); renderStats(); draw(); renderAdsb(); };
    box.appendChild(b);
  });
  if (!S.res.tracks.length) box.textContent = "No tone line found. Try clicking on one.";
}

function zoomTone() {
  const sp = S.res.spectrogram, tk = S.res.tracks[S.sel];
  S.view = { t0: sp.t0, t1: sp.t1, f0: sp.f0, f1: sp.f1 };
  if (tk) {
    const lo = Math.min(...tk.f), hi = Math.max(...tk.f), pad = Math.max(40, (hi - lo) * 0.6);
    S.view.f0 = Math.max(sp.f0, lo - pad); S.view.f1 = Math.min(sp.f1, hi + pad);
  }
}
$("zoom-tone").onclick = () => { zoomTone(); draw(); };
$("zoom-full").onclick = () => { const sp = S.res.spectrogram; S.view = { t0: sp.t0, t1: sp.t1, f0: sp.f0, f1: sp.f1 }; draw(); };

const PAD = { l: 52, r: 10, t: 8, b: 24 };
function geom(c) {
  const w = c.clientWidth, h = c.clientHeight, v = S.view;
  return {
    w, h, x: (t) => PAD.l + ((t - v.t0) / (v.t1 - v.t0)) * (w - PAD.l - PAD.r),
    y: (f) => PAD.t + (1 - (f - v.f0) / (v.f1 - v.f0)) * (h - PAD.t - PAD.b),
    t: (x) => v.t0 + ((x - PAD.l) / (w - PAD.l - PAD.r)) * (v.t1 - v.t0),
    f: (y) => v.f0 + (1 - (y - PAD.t) / (h - PAD.t - PAD.b)) * (v.f1 - v.f0),
  };
}
function setupCanvas(c) {
  const dpr = window.devicePixelRatio || 1, w = c.clientWidth, h = c.clientHeight;
  if (c.width !== Math.round(w * dpr) || c.height !== Math.round(h * dpr)) { c.width = Math.round(w * dpr); c.height = Math.round(h * dpr); }
  const g = c.getContext("2d"); g.setTransform(dpr, 0, 0, dpr, 0, 0); return g;
}
function ticks(a, b, n = 8) {
  const raw = (b - a) / n, mag = 10 ** Math.floor(Math.log10(raw)), st = [1, 2, 5, 10].map((m) => m * mag).find((s) => s >= raw);
  const out = []; for (let v = Math.ceil(a / st) * st; v <= b; v += st) out.push(+v.toFixed(6)); return out;
}

function draw() {
  if (!S.res) return;
  const c = $("spec"), g = setupCanvas(c), G = geom(c), v = S.view, im = S.img;
  g.fillStyle = "#000"; g.fillRect(0, 0, G.w, G.h);
  // image region for current view
  const sx = ((v.t0 - im.t0) / (im.t1 - im.t0)) * im.width, sw = ((v.t1 - v.t0) / (im.t1 - im.t0)) * im.width;
  const sy = ((im.f1 - v.f1) / (im.f1 - im.f0)) * im.height, sh = ((v.f1 - v.f0) / (im.f1 - im.f0)) * im.height;
  g.imageSmoothingEnabled = true;
  g.drawImage(im.canvas, sx, sy, sw, sh, PAD.l, PAD.t, G.w - PAD.l - PAD.r, G.h - PAD.t - PAD.b);
  // axes
  g.fillStyle = "#8b949e"; g.font = "11px system-ui"; g.strokeStyle = "rgba(255,255,255,.12)"; g.lineWidth = 1;
  g.textAlign = "right"; g.textBaseline = "middle";
  for (const f of ticks(v.f0, v.f1, Math.max(3, Math.floor(G.h / 70)))) { const y = G.y(f); g.fillText(`${f} Hz`, PAD.l - 4, y); g.beginPath(); g.moveTo(PAD.l, y); g.lineTo(G.w - PAD.r, y); g.stroke(); }
  g.textAlign = "center"; g.textBaseline = "top";
  for (const t of ticks(v.t0, v.t1, Math.max(3, Math.floor((G.w - PAD.l) / 80)))) { const x = G.x(t); g.fillText(fmtT(t), x, G.h - PAD.b + 5); }
  g.save(); g.beginPath(); g.rect(PAD.l, PAD.t, G.w - PAD.l - PAD.r, G.h - PAD.t - PAD.b); g.clip();
  const tk = S.res.tracks[S.sel];
  // other tracks faint
  S.res.tracks.forEach((o, i) => { if (i !== S.sel) dots(g, G, o, "rgba(57,211,83,.35)", 1.2); });
  if (tk) {
    dots(g, G, tk, "#39d353", 3);
    if (tk.fit_curve) line(g, G, tk.fit_curve.t, tk.fit_curve.f, "#fff", 1.4, [7, 5]);
    if (tk.fit) {
      const x = G.x(tk.fit.t_cpa); g.strokeStyle = "#ff6b6b"; g.setLineDash([5, 4]); g.lineWidth = 1.5;
      g.beginPath(); g.moveTo(x, PAD.t); g.lineTo(x, G.h - PAD.b); g.stroke(); g.setLineDash([]);
      g.fillStyle = "#ff6b6b"; g.textAlign = "left"; g.fillText("closest", x + 4, PAD.t + 4);
    }
  }
  if (S.adsbSel?.curve) line(g, G, S.adsbSel.curve.t, S.adsbSel.curve.f, "#ffb020", 2, [6, 4]);
  if (S.seed) { g.strokeStyle = "#4ea1ff"; g.lineWidth = 2; g.beginPath(); g.arc(G.x(S.seed[0]), G.y(S.seed[1]), 6, 0, 7); g.stroke(); }
  const pt = $("player").currentTime;
  if (pt > 0) { const x = G.x(pt); g.strokeStyle = "#4ea1ff"; g.lineWidth = 1; g.beginPath(); g.moveTo(x, PAD.t); g.lineTo(x, G.h - PAD.b); g.stroke(); }
  g.restore();
  drawLoud();
}
function dots(g, G, tk, col, r) { g.fillStyle = col; for (let i = 0; i < tk.t.length; i++) g.fillRect(G.x(tk.t[i]) - r / 2, G.y(tk.f[i]) - r / 2, r, r); }
function line(g, G, ts, fs, col, w, dash) { g.strokeStyle = col; g.lineWidth = w; g.setLineDash(dash); g.beginPath(); ts.forEach((t, i) => (i ? g.lineTo(G.x(t), G.y(fs[i])) : g.moveTo(G.x(t), G.y(fs[i])))); g.stroke(); g.setLineDash([]); }

function drawLoud() {
  const c = $("loud"), g = setupCanvas(c), L = S.res.loudness, w = c.clientWidth, h = c.clientHeight, v = S.view;
  g.fillStyle = "#0d1117"; g.fillRect(0, 0, w, h);
  if (!L.t.length) return;
  const x = (t) => PAD.l + ((t - v.t0) / (v.t1 - v.t0)) * (w - PAD.l - PAD.r);
  const lo = Math.min(...L.db), hi = Math.max(...L.db), y = (d) => 6 + (1 - (d - lo) / Math.max(hi - lo, 1)) * (h - 14);
  g.fillStyle = "#8b949e"; g.font = "11px system-ui"; g.textAlign = "right"; g.textBaseline = "middle"; g.fillText("loudness", PAD.l - 4, h / 2);
  g.save(); g.beginPath(); g.rect(PAD.l, 0, w - PAD.l - PAD.r, h); g.clip();
  g.strokeStyle = "#4ea1ff"; g.lineWidth = 1.4; g.beginPath(); L.t.forEach((t, i) => (i ? g.lineTo(x(t), y(L.db[i])) : g.moveTo(x(t), y(L.db[i])))); g.stroke();
  if (L.t_peak != null) { g.fillStyle = "#4ea1ff"; g.beginPath(); g.arc(x(L.t_peak), y(hi), 3.5, 0, 7); g.fill(); }
  const tk = S.res.tracks[S.sel];
  if (tk?.fit) { g.strokeStyle = "#ff6b6b"; g.setLineDash([5, 4]); g.beginPath(); g.moveTo(x(tk.fit.t_cpa), 0); g.lineTo(x(tk.fit.t_cpa), h); g.stroke(); g.setLineDash([]); }
  g.restore();
}

// spectrogram interaction
$("spec").addEventListener("mousemove", (e) => {
  if (!S.res) return; const r = e.target.getBoundingClientRect(), G = geom(e.target);
  const t = G.t(e.clientX - r.left), f = G.f(e.clientY - r.top);
  if (t < S.view.t0 || t > S.view.t1 || f < S.view.f0 || f > S.view.f1) return show($("hover"), false);
  $("hover").textContent = `${fmtT(t)} · ${f.toFixed(1)} Hz`; show($("hover"));
});
$("spec").addEventListener("mouseleave", () => show($("hover"), false));
$("spec").addEventListener("click", (e) => {
  if (!S.res) return; const r = e.target.getBoundingClientRect(), G = geom(e.target);
  const t = G.t(e.clientX - r.left), f = G.f(e.clientY - r.top);
  if ($("pick").checked) reanalyze([t, f]);
  else { $("player").currentTime = Math.max(0, t); draw(); }
});
$("spec").addEventListener("wheel", (e) => {
  if (!S.res) return; e.preventDefault();
  const r = e.target.getBoundingClientRect(), G = geom(e.target), t = G.t(e.clientX - r.left), sp = S.res.spectrogram;
  const k = e.deltaY > 0 ? 1.25 : 0.8, v = S.view;
  let a = t - (t - v.t0) * k, b = t + (v.t1 - t) * k;
  if (b - a > sp.t1 - sp.t0) { a = sp.t0; b = sp.t1; }
  if (a < sp.t0) { b += sp.t0 - a; a = sp.t0; } if (b > sp.t1) { a -= b - sp.t1; b = sp.t1; }
  if (b - a > 0.5) { v.t0 = a; v.t1 = b; draw(); }
}, { passive: false });
$("player").addEventListener("timeupdate", draw);
window.addEventListener("resize", draw);

// ------------------------------------------------------------------ numbers
function renderStats() {
  const tk = S.res.tracks[S.sel], box = $("stats"), L = S.res.loudness;
  if (!tk || !tk.fit) {
    $("summary").textContent = "No Doppler curve could be fitted. Tick “Click to pick a tone line” above and click on the line that bends down as the aircraft passes.";
    box.innerHTML = ""; return;
  }
  const f = tk.fit, sh = tk.shape, sg = f.sigma;
  $("summary").innerHTML =
    `The tone dropped from about <b>${Math.round(f.f_approach)} Hz</b> to <b>${Math.round(f.f_recede)} Hz</b> as it passed. ` +
    `Closest approach was <b>${fmtT(f.t_cpa)}</b> into the recording, about <b>${fmtDist(f.d)}</b> away, at roughly <b>${fmtSpeed(f.v)}</b>.` +
    (sh.fit_quality !== "good" ? ` <span class="muted">(Fit is ${sh.fit_quality}; treat these numbers as rough.)</span>` : "");
  const items = [
    ["Speed", fmtSpeed(f.v), `${pm(sg.v, (x) => fmtSpeed(x, 1))} · Mach ${f.mach.toFixed(2)}`],
    ["Closest distance", fmtDist(f.d), pm(sg.d, fmtDist)],
    ["Closest approach (heard)", fmtT(f.t_cpa), pm(sg.t_cpa, (x) => x.toFixed(2) + " s")],
    ["Source tone", `${f.f0.toFixed(1)} Hz`, pm(sg.f0, (x) => x.toFixed(1) + " Hz")],
    ["Approach → departure", `${Math.round(f.f_approach)} → ${Math.round(f.f_recede)} Hz`, `shift ${sh.shift_pct.toFixed(1)} %`],
    ["Pitch-drop duration", `${sh.transition_s.toFixed(1)} s`, "10 % to 90 % of the drop"],
    ["Steepest drop", `${(-sh.max_slope_hz_s).toFixed(1)} Hz/s`, `at ${fmtT(sh.t_steepest)}`],
    ["Loudest moment", fmtT(L.t_peak), L.t_peak != null ? `${(L.t_peak - f.t_cpa >= 0 ? "+" : "")}${(L.t_peak - f.t_cpa).toFixed(1)} s from closest` : ""],
    ["Curve coverage", sh.coverage, `tone heard ${fmtT(sh.track_start)} – ${fmtT(sh.track_end)}`],
    ["Fit quality", sh.fit_quality, `R² ${f.r2.toFixed(3)} · ${f.rms_hz.toFixed(2)} Hz rms · ${(f.inlier_frac * 100).toFixed(0)} % of points used`],
  ];
  if (S.res.meta?.start_time_unix || startUnix()) {
    const st = startUnix();
    if (st) items.splice(3, 0, ["Closest approach (clock time)", new Date((st + f.t_cpa) * 1000).toLocaleTimeString(undefined, { hour12: false }) + "." + String(Math.round(((st + f.t_cpa) % 1) * 10)), "from the recording start time below"]);
  }
  box.innerHTML = items.map(([k, v, s]) => `<div class="stat"><div class="k">${k}</div><div class="v">${v}</div><div class="s">${s || ""}</div></div>`).join("");
}
["u-speed", "u-dist"].forEach((id) => $(id).addEventListener("change", () => { renderStats(); renderAdsb(); }));

// ------------------------------------------------------------------ ADS-B
function pad(n, w = 2) { return String(n).padStart(w, "0"); }
function toLocalInput(unix, utc) {
  const d = new Date(unix * 1000);
  const p = utc ? [d.getUTCFullYear(), d.getUTCMonth() + 1, d.getUTCDate(), d.getUTCHours(), d.getUTCMinutes(), d.getUTCSeconds()]
                : [d.getFullYear(), d.getMonth() + 1, d.getDate(), d.getHours(), d.getMinutes(), d.getSeconds()];
  return `${p[0]}-${pad(p[1])}-${pad(p[2])}T${pad(p[3])}:${pad(p[4])}:${pad(p[5])}`;
}
function startUnix() {
  const v = $("start").value; if (!v) return null;
  const d = new Date($("tz").value === "utc" ? v + "Z" : v); return isNaN(d) ? null : d.getTime() / 1000;
}
function setLocation(c) { $("lat").value = c.latitude.toFixed(5); $("lon").value = c.longitude.toFixed(5); if (c.altitude != null) $("elev").value = Math.round(c.altitude); }
function prefillAdsb(m) {
  let hint = "";
  $("tz").value = "local";
  if (m.start_time_unix) { $("start").value = toLocalInput(m.start_time_unix); hint = "From when the microphone recording started."; }
  else if (m.creation_time) {
    const t = Date.parse(m.creation_time) / 1000;
    if (!isNaN(t)) { $("start").value = toLocalInput(t); hint = "From the file's creation time. Some phones store the end of the recording here, so check it."; }
  } else if (m.upload_time_unix) { $("start").value = toLocalInput(m.upload_time_unix); hint = "This is the upload time, which is usually not when it was filmed. Please correct it."; }
  else hint = "Enter when the recording started.";
  $("start-hint").textContent = hint;
  if (m.location_iso6709) {
    const g = m.location_iso6709.match(/([+-]\d+\.?\d*)([+-]\d+\.?\d*)([+-]\d+\.?\d*)?/);
    if (g) { $("lat").value = (+g[1]).toFixed(5); $("lon").value = (+g[2]).toFixed(5); if (g[3]) $("elev").value = Math.round(+g[3]); }
  }
  renderStats();
}
$("start").addEventListener("change", () => S.res && renderStats());
$("tz").addEventListener("change", () => S.res && renderStats());
$("geo").addEventListener("click", () => navigator.geolocation?.getCurrentPosition((p) => setLocation(p.coords), (e) => alertAdsb("Location not available: " + e.message), { enableHighAccuracy: true, timeout: 15000 }));
function srcNote() {
  const s = $("src").value;
  if (LIVE.includes(s) && S.liveRows) { show($("file-wrap"), false); $("src-note").textContent = `Using ${S.liveRows.length} position reports for ${new Set(S.liveRows.map((r) => r.hex)).size} aircraft recorded during your microphone recording.`; return; }
  show($("file-wrap"), s === "file");
  $("src-note").textContent = {
    opensky: S.config.opensky_account
      ? "Using your OpenSky account. History reaches back about an hour on a free account; older data needs a track file."
      : "No OpenSky account is set on the server, so only the last few seconds of live data are available. Set OPENSKY_CLIENT_ID and OPENSKY_CLIENT_SECRET for about an hour of history, or import a track file.",
    adsbfi: "Free live data with aircraft type and registration. With the live microphone, aircraft positions are recorded during the recording, so the real flight paths are used. For uploads it only works within a few minutes of the pass; for older recordings use a track file.",
    adsblol: "Free live data with aircraft type and registration. With the live microphone, aircraft positions are recorded during the recording, so the real flight paths are used. For uploads it only works within a few minutes of the pass; for older recordings use a track file.",
    file: "CSV or JSON with time, icao24/hex, lat, lon and altitude. Works with OpenSky track exports, ADS-B Exchange / readsb trace files, and your own receiver's logs.",
  }[s];
}
$("src").addEventListener("change", srcNote);
function alertAdsb(m) { $("adsb-error").textContent = m || ""; show($("adsb-error"), !!m); }

$("match").addEventListener("click", async () => {
  alertAdsb();
  const st = startUnix(), lat = num("lat"), lon = num("lon");
  if (!st) return alertAdsb("Enter the recording start time.");
  if (lat == null || lon == null) return alertAdsb("Enter your location, or press “Use my location”.");
  const fd = new FormData();
  Object.entries({ job_id: S.jobId, track_index: S.sel, lat, lon, alt_m: num("elev") ?? 0, start_time: new Date(st * 1000).toISOString(),
                   source: $("src").value, radius_km: num("radius") ?? 25, max_offset_s: num("offset") ?? 30 }).forEach(([k, v]) => fd.append(k, v));
  if ($("src").value === "file") { const f = $("adsb-file").files[0]; if (!f) return alertAdsb("Choose a track file."); fd.append("file", f); }
  else if (LIVE.includes($("src").value) && S.liveRows) fd.append("live_rows", JSON.stringify(S.liveRows));
  show($("adsb-busy"));
  try { S.adsb = await api("/api/adsb/match", { method: "POST", body: fd }); S.adsb.track = S.sel; S.adsbSel = S.adsb.candidates[0] || null; renderAdsb(); draw(); }
  catch (e) { alertAdsb(e.message); } finally { show($("adsb-busy"), false); }
});

function renderAdsb() {
  const box = $("adsb-results");
  if (!S.adsb || S.adsb.track !== S.sel) { box.innerHTML = ""; return; }
  const c = S.adsb.candidates;
  if (!c.length) { box.innerHTML = `<p class="note">${S.adsb.n_aircraft} aircraft were in the area, but none had a path that could produce this Doppler curve. Check the start time, time zone and your location.</p>`; return; }
  const top = c[0];
  const name = (x) => esc(x.callsign || x.info?.registration || x.icao24.toUpperCase());
  const head = top.likely
    ? `<p class="summary">Most likely: <b>${name(top)}</b>${top.info?.type ? ` (${esc(top.info.type)})` : ""}, passing ${fmtDist(top.cpa_dist_m)} away at ${fmtSpeed(top.speed_ms)} ground speed. Its predicted Doppler curve matches yours to within ${top.speed_error_ms.toFixed(1)} m/s${Math.abs(top.clock_offset_s) >= 1 ? `, if your recording clock was ${Math.abs(top.clock_offset_s).toFixed(1)} s ${top.clock_offset_s > 0 ? "behind" : "ahead"}` : ""}.</p>`
    : `<p class="summary">No aircraft matches clearly. The closest candidate is shown first; check the start time and location.</p>`;
  const rows = c.map((x, i) => `<tr data-i="${i}" class="${S.adsbSel === x ? "sel" : ""}">
      <td>${x.likely ? '<span class="badge">likely</span>' : '<span class="badge no">–</span>'}</td>
      <td><b>${name(x)}</b></td>
      <td><a href="https://globe.adsbexchange.com/?icao=${encodeURIComponent(x.icao24)}" target="_blank" rel="noopener" onclick="event.stopPropagation()">${esc(x.icao24)}</a></td>
      <td>${esc([x.info?.type, x.info?.registration].filter(Boolean).join(" · ")) || "–"}</td>
      <td>${fmtDist(x.cpa_dist_m)}</td><td>${fmtDist(x.cpa_alt_agl_m)}</td><td>${fmtSpeed(x.speed_ms)}</td>
      <td>${fmtT(x.cpa_time_in_recording_s)}</td><td>${x.clock_offset_s > 0 ? "+" : ""}${x.clock_offset_s.toFixed(1)} s</td>
      <td>${x.speed_error_ms.toFixed(1)} m/s</td><td>${x.info?.dead_reckoned ? "estimated" : "track"}</td></tr>`).join("");
  box.innerHTML = head + `<div class="tablewrap"><table><thead><tr><th></th><th>Flight</th><th>ICAO</th><th>Type</th><th>Closest</th><th>Height above you</th><th>Ground speed</th><th>Closest at</th><th>Clock fix</th><th>Curve misfit</th><th>Path</th></tr></thead><tbody>${rows}</tbody></table></div>
    <p class="note">${S.adsb.n_aircraft} aircraft checked. “Curve misfit” is how far the predicted pitch curve is from yours, expressed as a speed error; under about 3 m/s is a strong match. “Clock fix” is the shift applied to your recording's start time to line the curves up. “Estimated” paths are straight-line projections from a single position report.</p>`;
  box.querySelectorAll("tbody tr").forEach((tr) => tr.addEventListener("click", () => { S.adsbSel = c[+tr.dataset.i]; renderAdsb(); draw(); }));
}

api("/api/config").then((c) => { S.config = c; srcNote(); }).catch(() => srcNote());
