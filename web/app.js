"use strict";
const $ = (s, r = document) => r.querySelector(s);
const audio = $("#audio");
// the page is updated up to 60 times a second: touch it only where something changed
const setText = (e, v) => { if (e.textContent !== v) e.textContent = v; };
const setStyle = (e, k, v) => { const c = e._css || (e._css = {}); if (c[k] !== v) { c[k] = v; e.style[k] = v; } };
const pct = (x) => `${Math.round(Math.min(100, x) * 20) / 20}%`;  // 0.05% steps: under a pixel
const power = $("#power");
let S = null;          // last state
const deckPos = {};    // song id -> live playhead (s), for the song map
let stateAt = 0;       // performance.now() of last state
let on = false;
let retry = null;
// ---- sync: show exactly what the speaker is playing, not the server's guess
const cid = Math.random().toString(36).slice(2, 12);  // this page (for its SSE state)
let sid = null;        // current stream connection
let anchor = null;     // mix time where this connection's audio starts
let conn = 0;          // which connection of this sid the anchor belongs to
let setId = null;      // which run of the DJ / which set that connection belongs to
let base = null;       // the player's currentTime when this connection's audio started
let playingAt = 0;     // when it started playing (performance.now)
let offs = [];         // recent measured offsets {t, v}
let sentOff = 0, sentAt = 0, diagAt = 0, checkAt = 0, restartAt = -1e9, rebaseAt = 0;
// Keep every listener on the same moment: start where this device will be once it plays (its start delay is
// remembered), then remove small errors by playing up to 5 % faster or slower. iPhone Safari can do neither
// while playing, so it re-aligns once, early.
const SYNC = { tickMs: 500, deadZone: 0.03, jumpAbove: 1.5, jumpEveryMs: 8000, maxRate: 0.05, catchUp: 12 };
let errs = [], sampleAt = 0, jumpAt = 0, syncErr = null, calibrated = false;
const store = { get(k, d) { try { const v = localStorage.getItem(k); return v == null ? d : JSON.parse(v); } catch (e) { return d; } },
                set(k, v) { try { localStorage.setItem(k, JSON.stringify(v)); } catch (e) { /* private mode */ } } };
let startLead = store.get("djStartLead", 0.5);   // seconds this device takes from request to sound
let rateOk = store.get("djRateOk", true);         // does this device honour playbackRate?
let rateTry = null;                               // {at, err, rate}: a speed correction being watched
let realigned = false;                            // the one early re-align of this play session
function setRate(r) {
  if (Math.abs(r - audio.playbackRate) < 0.002 && r !== 1) return;
  try { audio.preservesPitch = true; audio.playbackRate = r; } catch (e) { /* not adjustable here */ }
}
function jumpBy(err) {  // move playback by -err seconds, only inside what is buffered
  const to = audio.currentTime - err;
  for (let i = 0; i < audio.buffered.length; i++) {
    if (to >= audio.buffered.start(i) + 0.3 && to <= audio.buffered.end(i) - 1) { audio.currentTime = to; return true; }
  }
  return false;
}
let starting = false;  // Start DJ was pressed here and the set doesn't run yet
const newStream = () => {
  sid = `${Date.now()}${Math.random().toString(36).slice(2, 6)}`;
  anchor = null; conn = 0; setId = null; base = null; playingAt = 0; offs = []; errs = []; syncErr = null;
  calibrated = false; rateTry = null;
  setRate(1);
  return `/stream.mp3?sid=${sid}&lead=${startLead.toFixed(2)}${starting && S ? `&start=${S.set_id}` : ""}`;
};
async function fetchAnchor() {
  const mySid = sid;
  for (let i = 0; i < 5 && mySid === sid && anchor == null; i++) {
    const r = await fetch(`/api/sync?sid=${mySid}`).then((x) => x.json()).catch(() => ({}));
    if (mySid === sid && r.anchor != null) { anchor = r.anchor; conn = r.conn; setId = r.set; }
    else await new Promise((ok) => setTimeout(ok, 500));
  }
}
// A browser that reconnects by itself keeps its old clock, which no longer describes the audio: start a fresh
// stream then (at most every 30 s, so it can never loop).
async function checkStream() {
  if (!on || !sid || anchor == null) return;
  const mySid = sid;
  const r = await fetch(`/api/sync?sid=${mySid}`).then((x) => x.json()).catch(() => null);
  if (!r || mySid !== sid || !on) return;
  // same set and same start byte = still our stream (iOS's two connections share one start)
  const replaced = r.anchor == null || r.set !== setId || Math.abs(r.anchor - anchor) > 0.05;
  if (replaced && performance.now() - restartAt > 30000) restartStream();
}
function restartStream() {
  if (!on) return;
  restartAt = performance.now();
  clearTimeout(retry);
  audio.src = newStream();
  audio.play().catch(() => {});
}
// iPhone Safari does not always reset currentTime to 0 for a new stream: measure from where it was
function noteBase() { if (base == null && sid) base = audio.currentTime; }
// mix time the listener hears right now, or null when it can't be measured
let whyNot = "";
function heardNow() {
  if (!on) { whyNot = "off"; return null; }
  if (anchor == null) { whyNot = "waiting for stream"; return null; }
  if (audio.paused) { whyNot = "paused"; return null; }
  if (audio.readyState < 2) { whyNot = "buffering"; return null; }
  if (base == null) { whyNot = "starting"; return null; }
  if (audio.currentTime + 0.5 < base) base = 0;  // the clock was reset after all
  return anchor + (audio.currentTime - base);
}
function median(xs) { const a = [...xs].sort((p, q) => p - q); return a.length ? a[a.length >> 1] : 0; }
let syncShown = "";
function showSync(txt) { if (txt !== syncShown) $("#sync").textContent = syncShown = txt; }

const fmt = (s) => {
  if (s == null || !isFinite(s)) return "0:00";
  s = Math.max(0, Math.round(s));
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
};
const post = (url, body) => fetch(url, {
  method: "POST", headers: { "Content-Type": "application/json" }, body: body ? JSON.stringify(body) : undefined,
}).then((r) => r.json()).catch(() => ({}));

// ------------------------------------------------------------ playback
const setOn = (v) => { on = v; document.body.classList.toggle("on", v); };
function start(begin) {  // begin: Start DJ. Without it this device only joins the set that runs
  starting = begin === true;
  if (!jingle.paused) jingle.pause();
  setOn(true);
  audio.src = newStream();
  audio.play().catch(() => {});
  setupMediaSession();
  setupAnalyser();
  resumeAudio();
  if (S) render(S0);
}
function stop() {
  setOn(starting = false);
  clearTimeout(retry);
  sid = null; anchor = null; base = null; offs = []; errs = []; syncErr = null;
  setRate(1);
  audio.pause();
  audio.removeAttribute("src");
  audio.load();
  if (S) render(S0);
}
power.onclick = () => (on ? stop() : start());
$("#go").onclick = () => start(true);
$("#dj").onclick = async () => {
  const keep = S && S.closing, r = await post("/api/dj", { op: keep ? "keep" : "stop" });
  flash(r.ok ? (keep ? "The set goes on" : "This is the last song") : r.reason ? cap(r.reason) : "That didn't work");
};

// ------------------------------------------------------------ computer: live equaliser of what this browser plays
// Never on iPhone/iPad: routing the stream through Web Audio can stop background playback there.
const wide = matchMedia("(min-width: 1000px)"), handheld = /iPhone|iPad|iPod|Android/.test(navigator.userAgent) ||
  (navigator.maxTouchPoints > 1 && /Macintosh/.test(navigator.userAgent));
let actx = null, analyser = null, fbuf = null;
function setupAnalyser() {
  if (actx || !wide.matches || handheld || !window.AudioContext) return;
  try {
    actx = new AudioContext();
    const src = actx.createMediaElementSource(audio);
    analyser = actx.createAnalyser();
    analyser.fftSize = 4096;
    analyser.smoothingTimeConstant = 0.72;
    analyser.minDecibels = -85;
    analyser.maxDecibels = -12;
    src.connect(analyser);
    analyser.connect(actx.destination);
    fbuf = new Uint8Array(analyser.frequencyBinCount);
  } catch (e) { analyser = null; }
}
const resumeAudio = () => { if (actx && actx.state !== "running") actx.resume().catch(() => {}); };
const BARS = 48;
$("#eq").innerHTML = "<i></i>".repeat(BARS);
const barEls = [...$("#eq").children];
const bandHz = Array.from({ length: BARS + 1 }, (_, i) => 30 * Math.pow(16000 / 30, i / BARS));  // log-spaced, 30 Hz to 16 kHz
let eqFlat = true;
function drawSpectrum() {
  if (!wide.matches || handheld) return;
  const live = analyser && on && !audio.paused && actx.state === "running";
  if (!live && eqFlat) return;
  eqFlat = !live;
  if (live) analyser.getByteFrequencyData(fbuf);
  const hz = live ? actx.sampleRate / analyser.fftSize : 1;
  barEls.forEach((bar, i) => {
    let m = 0;
    if (live) {
      const b0 = Math.max(1, Math.floor(bandHz[i] / hz)), b1 = Math.max(b0 + 1, Math.ceil(bandHz[i + 1] / hz));
      for (let k = b0; k < b1 && k < fbuf.length; k++) m = Math.max(m, fbuf[k]);
    }
    bar.style.transform = `translateY(${(100 - 100 * Math.pow(m / 255, 2.2)).toFixed(1)}%)`;
  });
}
// the stream can drop (network, phone sleep): reconnect while the user wants it on
const reconnect = () => {
  if (!on) return;
  clearTimeout(retry);
  retry = setTimeout(() => { if (on) { audio.src = newStream(); audio.play().catch(() => {}); } }, 1500);
};
audio.addEventListener("loadedmetadata", noteBase);
audio.addEventListener("loadeddata", noteBase);
audio.addEventListener("playing", () => {
  noteBase();
  resumeAudio();
  if (!playingAt) playingAt = performance.now();
  if (anchor == null) fetchAnchor();
});
audio.addEventListener("error", reconnect);
audio.addEventListener("ended", reconnect);
audio.addEventListener("pause", () => { if (on && !audio.ended && document.visibilityState === "visible" && audio.error) reconnect(); });

function setupMediaSession() {
  if (!("mediaSession" in navigator)) return;
  navigator.mediaSession.setActionHandler("play", () => start());
  navigator.mediaSession.setActionHandler("pause", () => stop());
  navigator.mediaSession.setActionHandler("stop", () => stop());
  navigator.mediaSession.setActionHandler("nexttrack", () => post("/api/skip"));
}
let lastMeta = "";
function updateMediaSession(d) {
  if (!("mediaSession" in navigator) || !d) return;
  if (lastMeta === d.id) return;
  lastMeta = d.id;
  navigator.mediaSession.metadata = new MediaMetadata({
    title: d.title || "", artist: d.artist || "", album: "DJ Not Found",
    artwork: [{ src: `/api/art/${d.id}`, sizes: "400x400", type: "image/jpeg" }],
  });
}

