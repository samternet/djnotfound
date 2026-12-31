"use strict";
const $ = (id) => document.getElementById(id);
const all = (q) => document.querySelectorAll(q);
const WAIT = { getting: "Getting the song ready", next: "Plays next" };
const DONE = { played: "Played", failed: "Couldn't be loaded", removed: "Taken off the list by the host" };
const SCREENS = ["closed", "recap", "gate", "who", "job", "home", "add", "next", "fun", "top"];
let hired = false;  // the job interview is open
let party = "", busy = false, noteT = 0, last = "", state = null;  // party: "in", "locked", "noname" (let in, but without a name yet), "closed", "over" (closed, with a recap card) or not known yet

async function call(op, body) {
  try {
    const r = await fetch("/api/" + op, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body || {}) });
    return { status: r.status, ...(await r.json()) };
  } catch { return { ok: false, status: 0, reason: "No connection. Check your internet." }; }
}
function note(m, stay) {
  clearTimeout(noteT);
  $("note").textContent = m || "";
  $("note").hidden = !m;
  if (m && !stay) noteT = setTimeout(() => note(standing, true), 5000);
}
let standing = "";  // the message that stays while it is true
function bad(p, m) { p.textContent = m || ""; p.hidden = !m; }

// ---- which screen: the address holds it, so the phone's back button works
const phone = matchMedia("(max-width: 999px)");  // tabs, and #view scrolls instead of the page
const box = () => (phone.matches ? $("view") : document.scrollingElement);
const at = {};  // how far each screen was scrolled
let on = "", deep = 0;
let pass = "";  // from the QR code's link: opens the page without the party code
function takeKey() {  // ...and leaves the address bar at once, so it isn't passed on by accident
  const m = /^#k=([\w-]{1,64})$/.exec(location.hash);
  if (!m) return false;
  pass = m[1];
  history.replaceState(null, "", location.pathname);
  return true;
}
takeKey();
async function useKey() {
  const r = await call("enter", { key: pass });
  if (!r.ok && !r.closed && r.status !== 200) return;  // no answer from the DJ: try again with the next refresh
  pass = "";
  bad($("code-bad"), r.ok || r.closed ? "" : r.reason);
}
function show() {
  let want = party === "in" ? ({ "#add": "add", "#next": "next", "#fun": "fun", "#top": "top" })[location.hash] || "home" : { locked: "gate", noname: "who", closed: "closed", over: "recap" }[party];
  if (hired && want && party === "in") want = "job";
  $("tabs").hidden = party !== "in" || hired;
  if (!want || want === on) return;
  const from = on;
  if (on) at[on] = box().scrollTop;
  for (const s of SCREENS) $(s).hidden = s !== want;
  on = want;
  box().scrollTop = want === "add" ? at.add || 0 : 0;
  for (const b of $("tabs").children) if (b.dataset.tab === want) b.setAttribute("aria-current", "page"); else b.removeAttribute("aria-current");
  if (from) bounce(document.querySelector("#tabs [aria-current] svg"));
  showVote();
  if (want === "home") fit();
  if (want === "who" && !phone.matches) $("name").focus();
  if (want === "add") resort();
}
addEventListener("hashchange", () => { if (takeKey()) return void refresh(); deep = location.hash ? deep + 1 : 0; show(); });
function home() {
  if (deep === 1) history.back();
  else location.hash = "";
}
// one step back always leads to "Playing", however many tabs were opened
function go(tab) {
  if (tab === "fun" && step === "done" && !known.includes("fun")) know("fun");
  if (tab === on) return box().scrollTo({ top: 0, behavior: calm.matches ? "auto" : "smooth" });
  if (tab === "home") return home();
  if (on === "home" || !phone.matches) location.hash = tab;
  else { history.replaceState(null, "", "#" + tab); show(); }
}
for (const b of $("tabs").children) b.onclick = () => go(b.dataset.tab);
addEventListener("focusout", () => { if (phone.matches) scrollTo(0, 0); });  // Safari can leave the page pushed up after its keyboard closes
for (const b of all(".back")) b.onclick = home;
for (const a of all(".votebar")) a.onclick = (e) => { e.preventDefault(); home(); };

// titles come from YouTube and from files: only ever set as text
function el(tag, cls, text) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text !== undefined) e.textContent = text;
  return e;
}
function row(title, small, before, button) {
  const li = el("li"), t = el("div", "t");
  t.append(el("b", "", title), el("small", "", small));
  if (before) li.append(el("span", "n", before));
  li.append(t);
  if (button) li.append(button);
  return li;
}
function btn(cls, text, label, act) {
  const b = el("button", cls, text);
  b.type = "button";
  b.setAttribute("aria-label", label);
  b.onclick = async () => { b.disabled = true; await act(); b.disabled = false; };
  return b;
}
function plus(label, act) {
  const b = btn("plus", "", label, act), s = document.createElementNS("http://www.w3.org/2000/svg", "svg"), u = document.createElementNS("http://www.w3.org/2000/svg", "use");
  s.setAttribute("aria-hidden", "true");
  u.setAttribute("href", "#i-plus");
  s.append(u);
  b.append(s);
  return b;
}
const asked = (x) => (x && x.by !== undefined ? `Requested by ${[x.by || "a guest", x.job].filter(Boolean).join(", ")}` : x && x.secret ? "Guess it before it plays" : "Autopicked");

// the playing title as large as it fits beside everything else on the screen, no word broken. Only where even the smallest
// title leaves no room, the equaliser goes
function fit() {
  if (on !== "home") return;
  const t = $("now-t"), wide = t.clientWidth, most = room() * .36;
  t.style.overflowWrap = "normal";
  const fits = (px) => {
    t.style.fontSize = px + "px";
    return t.scrollWidth <= wide && t.scrollHeight <= most && !over();
  };
  const tries = () => [[false, [64, 56, 48, 42, 36]], [true, [36, 32, 28, 24]]].some(([tight, sizes]) => {
    $("home").classList.toggle("tight", tight);
    return sizes.some(fits);
  });
  $("eq").hidden = false;
  if (!tries() && over()) {
    $("eq").hidden = true;
    tries();
  }
  t.style.overflowWrap = "";
}
// not innerHeight: that changes with every bounce of Safari's page, and the title and the equaliser went with it
const room = () => (phone.matches ? $("view").clientHeight : parseFloat(getComputedStyle($("home")).minHeight));
const over = () => $("home").offsetHeight > Math.ceil(room());
let fitT = 0, size = "";
function resized() {  // only once the size has settled, and only if it is a new one
  clearTimeout(fitT);
  fitT = setTimeout(() => {
    const now = [room(), $("home").clientWidth, phone.matches].join();
    if (on === "home" && now !== size) { size = now; fit(); }
  }, 120);
}
// ---- the equaliser: the real levels of the mix. The DJ sends them some seconds ahead, each with its time in the mix.
const BANDS = 24, CHARS = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz-_", FLAT = .05;
const bars = Array.from({ length: BANDS }, () => el("i")), high = bars.map(() => 0);
let levels = null, clock = 0, drawn = 0;  // clock: this phone's time (s) when the mix was at 0
$("eq").append(...bars);
function hear(eq, asked) {
  levels = eq || null;
  if (!eq) return;
  const c = (asked + performance.now()) / 2000 - eq.now;  // the DJ answered about halfway between asking and now
  clock = Math.abs(c - clock) < .3 ? clock + (c - clock) * .3 : c;  // one slow answer must not make the bars jump
}
function level(i, t) {  // 0..1, or 0 where no level is known
  const x = (t - levels.at) * levels.fps, k = Math.floor(x), v = levels.v;
  if (k < 0 || (k + 2) * BANDS > v.length) return 0;
  const a = CHARS.indexOf(v[k * BANDS + i]), b = CHARS.indexOf(v[(k + 1) * BANDS + i]);
  return (a + (b - a) * (x - k)) / 63;
}
function draw(ms) {
  requestAnimationFrame(draw);
  const dt = Math.min(.1, (ms - drawn) / 1000);
  drawn = ms;
  const round = phone.matches;
  if (round && !orbAsked) loadOrb();
  if (on !== "home") return;
  const play = levels && state && state.now && !calm.matches, t = performance.now() / 1000 - clock + .02;
  const pull = 1 - Math.exp(-dt / (play ? .02 : .15));  // the bars trail by 20 ms, so they look 20 ms ahead
  for (let i = 0; i < BANDS; i++) {
    high[i] += ((play ? level(i, t) : 0) - high[i]) * pull;
    if (!round) bars[i].style.transform = `translateY(${((1 - Math.max(FLAT, high[i])) * 100).toFixed(1)}%)`;
  }
  if (round && orb) drawOrb(ms, dt, play);
  feel(ms, dt, play);
}
// how much energy the song has, 0 to 1: how loud it is and how often the bass hits. The title glitches on those hits, never in a calm song
let loud = 0, deep3 = 0, beats = 0, struck = 0, glitched = 0, settled = 0;  // settled: until then the title moves, so the globe's place isn't measured
function feel(ms, dt, play) {
  const bass = (high[0] + high[1] + high[2]) / 3, all = high.reduce((a, b) => a + b, 0) / BANDS;
  loud += (all - loud) * (1 - Math.exp(-dt / 1.5));
  beats *= Math.exp(-dt / 2.5);
  const hit = play && bass > deep3 * 1.2 + .05 && ms - struck > 340;
  deep3 += (bass - deep3) * (1 - Math.exp(-dt / .8));
  if (!hit) return;
  struck = ms;
  beats++;
  const energy = .5 * Math.max(0, Math.min(1, (loud - .15) / .4)) + .5 * Math.min(1, beats / 4.5);
  if (energy < .45 || ms - glitched < 900 || leaving || ms < settled || Math.random() > .3 * (energy - .3) / .7) return;
  if (!$("shake").hidden || !$("year").hidden || !$("tip").hidden || document.querySelector("dialog[open]")) return;
  glitched = ms;
  glitch(energy > .75);
}
function glitch(wild) {
  const k = wild ? 1 : .5, split = (x) => `${-x}px 0 ${hue("#ff7a4d")}, ${x}px 0 ${hue("#c43a14")}`;
  const looks = [
    [{ transform: `translateX(${-6 * k}px) skewX(${-12 * k}deg)` }, { transform: `translateX(${5 * k}px) skewX(${8 * k}deg)` }, { transform: "none" }],
    [{ textShadow: split(5 * k) }, { textShadow: split(-4 * k) }, { textShadow: split(0) }],
    [{ opacity: 1 }, { opacity: 1 - .8 * k }, { opacity: 1 }],
    [{ transform: "none" }, { transform: `scale(1, ${1 + .14 * k})` }, { transform: "none" }],
  ];
  settled = performance.now() + 320;
  $(Math.random() < .75 ? "now-t" : "now-a").animate(looks[Math.floor(Math.random() * looks.length)], { duration: wild ? 300 : 200 });
}
function bounce(e) { if (e && !calm.matches && !document.hidden) e.animate([{}, { transform: "scale(1.35) rotate(-6deg)" }, { transform: "scale(.94)" }, {}], { duration: 420, easing: "ease-out" }); }
// phones: the TV's 3D sphere (orb.js), moved by the same levels, as large as fits beside and below the words
let orb = null, orbAsked = false, ball = null, goal = null, placed = 0, sharp = 2, slow = 0, ran = 0, seat = "";
function loadOrb() {
  orbAsked = true;
  const c = $("orb"), j = document.createElement("script");
  const make = () => { try { orb = window.Orb(c, "#22090d", 3); } catch { orb = null; } };  // --bg
  j.src = "/orb.js";
  j.onload = make;
  document.body.append(j);
  c.addEventListener("webglcontextlost", (e) => { e.preventDefault(); orb = null; c.hidden = $("grab").hidden = true; });  // phones do this to pages in the background
  c.addEventListener("webglcontextrestored", make);
}
function placeOrb() {
  const c = $("orb"), box = c.getBoundingClientRect(), k = Math.min(sharp, devicePixelRatio || 1);
  const w = Math.round(box.width * k), h = Math.round(box.height * k);
  if (!w || !h) return;
  if (c.width !== w || c.height !== h) { c.width = w; c.height = h; }
  const words = [];
  for (const id of ["now-t", "now-a", "now-by", "acts", "vote-end"]) {
    const g = document.createRange();
    g.selectNodeContents($(id));  // the title's box is as wide as the page, its words are not
    const r = (id === "acts" ? $(id) : g).getBoundingClientRect();
    if (r.width) words.push([0, r.top - box.top, r.right - box.left, r.bottom - box.top].map(Math.round));
  }
  const end = Math.round($("peek").getBoundingClientRect().top - box.top), key = JSON.stringify([words, end, w]);
  if (key === seat) return;
  seat = key;
  // all: the radius with the ring around the globe and its highest peaks. The largest circle that touches no words; if there is hardly room, a small one behind them
  const clear = (x, y, all) => words.every(([l, t, r, b]) => Math.hypot(Math.max(0, l - x, x - r), Math.max(0, t - y, y - b)) > all * .94);
  let all = Math.min(180, box.width / 2 - 8), x = 0, y = 0, free = false;
  for (; all >= 84 && !free; all -= 4) {
    for (y = end - 6 - all; y >= all && !free; y -= 6) for (x = box.width / 2; x <= box.width - 8 - all; x += 6) if (clear(x, y, all)) { free = true; break; }
    if (free) { y += 6; break; }
  }
  if (!free) { all = 84; x = box.width - 8 - all; y = end - 6 - all; }
  goal = [x, y, all / 1.45];
  c.style.opacity = free ? 1 : .6;
  const grab = $("grab");
  grab.style.width = grab.style.height = `${2 * all}px`;
  grab.style.transform = `translate(${x - all + box.left - $("home").getBoundingClientRect().left}px, ${y - all}px)`;
}
{  // a finger throws the globe round, as on the TV page
  const g = $("grab");
  let from = null;
  g.addEventListener("pointerdown", (e) => { from = [e.clientX, e.clientY]; g.setPointerCapture(e.pointerId); });
  g.addEventListener("pointermove", (e) => {
    if (!from || !orb) return;
    orb.push((e.clientX - from[0]) * .4, (e.clientY - from[1]) * .4);
    from = [e.clientX, e.clientY];
  });
  for (const t of ["pointerup", "pointercancel"]) g.addEventListener(t, () => { from = null; });
}
function drawOrb(ms, dt, play) {
  const c = $("orb");
  if (c.hidden) { c.hidden = $("grab").hidden = false; placed = 0; ball = null; seat = ""; }
  if (ms - placed > 250 && (!goal || ms > settled)) { placed = ms; placeOrb(); }
  if (!goal) return;
  ball = ball ? ball.map((v, i) => v + (goal[i] - v) * (1 - Math.exp(-dt * 8))) : goal;
  const k = c.width / c.clientWidth, still = calm.matches;
  orb.draw(still ? 0 : ms / 1000, still ? 0 : dt, high, ball[0] * k, ball[1] * k, ball[2] * k,
    [{ size: 1, a: play ? 1 : .5, col: tone("#ff6b40"), low: 1, mid: 1, high: 1, seed: 0 }]);
  ran += dt;
  slow += dt > .045 ? dt : 0;
  if (ran < 5) return;
  // under 22 pictures a second for most of 5 seconds: fewer pixels first, then none
  if (slow > 3) { if (sharp > 1) sharp = 1; else { orb = null; c.hidden = $("grab").hidden = true; } }
  ran = slow = 0;
}
addEventListener("resize", resized);
// iPhone Safari ignores user-scalable=no, so its pinch is stopped here
const eye = window.visualViewport, zoomed = () => !!eye && eye.scale > 1.02;
document.addEventListener("gesturestart", (e) => { if (phone.matches && !zoomed()) e.preventDefault(); }, { passive: false });
// it can also zoom on fast taps: the second tap is stopped here and passed on as a plain click
let tapAt = 0, tapX = 0, tapY = 0;
document.addEventListener("touchstart", (e) => { tapX = e.touches[0].clientX; tapY = e.touches[0].clientY; }, { passive: true });
document.addEventListener("touchend", (e) => {
  const t = e.changedTouches[0], el = e.target;
  if (!phone.matches || !e.cancelable || e.defaultPrevented || Math.hypot(t.clientX - tapX, t.clientY - tapY) > 10) return;
  const fast = e.timeStamp - tapAt < 400;
  tapAt = e.timeStamp;
  if (!fast || zoomed() || !el.closest || el.closest("input")) return;
  e.preventDefault();
  const b = el.closest("button, a, label, summary");
  if (b) b.click();
}, { passive: false });
// zoomed in anyway: pinch and double tap work again, and the page asks Safari for its normal size
let zoomT = 0;
if (eye) eye.addEventListener("resize", () => {
  clearTimeout(zoomT);
  const z = phone.matches && zoomed();
  document.documentElement.classList.toggle("zoomed", z);
  if (z) zoomT = setTimeout(() => {
    const m = document.querySelector("meta[name=viewport]"), was = m.content;
    m.content = "width=device-width, initial-scale=1, minimum-scale=1, maximum-scale=1.01, viewport-fit=cover";
    setTimeout(() => { m.content = was; }, 100);
  }, 400);
});
document.fonts?.ready.then(fit);