// ------------------------------------------------------------ decks
const icon = (n) => `<svg><use href="#i-${n}"/></svg>`;
const DECKS = ["a", "b"].map((k) => {
  const e = document.createElement("section");
  e.id = `deck-${k}`; e.className = "deck"; e.setAttribute("aria-label", `Deck ${k.toUpperCase()}`);
  e.innerHTML = `<div class="dh"><span class="tag n">${k.toUpperCase()}</span><span class="st"></span><span class="mt"><b></b><small></small></span>
    <button class="ghost more" aria-label="More for this song">${icon("dots")}</button></div>
    <div class="body"><h2 class="ttl n"></h2><p class="by dim"></p><canvas class="wave"></canvas>
    <p class="times split"><span></span><span></span></p><p class="facts dim"></p></div>`;
  $("#decks").append(e);
  const q = (s) => e.querySelector(s), el = { e, st: q(".st"), mt: q(".mt b"), ms: q(".mt small"), more: q(".more"), ttl: q(".ttl"), by: q(".by"),
    cv: q(".wave"), sec: q(".times span"), time: q(".times span+span"), facts: q(".facts"), key: `deck_${k}`, d: null };
  el.more.onclick = () => el.d && openSong({ ...el.d, tid: el.d.id, deck: true });
  return el;
});
const SEC = { body: "Groove", groove: "Groove", full: "Full groove", build: "Build", drop: "Drop", breakdown: "Breakdown", break: "Break", intro: "Intro", outro: "Outro",
  verse: "Verse", chorus: "Chorus", bridge: "Bridge" };
const secName = (l) => SEC[l] || l;
const askedBy = (d) => {
  const p = S.party;
  if (!p || !p.on) return "";
  if (d === S.live_deck) return p.now ? p.now.name : "";
  return (p.requests.find((r) => r.tid === d.id) || {}).name || "";
};
// what plays now and what comes, in words: "Breakdown, build in 0:28"
function sectionText(d, pos, rate) {
  const ph = d.phrases || [], i = ph.findIndex((p) => pos < p.e);
  if (i < 0 || pos < ph[0].s) return ph.length && i >= 0 ? "Intro" : "";
  const now = secName(ph[i].l), next = ph.slice(i + 1).find((p) => secName(p.l) !== now);
  return next ? `${now}, ${secName(next.l).toLowerCase()} in ${fmt((next.s - pos) / rate)}` : now;
}
function drawWave(k, d, pos, live) {
  const cv = k.cv, w = WAVES[d.id] && WAVES[d.id].v, W = k.w, H = k.h;
  if (!W || !H) return;
  const n = Math.floor(W / 5), at = live ? Math.floor((pos / d.duration) * n) : -1, key = `${d.id}|${W}|${H}|${at}|${!!w}|${hues}`;
  if (cv._k === key) return;
  cv._k = key;
  const dpr = window.devicePixelRatio || 1;
  if (cv.width !== Math.round(W * dpr) || cv.height !== Math.round(H * dpr)) { cv.width = Math.round(W * dpr); cv.height = Math.round(H * dpr); }
  const g = cv.getContext("2d"), v = new Array(n).fill(0);
  g.setTransform(dpr, 0, 0, dpr, 0, 0); g.clearRect(0, 0, W, H);
  if (w) w.t.forEach((t, i) => { const j = Math.min(n - 1, Math.floor((t / d.duration) * n)); v[j] = Math.max(v[j], w.v[i] / 100); });
  for (let i = 0; i < n; i++) {
    const h = Math.max(2, Math.pow(v[i], 1.25) * H);
    g.fillStyle = hue(i <= at ? "#ff7a4d" : "#8a4a4c");
    g.fillRect(i * 5, H - h, 3, h);
  }
}
// the largest titles that leave room for everything on this screen
let fitKey = "";
function fitDecks() {
  if (!S || !S.running || !$("#decks").offsetParent) { fitKey = ""; return; }
  const box = $("#decks"), show = DECKS.filter((k) => k.d && (wide.matches || k.big));
  const sizes = wide.matches ? [76, 66, 56, 48, 42, 36, 30] : [80, 72, 66, 60, 52, 46, 40, 34, 30, 26];
  box.className = "";
  show.forEach((k) => { k.ttl.style.overflowWrap = "normal"; k.ttl.style.webkitLineClamp = ""; });
  const bad = (k) => k.ttl.scrollHeight > k.ttl.clientHeight + 3 || k.ttl.scrollWidth > k.ttl.clientWidth + 1;
  if (wide.matches) show.forEach((k) => { for (const s of sizes) { if (!k.big && s > 48) continue; k.ttl.style.fontSize = `${s}px`; if (!bad(k)) break; } if (bad(k)) k.ttl.style.webkitLineClamp = "none"; });
  else fit: for (const tight of ["", "all", "t1", "t1 all", "t2", "t2 all", "t3", "t3 all"]) for (const s of !tight.includes("all") ? sizes : tight === "t3 all" ? [34, 30, 26, 22, 20, 18, 16] : [34, 30, 26]) {
    box.className = tight;
    show.forEach((k) => k.ttl.style.fontSize = `${s}px`);
    if (box.scrollHeight <= box.clientHeight && !show.some(bad)) break fit;
  }
  show.forEach((k) => k.ttl.style.overflowWrap = "");
  for (const k of DECKS) { k.w = k.cv.clientWidth; k.h = k.cv.clientHeight; }
}
const refit = () => { fitKey = ""; };
new ResizeObserver(refit).observe($("#v-decks"));
document.fonts.ready.then(refit);
document.fonts.addEventListener("loadingdone", refit);