// ---- a new song: the old one fades up and away, everything changes at once, and the new one comes in
const calm = matchMedia("(prefers-reduced-motion: reduce)");
const MOVES = ["now-t", "now-a", "now-by", "acts", "vote", "vote-end", "peek-by", "peek-t"];
let leaving = null, eyebrow = 0, going = [];
const song = (s) => (s && s.now ? JSON.stringify([s.now.title, s.now.artist]) : "");
function leave() {
  eyebrow = document.querySelector(".eyebrow").getBoundingClientRect().top;
  going = MOVES.map((id, i) => $(id).animate([{}, { opacity: 0, transform: "translateY(-8px)" }], { duration: 260, delay: i * 25, easing: "ease-in", fill: "forwards" }));
  return new Promise((r) => setTimeout(r, 460));  // not the animations' own end: that never comes on a page in the background
}
function arrive() {
  if (!leaving) return;
  leaving = null;
  for (const a of going) a.cancel();
  const e = document.querySelector(".eyebrow"), by = eyebrow - e.getBoundingClientRect().top, how = { duration: 620, easing: "cubic-bezier(.2,1.4,.4,1)" };
  settled = performance.now() + 760;
  e.animate([{ transform: `translateY(${by}px)` }, {}], how);
  for (const id of MOVES) {  // under the eyebrow all move as one, so no line crosses another
    const next = id.startsWith("peek");
    $(id).animate([{ opacity: 0, transform: `translateY(${next ? 12 : by + 22}px)` }, {}], { ...how, delay: next ? 120 : 0, fill: "backwards" });
  }
  setTimeout(fit, 350);
}

// ---- the vote to skip the song; the seconds count down here between two answers
let vote = null, voteEnd = 0, mixAt = 0;  // when the vote ends and when the next song comes in, on this phone's clock
const secs = (t) => Math.max(0, Math.round((t - Date.now()) / 1000));
// the DJ sends whole seconds: keep counting, and only follow when it is really somewhere else
function until(old, left) {
  if (left === undefined) return 0;
  const t = Date.now() + left * 1000;
  return old && Math.abs(old - t) < 2000 ? old : t;
}
function showVote() {
  const v = vote, open = !!v && v.yes !== undefined && !v.result, left = secs(voteEnd);
  $("ask-skip").hidden = !v || open || !!v.result || !v.can;
  const was = $("vote").hidden + "" + $("vote-end").hidden;
  $("votetab").hidden = !open || on === "home" || on === "job" || party !== "in";
  $("vote").hidden = !open;
  $("vote-end").hidden = !v || !v.result;
  for (const a of all(".votebar")) {
    a.hidden = !open || v.mine || !!v.new;
    if (open) a.textContent = `Report this song? Vote now, ${left} s left`;
  }
  if (open) {
    const more = Math.max(0, v.need - v.yes);
    $("vote-s").textContent = `${left} s`;
    $("vote-bar").style.width = `${Math.min(100, v.yes / v.need * 100)}%`;
    $("vote-t").textContent = `${v.yes} said yes, ${more} more needed`;
    $("votetab-t").textContent = `${left} s left, ${v.mine ? "you voted" : `${more} more needed`}`;
    $("yes").hidden = $("yes2").hidden = v.mine || !!v.new;
    $("voted").hidden = !v.mine;
  } else if (v && v.result) {
    const end = v.result === "skipped" ? "Skipped. The next song mixes in"
      : v.result === "late" ? "The next song is already coming." : `Vote over, ${v.yes} of ${v.joined} said yes. The song plays on.`;
    if ($("end-t").textContent !== end) $("end-t").textContent = end;
    const eta = secs(mixAt);
    $("end-s").textContent = v.result !== "skipped" ? "" : !mixAt ? "soon." : eta ? `after about ${eta} s.` : "any moment now.";
  }
  if (was !== $("vote").hidden + "" + $("vote-end").hidden) fit();
}
async function voteYes(e) {
  if (!vote) return;
  const b = e.currentTarget;
  b.disabled = true;
  const r = await call("vote", { song: vote.song });
  if (!r.ok) note(r.reason);
  await refresh();
  b.disabled = false;
}
$("ask-skip").onclick = $("yes").onclick = $("yes2").onclick = voteYes;
setInterval(() => { if (voteEnd || mixAt) showVote(); }, 500);

// ---- the DJ's mix, live, in the row that otherwise says what is next
let mix = null, mixFrom = 0, mixTo = 0;  // when it starts and ends, on this phone's clock
function hearMix(m, asked) {
  const t = Date.now() - (performance.now() - asked) / 2;  // when the DJ answered
  if (m) { mixFrom = t + m.in * 1000; mixTo = t + m.end * 1000; }
  mix = m || null;
  peek();
}
function peek() {
  if (!state) return;
  const now = Date.now(), first = state.line[0], n = state.line.length + state.more, set = (id, t) => { if ($(id).textContent !== t) $(id).textContent = t; };
  const soon = !!mix && !!state.now && now > mixFrom - 15000 && now < mixTo, on = soon && now >= mixFrom;
  const left = Math.ceil((mixFrom - now) / 1000);
  let small = !first ? "Up next" : first.by !== undefined ? `Next, from ${first.mine ? "you" : first.by || "a guest"}` : "Next, autopicked";
  let big = first ? first.title : "Nothing in line yet";
  const riddle = !soon && !!first && first.secret && openGuess();
  if (riddle) { small = "Next, a mystery song"; big = "Can you guess it?"; }
  if (soon) {
    const bpm = !mix.bpm ? "" : mix.bpm[0] === mix.bpm[1] ? `${mix.bpm[0]} BPM` : `${mix.bpm[0]} to ${mix.bpm[1]} BPM`;
    small = !on ? `Mixing in ${left} s` : [bpm, mix.how].filter(Boolean).join(" · ") || "Look, no hands";
    // near the end the new song already counts as the one playing
    big = !on ? mix.to || "" : mix.to === state.now.title && mix.from !== mix.to ? `Blending out of ${mix.from}` : `Blending into ${mix.to}`;
  }
  const long = $("peek").offsetHeight;
  set("peek-by", small);
  set("peek-t", big);
  set("peek-n", riddle ? "Guess" : n && !soon ? `All ${n}` : "");
  $("peek").classList.toggle("mixing", on);
  if ($("peek").offsetHeight !== long) fit();
}
setInterval(() => { if (mix && !leaving) peek(); }, 250);
$("peek").onclick = (e) => { if ($("peek-n").textContent === "Guess") { e.preventDefault(); askGuess(); } };

// ---- after the party: this guest's own card, a picture to share
let cardKey = "", cardFile = null;
const many = (n, one) => `${n} ${one}${n === 1 ? "" : "s"}`;
async function recap(c) {
  const key = JSON.stringify(c);
  if (key === cardKey) return;
  cardKey = key;
  cardFile = null;
  $("share").disabled = true;
  const words = [c.name, c.best].join(" ");
  await Promise.all([document.fonts.load("700 99px 'Barlow Condensed'", words + "a"), document.fonts.load("600 40px Barlow", words + "a")]).catch(() => {});
  drawCard(c);
  const blob = await new Promise((r) => $("card").toBlob(r, "image/png"));
  if (key !== cardKey || !blob) return;
  cardFile = new File([blob], "my-party-card.png", { type: "image/png" });
  $("share").textContent = canShare() ? "Share my card" : "Save my card";
  $("share").disabled = false;
}
const canShare = () => !!navigator.canShare && navigator.canShare({ files: [cardFile] });
$("share").onclick = async () => {
  if (!cardFile) return;
  if (canShare()) {
    try { return await navigator.share({ files: [cardFile] }); } catch (e) { if (e.name === "AbortError") return; }  // closed by the guest
  }
  const a = el("a"), url = URL.createObjectURL(cardFile);
  a.href = url;
  a.download = cardFile.name;
  a.click();
  setTimeout(() => URL.revokeObjectURL(url), 60000);
};
function drawCard(c) {
  const first = c.n === 1, g = $("card").getContext("2d"), X = 96, W = 1080 - 2 * X;
  const paper = hue(first ? "#ff7a4d" : "#3a1219"), ink = hue(first ? "#22090d" : "#fff0ea"), hot = hue(first ? "#22090d" : "#ff7a4d");
  const big = "'Barlow Condensed', 'Arial Narrow', system-ui, sans-serif", text = "Barlow, system-ui, sans-serif";
  const put = (t, y, px, color, face = big, weight = 700) => {  // one line, as large as px and no wider than the card
    g.font = `${weight} ${px}px ${face}`;
    const w = g.measureText(t).width;
    if (w > W) g.font = `${weight} ${Math.floor(px * W / w)}px ${face}`;
    g.fillStyle = color;
    g.fillText(t, X, y);
  };
  g.fillStyle = paper;
  g.fillRect(0, 0, 1080, 1920);
  g.textBaseline = "alphabetic";
  if (c.award) put(c.award, 200, 64, hot, text, 600);  // above the name, where nothing else stands
  if (c.name) put(c.name, 400, 170, ink);
  if (c.name && c.job) put(c.job, 475, 56, ink, text, 600);
  // the best thing to say about this guest, then the rest
  const [hero, under] = c.n ? [`#${c.n}`, first ? "DJ of the night" : "of tonight's DJs"] : c.songs ? [String(c.songs), c.songs === 1 ? "song played" : "songs played"] : [String(c.given), c.given === 1 ? "fire given" : "fires given"];
  put(hero, 940, 620, hot);
  put(under, 1090, 130, ink);
  const rest = [c.n && many(c.songs, "song") + " played", c.fires && many(c.fires, "fire") + " earned", (c.n || c.songs) && c.given && many(c.given, "fire") + " given", c.right && many(c.right, "right guess").replace("guesss", "guesses")].filter(Boolean);
  let y = 1240;
  for (const t of rest) { put(t, y, 68, ink, text, 600); y += rest.length > 3 ? 70 : 88; }
  if (c.best) {
    put("Biggest song", y + 50, 44, ink, text, 400);
    g.font = `700 84px ${big}`;
    if (g.measureText(c.best).width <= W * 1.3) put(c.best, y + 140, 84, ink);
    else {  // a very long title: two lines, parted at the space nearest the middle, and never cut
      const t = c.best, mid = t.length / 2, gaps = [...t.matchAll(/\s/g)].map((m) => m.index).sort((a, b) => Math.abs(a - mid) - Math.abs(b - mid));
      const cut = gaps.length ? gaps[0] : Math.round(mid);
      put(t.slice(0, cut).trim(), y + 112, 58, ink);
      put(t.slice(cut).trim(), y + 174, 58, ink);
    }
  }
  put(`DJ Not Found · ${new Date(c.at * 1000).toLocaleDateString("en-GB", { day: "numeric", month: "long", year: "numeric" })}`, 1760, 44, ink, text, 600);
  $("card").setAttribute("aria-label", [c.name, c.award, `${hero} ${under}`, ...rest, c.best && `Biggest song: ${c.best}`].filter(Boolean).join(". "));
}

// ---- a fire for another guest's song
$("fire").onclick = async () => {
  if (!vote || $("fire").getAttribute("aria-pressed") === "true") return;
  $("fire").disabled = true;
  const r = await call("fire", { song: vote.song });
  if (r.ok && !calm.matches) $("fire").firstElementChild.animate([{}, { transform: "scale(1.5) rotate(-8deg)" }, {}], { duration: 380, easing: "ease-out" });
  if (!r.ok) note(r.reason);
  await refresh();
  $("fire").disabled = false;
};
let burning = ["", 0];  // the song and its fires, as shown last
function fires(now) {
  const theirs = !!now && now.fires !== undefined, n = theirs ? now.fires : 0, count = `${n} ${n === 1 ? "fire" : "fires"}`, key = song({ now });
  if (burning[0] === key && n > burning[1] && !$("fire").disabled) bounce($("fire").hidden ? $("fires") : $("fire").firstElementChild);
  burning = [key, n];
  $("fire").hidden = !theirs || now.mine || state.blocked;
  $("fire").setAttribute("aria-pressed", String(theirs && now.fired));
  $("fire-t").textContent = n ? count : "Give it a fire";
  $("fires").hidden = !n || !$("fire").hidden;
  $("fires").textContent = count;
}
const points = (n) => `${n} ${n === 1 ? "point" : "points"}`;
const star = (x) => (x.mine ? "You" : x.name || "A guest");
function best(s) {
  const first = s.top.filter((x) => x.n === 1);
  $("best").hidden = !first.length;
  if (first.length) $("best-t").textContent = first.map(star).join(first.length > 2 ? ", " : " and ") + `, ${points(first[0].points)}`;
  $("stars").replaceChildren(...s.top.map((x) => {
    const li = el("li", x.n === 1 ? "one" : "");
    li.append(el("span", "n", String(x.n)), el("b", "", star(x)), el("span", "", points(x.points)));
    return li;
  }));
  $("top-me").textContent = !s.top.length ? "Nobody has points yet. Add a song and be the first."
    : !s.me ? "You have no points yet." : s.top.some((x) => x.mine) ? "" : `You are number ${s.me.n} with ${points(s.me.points)}.`;
}

// ---- this guest's own song is on: once for each time it plays, never over a vote, a form or something being typed
let ring = null, shownFor = "";
try { shownFor = localStorage.getItem("yours") || ""; } catch { /* private mode */ }
function yours() {
  const d = $("yours"), s = state;
  if (d.open) { if (!s || !s.now || !s.now.mine || !vote || vote.song !== shownFor || vote.yes !== undefined) d.close(); return; }
  if (!s || !s.now || !s.now.mine || !vote || vote.yes !== undefined || vote.song === shownFor || document.hidden) return;
  if (document.querySelector("dialog[open]") || document.activeElement?.matches("input")) return;
  shownFor = vote.song;
  try { localStorage.setItem("yours", shownFor); } catch { /* private mode */ }
  $("yours-n").textContent = [s.name, s.job].filter(Boolean).join(", ");
  $("yours-t").textContent = s.now.title || "";
  d.showModal();
  buzz([200, 100, 200, 100, 400]);
  d.focus();  // not the X: Safari would draw its focus outline around it
  // the ring is the clock: the screen closes when it is empty
  ring = $("ring").firstElementChild.animate([{ strokeDashoffset: 0 }, { strokeDashoffset: 1 }], { duration: 8000, fill: "forwards" });
  ring.onfinish = async () => {
    if (!calm.matches) await Promise.race([d.animate([{}, { transform: "translateY(100%)" }], { duration: 300, easing: "ease-in", fill: "forwards" }).finished, new Promise((r) => setTimeout(r, 500))]);
    d.close();
  };
}
$("yours").addEventListener("click", () => $("yours").close());
$("yours").addEventListener("close", () => { for (const a of $("yours").getAnimations({ subtree: true })) a.cancel(); });