function tick() {
  if (!S) return;
  const nowMs = performance.now();
  if (on && nowMs - checkAt > 5000) { checkAt = nowMs; checkStream(); }
  // no update for a while (phone asleep, server restarting): don't guess the playheads forward
  const stale = nowMs - stateAt > 8000;
  if (stale && nowMs - esOpenedAt > 8000) connect();
  const dt = Math.min((nowMs - stateAt) / 1000, 8);
  // seconds of mix between the state snapshot and what is audible now
  let el = dt;
  const h = heardNow();
  if (h != null && S.running) {
    const nominal = S.heard - S.off + dt;      // the moment every listener should hear now
    const want = h - nominal;                   // + = this player is ahead of it
    if (nowMs - playingAt < 4000) {
      showSync("sync: settling…");              // the first seconds of playback report time unevenly
    } else if (Math.abs(want) >= 30) {
      // the player's clock does not describe this stream: measure from here on as if it matched
      showSync("sync: estimated (player clock reset)");
      if (nowMs - rebaseAt > 5000) { rebaseAt = nowMs; base = audio.currentTime - (nominal - anchor); errs = []; }
    } else {
      el = h - S.heard;                         // the playheads follow the real audio
      if (nowMs - sampleAt >= SYNC.tickMs) {
        sampleAt = nowMs;
        errs.push(want);
        if (errs.length > 5) errs.shift();
        syncErr = median(errs);                 // a stray reading does not move the player
        if (errs.length >= 3 && !audio.seeking) {
          if (!calibrated) {  // how far off did this start land? remember it for the next start
            calibrated = true;
            startLead = Math.min(3, Math.max(0, startLead - syncErr));
            store.set("djStartLead", +startLead.toFixed(2));
            if (!rateOk && Math.abs(syncErr) > 0.2 && !realigned && performance.now() - restartAt > 30000) {
              realigned = true;           // this device can't fine-tune while playing: start again, aligned
              showSync("sync: aligning…");
              restartStream();
              return;
            }
          }
          if (rateOk && Math.abs(syncErr) > SYNC.jumpAbove && nowMs - jumpAt > SYNC.jumpEveryMs && jumpBy(syncErr)) {
            jumpAt = nowMs; errs = []; rateTry = null;
          } else if (!rateOk || Math.abs(syncErr) <= SYNC.deadZone) {
            setRate(1); rateTry = null;
          } else {
            const r = 1 - Math.max(-SYNC.maxRate, Math.min(SYNC.maxRate, syncErr / SYNC.catchUp));
            setRate(r);
            if (Math.abs(syncErr) > 0.15) {
              if (!rateTry) rateTry = { at: nowMs, err: syncErr, rate: r };
              else if (nowMs - rateTry.at > 6000) {  // did 6 s at this speed move the error as much as it should?
                const expected = Math.abs(rateTry.rate - 1) * (nowMs - rateTry.at) / 1000;
                const moved = (syncErr - rateTry.err) * Math.sign(rateTry.rate - 1);
                if (moved < 0.3 * expected) {
                  rateOk = false; store.set("djRateOk", false); setRate(1);
                  if (!realigned && nowMs - playingAt < 90000 && performance.now() - restartAt > 30000) {
                    realigned = true; showSync("sync: aligning…"); restartStream(); return;
                  }
                }
                else store.set("djRateOk", true);
                rateTry = null;
              }
            } else rateTry = null;
          }
        }
        if (Math.abs(syncErr - sentOff) > 0.1 && nowMs - sentAt > 1000) {  // the server plans for this player
          sentOff = syncErr; sentAt = nowMs;
          post("/api/sync", { cid, off: syncErr });
        }
      }
      if (syncErr != null) {
        const v = Math.abs(syncErr) < 0.05 ? "±0.0" : `${syncErr > 0 ? "+" : ""}${syncErr.toFixed(1)}`;
        const locked = Math.abs(syncErr) < (rateOk ? 0.1 : 0.2);
        showSync(locked ? `sync: locked (${v} s)`
          : rateOk ? `sync: catching up (${v} s)` : `sync: ${v} s (this device can't fine-tune; next start will be closer)`);
      }
    }
    if (nowMs - diagAt > 5000) {                // for the server log: what this player reports
      diagAt = nowMs;
      post("/api/sync", { cid: `${cid}-diag`, off: want, diag: { sid, conn, a: anchor, base: +(base ?? -1).toFixed(2),
        ct: +audio.currentTime.toFixed(2), want: +want.toFixed(2), rate: +audio.playbackRate.toFixed(3), rateOk, lead: startLead, rs: audio.readyState,
        buf: audio.buffered.length ? +audio.buffered.end(audio.buffered.length - 1).toFixed(2) : null } });
    }
  } else if (S.running && on) {
    showSync(`sync: estimated (${whyNot})`);
  } else showSync("");
  if (stale) { showSync("sync: reconnecting to the DJ…"); el = Math.min(el, 8); }
  const t = S.transition, sIn = t ? t.starts_in - el : 0, eIn = t ? t.ends_in - el : 0, swIn = t ? t.swap_in - el : 0;
  const mixing = !!(t && S.running && sIn <= 0 && eIn > 0), both = mixing && S.deck_a && S.deck_b;
  document.body.classList.toggle("mixing", mixing);
  let shape = `${S.running}|${mixing}|${wide.matches}`;
  for (const k of DECKS) {
    const d = k.d = S[k.key];
    const live = !!d && S.running && d.starts_in - el <= 0;
    k.big = both || (d ? d === S.live_deck : !S.live_deck);
    k.e.classList.toggle("big", !!k.big);
    k.more.hidden = !d;
    k.cv.hidden = !d;
    if (!d) {
      for (const [x, v] of [[k.st, "Empty"], [k.mt, S.closing ? "No more songs" : "Picking the next song"], [k.ms, ""], [k.ttl, S.closing ? "No more songs" : S.live_deck ? "Picking the next song" : "Loading the first song"], [k.by, ""], [k.sec, ""], [k.time, ""], [k.facts, ""]]) setText(x, v);
      shape += `|-${k.big}`;
      continue;
    }
    const rate = 1 + (d.pitch || 0) / 100, wait = d.starts_in - el;
    const pos = live ? d.pos + Math.max(0, el - Math.max(0, d.starts_in)) * rate : (wait > 0 && d.entry != null ? d.entry : d.pos);
    deckPos[d.id] = live ? pos : null;
    const by = askedBy(d), bpm = `${Math.round(d.play_bpm)} BPM`;
    setText(k.st, !live ? (wait > 0 ? `Next, starts in ${fmt(wait)}` : "Next") : both ? (d === S.out_deck ? "Going out" : "Coming in") : d.looping ? "On air, looping" : "On air");
    setText(k.ttl, d.title || "Untitled"); setText(k.mt, d.title || "Untitled");
    setText(k.ms, [`From ${fmt(pos)}`, bpm, d.key, by && `asked by ${by}`].filter(Boolean).join(", "));
    setText(k.by, [d.artist, by && `asked by ${by}`].filter(Boolean).join(", "));
    setText(k.sec, live ? sectionText(d, pos, rate) : `From ${fmt(pos)}`);
    setText(k.time, live ? `${fmt(pos)} / ${fmt(d.duration)}` : fmt(d.duration));
    const beat = Math.floor((pos - d.downbeat) / (d.bar_len / 4) - d.phrase_phase * 4);
    setText(k.facts, [bpm + (Math.abs(d.pitch) >= 0.05 ? ` (${d.pitch > 0 ? "+" : ""}${d.pitch.toFixed(1)}%)` : d.conf < 0.55 ? ", no beat-match" : ""), d.key, d.genre_label,
      wide.matches && live && isFinite(beat) && `beat ${((beat % 32) + 32) % 32 + 1} of 32`].filter(Boolean).join(", "));
    shape += `|${d.id}${k.big}${k.facts.textContent.length > 40}`;
    if (!WAVES[d.id]) loadWave(d.id);
    k.args = [d, pos, live];
  }
  if (shape !== fitKey) { fitDecks(); if ($("#decks").offsetParent) fitKey = shape; }
  for (const k of DECKS) if (k.d && (k.big || wide.matches)) drawWave(k, ...k.args);

  const [la, lb] = [S.deck_a, S.deck_b].map((d) => (d ? levelsAt(d, el) : [0, 0, 0, 0, 0]));
  let c = "", mini = "";
  if (t) {
    const a = S.out_deck, echo = t.type === "echo_out", barS = a ? a.bar_len / (1 + (a.pitch || 0) / 100) : 0;
    if (sIn > 0 && echo && barS > 0 && sIn < 16 * barS) { const n = Math.ceil(sIn / barS); c = `echo in ${n} bar${n === 1 ? "" : "s"}`; }
    else if (sIn > 0) c = `in ${fmt(sIn)}`;
    else if (swIn > 0 && echo) c = `${(S.in_deck && SIDE[S.in_deck.id]) || "B"} drops ${fmt(swIn)}`;
    else if (swIn > 0 && /blend|swap/.test(t.type)) c = `swap ${fmt(swIn)}`;
    else if (eIn > 0) c = "mixing";
    mini = sIn > 0 ? `mix in ${fmt(sIn)}` : "mixing";
    const total = Math.max(1, t.ends_in - t.starts_in);
    setStyle($("#mix-prog"), "width", pct(sIn > 0 ? 0 : Math.min(1, -sIn / total) * 100));
    setStyle($("#mix-swap"), "left", pct(Math.max(0, (t.swap_in - t.starts_in) / total) * 100));
  }
  setText($("#mix-count"), c); setText($("#mini-s"), mini);
  setStyle($("#xf"), "left", pct((la[0] + lb[0] > 0.02 ? lb[0] / (la[0] + lb[0]) : S.live_side === "B" ? 1 : 0) * 100));
  PARTS.forEach(([ua, ub], i) => { setStyle(ua, "width", pct(la[i + 1] * 100)); setStyle(ub, "width", pct(lb[i + 1] * 100)); });
  drawSpectrum();
  setText($("#status"), stale ? "Reconnecting" : S.running ? `${S.listeners} listening` : "");
}
const PARTS = ["Drums", "Bass", "Others", "Vocal"].map((n) => {
  $("#parts").insertAdjacentHTML("beforeend", `<div class="pr"><i><u></u></i><span>${n}</span><i><u></u></i></div>`);
  return $("#parts").lastElementChild.querySelectorAll("u");
});
// a deck's [fader, drums, bass, others, vocal] at el seconds after the last update (sampled every 0.25 s)
function levelsAt(d, el) {
  const L = d.levels;
  if (!L || !L.length) return [0, 0, 0, 0, 0];
  const x = Math.max(0, Math.min(L.length - 1, el / 0.25)), i = Math.floor(x), f = x - i, j = Math.min(L.length - 1, i + 1);
  return L[i].map((v, k) => v + (L[j][k] - v) * f);
}
const camelotFit = (k1, k2) => {
  if (!k1 || !k2) return null;
  const d = Math.abs(parseInt(k1, 10) - parseInt(k2, 10)) % 12;
  return Math.min(d, 12 - d) <= 1;
};

// ---- fixed decks: A song keeps the deck it loaded on; songs alternate A, B, A, B.
const SIDE = store.get("rxSide", {}); let lastSide = store.get("rxLast", "B");  // kept across reloads
function fixSides(s) {
  const older = s.deck_a, newer = s.deck_b;  // the server sends the playing song first
  for (const d of [older, newer]) {
    if (d && d.side) { SIDE[d.id] = d.side; lastSide = d.side; continue; }  // the DJ says which deck
    if (!d || SIDE[d.id]) continue;
    const other = d === older ? newer : older;
    const taken = other && SIDE[other.id];
    SIDE[d.id] = taken ? (taken === "A" ? "B" : "A") : (lastSide === "A" ? "B" : "A");
    lastSide = SIDE[d.id];
  }
  const live = newer && newer.on_air && (!older || !older.on_air || (s.transition && s.transition.swap_in <= 0)) ? newer : older;
  const out = { ...s, deck_a: null, deck_b: null, out_deck: older, in_deck: newer, live_deck: live,
                live_side: live ? SIDE[live.id] : null };
  for (const d of [older, newer]) if (d) out[SIDE[d.id] === "A" ? "deck_a" : "deck_b"] = d;
  for (const k of Object.keys(SIDE)) if (![older, newer].some((d) => d && String(d.id) === k)) delete SIDE[k];
  store.set("rxSide", SIDE); store.set("rxLast", lastSide);
  return out;
}
const cap = (s) => s.charAt(0).toUpperCase() + s.slice(1);
let S0 = null, libShown = "";
function render(raw) {
  if (raw !== S0) { S0 = raw; stateAt = performance.now(); }
  if (raw.running) starting = false;
  else if (on && !starting) return stop();  // the set is over: only Start DJ begins a new one
  const s = S = fixSides(raw), last = s.closing, L = s.library, set = s.settings, t = s.transition, live = s.live_deck;
  repaint(s.hue);
  renderBoot(s);
  document.body.classList.toggle("run", s.running);
  if (live && s.running) updateMediaSession(live);
  setText($("#mini-t"), live ? live.title || "Untitled" : "Loading the first song");
  $("#mini-t").classList.toggle("long", $("#mini-t").textContent.length > 50);
  if (!s.running) {
    setText($("#off-t"), on ? "Starting the set" : "Ready to play");
    setText($("#off-s"), L.analyzed < 2 ? `Waiting for songs: ${L.analyzed} of ${L.total} analysed.` : `The DJ mixes ${set.pool && set.pool.type !== "all" ? "your pick of songs" : `your ${n0(L.analyzed)} songs`} live.`);
  }
  setText($("#mix-name"), t ? t.name || t.type : last ? "Last song" : "Planning the next mix");
  // the planner writes A for the song going out and B for the one coming in: name the decks as they are shown
  const outB = s.out_deck && SIDE[s.out_deck.id] === "B";
  setText($("#mix-desc"), t ? (outB ? t.desc.replace(/\b[AB]\b/g, (m) => (m === "A" ? "B" : "A")) : t.desc) : last ? "Nothing is mixed in after it." : "The DJ is picking how to mix into the next song.");
  if (!t) setStyle($("#mix-prog"), "width", "0%");
  const o = s.out_deck, n = s.in_deck, fit = o && n ? camelotFit(o.key, n.key) : null;
  setText($("#mix-keys"), o && n ? `Keys ${o.key || "?"} to ${n.key || "?"}${fit == null ? "" : fit ? ", fit" : ", clash"}` : "");
  setText($("#mix-tempo"), o && n ? `${Math.round(o.play_bpm)} to ${Math.round(n.bpm)} BPM` : "");
  setText($("#dj"), last ? "Keep playing" : "Stop DJ");
  for (const b of ["#skip", "#mini-skip", "#other"]) $(b).disabled = !!last;
  const msg = last ? `Last song. The DJ stops when it ends, in ${fmt(last.in)}${s.party && s.party.on ? ", and the party ends too" : ""}.` : s.message || (s.rubberband === false ? "ffmpeg without Rubber Band: lower-quality tempo matching" : "");
  setText($("#msg"), msg); $("#msg").hidden = !msg;
  // settings
  for (const k of ["mode", "length"]) document.querySelectorAll(`#${k} button`).forEach((x) => x.setAttribute("aria-pressed", x.dataset.v === set[k]));
  $("#beat-only").checked = !!set.beat_only;
  const pv = set.pool && set.pool.type !== "all" ? `${set.pool.type}:${set.pool.value}` : "all";
  if (document.activeElement !== $("#pool") && $("#pool").value !== pv) { ensurePoolOption(pv); $("#pool").value = pv; }
  const lib = [`${n0(L.analyzed)} of ${n0(L.total)} songs analysed, ${n0(L.beat_mixable)} beat-mixable`, L.pending && `Analysing, ${n0(L.pending)} left`, L.scanning && "Scanning the music folder",
    genresLine(L.genres), stemsLine(L.stems)].filter(Boolean).map(esc).join("<br>");
  if (lib !== libShown) $("#lib").innerHTML = libShown = lib;
  renderHistory(s.history);
  setText($("#set-stats"), s.running ? `${s.set_tracks} songs, ${Math.round(s.heard / 60)} min` : "");
  if (s.notice && s.notice.at !== noticed) { noticed = s.notice.at; flash(s.notice.text); }
  renderParty(s);
  renderLine(s);
  refitLibrary(s);
}