// ---- everything the DJ tells this guest
let voteSong = "";
async function refresh() {
  if (pass) await useKey();
  const t = performance.now(), { vote: v, eq, mix: m, hue: pick, ...s } = await call("state");
  const half = (t + performance.now()) / 2;  // about when the DJ answered; what follows can take a while
  repaint(pick);
  hear(eq, t);
  if (s.ok && state && on === "home" && song(s) !== song(state) && !calm.matches && !document.hidden) leaving ??= leave();
  if (leaving) await leaving;
  vote = s.ok && !s.blocked && v ? v : null;
  const same = vote && vote.song === voteSong;
  voteEnd = until(same ? voteEnd : 0, vote && !vote.result ? vote.left : undefined);
  mixAt = until(same ? mixAt : 0, vote && vote.result === "skipped" ? vote.eta : undefined);
  voteSong = vote ? vote.song : "";
  showVote();
  if (!s.ok) {
    arrive();
    if (s.closed || s.locked || s.noname) {  // nothing of the party stays on the page
      party = s.locked ? "locked" : s.noname ? "noname" : s.recap ? "over" : "closed";
      if (s.recap) recap(s.recap);
      mix = null;
      $("why").textContent = s.reason || "";
      closeAll();
      unshake();
      for (const id of ["line", "done", "hits", "stars"]) $(id).replaceChildren();
      last = "";
      loaded = false;
      state = null;
      if (standing) { standing = ""; note(""); }
      return show();
    }
    standing = s.reason || "Something went wrong";
    return note(standing, true);
  }
  if (standing) { standing = ""; note(""); }
  party = "in";
  state = s;
  newKey = s.list;
  if (!loaded || shown < 0) { loaded = true; songs(); } else resort();
  hearMix(m, t);
  const key = JSON.stringify(s);
  if (key !== last) { last = key; paint(s); }
  show();
  arrive();
  newYear(s.year, half);
  onCall(s.call);
  funny(s, half);
  yours();
}
function paint(s) {
  const stop = s.blocked ? "The host has turned off requests from this phone." : s.paused ? "Requests are paused right now." : "";
  $("closed-for").textContent = stop;
  $("closed-for").hidden = !stop;
  $("to-add").hidden = !!stop;
  for (const f of all("footer")) f.hidden = !!stop;
  $("tabs").children[1].hidden = !!stop;
  const title = s.now ? s.now.title || "–" : "The DJ is not playing";
  $("now-t").textContent = title;
  $("now-a").textContent = s.now ? s.now.artist || "" : "";
  $("now-by").textContent = !s.now ? "" : s.now.mine ? "Your song. Nobody plays it better." : asked(s.now);
  $("now-by").className = s.now && s.now.by !== undefined ? "picked" : "dim";
  fires(s.now);
  best(s);
  peek();
  fit();
  $("me").hidden = !s.name;
  $("me-t").textContent = `Hello ${[s.name, s.job].filter(Boolean).join(", ")}` + (s.asked ? ". Your name change request is pending." : "");
  $("line").replaceChildren(...s.line.map((x) => {
    const li = row(x.title, [x.mine ? "Your song" : asked(x), WAIT[x.step], hyped(x)].filter(Boolean).join(" · "), String(x.n),
      x.mine && x.step !== "next" ? btn("link", "Remove", "Remove " + x.title, async () => {
        const r = await call("cancel", { id: x.id });
        note(r.ok ? "Removed" : r.reason);
        await refresh();
      }) : x.by !== undefined && !x.mine && !s.blocked ? hype(x) : x.secret && openGuess() ? btn("soft", "Guess", "Guess the mystery song", askGuess) : null);
    li.className = [x.mine && "mine", x.hypes && `hot hot${Math.min(3, x.hypes)}`].filter(Boolean).join(" ");
    return li;
  }));
  news(s.line);
  $("empty").hidden = s.line.length > 0;
  $("more").hidden = !s.more;
  $("more").textContent = `${s.more} more ${s.more === 1 ? "song" : "songs"} in line`;
  $("done-box").hidden = !s.done.length;
  $("done").replaceChildren(...s.done.map((x) => row(x.title, x.state === "failed" && x.error ? x.error : DONE[x.state])));
  typed();
}

// what changed in the queue since the last time: a new song slides in, one that moved glides to its new place, more hype bounces
let queued = null;
function news(line) {
  const old = queued, li = $("line").children, key = (x) => JSON.stringify([x.title, x.by]);
  queued = line.map((x) => [key(x), x.hypes || 0]);
  if (!old || on !== "next" || calm.matches || document.hidden || !$("tip").hidden) return;
  const how = { duration: 480, easing: "cubic-bezier(.2,1.3,.4,1)" };
  queued.forEach(([k, hypes], i) => {
    const was = old.findIndex((x) => x[0] === k);
    if (was < 0) li[i].animate([{ opacity: 0, transform: "translateX(-28px)" }, {}], how);
    else if (was !== i) li[i].animate([{ transform: `translateY(${Math.max(-3, Math.min(3, was - i)) * li[i].offsetHeight}px)` }, {}], how);
    if (was >= 0 && hypes > old[was][1]) bounce(li[i].querySelector(".hype svg"));
  });
}

// ---- the name, asked once, before the party opens
function open(id) {
  bad($(id).querySelector(".bad"));
  $(id).showModal();
  $(id).focus();
}
function closeAll() { for (const d of all("dialog")) d.close(); }
for (const b of all(".shut")) b.onclick = closeAll;
for (const d of all("dialog")) d.onclick = (e) => { if (e.target === d && e.clientY < d.getBoundingClientRect().top) closeAll(); };
$("change").onclick = () => { $("newname").value = ""; open("rename"); };
async function sendName(e, op, box) {
  e.preventDefault();
  const b = e.target.querySelector(".main");
  if (b.disabled) return;
  b.disabled = true;
  const r = await call(op, { name: $(box).value.trim() });
  b.disabled = false;
  if (!r.ok) return bad(e.target.querySelector(".bad"), r.reason);
  if (op === "name" && r.job) interview(r.job);
  closeAll();
  if (op === "rename") note("The admin has been asked");
  await refresh();
}
$("who").querySelector("form").onsubmit = (e) => sendName(e, "name", "name");
$("rename").querySelector("form").onsubmit = (e) => sendName(e, "rename", "newname");
try { $("name").value = localStorage.getItem("nickname") || ""; } catch { /* private mode */ }
$("name").onchange = () => { try { localStorage.setItem("nickname", $("name").value.trim()); } catch { /* private mode */ } };

async function add(what) {
  if (busy) return;
  busy = true;
  const r = await call("request", what);
  busy = false;
  if (!r.roast) note(r.ok ? r.note : r.reason);
  if (r.ok && $("q").value) { $("q").value = ""; songs(); }
  await refresh();
  if (r.ok) { go("next"); at.add = 0; guided("line"); }
  if (r.roast) ticket(r);
}

// ---- the library, a page at a time
let loaded = false, ask = 0, shown = 0, listKey = "", newKey = "", after = "", genre = "";  // listKey: the order of the list on the page; newKey: the newest one
// a new song is lined up: sort again, but never under the fingers of someone who has scrolled into the list
const resort = () => { if (listKey && newKey !== listKey && on === "add" && !$("q").value && box().scrollTop < 40) songs(); };
async function songs(more) {
  const mine = ++ask, q = $("q").value.trim();
  if (!more) shown = 0;
  $("page").disabled = true;
  const r = await call("search", { q: isLink(q) ? "" : q, genre, start: shown, list: listKey });
  if (mine !== ask) return;  // a newer search is on its way
  $("page").disabled = false;
  if (!r.ok) {
    if (!r.locked && !r.closed && !r.noname) note(r.reason);
    if (!more) shown = -1;  // try again with the next refresh
    return;
  }
  if (r.list) listKey = r.list;
  if (r.genres) chips(r.genres);
  if (!more) $("hits").replaceChildren();
  $("hits").append(...r.tracks.map((t) => row(t.title || "Untitled", t.artist || "", "", plus("Add " + t.title, () => add({ id: t.id })))));
  shown += r.tracks.length;
  if (!more) after = r.after ? `Best after ${r.after}` : "";
  $("found").textContent = !r.total ? "No song found. Try fewer words, or paste a YouTube link." : q ? `${r.total.toLocaleString("en")} ${r.total === 1 ? "song" : "songs"}` : after;
  $("found").hidden = !$("found").textContent;
  $("page").hidden = !r.tracks.length || shown >= r.total;
}
function chips(list) {
  const g = [{ key: "", label: "All" }, ...list], key = JSON.stringify(g.map((x) => x.key));
  if ($("genres").dataset.key !== key) {
    $("genres").dataset.key = key;
    $("genres").replaceChildren(...g.map((x) => {
      const b = el("button", "", x.label);
      b.type = "button";
      b.value = x.key;
      b.onclick = () => { genre = x.key; press(); box().scrollTop = 0; songs(); };
      return b;
    }));
  }
  press();
}
const press = () => { for (const b of $("genres").children) b.setAttribute("aria-pressed", String(b.value === genre)); };
$("page").onclick = () => songs(true);
if ("IntersectionObserver" in window) {
  let seen = null;
  const watch = () => {
    seen?.disconnect();
    seen = new IntersectionObserver((e) => { if (e[0].isIntersecting && !$("page").disabled) songs(true); }, { root: phone.matches ? $("view") : null, rootMargin: "400px" });
    seen.observe($("page"));
  };
  phone.addEventListener("change", watch);
  watch();
}

const isLink = (q) => /^(https?:\/\/)?([a-z]+\.)?(youtube\.com|youtu\.be)\//i.test(q);
function typed() {  // the add screen shows one thing: the songs, a pasted link, or that this guest's songs are in line
  const stop = !state || state.blocked || state.paused, full = !stop && !state.left, link = isLink($("q").value.trim());
  $("clear").hidden = !$("q").value;
  $("full").hidden = !full;
  $("find").hidden = stop || full;
  $("link").hidden = stop || full || !link;
  $("lib").hidden = stop || full || link;
  if (stop && on === "add") home();
}
let typeT = 0;
$("q").oninput = () => { typed(); clearTimeout(typeT); if (!isLink($("q").value.trim())) typeT = setTimeout(() => { box().scrollTop = 0; songs(); }, 350); };
$("clear").onclick = () => { $("q").value = ""; typed(); songs(); $("q").focus(); };
$("find").onsubmit = (e) => {
  e.preventDefault();
  $("q").blur();
  if (isLink($("q").value.trim())) $("add-link").click();
  else { clearTimeout(typeT); songs(); }
};
$("add-link").onclick = async () => {
  $("add-link").disabled = true;
  await add({ url: $("q").value.trim() });
  $("add-link").disabled = false;
};

// ---- the party code
$("enter").onsubmit = async (e) => {
  e.preventDefault();
  const b = $("enter").querySelector("button");
  if (b.disabled) return;
  b.disabled = true;
  const r = await call("enter", { code: $("code").value });
  bad($("code-bad"), r.ok ? "" : r.reason);
  if (r.ok) { $("code").value = ""; $("code").blur(); }
  await refresh();
  b.disabled = false;
};
$("code").oninput = () => { bad($("code-bad")); if ($("code").value.replace(/\s/g, "").length === 6) $("enter").requestSubmit(); };

// ---- the first-time guide: queue one song, then what else there is. It points at the real buttons, adds nothing by itself,
// and waits while a vote runs, a form is open or a message shows. Remembered in this browser
const visible = (q) => [...all(q)].find((e) => {
  const r = e.getBoundingClientRect(), v = $("view").getBoundingClientRect(), low = e.closest("#tabs") ? innerHeight : Math.min(v.bottom, innerHeight);
  return r.width && r.top >= 0 && r.bottom <= low;
});
const STEPS = {
  open: { on: () => on !== "add", at: () => visible("#tabs [data-tab=add], #to-add, .screen:not([hidden]) footer .main"), h: "Queue your first song", t: "Tap here to pick one." },
  find: { on: () => on === "add" && !$("lib").hidden, at: () => visible("#q"), h: "Find your song", t: "Search for it, or paste a YouTube link.", ok: "Next", next: "pick" },
  pick: { on: () => on === "add", at: () => visible($("link").hidden ? "#hits .plus" : "#add-link"), h: "Put it in line", t: "Tap the orange button." },
  line: { on: () => on === "next", at: () => visible("#line .mine .t"), h: "Your song is in line", t: "This number is its place. This page tells you when it plays.", ok: "Got it", next: "done" },
};
// after the tour, each of these comes once, the first time its button is on the screen
const TIPS = {
  fire: { at: () => visible('#fire[aria-pressed="false"]'), h: "Like this song?", t: "Tap the flame. The guest who picked it gets a point." },
  skip: { at: () => visible("#ask-skip"), h: "Not your taste?", t: "Tap to start a vote. The song goes if more than half of the guests here say yes." },
  top: { at: () => visible("#best"), h: "Become DJ of the night", t: "Every fire on your songs is a point. After the party you get a card to share." },
  fun: { at: () => visible("#tabs [data-tab=fun], #to-fun"), h: "Bored already?", t: "Throw a pizza at the TV, guess the mystery song, or ask where the DJ is." },
};
let step = "", scrolled = false, seen = false, known = [];  // known: the tips this guest has had
try {
  step = localStorage.getItem("guide") || "";
  known = (localStorage.getItem("tips") ?? (step === "done" ? "fire skip top" : "")).split(" ");
} catch { /* private mode */ }
if (step === "react" || step === "top") step = "done";  // from the first version of the guide
if (step !== "done" && !STEPS[step]) step = "";
const tipsLeft = () => Object.keys(TIPS).some((k) => !known.includes(k));
function know(...tips) {
  known = tips.length ? [...known, ...tips] : [];
  try { localStorage.setItem("tips", known.join(" ")); } catch { /* private mode */ }
}
function keep(to) {
  step = to;
  scrolled = seen = false;
  try { localStorage.setItem("guide", to); localStorage.setItem("tips", known.join(" ")); } catch { /* private mode */ }
}
const guide = (to) => { keep(to); tip(); }, move = (to) => { keep(to); return spot(); };
const guided = (to) => { if (["open", "find", "pick"].includes(step)) guide(to); };
function spot() {  // what the popup says and points at now, if it may show
  const s = state;
  if (!s || party !== "in" || !on) return;
  // no song to add now, or already songs of their own here: only the tips
  if (["", "open", "find", "pick"].includes(step) && (!s.left || s.paused || s.blocked || (!step && (s.done.length || s.line.some((x) => x.mine))))) return move("done");
  if (!step) return move("open");
  if (step === "open" && on === "add") return move("find");
  if ((step === "find" || step === "pick") && on !== "add") return move("open");
  if (step === "find" && $("q").value) return move("pick");
  if (step === "line" && (seen && on !== "next" || !s.line.some((x) => x.mine))) return move("done");
  if ((vote && vote.yes !== undefined && !vote.result) || leaving || !$("note").hidden || !$("shake").hidden || !$("year").hidden || document.querySelector("dialog[open]") || (step === "pick" && scrolled)) return;
  if (step !== "done") return STEPS[step].on() && STEPS[step].at() && { ...STEPS[step], a: STEPS[step].at() };
  if (on !== "home") return;
  for (const k in TIPS) {
    const a = !known.includes(k) && TIPS[k].at();
    if (a) return { ...TIPS[k], a, ok: "Got it", tip: k };
  }
}
let told = null;  // what the popup says
function tip() {
  const t = $("tip"), x = spot();
  if (t.hidden !== !x) t.hidden = !x;
  if (!x) return;
  const a = x.a;
  told = x;
  seen = true;
  if ($("tip-h").textContent !== x.h) { $("tip-h").textContent = x.h; $("tip-t").textContent = x.t; }
  $("tip-ok").hidden = !x.ok;
  $("tip-ok").textContent = x.ok || "";
  const r = a.getBoundingClientRect(), w = t.offsetWidth, h = t.offsetHeight, mid = r.left + (a.matches("#q, .t") ? Math.min(60, r.width / 2) : r.width / 2);
  const under = r.bottom + 14 + h <= innerHeight - 8, left = Math.max(12, Math.min(mid - w / 2, document.documentElement.clientWidth - w - 12));
  t.style.transform = `translate(${left}px, ${under ? r.bottom + 14 : Math.max(8, r.top - 14 - h)}px)`;
  $("tip-a").style.left = `${Math.max(20, Math.min(mid - left, w - 20))}px`;
  $("tip-a").style.top = under ? "-7px" : `${h - 9}px`;
}
$("tip-skip").onclick = () => { know(...Object.keys(TIPS)); guide("done"); };
$("tip-ok").onclick = () => { if (told.tip) { know(told.tip); tip(); } else guide(told.next); };
$("how").onclick = () => { know(); guide("open"); };
// whoever uses a button needs no tip about it
for (const [id, k] of [["fire", "fire"], ["ask-skip", "skip"], ["best", "top"], ["to-fun", "fun"]]) $(id).addEventListener("click", () => { if (step === "done" && !known.includes(k)) know(k); });
for (const e of [$("view"), window]) e.addEventListener("scroll", () => { if (step === "pick" && !$("tip").hidden) scrolled = true; if (step !== "done" || tipsLeft()) tip(); }, { passive: true });
setInterval(() => { if ((step !== "done" || tipsLeft()) && !document.hidden) tip(); }, 250);