// ------------------------------------------------------------ history: rate each mix and write a note (saved on the server with that mix's plan)
let histKey = "", histItems = [], noteOpen = null;
function renderHistory(hist) {
  histItems = hist;
  const key = JSON.stringify(hist.map((h) => [h.id, h.at, h.mix_id, h.note, h.rating, h.mixing]));
  if (noteOpen || key === histKey) return;  // never rebuild under a note being written
  histKey = key;
  $("#hist-none").hidden = !!hist.length;
  $("#history").innerHTML = hist.map((h) => {
    const r = h.rating || 0, via = (h.via || "").toLowerCase();
    const how = h.mix_id ? (h.mixing ? `mixing now, ${via || "mix"}` : via || "mix") : "";
    return `<li${h.mix_id ? ` data-mid="${esc(h.mix_id)}"` : ""}><span class="t"><b>${esc(h.title)}</b><small>${esc([h.artist, how].filter(Boolean).join(", "))}</small><small class="more-info">${esc([fmt(h.at || 0), h.bpm && `${h.bpm} BPM`, h.key].filter(Boolean).join(", "))}</small></span>
      ${h.mix_id ? `<button class="sq good" data-r="1" aria-label="Good mix" aria-pressed="${r > 0}">${icon("good")}</button><button class="sq bad" data-r="-1" aria-label="Bad mix" aria-pressed="${r < 0}">${icon("bad")}</button>
      <button class="nt">${h.note ? esc(h.note) : "Add a note"}</button>` : ""}</li>`;
  }).join("");
}
function openNote(li) {
  const h = histItems.find((x) => x.mix_id === li.dataset.mid) || {};
  noteOpen = { mid: li.dataset.mid };
  li.querySelector(".nt").hidden = true;
  li.insertAdjacentHTML("beforeend", `<form>${h.desc ? `<p class="dim">${esc(h.desc)}</p>` : ""}<textarea maxlength="4000" aria-label="Note on this mix" placeholder="How did this mix sound? Where did it go wrong?">${esc(h.note || "")}</textarea>
    <p class="warn" hidden></p><div class="two"><button type="button" class="soft no-save">Cancel</button><button class="main">Save</button></div></form>`);
  li.querySelector("textarea").focus();
}
const noteDirty = () => { const t = $("#history textarea"); return !!t && t.value !== t.defaultValue; };
function closeNote() { noteOpen = null; histKey = ""; renderHistory(histItems); }
const postNote = async (mid, note, rating) => {
  const r = await fetch(`/api/mix/${encodeURIComponent(mid)}/note`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ note, rating }) });
  if (!r.ok) throw new Error((await r.json().catch(() => ({}))).reason || r.status);
};
async function rateMix(li, v) {  // one tap rates the mix, a second tap on the same button takes it back
  const h = histItems.find((x) => x.mix_id === li.dataset.mid);
  if (!h) return;
  const rating = h.rating === v ? 0 : v;
  try {
    await postNote(h.mix_id, h.note || "", rating);
    h.rating = rating;
    li.querySelectorAll("[data-r]").forEach((b) => b.setAttribute("aria-pressed", +b.dataset.r === rating));
  } catch (e) { flash(`Rating not saved (${e.message}). Try again.`); }
}
$("#history").addEventListener("submit", async (e) => {
  e.preventDefault();
  const f = e.target, note = f.querySelector("textarea").value, btn = f.querySelector(".main"), err = f.querySelector(".warn");
  btn.disabled = true; btn.textContent = "Saving";
  try {
    const h = histItems.find((x) => x.mix_id === noteOpen.mid);
    await postNote(noteOpen.mid, note, (h && h.rating) || 0);
    if (h) h.note = note.trim();
    closeNote();
  } catch (x) { btn.disabled = false; btn.textContent = "Save"; err.hidden = false; err.textContent = `Not saved (${x.message}). Try again.`; }
});
$("#history").addEventListener("click", (e) => {
  const li = e.target.closest("li[data-mid]"), b = e.target.closest("button");
  if (!li || !b) return;
  if (b.classList.contains("nt")) { const mid = li.dataset.mid; if (noteOpen) { if (noteDirty()) return flash("Save or cancel the note you are writing first."); closeNote(); } openNote($(`#history li[data-mid="${CSS.escape(mid)}"]`)); }
  else if (b.dataset.r) rateMix(li, +b.dataset.r);
  else if (b.classList.contains("no-save")) closeNote();
});