// ---- the fun around it. First a job interview, right after the name
const buzz = (how) => { try { navigator.vibrate?.(how); } catch { /* not allowed */ } };
function interview(job) {
  hired = true;
  $("job-ask").hidden = false;
  $("job-no").hidden = true;
  $("job-t").textContent = job;
}
for (const b of $("job-ask").querySelectorAll("button")) b.onclick = () => {  // every answer is the wrong one
  $("job-ask").hidden = true;
  $("job-no").hidden = false;
  $("job-no").querySelector("h1").focus();
};
$("job-ok").onclick = () => { hired = false; if (location.hash === "#add") show(); else location.hash = "add"; };

// a request comes as a torn ticket, with a remark about the song
let ticketT = 0;
function ticket(r) {
  const s = state;
  $("ti-n").textContent = `No. ${r.n}`;
  $("ti-who").textContent = s ? [s.name, s.job].filter(Boolean).join(", ") : "";
  $("ti-h").textContent = r.title || "A song from YouTube";
  $("ti-h").className = r.title.length > 60 ? "long" : "";
  $("ti-a").textContent = r.artist;
  $("ti-r").textContent = r.roast;
  closeAll();
  $("ticket").showModal();
  $("ticket").focus();
  clearTimeout(ticketT);
  ticketT = setTimeout(() => $("ticket").close(), 9000);
}
$("ticket").onclick = () => $("ticket").close();
$("ticket").addEventListener("close", () => { clearTimeout(ticketT); tip(); });

// hype for a song that waits: it shakes and glows, and enough hype takes it to the front
const hyped = (x) => (x.up ? "Hyped to the front" : x.hypes && x.more ? `${many(x.more, "more hype")} to jump the line` : x.mine && x.hypes ? many(x.hypes, "hype") : "");
function hype(x) {
  const b = btn("hype", "", `Hype ${x.title}, ${many(x.hypes, "hype")}`, async () => {
    if (x.hyped) return;
    const r = await call("hype", { id: x.rid });
    if (!r.ok) note(r.reason);
    else {
      buzz(30);
      note(r.up ? "Enough hype. This one goes to the front." : r.more ? `Hyped. ${r.more} more and it jumps to the front.` : "Hyped. It can't move up any further, but it feels loved.");
    }
    await refresh();
  });
  const i = $("fire").firstElementChild.cloneNode(true);
  i.setAttribute("class", "");
  i.firstElementChild.setAttribute("href", "#i-hype");
  b.append(i, el("span", "", x.hypes ? String(x.hypes) : "Hype"));
  b.setAttribute("aria-pressed", String(x.hyped));
  return b;
}

// the mystery song: the DJ's own pick, whose title nobody sees until it mixes in
function openGuess() { const g = state && state.guess; return !!g && !g.end && g.mine === null && !state.blocked; }
function askGuess() {
  if (!openGuess()) return;
  const g = state.guess;
  $("picks").replaceChildren(...g.picks.map((p, i) => {
    const b = btn("pick", "", [p.title, p.artist].filter(Boolean).join(", "), async () => {
      const r = await call("guess", { id: g.id, pick: i });
      $("guess").close();
      note(r.ok ? "Locked in. You'll know when it plays." : r.reason);
      await refresh();
    });
    b.append(el("b", "", p.title), el("small", "", p.artist));
    return b;
  }));
  $("guess").dataset.id = g.id;
  $("guess").showModal();
  $("guess").focus();
}
$("riddle-go").onclick = askGuess;
let answered = 0;  // the riddle whose answer was shown
function funny(s, half) {
  const g = s.guess, mine = g && g.mine !== null ? g.picks[g.mine] : null;
  if ($("guess").open && (!openGuess() || $("guess").dataset.id !== String(g.id))) $("guess").close();
  if (g && g.end && answered !== g.id && document.querySelector("dialog[open]") === null) {
    answered = g.id;
    note(g.end === "void" ? "The DJ changed its mind, so your guess doesn't count." : g.answer === g.mine ? `You guessed it: ${g.picks[g.answer].title}. That's 1 point.` : `It was ${g.picks[g.answer].title}. Good guess, wrong song.`);
  }
  $("riddle").hidden = !g || !!g.end;
  $("riddle-go").hidden = !openGuess();
  $("riddle-t").textContent = mine ? `You said ${mine.title}. ${many(g.guessed, "guess").replace("guesss", "guesses")} so far.` : "One song in the line is a secret. Right guesses earn a point.";
  $("throw-t").textContent = s.blocked ? "The host has turned this off for your phone." : s.tv ? "Tap one. It flies across the big screen with your name on it." : "No TV is connected right now. When there is one, you can throw things at it.";
  for (const b of $("things").children) b.disabled = !s.tv || s.blocked;
  if (s.shake && (s.shake.id !== shook || shakeT)) plan(s.shake, half);
  else if (!s.shake && shakeT) { clearTimeout(shakeT); shakeT = 0; shook = 0; }  // called off
}

let callSaid = "";  // the TV calls this guest by name: what the phone said about it last
function onCall(c) {
  if (!c) return;
  const step = `${c.id} ${c.state === "wait" && c.left < 32 ? "hurry" : c.state}`;
  if (step === callSaid) return;
  callSaid = step;
  note(c.state === "wait" ? `The TV is calling you! Add a song or throw something. ${c.left} seconds left.` : c.say);
  buzz(c.state === "lost" ? 400 : [200, 100, 200]);
}

const THINGS = { pizza: ["🍕", "a pizza"], dance: ["💃", "a dancer"], chicken: ["🐔", "a chicken"], tomato: ["🍅", "a tomato"], shoe: ["👟", "a shoe"], party: ["🎉", "confetti"] };
for (const [what, [sign, name]] of Object.entries(THINGS)) {
  const b = el("button", "", ""), i = el("span", "", sign);
  b.type = "button";
  b.setAttribute("aria-label", `Throw ${name}`);
  b.append(i);
  b.onclick = async () => {
    const r = await call("throw", { what });
    if (!r.ok) return note(r.reason);
    buzz(20);
    if (!calm.matches) i.animate([{}, { transform: "translateY(-70vh) rotate(400deg) scale(.4)", opacity: 0 }], { duration: 600, easing: "ease-in" });
  };
  $("things").append(b);
}

const EXCUSES = ["Stuck in traffic since 2019.", "Buying one more cable.", "In the toilet. It's been a while.", "Looking for the other DJ.", "Arguing with a USB stick.", "Left to get ice. Came back with nothing. Left again.",
  "Still parking.", "Behind you. No, other side.", "At a different party. A worse one.", "Reading the terms and conditions.", "Waiting for the software update to finish.", "Asked for a raise. We don't pay.", "Abducted. The aliens want house music.",
  "Practising in the kitchen.", "Went to find signal.", "Asleep on the coats.", "Replaced by a phone. You're holding it.", "Doing a sound check. In another city.", "404.", "We'd tell you, but then we'd need a DJ."];
let excuses = [];
$("where").onclick = () => {
  if (!excuses.length) excuses = EXCUSES.map((x) => [Math.random(), x]).sort((a, b) => a[0] - b[0]).map((x) => x[1]);
  $("excuse").textContent = excuses.pop();
  $("where").textContent = "Ask again";
};

// shake for the drop: the page fills the screen for the last 8 s. Shaking and tapping both count; one message goes to the DJ
let shook = 0, shakeT = 0, shakeAt = 0, hits = 0, pull = null, tick = 0;
const Motion = window.DeviceMotionEvent, mustAsk = !!Motion && typeof Motion.requestPermission === "function";
const shakeButton = (off) => { $("shake-on").hidden = off || !mustAsk || !isSecureContext; };
shakeButton(false);
if (mustAsk) Motion.requestPermission().then((r) => shakeButton(r === "granted")).catch(() => { /* iPhones want a tap first */ });
$("shake-on").onclick = async () => {
  const r = await Motion.requestPermission().catch(() => "denied");
  shakeButton(true);
  note(r === "granted" ? "Ready. Wait for the drop." : "No problem. Tapping works too.");
};
function plan(x, half) {
  clearTimeout(shakeT);
  shook = x.id;
  shakeAt = half + x.in * 1000;
  const wait = shakeAt - performance.now() - 8000;
  shakeT = wait > -5000 ? setTimeout(shakeIt, Math.max(0, wait)) : 0;
}
function shakeIt() {
  shakeT = 0;
  if (document.hidden || !$("year").hidden || party !== "in" || hired || document.querySelector("dialog[open]") || document.activeElement?.matches("input") || (vote && vote.yes !== undefined && !vote.result)) return;
  hits = 0;
  pull = null;
  force = 0;
  sentHits = 0;
  $("shake").className = "";
  $("shake").hidden = false;
  shove(true);
  $("tip").hidden = true;
  $("shake-h").textContent = "Shake it!";
  $("shake-p").textContent = "Or tap like mad";
  addEventListener("devicemotion", moved);
  buzz(150);
  clearInterval(tick);
  let shown = "";
  tick = setInterval(() => {
    const left = (shakeAt - performance.now()) / 1000, n = left > 0 ? String(Math.min(8, Math.ceil(left))) : "";
    if (left < -2.6) return unshake();
    if (left > 0) $("shake").className = left < .4 ? "hold" : "";
    if (n === shown) return;
    shown = n;
    $("shake-n").textContent = n;
    if (n) return land($("shake-n"), 1.8, 260);
    $("shake").className = "boom";
    $("shake-h").textContent = "Drop!";
    $("shake-p").textContent = hits >= 3 ? "Look at the TV. You did that." : "Next time, move something.";
    land($("shake-h"), 5, 420);
    buzz([300, 80, 120, 80, 120]);
    if (hits >= 3) confetti($("shake"), 50, 500);
  }, 50);
  requestAnimationFrame(quake);
}
const land = (e, from, duration) => { if (!calm.matches) e.animate([{ opacity: 0, scale: from }, { opacity: 1, scale: 1 }], { duration, easing: "cubic-bezier(.2,1.6,.4,1)" }); };
let force = 0, quaked = 0, sentHits = 0, pushes = [];
function quake(t) {  // the number shakes as hard as the hand does
  if ($("shake").hidden) return;
  force *= Math.exp(-Math.min(100, t - quaked) / 500);
  quaked = t;
  const left = (shakeAt - performance.now()) / 1000, a = left > 0 ? Math.min(1, force) : 0, size = (1 + .22 * a) * (left > 0 && left < .4 ? left / .4 : 1);
  if (!calm.matches) $("shake-n").style.transform = `translate(${a * 26 * Math.sin(t * .047)}px, ${a * 18 * Math.sin(t * .061)}px) rotate(${a * 11 * Math.sin(t * .037)}deg) scale(${size})`;
  requestAnimationFrame(quake);
}
function shove(on) {  // the shake pushes the page up and out; afterwards it drops back in
  for (const x of pushes) x.cancel();
  pushes = [];
  if (calm.matches) return;
  const pages = [...document.querySelectorAll("main")].filter((x) => !x.hidden), easing = on ? "cubic-bezier(.5,0,.3,1)" : "cubic-bezier(.2,1.15,.4,1)", up = { transform: "translateY(-100vh)" }, low = { transform: "translateY(100vh)" }, at = { transform: "none" };
  if (on) $("shake").animate([low, at], { duration: 480, easing });
  for (const x of pages) {
    const a = x.animate(on ? [at, up] : [low, at], { duration: on ? 480 : 600, easing, fill: on ? "forwards" : "none" });
    if (on) pushes.push(a);
  }
}
function unshake() {
  clearInterval(tick);
  clearTimeout(shakeT);
  shakeT = 0;
  removeEventListener("devicemotion", moved);
  if ($("shake").hidden) return;
  $("shake").hidden = true;
  $("shake-n").style.transform = "";
  for (const b of $("shake").querySelectorAll(".bit")) b.remove();
  shove(false);
}
function moved(e) {
  const a = e.accelerationIncludingGravity;
  if (!a || a.x === null) return;
  if (pull && Math.hypot(a.x - pull[0], a.y - pull[1], a.z - pull[2]) > 9 && performance.now() - lastHit > 70) hit();
  pull = [a.x, a.y, a.z];
}
let lastHit = 0;
function hit() {
  if (performance.now() > shakeAt || $("shake").hidden) return;
  lastHit = performance.now();
  hits++;
  force = Math.min(1.3, force + .2);
  if (hits !== 3) return;
  $("shake-p").textContent = "The TV feels that. Keep going!";
  tellHits(shook);
}
async function tellHits(id) {  // now and then, how often this phone shook since the last time: the number on the TV shakes with it
  if (id !== shook || $("shake").hidden || performance.now() > shakeAt) return;
  const n = hits - sentHits;
  sentHits = hits;
  const r = n ? await call("shake", { id, hits: n }) : { ok: true };
  if (r.ok) setTimeout(tellHits, (r.wait || .7) * 1000, id);
}
function confetti(host, n, spread) {
  if (calm.matches) return;
  for (let i = 0; i < n; i++) {
    const b = el("i", "bit");
    b.style.left = `${Math.random() * 100}%`;
    b.style.background = `var(--${["bg", "ink", "edge"][i % 3]})`;
    host.append(b);
    b.animate([{ transform: "translateY(-30px)" }, { transform: `translateY(105vh) rotate(${Math.random() * 1400 - 700}deg)` }], { duration: (spread < 1000 ? 1300 : 2500) + Math.random() * (spread < 1000 ? 900 : 3000), delay: Math.random() * spread, fill: "both" }).onfinish = () => b.remove();
  }
}
$("shake").onclick = hit;
$("shake").addEventListener("touchstart", (e) => { e.preventDefault(); hit(); }, { passive: false });  // each finger counts, and Safari can't zoom on fast taps

// the New Year countdown: the last minute, then confetti. The DJ sends the seconds left, so this phone's clock doesn't matter.
// A tap puts it away, but it comes back for the last 10 s. 5 minutes before, a heads-up of 10 s
let year = null, yearT = 0, yearOff = false, popped = false;
function newYear(y, half) {
  year = y ? { ...y, at: half + y.in * 1000 } : null;
  if (year && !yearT) { yearOff = popped = false; yearT = setInterval(midnight, 100); }
}
function midnight() {
  const left = year ? (year.at - performance.now()) / 1000 : -99, big = left <= 10 && left > -2, soon = left <= 300 && left > 290;
  if (big || (left > 60 && !soon)) yearOff = false;
  $("year").hidden = !big && (yearOff || (left > 60 && !soon) || left <= -12 || (left > 0 && !!document.activeElement?.matches("input")));
  if (left <= -12) { clearInterval(yearT); yearT = 0; }
  if ($("year").hidden) return;
  $("year").classList.toggle("new", left <= 0);
  $("yr-h").textContent = soon ? "5 minutes to go" : left > 0 ? `${year.year} starts in` : "Happy New Year!";
  const n = String(left > 0 && !soon ? Math.ceil(left) : year.year);
  if ($("yr-n").textContent !== n) {
    $("yr-n").textContent = n;
    if (left <= 10) $("yr-n").className = $("yr-n").className === "n pop" ? "n pop2" : "n pop";
  }
  $("yr-p").textContent = soon ? "Grab a drink and find the others." : left > 10 ? "Tap to put this away for now" : "";
  if (left > 0) popped = false;
  if (left > 0 || popped) return;
  popped = true;
  buzz([200, 100, 200, 100, 400]);
  confetti($("year"), 80, 5000);
}
$("year").onclick = () => { yearOff = true; };

requestAnimationFrame(draw);
(async function loop() {
  if (!document.hidden) await refresh();
  setTimeout(loop, party === "closed" || party === "over" ? 20000 : voteEnd || mixAt ? 3000 : 7000);
})();
// the host's colour: one question that stays open until it changes, so it needn't wait for the next refresh
let hold = null;
(async function colour() {
  let wait = 1000;  // after an answer: the new colour is loading
  if (!document.hidden && window.hues) {
    hold = new AbortController();
    const late = setTimeout(() => hold.abort(), 70000);
    try {
      const r = await fetch("/api/hue?c=" + hues.slice(1), { method: "POST", body: "{}", signal: hold.signal });
      if (r.ok) repaint((await r.json()).hue); else wait = 30000;
    } catch { wait = document.hidden ? 1000 : 10000; }
    clearTimeout(late);
  }
  setTimeout(colour, wait);
})();
document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); else if (hold) hold.abort(); });