function stemsLine(st) {
  if (!st || st.state === "not running") return "Stem mixes: off";
  const dev = st.device ? ` (${st.device === "cuda" ? "GPU" : "CPU"})` : "";
  if (st.state === "mapping") return `Stems ${st.separated} of ${st.total}, paused while mapping. Song maps ${st.mapped} of ${st.separated}${dev}`;
  if (st.state === "listening for genres") return `Listening for genres, ${st.to_listen} songs to go${dev}`;
  const what = { idle: "done", "loading model": "loading models" }[st.state] || st.state;
  return `Stems${st.total != null ? ` ${st.done} of ${st.total}` : ""}: ${what}${dev}`;
}
const genresLine = (g) => (!g || g.sorted == null ? "" : `Genres: ${g.sorted} sorted${g.unsorted ? `, ${g.unsorted} not yet` : ""}`);
const esc = (x) => String(x ?? "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));

function ensurePoolOption(v) {
  const sel = $("#pool");
  if (![...sel.options].some((o) => o.value === v)) {
    const o = document.createElement("option");
    o.value = v; o.textContent = v === "folder:" ? "Loose files in the music folder" : v.replace(":", ": ");
    sel.appendChild(o);
  }
}

// ------------------------------------------------------------ controls
const busy = (r, m) => { if (r && r.ok === false) flash(r.reason === "already mixing" ? m : cap(r.reason || "That didn't work")); return r && r.ok !== false; };
const skip = async () => { if (busy(await post("/api/skip"), "Already mixing. Skip after this mix.")) flash("Skipping at the next clean point"); };
$("#skip").onclick = $("#mini-skip").onclick = skip;
$("#other").onclick = async () => { if (busy(await post("/api/reshuffle"), "Already mixing into the next song")) flash("Picking a different next song"); };
document.querySelectorAll(".seg").forEach((g) => (g.onclick = (e) => { const b = e.target.closest("button"); if (b) post("/api/settings", { [g.id]: b.dataset.v }); }));
$("#beat-only").onchange = (e) => post("/api/settings", { beat_only: e.target.checked });
$("#pool").onchange = (e) => {
  const v = e.target.value;
  post("/api/settings", { pool: v === "all" ? { type: "all" } : { type: v.split(":")[0], value: v.slice(v.indexOf(":") + 1) } });
};
$("#rescan").onclick = () => { post("/api/rescan"); flash("Scanning the music folder"); };
let flashT;
function flash(m) {  // a popover, so it also shows above an open dialog
  const n = $("#note");
  n.textContent = m;
  if (n.showPopover) { if (n.matches(":popover-open")) n.hidePopover(); n.showPopover(); }
  clearTimeout(flashT);
  flashT = setTimeout(() => { if (n.hidePopover) n.hidePopover(); n.textContent = ""; }, 4000);
}
function tab(k) {
  if (document.body.dataset.tab === k) $(`#v-${k}`).scrollTo({ top: 0, behavior: "smooth" });
  document.body.dataset.tab = k;
  document.querySelectorAll("nav button").forEach((b) => (b.dataset.tab === k ? b.setAttribute("aria-current", "page") : b.removeAttribute("aria-current")));
  refit();
}
document.querySelectorAll("nav button").forEach((b) => (b.onclick = () => tab(b.dataset.tab)));
$("#mini-t").onclick = () => tab("decks");
tab("decks");
function side(k) {
  document.body.dataset.side = k; store.set("djSide", k);
  document.querySelectorAll("#side-tabs button").forEach((b) => b.setAttribute("aria-pressed", b.dataset.side === k));
}
$("#side-tabs").onclick = (e) => { const b = e.target.closest("button"); if (b) side(b.dataset.side); };
side(store.get("djSide", "party"));

// dialogs: the X, a tap outside and Esc close them
const openDlg = (d) => { d.showModal(); const x = d.querySelector(".shut"); if (x) x.focus({ preventScroll: true }); };  // never land on a picker (iOS opens it on focus)
document.querySelectorAll("dialog").forEach((d) => d.addEventListener("click", (e) => { if (e.target === d || e.target.closest(".shut")) d.close(); }));
$("#to-set").onclick = () => openDlg($("#setdlg"));

// the app's settings: they count at once, for everybody
const country = (c) => { try { return new Intl.DisplayNames(["en"], { type: "region" }).of(c); } catch { return c; } };
function paintPrefs(p) {
  if (!p.ok) return flash(p.reason || "The DJ isn't answering");
  $("#vpn-box").hidden = !p.imports;
  $("#vpn-set").hidden = !p.vpn_kind;
  $("#vpn-none").hidden = !!p.vpn_kind;
  $("#vpn-none").textContent = p.vpn_kind === "" ? "They use your normal connection. To add a VPN, follow \"Set up a VPN\" in the installation guide." : "The downloader isn't running, so nothing can be changed here.";
  $("#vpn-on").checked = p.vpn;
  $("#tv-jokes").checked = p.tv_jokes;
  $("#vpn-fail").hidden = !p.vpn;
  document.querySelectorAll("#colours button").forEach((b) => b.setAttribute("aria-pressed", b.dataset.v.toLowerCase() === p.colour));
  $("#own").value = p.colour;
  $("#own-said").textContent = p.shown === p.colour ? "" : "Shown a little lighter or darker than your pick, so everything stays easy to read.";
  repaint(p.colour);
  document.querySelectorAll("#appdlg .seg").forEach((g) => g.querySelectorAll("button").forEach((b) => b.setAttribute("aria-pressed", b.dataset.v === String(p[g.dataset.p]))));
  $("#jingle-t").textContent = p.jingle || "None";
  $("#jingle-no").hidden = !p.jingle;
}
const setPref = async (body) => { const r = await post("/api/prefs", body); paintPrefs(r); return r.ok; };
$("#to-app").onclick = async () => {
  const p = await fetch("/api/prefs").then((r) => r.json()).catch(() => ({}));
  paintPrefs(p);
  if (!p.ok) return;
  $("#vpn-said").textContent = "";
  $("#setdlg").close();
  openDlg($("#appdlg"));
  calmLeft();
  paintLeft(await fetch("/api/leftovers").then((r) => r.json()).catch(() => ({})));
};
const signOut = async (q) => { const r = await post(`/logout${q}`, {}); if (r.ok) location.reload(); else flash("That didn't work. Try again."); };
$("#out").onclick = () => signOut("");
$("#out-all").onclick = () => signOut("?all=1");
let leftT = 0;
const calmLeft = () => { clearTimeout(leftT); leftT = 0; $("#left-go").textContent = "Delete these files"; };
const gb = (b) => (b >= 1e9 ? `${(b / 1e9).toFixed(1)} GB` : `${Math.max(1, Math.round(b / 1e6))} MB`);
function paintLeft(r) {  // separated parts (stems) of songs that left the library
  const d = r.done;
  $("#left-box").hidden = !r.songs && !d;
  $("#left-go").hidden = !r.songs;
  $("#left-said").textContent = (d ? `${gb(d.bytes)} freed. ${d.failed ? `${d.failed} files couldn't be deleted. ` : ""}` : "")
    + (r.songs ? `Files for stem mixes from ${r.songs.toLocaleString()} ${r.songs === 1 ? "song that is" : "songs that are"} no longer in your library take up ${gb(r.bytes)}.` : "");
}
$("#left-go").onclick = async () => {  // a second tap confirms
  if (!leftT) { $("#left-go").textContent = "Tap again to delete them for good"; leftT = setTimeout(calmLeft, 4000); return; }
  calmLeft();
  $("#left-go").disabled = true;
  $("#left-said").textContent = "Deleting. This can take a few minutes.";
  const r = await post("/api/leftovers", {});
  $("#left-go").disabled = false;
  if (r.ok) paintLeft(r); else $("#left-said").textContent = "That didn't work. Try again.";
};
document.querySelectorAll("#appdlg .seg").forEach((g) => (g.onclick = (e) => { const b = e.target.closest("button"); if (b) setPref({ [g.dataset.p]: JSON.parse(b.dataset.v) }); }));
$("#vpn-on").onchange = (e) => setPref({ vpn: e.target.checked });
$("#tv-jokes").onchange = (e) => setPref({ tv_jokes: e.target.checked });
$("#colours").onclick = (e) => { const b = e.target.closest("button"); if (b) setPref({ colour: b.dataset.v.toLowerCase() }); };
$("#own").onchange = (e) => setPref({ colour: e.target.value });
$("#jingle-no").onclick = () => setPref({ jingle: 0 });
$("#vpn-test").onclick = async () => {
  const b = $("#vpn-test"), say = (m) => { $("#vpn-said").textContent = m; };
  b.disabled = true;
  say("Testing. This takes a few seconds.");
  const r = await post("/api/vpn/test", {});
  b.disabled = false;
  say(r.state === "gone" ? "The VPN isn't running, or its address is wrong." : r.state === "down" ? "The VPN is running, but nothing gets through it."
    : r.state !== "up" ? "The downloader didn't answer. Try again in a minute." : r.hidden === false ? "It answers, but downloads would still show your own address. This isn't a working VPN."
    : `It works. YouTube sees a visitor from ${r.country ? country(r.country) : "another address"}.`);
};
const mixHome = $("#mixinfo").parentNode;
$("#mix-open").onclick = () => {  // phone: the mix in detail
  if (wide.matches || !S) return;
  $("#mixdlg-h").textContent = $("#mix-name").textContent;
  $("#mixdlg").append($("#mixinfo"));
  openDlg($("#mixdlg"));
};
$("#mixdlg").addEventListener("close", () => mixHome.append($("#mixinfo")));
const wideNow = () => { if (wide.matches && $("#mixdlg").open) $("#mixdlg").close(); $("#mix-open").tabIndex = wide.matches ? -1 : 0; refit(); };
wide.addEventListener("change", wideNow); wideNow();

// delete a song: confirm, then the DJ moves it to .dj-trash in the music folder (after it finishes if playing)
const isImport = (id) => id >= 1e9;  // a YouTube song
function askDelete(title, yt) {
  const d = $("#confirmdel");
  $("#cd-title").textContent = `Delete ${title}?`;
  $("#cd-text").textContent = yt ? "It is a YouTube song: its files are deleted for good. If it is playing, that happens after it finishes." : "It moves to the .dj-trash folder in your music folder (empty it yourself when sure). If it is playing or up next, it goes after it finishes.";
  return new Promise((res) => {
    const end = (v) => { d.onclose = null; if (d.open) d.close(); res(v); };
    $("#cd-yes").onclick = () => end(true);
    $("#cd-no").onclick = () => end(false);
    d.onclick = (e) => { if (e.target === d) end(false); };  // tap outside
    d.onclose = () => end(false);  // Esc
    d.showModal();
  });
}
async function deleteSong(id, title) {
  if (!(await askDelete(title, isImport(id)))) return false;
  const r = await post(`/api/track/${id}/delete`, {});
  if (!r || !r.ok) { flash((r && r.reason) || "Couldn't delete that song"); return false; }
  flash(r.when === "later" ? `"${title}" will be deleted after it finishes` : r.youtube ? `"${title}" deleted` : `"${title}" moved to .dj-trash`);
  return true;
}
let FACETS = null;  // the genre list
// the song menu, the same for every list: s = {tid, title, artist, ..., req: a guest's request, own: in the host's queue, deck}
let SM = null;
async function openSong(s) {
  SM = s;
  const sm = $("#songmenu"), show = (k, v) => { sm.querySelector(`[data-do=${k}]`).hidden = !v; };
  $("#sm-title").textContent = s.title || "YouTube song";
  $("#sm-sub").textContent = [s.artist, s.bpm && `${Math.round(s.bpm)} BPM`, s.key, s.req && `asked by ${s.req.name}`].filter(Boolean).join(", ");
  show("add", s.tid && !s.deck && !s.own && !s.req && !queueIds.includes(s.tid));
  show("unname", s.req && s.req.shown); show("block", s.req); show("remove", s.req || s.own);
  show("map", s.tid && !s.loading); show("jingle", s.tid && !s.loading && !isImport(s.tid)); show("del", s.tid && !s.loading);
  const g = $("#sm-genre");
  g.parentNode.hidden = !s.tid || s.loading;
  g.innerHTML = `<option value="">${esc(s.genre_label || "Pick one")}</option>`;
  openDlg(sm);
  if (!FACETS) await loadFacets();
  if (!FACETS || SM !== s) return;
  g.innerHTML += FACETS.families.filter((f) => f.key !== "unknown").map((f) => `<option value="${esc(f.key)}">${esc(f.label)}</option>` +
    f.styles.map((x) => `<option value="${esc(x.key)}">&nbsp;&nbsp;· ${esc(x.label)}</option>`).join("")).join("") + '<option value="-">Automatic (undo my fix)</option>';
}
$("#sm-genre").onchange = async (e) => {
  const value = e.target.value === "-" ? "" : e.target.value;
  if (!e.target.value) return;
  $("#songmenu").close();
  const r = await post(`/api/track/${SM.tid}/genre`, { value });
  flash(!r.ok ? "Couldn't save that genre" : value ? `Genre saved: ${r.label}` : "Genre back to automatic (from the next genre sort)");
  if (r.ok) search();
};
$("#songmenu").addEventListener("click", async (e) => {
  const b = e.target.closest("[data-do]"), s = SM;
  if (!b) return;
  $("#songmenu").close();
  const k = b.dataset.do;
  if (k === "add") addSong(s.tid, s.title);
  else if (k === "map") openMap(s.tid);
  else if (k === "jingle") { if (await setPref({ jingle: s.tid })) flash(`"${s.title}" plays while the DJ starts`); }
  else if (k === "remove" && !s.req) queueOp({ op: "remove", id: s.tid });
  else if (k === "del") { if (await deleteSong(s.tid, s.title)) { libResults = libResults.filter((x) => x.id !== s.tid); renderResults(); } }
  else partyOp(k, s.req.id);
});

async function loadFacets() {
  const f = await fetch("/api/facets").then((r) => r.json()).catch(() => null);
  if (!f || !f.families) return;
  FACETS = f;
  const sel = $("#pool");
  const cur = sel.value;
  sel.innerHTML = '<option value="all">Whole library</option>';
  const dance = document.createElement("optgroup"); dance.label = "Dance genres";
  const other = document.createElement("optgroup"); other.label = "Other genres";
  for (const fam of f.families) {
    if (fam.key === "unknown") continue;
    const grp = fam.dance ? dance : other;
    grp.insertAdjacentHTML("beforeend", `<option value="family:${esc(fam.key)}">${esc(fam.label)} (${fam.count})</option>`);
    for (const st of fam.styles) grp.insertAdjacentHTML("beforeend", `<option value="family:${esc(st.key)}">&nbsp;&nbsp;· ${esc(st.label)} (${st.count})</option>`);
  }
  const unk = f.families.find((x) => x.key === "unknown");
  if (unk) other.insertAdjacentHTML("beforeend", `<option value="family:unknown">Unsorted (${unk.count})</option>`);
  const d = document.createElement("optgroup"); d.label = "Folder";
  const loose = f.folders.find(([name]) => name === "");
  if (loose) d.insertAdjacentHTML("beforeend", `<option value="folder:">Loose files in the music folder (${loose[1]})</option>`);
  for (const [name, n] of f.folders.filter(([name]) => name)) d.insertAdjacentHTML("beforeend", `<option value="folder:${esc(name)}">${esc(name)} (${n})</option>`);
  sel.append(dance, other, d);
  ensurePoolOption(cur); sel.value = cur;
}

// ------------------------------------------------------------ state stream
let es = null, esOpenedAt = 0, esRetry = null;
function connect() {
  clearTimeout(esRetry);
  if (es) es.close();
  esOpenedAt = performance.now();
  es = new EventSource(`/api/events?cid=${cid}`);
  es.onopen = () => { sentOff = 0; sentAt = 0; };  // server forgets the offset when the stream drops
  es.onmessage = (e) => render(JSON.parse(e.data));
  es.onerror = async () => {
    es.close(); esRetry = setTimeout(connect, 3000);
    if ((await fetch("/api/state").catch(() => ({}))).status === 401) location.reload();  // the password has changed
  };
}
// back from the lock screen / another app: the live updates and the stream may both have gone stale
document.addEventListener("visibilitychange", () => {
  if (document.visibilityState !== "visible") return;
  if (performance.now() - stateAt > 3000) connect();
  checkAt = 0;
});
// ------------------------------------------------------------ start-up screen and intro music
// Shown until the DJ's song list is ready (after a restart that can take a while). The intro starts by
// itself where the browser allows it; iPhone needs a tap first.
const boot = $("#boot"), jingle = $("#jingle");
let booted = false, jingleTried = false;
const n0 = (x) => Number(x || 0).toLocaleString("en-IN");
function renderBoot(s) {
  if (booted) return;
  const L = s.loading || { ready: true };
  if (L.ready) return bootDone();
  const fill = $("#boot-fill");
  if (L.total > 0) {
    fill.classList.remove("wait");
    fill.style.width = `${Math.max(3, Math.round(100 * L.done / L.total))}%`;
    $("#boot-title").textContent = "Getting your songs ready";
    $("#boot-sub").textContent = `${n0(L.done)} of ${n0(L.total)} songs, ${Math.round(100 * L.done / L.total)}%`;
  } else {
    fill.classList.add("wait");
    $("#boot-title").textContent = "Still no DJ. Starting without one.";
    $("#boot-sub").textContent = L.scanning ? "Reading your music folder" : "Checking your library";
  }
}
function bootDone() {
  booted = true;
  boot.classList.add("done");
  setTimeout(() => boot.remove(), 800);
  loadFacets();
  search();
  fadeJingle();
}
function playJingle() {
  if (!jingle.src) jingle.src = "/jingle";
  jingle.volume = 0.8;
  return jingle.play().then(() => {
    $("#boot-music").hidden = true;
    $("#boot-track").hidden = false;
  });
}
function fadeJingle() {
  if (jingle.paused) return;
  const t0 = performance.now(), v0 = jingle.volume;
  const step = () => {
    const k = (performance.now() - t0) / 3000;
    if (k >= 1 || jingle.volume === v0 && k > 0.1 && v0 === 1) { jingle.pause(); return; }  // iPhone: no volume control
    jingle.volume = Math.max(0, v0 * (1 - k));
    requestAnimationFrame(step);
  };
  requestAnimationFrame(step);
}
// only if the start-up takes a moment (no music for a page that is ready at once)
setTimeout(() => {
  if (booted || jingleTried) return;
  jingleTried = true;
  playJingle().catch(() => { if (!booted) $("#boot-music").hidden = false; });
}, 1200);
$("#boot-music").addEventListener("click", () => { jingleTried = true; playJingle().catch(() => {}); });
jingle.addEventListener("error", () => { $("#boot-music").hidden = true; $("#boot-track").hidden = true; });

// ------------------------------------------------------------ songs: search the library or paste a YouTube link
let libResults = [], queueIds = [], searchT = 0, searchSeq = 0;
// how a song would fit after what is playing now
function fitOf(t) {
  const d = S && S.live_deck;
  if (!d || !d.play_bpm) return "";
  if (Math.abs(t.bpm / d.play_bpm - 1) > 0.06 || t.conf < 0.55) return "tempo jump";
  return camelotFit(d.key, t.key) === false ? "key clash" : "fits now";
}
function renderResults() {
  const next = new Set((S && S.party && S.party.requests || []).map((r) => r.tid));
  $("#results").innerHTML = libResults.map((t) => {
    const i = queueIds.indexOf(t.id), inn = i >= 0 || next.has(t.id);
    return `<li data-id="${t.id}"><button class="t"><b>${esc(t.title)}</b><small>${esc([t.artist, `${Math.round(t.bpm)} BPM`, t.key, fitOf(t)].filter(Boolean).join(", "))}</small></button>
      ${inn ? '<span class="dim in">In line</span>' : `<button class="sq add" aria-label="Add ${esc(t.title)} to your queue">${icon("plus")}</button>`}</li>`;
  }).join("");
}
async function search() {
  const q = $("#q").value.trim(), seq = ++searchSeq;
  if (ytLink(q)) return;
  const r = await fetch(`/api/tracks?v=2&limit=80&q=${encodeURIComponent(q)}`).then((x) => x.json()).catch(() => null);
  if (!r || seq !== searchSeq) return;
  libResults = r.tracks || [];
  $("#lib-count").textContent = !r.total ? "No songs match" : (q ? `${n0(r.total)} match${r.total === 1 ? "" : "es"}` : `${n0(r.total)} songs`) + (r.after && r.after.title ? `, best after ${r.after.title}` : "");
  renderResults();
}
async function addSong(id, title) {
  const r = await post("/api/queue", { op: "add", id });
  if (r.queue) { queueIds = r.queue; renderResults(); }
  flash(r.note || (r.queue ? `Added: ${title}` : r.reason || "Couldn't add that song"));
  return !!r.queue;
}
$("#results").addEventListener("click", (e) => {
  const li = e.target.closest("li"), b = e.target.closest("button"), t = li && libResults.find((x) => x.id === +li.dataset.id);
  if (!t || !b) return;
  if (b.classList.contains("add")) { b.disabled = true; addSong(t.id, t.title).then((ok) => { if (!ok) b.disabled = false; }); } else openSong({ ...t, tid: t.id });
});
const ytLink = (u) => /^(https?:\/\/)?([\w-]+\.)*(youtube\.com|youtu\.be)\//i.test(u);
const isList = (u) => /[?&]list=(?!RD(?!CLAK))[\w-]{10,}/.test(u);  // same rule as list_id() in app/imports.py
$("#q").addEventListener("input", () => {
  const u = $("#q").value.trim(), yt = ytLink(u), list = isList(u);
  $("#q-x").hidden = !u;
  $("#yt").hidden = !yt; $("#results").hidden = $("#lib-count").hidden = yt;
  clearTimeout(searchT);
  if (!yt) { searchT = setTimeout(search, 220); return; }
  const off = S && !S.imports;
  $("#yt-t").textContent = list ? "That's a YouTube playlist" : "That's a YouTube link";
  $("#yt-s").textContent = off ? "YouTube songs are switched off on this DJ." : list ? "The DJ adds the songs as it plays. They are deleted after they play." : "The DJ fetches the song and adds it to your queue. It is deleted after it plays.";
  $("#yt-add").textContent = list ? "Add in order" : "Add this song";
  $("#yt-add").hidden = off;
  $("#yt [data-order=random]").hidden = off || !list;
  $("#yt [data-order=one]").hidden = off || !list || !/[?&]v=|youtu\.be\/|\/shorts\//.test(u);
});
$("#q-x").onclick = () => { $("#q").value = ""; $("#q").dispatchEvent(new Event("input")); $("#q").focus(); };
$("#q").addEventListener("keydown", (e) => { if (e.key === "Enter") $("#q").blur(); });
$("#yt").addEventListener("click", async (e) => {
  const b = e.target.closest("[data-order]");
  if (!b) return;
  b.disabled = true;
  const r = await post("/api/imports", { url: $("#q").value.trim(), order: b.dataset.order });
  b.disabled = false;
  if (r.ok) { $("#q").value = ""; $("#q").dispatchEvent(new Event("input")); }
  flash(r.ok ? r.note || "Song added. It joins your queue when it's ready." : r.reason || "Couldn't add that link");
});
let lastFitKey = "", fitT = 0;
function refitLibrary(s) {  // the songs lined up changed: sort the library by fit again
  const k = [s.deck_a && s.deck_a.id, s.deck_b && s.deck_b.id, (s.queue || []).map((t) => t.id).join(".")].join("|");
  if (k === lastFitKey) return;
  lastFitKey = k;
  clearTimeout(fitT);
  fitT = setTimeout(search, 400);
}

// ------------------------------------------------------------ up next: guests' requests, your queue, songs on their way, then the DJ's own plan
const YT_STEP = { listing: "Reading the playlist", waiting: "Waiting for YouTube", downloading: "Downloading", analysing: "Analysing", splitting: "Splitting into stems" };
const lower = (x) => x.charAt(0).toLowerCase() + x.slice(1);
const PT_STEP = { getting: "getting ready", next: "plays next" };
function importStep(t) {
  if (t.state === "failed") return t.error || "Failed";
  if (t.state === "parked") return `${t.stuck ? "Paused, the last 3 failed. " : ""}${t.count} more, added as the DJ plays${t.skipped ? `, ${t.skipped} over 10 min skipped` : ""}`;
  return YT_STEP[t.state] + (t.state === "downloading" && t.percent ? `, ${t.percent}%` : "") + (t.no_vpn ? ", without VPN" : "");
}
const ops = (first, last) => `<span class="ops"><button class="sq" data-op="up" aria-label="Move up"${first ? " disabled" : ""}>${icon("up")}</button><button class="sq" data-op="down" aria-label="Move down"${last ? " disabled" : ""}>${icon("down")}</button><button class="sq" data-op="remove" aria-label="Remove">${icon("x")}</button></span>`;
let LINE = [], lineKey = "", editing = false;
function renderLine(s) {
  const q = s.queue || [], reqs = s.party && s.party.on ? s.party.requests : [], imp = s.imports || [];
  const byReq = new Map(reqs.map((r) => [r.tid, r])), decks = [s.deck_a, s.deck_b].filter(Boolean).map((d) => d.id);
  const own = q.filter((t) => !byReq.has(t.id)), mine = own.filter((t) => !t.request);
  const line = reqs.filter((r) => !decks.includes(r.tid)).map((r) => {
    const t = q.find((x) => x.id === r.tid) || {}, i = r.step === "getting" && imp.find((x) => x.id === r.tid);
    return { ...t, tid: r.tid, title: r.title || "YouTube song", artist: r.artist, req: r, loading: r.step === "getting", mark: true, first: r === reqs[0], last: r === reqs[reqs.length - 1],
      sub: [`Asked by ${r.name}`, i ? lower(importStep(i)) : PT_STEP[r.step], r.youtube && !i && "YouTube"] };
  });
  own.forEach((t) => line.push({ ...t, tid: t.id, own: true, mark: !!t.request, first: t === own[0], last: t === own[own.length - 1],
    sub: [t.request ? `Asked by ${t.request}` : "Your pick", t.artist, t.youtube && "YouTube, deleted after it plays"] }));
  imp.filter((t) => !byReq.has(t.id)).forEach((t) => line.push({ imp: t, title: t.title || "YouTube song", sub: [importStep(t)] }));
  (s.ahead || []).filter((t) => !decks.includes(t.id) && !line.some((x) => x.tid === t.id)).forEach((t) => line.push({ ...t, tid: t.id, sub: ["DJ's plan", t.artist] }));
  const moved = q.map((t) => t.id).join() !== queueIds.join();
  queueIds = q.map((t) => t.id);
  const next = s.in_deck && !s.in_deck.on_air ? s.in_deck : null;
  const key = JSON.stringify([line, editing, next && next.id]);
  if (key === lineKey) return;
  lineKey = key; LINE = line;
  setText($("#q-after"), next ? `After ${next.title}, which is next on deck ${SIDE[next.id]}.` : line.length ? "" : s.closing ? "The DJ stops after the last song." : s.running ? "The DJ is planning the next songs." : "Add songs, or let the DJ choose once the set starts.");
  $("#q-after").hidden = !$("#q-after").textContent;
  $("#q-edit").hidden = !line.some((x) => x.req || x.own);
  if ($("#q-edit").hidden) editing = false;
  $("#q-edit").textContent = editing ? "Done" : "Change order";
  $("#q-clear").hidden = !mine.length;
  $("#line").innerHTML = line.map((x, i) => `<li data-i="${i}"${x.mark ? ' class="mine"' : ""}><span class="no n">${i + 1}</span>
    <${x.imp ? "span" : "button"} class="t"><b>${esc(x.title)}</b><small>${esc(x.sub.filter(Boolean).join(", "))}</small>${x.bpm ? `<small class="more-info">${esc([`${Math.round(x.bpm)} BPM`, x.key, x.duration && fmt(x.duration)].filter(Boolean).join(", "))}</small>` : ""}</${x.imp ? "span" : "button"}>
    ${x.imp ? `<span class="ops">${x.imp.state === "failed" ? `<button class="sq" data-op="retry" aria-label="Try again">${icon("again")}</button>` : ""}<button class="sq" data-op="cancel" aria-label="${x.imp.state === "parked" ? "Cancel the rest of the playlist" : "Cancel"}">${icon("x")}</button></span>`
      : editing && (x.req || x.own) ? ops(x.first, x.last) : ""}</li>`).join("");
  if (moved) renderResults();
}
const queueOp = async (body) => { const r = await post("/api/queue", body); if (r.note) flash(r.note); };
$("#line").addEventListener("click", (e) => {
  const li = e.target.closest("li"), b = e.target.closest("button"), x = li && LINE[+li.dataset.i];
  if (!x || !b) return;
  const op = b.dataset.op;
  if (!op) return openSong(x);
  if (x.imp) return post("/api/imports", { op, id: x.imp.id });
  if (x.req) return partyOp(op, x.req.id);
  if (op === "remove") return queueOp({ op, id: x.tid });
  const own = LINE.filter((y) => y.own), to = own[own.indexOf(x) + (op === "up" ? -1 : 1)];
  if (to) queueOp({ op: "move", id: x.tid, index: queueIds.indexOf(to.tid) });
});
$("#q-edit").onclick = () => { editing = !editing; if (S) renderLine(S); };
$("#q-clear").onclick = () => queueOp({ op: "clear" });

// ------------------------------------------------------------ party: guests ask for songs on their own page (app/party.py)
// Opened at home: guests get the home address, as in the QR code (Party.home_url in app/party.py)
const HOME = /^(192\.168|10\.\d+|172\.(1[6-9]|2\d|3[01]))\.\d+\.\d+$/.test(location.hostname) && `${location.hostname}:9160`;
let noticed = 0;  // the last message from the DJ that was shown
let lastPtKey = "", ptUrl = "", ptQr = "", ptEndT = 0;
const PT_DONE = { block: "Blocked. Tap New code in Party, so this phone can't come back as somebody else.", new_code: "New code. Guests who are in stay in." };
const partyOp = async (op, id) => { const r = await post("/api/party", { op, id }); if (r && r.ok === false) flash(r.reason); else if (r && r.ok && PT_DONE[op]) flash(PT_DONE[op]); return r; };
function renderParty(s) {
  const p = s.party, key = JSON.stringify(p);
  if (!p || key === lastPtKey) return;
  lastPtKey = key;
  $("#pt-off").hidden = p.on; $("#pt-on").hidden = !p.on;
  const asks = p.on ? p.asks.length + p.tvs.ask.length : 0;
  $("#badge").hidden = !asks;
  if (p.qr !== ptQr) { ptQr = p.qr; $("#pt-qr").src = p.qr; }  // a new one for each party
  const at = HOME || p.url.replace(/^https?:\/\//, "");
  if (p.url !== ptUrl) { ptUrl = p.url; $("#pt-url").textContent = at; $("#pt-wifi").hidden = !HOME; }
  if (!p.on) return;
  $("#badge").textContent = asks;
  $("#pt-tvs").innerHTML = p.tvs.ask.map((t) => `<div class="ask" data-id="${t.id}"><div class="split"><p><b>A screen wants to connect</b>Allow it if the TV or laptop shows this number.</p><span class="n">${t.n}</span></div><div class="two"><button class="main" data-op="tv_ok">Allow</button><button class="soft" data-op="tv_no">Decline</button></div></div>`).join("")
    + p.tvs.on.map((t) => `<div class="card split" data-id="${t.id}"><p><b>Screen ${t.n} ${t.here || t.plays ? "is connected" : "is not open"}</b><small>${t.plays ? "Playing the music" : t.here ? "Screen only, no sound" : "Allowed until the party ends"}</small></p><button class="soft" data-op="tv_off">Remove</button></div>`).join("");
  $("#pt-tv").textContent = p.tvs.ask.length + p.tvs.on.length ? "" : `For a TV or laptop screen, open ${at}/tv on it.`;
  $("#pt-tvn").hidden = !p.tvs.more;
  $("#pt-code").textContent = `${p.code.slice(0, 3)} ${p.code.slice(3)}`;
  $("#pt-count").textContent = `${p.guests} ${p.guests === 1 ? "guest has" : "guests have"} asked, ${p.played} played`;
  $("#pt-pause").textContent = p.paused ? "Allow requests" : "Pause requests";
  $("#pt-asks").innerHTML = p.asks.map((a) => `<div class="card" data-id="${a.id}"><p>${esc(a.old)} wants to be called <b>${esc(a.new)}</b></p><div class="two"><button class="soft" data-op="name_no">Decline</button><button class="main" data-op="name_ok">Approve</button></div></div>`).join("");
  $("#pt-now").hidden = !p.now;
  if (p.now) { $("#pt-now").dataset.id = p.now.id; $("#pt-now small").textContent = `Asked by ${p.now.name}`; }
  $("#pt-none").hidden = p.requests.length > 0;
  $("#pt-list").innerHTML = p.requests.map((r, i) => `<li data-id="${r.id}"><span class="no n">${i + 1}</span><button class="t"><b>${esc(r.title || "YouTube song")}</b><small>${esc([r.name, PT_STEP[r.step] || "ready", r.youtube && "YouTube"].filter(Boolean).join(", "))}</small></button>${ops(i === 0, i === p.requests.length - 1)}</li>`).join("");
}
const calm = () => { clearTimeout(ptEndT); ptEndT = 0; $("#pt-end").textContent = "End party"; };
$("#pt-start").onclick = () => partyOp("start");
$("#pt-pause").onclick = () => partyOp(S.party.paused ? "resume" : "pause");
$("#pt-new").onclick = () => partyOp("new_code");
$("#pt-tvn").onsubmit = async (e) => { e.preventDefault(); const r = await partyOp("tv_n", +$("#pt-tvi").value); if (r && r.ok) $("#pt-tvi").value = ""; };
$("#pt-end").onclick = () => {  // a second tap confirms
  if (ptEndT) { calm(); return partyOp("end"); }
  $("#pt-end").textContent = "Tap again to end it and remove all requests";
  ptEndT = setTimeout(calm, 4000);
};
$("#pt-copy").onclick = async () => { try { await navigator.clipboard.writeText(ptUrl); flash("Link copied"); } catch { prompt("Copy this link", ptUrl); } };
$("#pt-now button").onclick = () => partyOp("unname", +$("#pt-now").dataset.id);
for (const l of ["#pt-list", "#pt-asks", "#pt-tvs"]) $(l).addEventListener("click", (e) => {
  const b = e.target.closest("button"), row = b && b.closest("[data-id]");
  if (!row) return;
  if (b.dataset.op) return partyOp(b.dataset.op, +row.dataset.id);
  const r = S.party.requests.find((x) => x.id === +row.dataset.id);
  if (r) openSong({ ...(S.queue.find((t) => t.id === r.tid) || {}), tid: r.tid, title: r.title, artist: r.artist, req: r, loading: r.step === "getting" });
});

// ------------------------------------------------------------ song map viewer
const SEC_COL = { intro: "#3b6ea8", groove: "#4f5d73", build: "#d9a03a", drop: "#ff5a36", breakdown: "#2fd5c8",
  outro: "#6b4fa8", verse: "#487554", chorus: "#ff7a4f", bridge: "#a84f8d", break: "#2fa8d5", full: "#b94945" };
let MV = null;
async function openMap(id) {
  const r = await fetch(`/api/map/${id}`).then((x) => (x.ok ? x.json() : null)).catch(() => null);
  if (!r) { flash("No song map for this song yet"); return; }
  MV = r;
  $("#mapview").hidden = false;
  const m = r.map;
  $("#mv-title").textContent = `${r.artist ? r.artist + " – " : ""}${r.title || ""}`;
  $("#mv-info").textContent = m ? `${m.bpm.toFixed(1)} BPM (constant fit ${m.fit.bpm.toFixed(2)}, ±${m.fit.rms_ms} ms) · key ${m.key || "–"} · ${m.mode === "edm" ? "EDM sections" : "song sections"} · beats: ${m.beat_model || "?"} · drums: ${m.drum_model || m.drum_split} · ${m.bars.length} bars`
    : "Not mapped yet: only the current analysis is shown.";
  drawMap();
}
function mvClose() { $("#mapview").hidden = true; MV = null; }
// the one sections row: what the DJ uses (the song map's sections, named from what plays in them), or
// the old 8-bar labels for a song without a map. A correction is kept by the map section (or old phrase).
function mvSecs() {
  if (!MV || !MV.old) return [];
  const o = MV.old, end = o.downbeat + o.bars * o.bar_s;
  if (o.sections && o.sections.length) {
    const sc = o.sections;
    return sc.map((s, i) => ({ which: "map", bar: s.mbar, t: s.t, t1: i + 1 < sc.length ? sc[i + 1].t : end, label: s.label, conf: 1, s: { bar: s.bar, t: s.t } }));
  }
  const ph = o.phrases;
  return ph.map((p, i) => ({ which: "old", bar: p.bar, t: p.t, t1: i + 1 < ph.length ? ph[i + 1].t : end, label: p.label === "body" ? "groove" : p.label, conf: 1, s: { bar: p.bar, t: p.t } }));
}
const WAVES = {};
function loadWave(id) {
  if (!WAVES[id]) WAVES[id] = fetch(`/api/wave/${id}`).then((r) => (r.ok ? r.json() : null)).catch(() => null)
    .then((w) => { WAVES[id] = Promise.resolve(w); WAVES[id].v = w; return w; });
  return WAVES[id];
}
function lighten(hex, f) {  // a colour mixed toward white (readable text on its own dark tint)
  const v = parseInt(hex.slice(1, 7), 16), ch = (sh) => Math.round(((v >> sh) & 255) + (255 - ((v >> sh) & 255)) * f);
  return `rgb(${ch(16)},${ch(8)},${ch(0)})`;
}
function drawMap() {
  if (!MV) return;
  const cv = $("#mv-canvas"), W = cv.clientWidth, H = MV.h || 330, dpr = window.devicePixelRatio || 1;
  if (cv.width !== W * dpr || cv.height !== H * dpr) { cv.width = W * dpr; cv.height = H * dpr; cv.style.height = H + "px"; }
  const g = cv.getContext("2d");
  g.setTransform(dpr, 0, 0, dpr, 0, 0);
  g.clearRect(0, 0, W, H);
  const m = MV.map, dur = m ? m.duration : (MV.old.downbeat + MV.old.bars * MV.old.bar_s);
  const L = 92, X = (t) => L + (t / dur) * (W - L - 8);
  const fixes = {}; for (const f of MV.fixes) fixes[`${f.map}:${f.bar}`] = f.label;
  g.font = "11px system-ui"; g.textBaseline = "middle";
  const lane = (y, h, name) => { g.fillStyle = "#8a93a3"; g.fillText(name, 6, y + h / 2); };
  const rows = [];
  // sections: a loudness waveform coloured by section, with the section names in pills under it
  const secs = mvSecs();
  const secAt = (t) => secs.find((s) => t >= s.t && t < s.t1) || secs[secs.length - 1];
  const colOf = (s) => SEC_COL[(s && (fixes[`${s.which}:${s.bar}`] || s.label))] || "#555";
  const WY = 6, WH = 58, PY = WY + WH + 6, PH = 22;
  if (m && m.feat && m.feat.mix) {
    const mix = m.feat.mix, bts = m.beats;
    const top = [...mix].sort((p, q) => p - q)[Math.floor(mix.length * 0.98)], floor = top - 22;
    const bw = Math.max(1, (W - L - 8) / mix.length * 0.72);
    for (let k = 0; k < mix.length; k++) {
      const t = bts[k], v = Math.max(0, Math.min(1, (mix[k] - floor) / (top - floor)));
      const h = Math.max(2, Math.pow(v, 1.25) * WH * (0.86 + 0.14 * ((k * 7919) % 13) / 12)), x = X(t), c = colOf(secAt(t));
      const gr = g.createLinearGradient(0, WY + WH - h, 0, WY + WH);
      gr.addColorStop(0, c); gr.addColorStop(1, c + "55");
      g.fillStyle = gr; g.fillRect(x, WY + WH - h, bw, h);
    }
    g.fillStyle = "#ffffff14"; g.fillRect(L, WY + WH, W - L - 8, 1);
    // the energy line, over the waveform
    if (m.energy && m.bars) {
      const nb = m.bars.length, bt = (k) => m.beats[m.bars[k][0]];
      g.strokeStyle = "#ffd27a"; g.lineWidth = 1.5; g.globalAlpha = 0.9; g.beginPath();
      m.energy.forEach((e, k) => { if (k >= nb) return; const xx = X(bt(k)) + (X(k + 1 < nb ? bt(k + 1) : m.duration) - X(bt(k))) / 2, yy = WY + WH - (e / 100) * (WH - 4) - 2; k ? g.lineTo(xx, yy) : g.moveTo(xx, yy); });
      g.stroke(); g.globalAlpha = 1;
    }
  }
  lane(PY, PH, "sections");
  const SHORT = { intro: "In", groove: "Grv", build: "Bld", drop: "Drop", full: "Full", breakdown: "Brk", outro: "Out" };
  g.font = "600 12px system-ui"; g.textAlign = "center";
  // neighbouring parts with the same name read as one pill (a tap still corrects the exact part under it)
  const runs = [];
  for (const s of secs) {
    const lab = fixes[`${s.which}:${s.bar}`] || s.label, fx = !!fixes[`${s.which}:${s.bar}`], r = runs[runs.length - 1];
    if (r && r.lab === lab && !fx && !r.fx) { r.cuts.push(s.t); r.t1 = s.t1; } else runs.push({ lab, fx, t: s.t, t1: s.t1, cuts: [] });
    rows.push({ which: s.which, y: WY, h: PY + PH - WY, x0: X(s.t), x1: X(s.t1), s: s.s });
  }
  for (const s of runs) {
    const lab = s.lab, c = SEC_COL[lab] || "#555";
    const x0 = X(s.t) + 1, x1 = X(s.t1) - 1, w = x1 - x0;
    if (w < 2) continue;
    g.fillStyle = c + "40"; g.beginPath(); g.roundRect(x0, PY, w, PH, 6); g.fill();
    g.fillStyle = c + "99";  // where the parts inside a merged pill meet (each part can be tapped)
    for (const ct of s.cuts) g.fillRect(X(ct), PY + 5, 1, PH - 10);
    if (s.fx) { g.strokeStyle = "#ffffffaa"; g.lineWidth = 1; g.stroke(); }
    const full = lab.charAt(0).toUpperCase() + lab.slice(1), short = SHORT[lab] || full.slice(0, 3);
    const txt = g.measureText(full).width + 10 <= w ? full : g.measureText(short).width + 8 <= w ? short : "";
    if (txt) { g.fillStyle = lighten(c, 0.6); g.fillText(txt, x0 + w / 2, PY + PH / 2 + 1); }
  }
  g.textAlign = "left"; g.font = "11px system-ui";
  if (m) {
    const nb = m.bars.length, bt = (k) => m.beats[m.bars[k][0]];
    const bx = (k) => X(bt(k)), bw = (k) => Math.max(1, X(k + 1 < nb ? bt(k + 1) : m.duration) - X(bt(k)));
    let y;
    // parts
    y = PY + PH + 16;
    const parts = [["kick", "#ff5a36"], ["hihat", "#ffb547"], ["drums", "#e8ebf0"], ["bass", "#7b8cff"], ["other", "#2fd5c8"], ["vocals", "#ff7ad9"]];
    for (const [p, c] of parts) {
      lane(y, 16, p); const on = m.parts[p].on;
      g.fillStyle = c;
      on.forEach((v, k) => { if (v > 0) { g.globalAlpha = v / 100; g.fillRect(bx(k), y, bw(k), 16); } });
      g.globalAlpha = 1; y += 19;
    }
    // vocal phrases (hooks brighter)
    lane(y, 14, "phrases");
    for (const [a, z, gid] of m.vocal.phrases) {
      g.fillStyle = gid === m.vocal.hook_group && gid >= 0 ? "#ff7ad9" : gid >= 0 ? "#b56aa0" : "#5c4a58";
      g.fillRect(X(a), y + 2, Math.max(1, X(z) - X(a)), 10);
    }
    y += 20;
    // risers, rolls, fills, impacts
    lane(y, 16, "fx");
    for (const r of m.risers) { const x1 = bx(r.end_bar), x0 = bx(Math.max(0, r.end_bar - r.bars));
      g.fillStyle = "rgba(217,160,58,.55)"; g.beginPath(); g.moveTo(x0, y + 16); g.lineTo(x1, y); g.lineTo(x1, y + 16); g.fill(); }
    g.fillStyle = "#2fd5c8"; for (const r of m.rolls) g.fillRect(X(m.beats[r.beat]), y + 12, Math.max(2, X(m.beats[Math.min(m.beats.length - 1, r.beat + r.beats)]) - X(m.beats[r.beat])), 4);
    g.fillStyle = "#e8ebf0"; for (const k of m.fills) g.fillRect(bx(k), y, 2, 8);
    y += 22;
    // loops per part
    for (const [p, c] of [["drums", "#e8ebf0"], ["bass", "#7b8cff"], ["other", "#2fd5c8"], ["vocals", "#ff7ad9"]]) {
      lane(y, 8, `${p} loops`);
      g.fillStyle = c; g.globalAlpha = 0.6;
      for (const [k, n] of m.parts[p].loops) g.fillRect(bx(k), y, Math.max(2, bx(Math.min(nb - 1, k + n)) - bx(k) - 1), 8);
      g.globalAlpha = 1; y += 12;
    }
    // ruler
    y += 6; g.fillStyle = "#8a93a3";
    const step = 8 * Math.max(1, Math.ceil(28 / Math.max(1, bx(8) - bx(0))));  // labels never overlap on a phone
    for (let k = 0; k < nb; k += 8) { g.fillRect(bx(k), y, 1, 6); if (k % step === 0 && bx(k) + 24 < W) g.fillText(String(k), bx(k) + 2, y + 12); }
    if (y + 24 > H && !MV.grown) { MV.h = Math.ceil(y + 24); MV.grown = true; return drawMap(); }  // make room for the ruler
    // drops
    for (const d of (MV.old && MV.old.drops) || []) { g.fillStyle = "#ff5a36aa"; g.fillRect(X(d), WY, 1, WH); }
  }
  // playhead when the song is on a deck
  const pos = deckPos[MV.id];
  if (pos != null) {
    const px = X(pos);
    g.fillStyle = "#fff"; g.fillRect(px - 1, WY, 2, H - WY - 4);
    g.beginPath(); g.moveTo(px - 6, WY - 2); g.lineTo(px + 6, WY - 2); g.lineTo(px, WY + 7); g.closePath(); g.fill();
  }
  MV.rows = rows;
}
function mvPick(e) {
  if (!MV || !MV.rows) return;
  const r = e.target.getBoundingClientRect(), x = e.clientX - r.left, y = e.clientY - r.top;
  const hit = MV.rows.find((q) => x >= q.x0 && x < q.x1 && y >= q.y && y < q.y + q.h);
  const box = $("#mv-fix");
  if (!hit) { box.hidden = true; return; }
  box.hidden = false;
  box.style.left = `${Math.min(r.width - 260, x)}px`; box.style.top = `${y + 70}px`;
  box.innerHTML = `<div class="mv-q">Bar ${hit.s.bar} (${fmt(hit.s.t)}) is really…</div>` +
    MV.labels.map((l) => `<button data-l="${l}" style="background:${SEC_COL[l]}">${l}</button>`).join("") +
    `<button data-l="">✕ undo</button>`;
  box.onclick = async (ev) => {
    const b = ev.target.closest("[data-l]"); if (!b) return;
    const res = await post(`/api/map/${MV.id}/label`, { bar: hit.s.bar, label: b.dataset.l, map: hit.which });
    if (res && res.fixes) MV.fixes = res.fixes;
    box.hidden = true; drawMap();
  };
}
$("#mv-close").onclick = mvClose;
$("#mv-canvas").addEventListener("click", mvPick);
document.addEventListener("keydown", (e) => { if (e.key === "Escape") mvClose(); });
setInterval(() => { if (MV) drawMap(); }, 250);
window.addEventListener("resize", () => { if (MV) drawMap(); });

/* iPhone Safari ignores user-scalable=no, so stop its pinch gesture here. */
document.addEventListener("gesturestart", (e) => e.preventDefault(), { passive: false });

connect();
loadFacets();
setInterval(loadFacets, 120000);
requestAnimationFrame(function frame() { tick(); requestAnimationFrame(frame); });
