// The party screen for a TV or laptop. The host lets it in on the DJ page, by the number it shows. It can play the stream too.
// Written for old TV browsers too, so no arrow functions, fetch or newer.
(function () {
  "use strict";
  var root = document.documentElement, fresh = true, was = false, song = null, last = null, answered = Date.now();
  function $(id) { return document.getElementById(id); }
  function put(id, text) { $(id).textContent = text || ""; $(id).hidden = !text; }
  function el(tag, text, cls) { var e = document.createElement(tag); if (text !== undefined) e.textContent = text; if (cls) e.className = cls; return e; }
  function time() { return performance.now() / 1000; }

  // ---- the size: on a TV, and full screen anywhere, one picture of 1920x1080 as large as fits; else the laptop page
  var TV = /TV|Tizen|Web0S|webOS|BRAVIA|VIDAA|Viera|AFT[A-Z]|CrKey/i.test(navigator.userAgent), lap = null;
  function real() { return !!(document.fullscreenElement || document.webkitFullscreenElement); }
  function isFull() { return real() || innerWidth >= 1000 && innerHeight >= screen.height - 2; }
  function size() {
    var w = innerWidth, h = innerHeight, before = lap, thin = w < 900;
    lap = !TV && !isFull();
    root.className = (lap ? thin ? "lap thin" : "lap" : "") + (orb ? " orb" : "") + (/idle/.test(root.className) ? " idle" : "");
    root.style.fontSize = (lap ? thin ? 100 : Math.max(80, Math.min(150, w / 14.4, h / 7.8)) : Math.min(w / 19.2, h / 10.8)) + "px";
    $("full").textContent = real() ? "Exit full screen" : "Full screen";
    if (lap !== before) {
      if (lap) $("right").insertBefore($("queue"), $("stars")); else $("left").appendChild($("queue"));
      if (last && !$("party").hidden) fill(last);
    }
    fit();
  }
  function below(id) {  // does this column's content end below the column?
    var k = (id === "left" && !$("desk").hidden ? $("desk") : $(id)).children, i = k.length - 1;
    while (i > 0 && k[i].hidden) i--;
    return k[i].getBoundingClientRect().bottom > $(id).getBoundingClientRect().bottom + 1;
  }
  function fit() {  // the largest text with which every title shows in full: titles are never cut
    var t = $("title"), px = parseFloat(root.style.fontSize), mix = !$("desk").hidden, i = 0, q = 0, d = 0, r = 0, n,
      most = innerWidth < 900 && lap ? orb ? 2.2 : 3.8 : orb ? lap ? 1.7 : 2.5 : (lap ? 2.4 : 4) - ($("song").hidden ? 0 : lap ? .5 : 1.4),
      sizes = lap ? [1.3, 1.1, .92, .76, .62, .5, .42, .36, .3] : [2.1, 1.8, 1.5, 1.24, 1, .84, .7, .6, .5],
      line = lap ? [.18, .165, .15, .135] : [.36, .32, .28, .25, .22], decks = lap ? [.24, .21, .18, .16, .14] : [.42, .36, .31, .27, .24];
    if ($("party").hidden || away) return;  // measured once everything is back in its place
    $("top").style.fontSize = ""; $("party").className = "";
    if (orb) sizes = lap ? sizes.slice(2) : sizes.slice(3);
    for (n = 0; n < 30; n++) {
      t.style.fontSize = sizes[i] + "rem"; t.style.wordWrap = "normal";
      $("next").style.fontSize = line[q] + "rem";
      $("da").children[1].style.fontSize = $("db").children[1].style.fontSize = decks[d] + "rem";
      if (!mix && i < sizes.length - 1 && (t.scrollHeight > most * px || t.scrollWidth > t.clientWidth + 1)) { i++; continue; }
      if (below("left")) {
        if (mix) { if (d < decks.length - 1) { d++; continue; } }
        else if (!lap && q < line.length - 1 && q <= i / 2) { q++; continue; }
        else if (i < sizes.length - 1) { i++; continue; }
        if (!lap && !$("party").className) { $("party").className = "tight"; continue; }
      }
      if (below("right")) {
        if (lap && q < line.length - 1) { q++; continue; }
        if (r < 3) { $("top").style.fontSize = (lap ? .18 : .38) * [.88, .78, .68][r++] + "rem"; continue; }
      }
      break;
    }
    t.style.wordWrap = "";
    sharp();
  }

  // ---- big screens push the party off the screen, from the left. After them everything flies back in from its own side
  var PIECES = ["orb", "bar", "now", "song", "desk", "eq", "queue", "log", "card", "stars"], holds = {}, pushed = false, away = false, asleep = false, turnNo = 0, finish = null, spoken = "",
    calm = !!window.matchMedia && matchMedia("(prefers-reduced-motion: reduce)").matches;
  var playing = [];  // the short moves on now: [element, class, timer]. A big screen ends them all
  function quiet() { return calm || away || asleep || pushed || $("party").hidden || !$("year").hidden; }
  function rest(x) { var i = playing.indexOf(x); if (i < 0) return; playing.splice(i, 1); clearTimeout(x[2]); x[0].classList.remove(x[1]); x[0].style.animationDelay = ""; }
  function kick(e, cls, ms, wait) {  // one short move, named by a class in tv.css
    var x = [e, cls, 0], i;
    if (!e || !e.classList || quiet()) return;
    for (i = 0; i < playing.length; i++) if (playing[i][0] === e) return;
    if (wait) e.style.animationDelay = wait.toFixed(2) + "s";
    e.classList.add(cls); playing.push(x);
    x[2] = setTimeout(function () { rest(x); }, ms + (wait || 0) * 1000);
  }
  function bare() { while (playing.length) rest(playing[0]); for (var i = 0, s; i < PIECES.length; i++) { s = $(PIECES[i]).style; s.transition = s.transform = s.transformOrigin = ""; } }
  function standing() {  // what shows now, and where
    var out = [], i, e, r, k, x;
    for (i = 0; i < PIECES.length && !$("party").hidden; i++) {
      e = $(PIECES[i]); r = e.getBoundingClientRect(); x = r.left;
      if (e.hidden || !r.width) continue;
      if (i === 0 && spot) { k = r.width / e.width; x += (spot[0] - spot[2] * 1.2) * k; e.style.transformOrigin = spot[0] * k + "px " + spot[1] * k + "px"; }  // the ball, not its canvas
      out.push({ e: e, id: PIECES[i], x: x, right: r.right, y: r.top, low: r.bottom });
    }
    return out;
  }
  function push(panel, all) {
    var list = [], begun = time(), w = innerWidth, end = w * 1.08, no, i;
    if (finish) finish();
    no = ++turnNo;
    if (all) { bare(); list = standing(); away = true; $("stage").className = "shove"; }
    for (i = 0; i < list.length; i++) list[i].e.style.transition = "none";
    function put(edge) {
      for (var i = 0, d; i < list.length; i++) {
        d = edge - list[i].x;
        if (d > 0) list[i].e.style.transform = "translateX(" + d.toFixed(1) + "px) rotate(" + (d / w * (i ? i % 2 ? 9 : -7 : 200)).toFixed(2) + "deg)";
      }
    }
    finish = function () { finish = null; turnNo++; asleep = true; panel.style.transform = ""; put(end); };
    function step() {
      if (no !== turnNo) return;
      var p = (time() - begun) / .8, edge;
      if (p >= 1) return finish();
      edge = p * p * (3 - 2 * p) * end;
      panel.style.transform = "translateX(" + (Math.min(w, edge) - w).toFixed(1) + "px)";
      put(edge);
      requestAnimationFrame(step);
    }
    step();
  }
  function enter() {
    var list, w = innerWidth, h = innerHeight, no = ++turnNo, i, x, s;
    if (calm || $("party").hidden) { $("stage").className = ""; return; }
    list = standing(); away = true; $("stage").className = "shove";
    for (i = 0; i < list.length; i++) {
      x = list[i]; s = x.e.style; s.transition = "none";
      s.transform = x.id === "orb" ? "scale(.02) rotate(-200deg)" : x.id === "bar" ? "translateY(" + (-x.low - 20) + "px)"
        : x.id === "queue" || x.id === "log" || x.id === "eq" ? "translateY(" + (h - x.y + 20) + "px)"
        : x.id === "card" || x.id === "stars" ? "translateX(" + (w - x.x + 40) + "px) rotate(9deg)" : "translateX(" + (-x.right - 40) + "px) rotate(-5deg)";
    }
    i = $("stage").offsetWidth;  // the browser takes the start in before it moves
    for (i = 0; i < list.length; i++) { s = list[i].e.style; s.transition = "transform .95s cubic-bezier(.18,1.25,.4,1) " + (i * .06).toFixed(2) + "s"; s.transform = "none"; }
    setTimeout(function () { if (no !== turnNo) return; bare(); away = false; $("stage").className = ""; fit(); }, 1700);
  }
  function cover(who, now, panel, cut) {
    if (!!holds[who] === now) return;
    holds[who] = now;
    if (now) {
      if (cut || calm) { if (!pushed) { bare(); turnNo++; away = asleep = true; } }
      else push(panel, !pushed);
      pushed = true;
    }
    else if (!holds.joke && !holds.year) {
      if (finish) finish();
      pushed = away = asleep = false; bare(); fit(); enter();
    }
  }

  // ---- before the party screen: one message
  function say(top, big, text, low) {
    var words = [top, big, text].join("|");
    if ($("msg").hidden || words !== spoken) $("msg").className = $("msg").className === "in" ? "in2" : "in";
    spoken = words;
    $("msg").hidden = false; $("party").hidden = $("orb").hidden = true;
    put("m-top", top); put("m-big", big); put("m-text", text); put("m-low", low);
    $("m-big").className = top ? "num" : "";
    $("m-aw").hidden = true;
    levels = song = plan = null;
    wipe();
    stop();
    hush = false; tune = ""; soften(true);
  }

  function awards(list) {  // under the goodbye: who did what
    var box = $("m-aw"), i, d;
    box.textContent = ""; box.hidden = !list.length;
    if (list.length) $("m-big").className = "less";
    for (i = 0; i < list.length; i++) {
      d = box.appendChild(el("div"));
      d.appendChild(el("span", list[i].title)); d.appendChild(el("b", list[i].name || "A guest"));
    }
  }

  // ---- the party
  function show(s) {
    var first = $("party").hidden, now = s.now, key = now ? JSON.stringify([now.title, now.artist]) : "";
    $("msg").hidden = true; $("party").hidden = false; $("orb").hidden = !orb;
    last = s;
    if (first) { size(); if (TV || isFull()) main().focus(); }  // OK on the remote then presses Play
    if (first || key === song) { fill(s); if (first && !pushed) enter(); return; }
    song = key;
    $("now").className = "away";  // a new song: the old one fades out first
    setTimeout(function () { fill(s); $("now").className = ""; }, 300);
  }
  var lined = null, starred = null, burning = ["", 0];  // what the lists and the flame showed last, so only news moves
  function fill(s) {
    var now = s.now, qr = $("qr"), box, i, x, d, keys, none = s.set ? "The music starts soon" : "The admin will start the set shortly";
    song = now ? JSON.stringify([now.title, now.artist]) : "";
    $("lead").textContent = now ? "Now Playing" : "";
    if ($("title").textContent !== (now ? now.title || "" : none)) { put("title", now ? now.title : none); }
    put("artist", now ? now.artist : s.set ? "" : press());
    $("by").hidden = !now || !now.by && now.fires === null;
    put("who", now && now.by ? "Requested by " + now.by + (now.job ? ", " + now.job : "") : now && now.fires !== null ? "Requested by a guest" : "");
    $("fires").textContent = now && now.fires || "";
    $("flame").style.display = now && now.fires ? "" : "none";
    if (now && burning[0] === song && now.fires > burning[1]) kick($("flame"), "leap", 700);
    burning = [song, now && now.fires || 0];
    if ($("qr-d").getAttribute("d") !== s.qr.d) {
      qr.setAttribute("viewBox", "-4 -4 " + (s.qr.size + 8) + " " + (s.qr.size + 8));
      $("qr-d").setAttribute("d", s.qr.d);
      $("wifi").hidden = !s.qr.home;
    }
    box = $("next"); box.textContent = ""; keys = [];
    for (i = 0; i < s.line.length; i++) {
      x = s.line[i]; d = el("div");
      if (!lap) d.appendChild(el("small", ["Next", "Then", "After that", ""][i] + (x.by ? ", from " + x.by : x.secret ? ", guess it on your phone" : ", autopicked")));
      d.appendChild(el("b", x.title || "A song from YouTube"));
      if (lap) d.appendChild(el("small", x.by || (x.secret ? "Guess it on your phone" : "Autopicked")));
      box.appendChild(d);
      keys.push(x.title + "|" + x.by);
      if (lined && lined[i] !== keys[i]) kick(d, "slide", 600, i * .09);
    }
    lined = keys;
    $("queue").style.visibility = s.line.length ? "" : "hidden";
    $("queue").hidden = !lap && !$("desk").hidden;
    $("stars").hidden = !s.top.length;
    box = $("top"); box.textContent = ""; keys = [];
    for (i = 0; i < s.top.length; i++) {
      x = s.top[i]; d = el("div");
      d.appendChild(el("span", x.n, "n"));
      d.appendChild(el("b", x.name || "A guest"));
      d.appendChild(el("small", x.points + (x.points === 1 ? " point" : " points")));
      box.appendChild(d);
      keys.push([x.name, x.points]);
      if (starred && (!starred[i] || starred[i][0] !== x.name)) kick(d, "slide", 600, i * .09);
      else if (starred && starred[i][1] !== x.points) kick(d.lastChild, "leap", 700);
    }
    starred = keys;
    fit();
  }

  // ---- asking the DJ
  function ask() {
    var r = new XMLHttpRequest(), sent = time(), done = false, turn = ++turns, mine = sid, off = want ? late : 0, body = fresh ? { fresh: 1 } : {};
    if (want) { body.sid = sid; body.off = Math.round(off * 1000); }
    function next(s) {
      if (done) return;
      done = true;
      var wait = answer(s, sent, off, mine);
      if (wait && turn === turns) again = setTimeout(ask, wait * 1000);
    }
    r.open("POST", "/api/tv");
    r.setRequestHeader("Content-Type", "application/json");
    r.timeout = 10000;
    r.onload = function () { var s = null; try { s = JSON.parse(r.responseText); } catch (e) { /* not the DJ */ } next(r.status === 200 ? s : null); };
    r.onerror = r.ontimeout = function () { next(null); };
    r.send(JSON.stringify(body));
  }
  function answer(s, sent, off, mine) {  // returns the seconds until the next question, 0 for none
    if (!s) { if (Date.now() - answered > 20000) $("lost").hidden = false; return 5; }
    answered = Date.now(); $("lost").hidden = true; fresh = false; repaint(s.hue);
    count12(s.ok && s.year, (sent + time()) / 2);
    if (s.ok) { was = true; if (want && mine === sid && typeof s.anchor === "number") anchor = s.anchor; joins(s.set); show(s); hear(s.eq, sent, off); tunes(s.intro || ""); plan = s.desk || null; felt(s.shake); return 4; }
    if (s.n) { say("Waiting for the DJ", s.n, "Open Party in the DJ app and allow the screen with this number.", !FULL ? "" : TV ? "Press OK on the remote for full screen." : lap ? "Click anywhere for full screen." : ""); return 2; }
    if (s.closed) { fresh = true; was = was || !!s.awards; say("", was ? "DJ still not found. Great night, though." : "The party hasn't started", "Leave this page open. A number for the DJ shows here when " + (was ? "the next one starts." : "it does.")); awards(s.awards || []); return 6; }
    if (s.full) { fresh = true; say("", "Too many screens are waiting", "This one tries again by itself."); return 15; }
    say("", "This screen isn't connected", "Reload the page to ask the DJ again.");
    return 0;
  }

  // ---- the equaliser: the real levels of the mix, the same way as on the guests' page (app.js)
  var BANDS = 24, CHARS = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz-_", bars = [], high = [], levels = null, clock = 0, drawn = 0, b;
  for (b = 0; b < BANDS; b++) { bars.push($("eq").appendChild(el("i"))); high.push(0); }
  function hear(eq, sent, off) {
    levels = eq || null;
    if (!eq) return;
    var c = (sent + time()) / 2 - (eq.now - off);  // when everyone hears mix time 0
    clock = Math.abs(c - clock) < .3 ? clock + (c - clock) * .3 : c;
  }
  function level(i, t) {
    var x = (t - levels.at) * levels.fps, k = Math.floor(x), v = levels.v, a;
    if (k < 0 || (k + 2) * BANDS > v.length) return 0;
    a = CHARS.indexOf(v.charAt(k * BANDS + i));
    return (a + (CHARS.indexOf(v.charAt((k + 1) * BANDS + i)) - a) * (x - k)) / 63;
  }
  function draw() {
    requestAnimationFrame(draw);
    if ($("party").hidden) { if (glow) edge.style.opacity = glow = 0; return; }
    var t = time(), own = heard(), dt = Math.min(.1, t - drawn), pull = 1 - Math.exp(-dt / (levels ? .02 : .15)), i;
    drawn = t; dt = Math.max(dt, .001);
    for (i = 0; i < BANDS; i++) {
      high[i] += ((levels ? level(i, (own === null ? t - clock : own) + .02) : 0) - high[i]) * pull;
      bars[i].style.transform = "translateY(" + ((1 - Math.max(.05, high[i])) * 100).toFixed(1) + "%)";
    }
    own = levels && plan ? (own === null ? t - clock : own) + .02 : null;
    decks(own);
    pulse(own, dt);
    jokes(own);
    if (orb && !asleep) round(t, dt, own);  // nobody sees the sphere behind a big screen
  }

  // ---- what the DJ does, at the mix time this screen plays. All of it comes from the plan the mixer follows (app/desk.py)
  var plan = null, mapped = 0, ROWS = ["Bass", "Mids", "Highs", "Drums", "Vocals"], row = [],
    FX = [[1, "Echo"], [2, "Filter"], [4, "Loop"], [8, "Spin"], [16, "Riser"]],
    PART = { body: "Groove", full: "Full groove", build: "Build-up", drop: "Drop", breakdown: "Breakdown", intro: "Intro", outro: "Outro", "break": "Break" },
    SAY = {
      trance_swap: "The new song swells up from under the old one, straight into its drop.",
      breakdown_mix: "New drums ride over the old song's quiet part.",
      drop_skip: "The new song's intro hides under the old drop, then takes over.",
      acapella_blend: "The new voice sings over the old music first.",
      hook_tease: "You hear a bit of the new hook before the song arrives.",
      vocal_tease: "You hear the new voice before the song arrives.",
      kick_roll: "The kick rolls faster and faster, then the new song lands.",
      trance_blend: "A long blend with only one melody at a time.",
      drum_swap: "The music changes first, the drums change last.",
      seamless_blend: "Highs change first, then mids, then bass.",
      eq_swap: "Highs, bass and mids change over one by one.",
      eq_blend: "Both songs play together, and the bass changes over in the middle.",
      filter_blend: "One song sinks into a filter while the other rises out of one.",
      long_blend: "Slow and simple: one fader up, one fader down.",
      drop_mix: "Two build-ups together, one drop.",
      echo_out: "The old song leaves in an echo, the new one lands on the beat.",
      cut_mix: "Quick cuts back and forth between two drops.",
      filter_fade: "The old song fades into a filter, the new one fades in.",
      fade: "One song fades out, the other fades in.",
      acapella_handover: "The old voice finishes its line over the new music.",
      half_time: "Same pulse, but the new song counts it at half or double speed.",
      spinback: "The old record is spun back, and the new one lands.",
      vinyl_brake: "The old record is stopped by hand, and the new one lands."
    };
  for (b = 0; b < ROWS.length; b++) {
    row.push($("rows").appendChild(el("div")));
    row[b].appendChild(el("p")).appendChild(el("i")); row[b].appendChild(el("span", ROWS[b])); row[b].appendChild(el("p")).appendChild(el("i"));
  }
  function write(e, text) { if (e.textContent !== text) e.textContent = text; }
  function sharp() {  // the canvases get as many pixels as they show
    var c = document.querySelectorAll("#party canvas"), k = Math.min(2, window.devicePixelRatio || 1), i, w, h;
    for (i = 0; i < c.length; i++) {
      w = Math.round(c[i].clientWidth * k); h = Math.round(c[i].clientHeight * k);
      if (w && h && (c[i].width !== w || c[i].height !== h)) { c[i].width = w; c[i].height = h; }
    }
    mapped = 0;
    place();
  }
  function at(d, t) {  // this deck's values at mix time t: see sample() in app/desk.py
    var x = Math.max(0, Math.min(d.s.length - 1, (t - plan.at) / plan.step)), k = Math.floor(x), p = d.s[k], q = d.s[k + 1], out, i;
    if (!q || Math.abs(q[0] - p[0]) > 50) return p;  // a jump to another place in the song
    out = p.slice();
    for (i = 0; i < 8; i++) out[i] += (q[i] - p[i]) * (x - k);
    return out;
  }
  function decks(t) {
    var m = t !== null && plan.mix, mixing = !!m && t > m.start - 8 && t < m.end && !!plan.b.s, cur = t === null ? null : m && t >= m.end && plan.b.s ? plan.b : plan.a, small = !cur || mixing;
    if ($("desk").hidden === mixing || $("song").hidden !== small) {
      $("desk").hidden = !mixing; $("song").hidden = small;
      $("now").hidden = $("eq").hidden = mixing; $("queue").hidden = mixing && !lap;
      if (mixing) name(m);
      fit();
      if (mixing) kick($("desk"), "come", 700); else if (!small) kick($("song"), "come", 700);
    }
    if (last && last.now) write($("lead"), !mixing ? "Now Playing" : t < m.start ? "Next mix" : "Look, no hands");
    if (mixing) mix(m, t); else if (cur) solo(cur, cur === plan.a ? m : null, t);
  }
  function name(m) {
    var k, d;
    write($("mx-name"), m.name); write($("mx-say"), SAY[m.type] || ""); write($("mx-desc"), m.desc);
    for (k = 0; k < 2; k++) {
      d = k ? plan.b : plan.a;
      write($(k ? "db" : "da").children[1], d.title || "A song from YouTube");
      write($(k ? "db" : "da").querySelector(".key"), d.key || "");
    }
    row[3].hidden = row[4].hidden = !m.parts;
    $("mx-line").children[1].style.left = m.swap > m.start + .5 && m.swap < m.end - .5 ? (m.swap - m.start) / (m.end - m.start) * 100 + "%" : "-1rem";
  }
  function count(s, bpm) {  // seconds as bars of the beat that plays
    var n = bpm ? Math.max(1, Math.ceil(s * bpm / 240 - .05)) : Math.max(1, Math.ceil(s));
    return n + (bpm ? " bar" : " second") + (n === 1 ? "" : "s");
  }
  function mix(m, t) {
    var a = at(plan.a, t), b = at(plan.b, t), k, i, v, f, knob = $("fader").querySelector("i").style, swap = m.swap > m.start + .5 && m.swap < m.end - .5,
      bpm = !plan.a.clear || !plan.b.clear ? 0 : (t < m.swap ? a : b)[1] / 10;
    if ($("mx-name").textContent !== m.name || $("db").children[1].textContent !== (plan.b.title || "A song from YouTube")) { name(m); fit(); }  // the plan changed
    write($("mx-in"), t < m.start ? "Starts in " + count(m.start - t, bpm) : swap && t < m.swap ? "B takes over in " + count(m.swap - t, bpm) : count(m.end - t, bpm) + " left");
    $("mx-line").children[0].style.transform = "scaleX(" + Math.max(0, (t - m.start) / (m.end - m.start)).toFixed(4) + ")";
    for (k = 0; k < 2; k++) {
      v = k ? b : a; f = "";
      write($(k ? "db" : "da").querySelector(".bpm"), (k ? plan.b : plan.a).clear ? (v[1] / 10).toFixed(1) + " BPM" : "");
      for (i = 0; i < FX.length; i++) if (v[8] & FX[i][0]) f += (f ? ", " : "") + (f ? FX[i][1].toLowerCase() : FX[i][1]);
      write($(k ? "db" : "da").querySelector(".fx"), f);
      for (i = 0; i < ROWS.length; i++) row[i].children[k * 2].firstChild.style.transform = "scaleX(" + (v[3 + i] / 100).toFixed(3) + ")";
    }
    v = ((b[2] - a[2]) / 2 + 50).toFixed(1);
    knob.left = v + "%"; knob.transform = "translateX(-" + v + "%)";
    track(t);
  }
  function track(t) {  // the beats of both songs run past the middle line: A upwards, B downwards, as loud as the deck sends them
    var c = $("beats").firstChild, g = c.getContext("2d"), w = c.width, h = c.height, unit = parseFloat(root.style.fontSize) * Math.min(2, window.devicePixelRatio || 1), wide = Math.max(2, unit * (lap ? .06 : .12)), k, i, y, d, x, tall;
    g.clearRect(0, 0, w, h);
    for (k = 0; k < 2; k++) {
      d = k ? plan.b : plan.a;
      for (i = 0; i < d.beats.length; i++) {
        y = d.beats[i]; x = w / 2 + (y[0] - t) / 16 * w;
        if (x < -wide || x > w + wide) continue;
        tall = Math.max(.05, y[1] / 100) * (h / 2 - 2);
        g.fillStyle = hue(k ? y[2] ? "#fff0ea" : "#a08580" : y[2] ? "#ff7a4d" : "#a24a31");
        g.fillRect(Math.round(x), k ? h / 2 + 1 : h / 2 - 1 - tall, wide, tall);
      }
    }
    g.fillStyle = hue("#6b2f36"); g.fillRect(0, h / 2 - 1, w, 2);
    g.fillStyle = hue("#fff0ea"); g.fillRect(w / 2 - 1.5, 0, 3, h);
  }
  function solo(d, m, t) {
    var v = at(d, t), pos = v[0] / 100, i, p, now = null, next = null, beat = Math.floor((pos - d.first) / d.bar * 4), n = Math.floor(t * 1000), k = $("lamps").children, left;
    $("lamps").style.display = d.clear ? "" : "none";
    for (i = 0; i < 4; i++) { p = (beat % 4 + 4) % 4 === i ? "on" : ""; if (k[i].className !== p) k[i].className = p; }
    if (Math.abs(n - mapped) < 200) return;
    mapped = n;
    write($("sg-bpm"), d.clear ? (v[1] / 10).toFixed(1) + " BPM" : ""); write($("sg-key"), d.key ? "Key " + d.key : "");
    for (i = 0; i < d.parts.length; i++) {
      p = d.parts[i];
      if (p[0] <= pos + .05) now = p; else if (now && !next && p[2] !== now[2] && (!m || p[0] < m.from)) next = p;
    }
    i = next ? Math.max(1, Math.ceil((next[0] - pos) / d.bar - .05)) : 0;
    write($("sg-part"), !now ? "" : (PART[now[2]] || now[2]) + (next && d.clear ? ", " + (PART[next[2]] || next[2]).toLowerCase() + " in " + i + (i === 1 ? " bar" : " bars") : ""));
    left = m ? Math.max(0, Math.round(m.start - t)) : 0;
    write($("sg-mix"), m ? m.name + " in " + Math.floor(left / 60) + ":" + ("0" + left % 60).slice(-2) : "");
    map(d, m, pos);
  }
  function map(d, m, pos) {  // the whole song: how loud each piece is, what has played, and where the mix starts
    var c = $("map").firstChild, g = c.getContext("2d"), w = c.width, h = c.height, n = d.shape.length, i, x, s, tall;
    g.clearRect(0, 0, w, h);
    for (i = 0; i < n; i++) {
      s = i / n * d.dur; tall = Math.max(.04, d.shape[i] / 100) * h * .84;
      g.fillStyle = hue(m && s >= m.from ? "#4d1d25" : s <= pos ? "#ff7a4d" : "#9c5a5f");
      g.fillRect(Math.round(i / n * w), h - tall, Math.max(1, Math.floor(w / n * .7)), tall);
    }
    g.fillStyle = hue("#d3aba6");
    for (i = 1; i < d.parts.length; i++) if (d.parts[i][2] !== d.parts[i - 1][2]) g.fillRect(Math.round(d.parts[i][0] / d.dur * w), 0, 2, h * .12);
    if (m) { x = Math.round(m.from / d.dur * w); g.fillStyle = hue("#ff9a77"); g.fillRect(x, 0, Math.max(2, h * .05), h); }
    g.fillStyle = hue("#fff0ea"); g.fillRect(Math.round(pos / d.dur * w) - 2, 0, 4, h);
  }

  // ---- the jokes, only in the picture: the sound and the mix never know. Every TV works them out from the DJ's plan and
  // finds the same one. "You're the DJ now": 12 s before a drop, at most every 10 minutes. The fake crash: 8 s, every 30
  var joke = null, near = null, chosen = "", box = $("joke"), said = $("joke-t"), LAST = "tvJokes", told = { dj: 0, crash: 0 };
  try { told = JSON.parse(localStorage.getItem(LAST)) || told; } catch (e) { /* private mode */ }
  function hash(text) {
    var h = 7, i;
    for (i = 0; i < text.length; i++) h = (h * 31 + text.charCodeAt(i)) % 1000000007;
    for (i = 0; i < 3; i++) h = (h * 48271 + 11) % 2147483647;
    return h;
  }
  var shake = null;  // {id, at, n, here}: the phones are asked to shake before this drop; then it gets no other joke
  var heat = 0, seen = 0, jolt = 0, felt_at = 0, leaving = 0;  // heat: how hard the phones shake now, 0 to 1 and a bit
  function felt(x) {
    shake = x || null;
    if (!shake || !joke || joke.id !== shake.id || typeof shake.hits !== "number") return;
    heat = Math.min(1.3, heat + Math.max(0, shake.hits - seen) / (5 * Math.max(1, shake.here)));
    seen = shake.hits;
  }
  function gone() {
    clearTimeout(leaving); leaving = heat = jolt = 0;
    box.hidden = true; box.className = "";
    $("jk").textContent = $("jk-top").textContent = $("jk-low").textContent = ""; $("jk").style.transform = $("fill").style.transform = "";
    $("jk").appendChild(said = el("p")); said.id = "joke-t";
  }
  function wipe() {
    joke = near = null;
    if (box.hidden || leaving) return;
    cover("joke", false);
    if (calm || $("party").hidden) return gone();
    box.className += " bye"; leaving = setTimeout(gone, 480);
  }
  function tell(text, cls, top, low) {  // as large as fits: a name is never cut
    var w = innerWidth, h = innerHeight, size = cls ? Math.min(w * .3, h * (top ? .5 : .6)) : Math.min(w * .115, h * .2), old = said, i;
    if (leaving) gone();
    if (box.hidden) { gone(); old = said; box.className = joke.kind; box.hidden = false; rays(); cover("joke", true, box, joke.kind === "crash"); }
    else if (said.textContent === text) { write($("jk-top"), top || ""); write($("jk-low"), low || ""); return; }
    write($("jk-top"), top || ""); write($("jk-low"), low || "");
    $("jk-top").style.fontSize = Math.round(Math.min(w * .1, h * .15)) + "px"; $("jk-low").style.fontSize = Math.round(Math.min(w * .05, h * .07)) + "px";
    old.removeAttribute("id"); old.className = "out";  // the old words fly out while the new ones land
    setTimeout(function () { if (old.parentNode) old.parentNode.removeChild(old); }, 280);
    said = el("p", text, cls || ""); said.id = "joke-t"; said.style.wordWrap = "normal"; $("jk").appendChild(said);
    for (i = 0; i < 14; i++) {
      said.style.fontSize = Math.round(size) + "px";
      if (said.scrollWidth <= said.clientWidth + 1 && said.offsetHeight <= h * .86) break;
      size *= .88;
    }
    said.style.wordWrap = "";
  }
  function look(cls) { cls = joke.kind + (cls ? " " + cls : ""); if (box.className !== cls) box.className = cls; }
  function react(left, base) {  // the number shakes as hard as the phones do; after the drop the word jumps with the bass
    var t = time(), dt = Math.min(.1, t - felt_at), level, a, w = innerWidth, size;
    felt_at = t; heat *= Math.exp(-dt / .9); jolt *= Math.exp(-dt * 3.2);
    if (calm) return;
    level = left > 0 ? Math.pow(Math.min(1, Math.max(heat, base)), .6) : 0; a = level + jolt;
    size = 1 + .28 * level + (left > 0 ? 0 : (high[0] + high[1] + high[2]) / 3 * (left > -2.4 ? .16 : .05));
    if (left > 0 && left < .4) size *= left / .4;  // sucked in, right before the drop
    $("jk").style.transform = "translate(" + (a * w * .02 * (Math.sin(t * 47) + .5 * Math.sin(t * 83))).toFixed(1) + "px," + (a * w * .013 * Math.sin(t * 59)).toFixed(1) + "px) rotate(" + (a * 6 * Math.sin(t * 37)).toFixed(2) + "deg) scale(" + size.toFixed(3) + ")";
    $("fill").style.transform = "scaleY(" + level.toFixed(3) + ")";
    return level;
  }
  function rays() {  // drawn when the big screen appears, with as many pixels as it shows, so the drop has only to turn them
    var c = $("rays"), side = Math.ceil(Math.sqrt(innerWidth * innerWidth + innerHeight * innerHeight)) + 4, px = Math.min(3200, Math.round(side * Math.min(2, window.devicePixelRatio || 1))), g = c.getContext("2d"), i;
    if (c.width !== px) c.width = c.height = px;
    c.style.width = c.style.height = side + "px"; c.style.margin = -side / 2 + "px 0 0 " + -side / 2 + "px";
    g.clearRect(0, 0, px, px); g.fillStyle = hue("#ff9a77");
    for (i = 0; i < 12; i++) { g.beginPath(); g.moveTo(px / 2, px / 2); g.arc(px / 2, px / 2, px / 2, i * Math.PI / 6, (i + .5) * Math.PI / 6); g.fill(); }
  }
  function boom(power) {  // the drop: a flash, rings, turning rays, and confetti in three waves
    var i, mine = joke;
    joke.done = true; look("boom"); jolt = 1.6; burst(power);
    if (power > .2) for (i = 1; i < 3; i++) setTimeout(function () { if (joke === mine) burst(.35 * power); }, i * 750);
  }
  // a guest who is called has some time to do something on the phone. The guests' page server keeps the time and knows who did (calls() in requests/server.py)
  var wanted = "", called = null, judged = 0;
  function task(who) { return called && called.name === who && called.state === "wait" ? "Add a song, or throw something at this screen. You have " + called.left + " seconds." : ""; }
  function verdict() {  // the end of a call: true while it is on the screen
    if (joke && joke.kind === "call") {
      if (time() > joke.until) { wipe(); return true; }
      tell(joke.text); look(joke.state);
      return true;
    }
    if (joke || !called || called.state === "wait" || called.id === judged) return false;
    judged = called.id; joke = { kind: "call", who: called.name, state: called.state, text: called.say, until: time() + 6 };
    if (called.state === "won") burst(.8);
    return true;
  }
  function act(left) {  // the shake and "you're the DJ now": what shows this long before the drop, and after it
    var pos = joke.n, here = Math.max(pos, shake ? shake.here : 0), mine = joke.kind === "shake", level = react(left, mine && here ? .3 * pos / here : 0) || 0;
    if (left > 0 && left < .4) look("hold");
    if (left > 3 && !mine) tell(joke.who + ", you're the DJ. Do something.", "", "", task(joke.who));
    else if (left > 0) tell(String(Math.min(8, Math.ceil(left))), "num", !mine ? "" : left > 3 ? "Shake your phone!" : level > .6 ? "Don't stop!" : "Harder!", !mine ? "" : pos ? pos + " of " + here + " are at it" : "Or tap it like mad");
    else {
      if (box.hidden) return wipe();
      if (!joke.done) boom(!mine ? .5 : pos ? Math.min(1, .25 + .75 * pos / Math.max(3, here)) : 0);
      if (left > -2.4) tell("DROP", "big");
      else if (left > -6) tell(!mine ? called && called.name === joke.who && called.id !== judged ? called.state === "wait" ? joke.who + ", the party is waiting. Check your phone." : "Wait for it\u2026" : "You did nothing. It was perfect." : pos ? pos === 1 ? "One phone did all that." : pos + " phones did that." : "Nobody shook. The DJ would be hurt.");
      else wipe();
    }
  }
  function drop(d, pos) {  // the next part that becomes a drop: [where it starts, the part before it]
    for (var i = 1; i < d.parts.length; i++) if (d.parts[i][2] === "drop" && d.parts[i - 1][2] !== "drop" && d.parts[i][0] > pos) return [d.parts[i][0], d.parts[i - 1][2]];
    return null;
  }
  function pick(d, next, at) {  // which joke this drop gets. at: its mix time, the clock that all TVs share
    var seed = "|" + d.title + "|" + next[0] + "|" + Math.floor(at / 600), now = Date.now(), names = last.names || [], who = "", best = -1, i, h, dj, crash;
    dj = names.length > 0 && Math.abs(now - told.dj) > 6e5;
    crash = (next[1] === "breakdown" || next[1] === "break" || next[1] === "build") && Math.abs(now - told.crash) > 18e5;
    if (!dj && !crash) return null;
    if (dj && crash) { dj = hash("joke" + seed) % 2 === 0; }
    for (i = 0; i < names.length; i++) { h = hash(names[i] + seed); if (h > best) { best = h; who = names[i]; } }
    told[dj ? "dj" : "crash"] = now;
    try { localStorage.setItem(LAST, JSON.stringify(told)); } catch (e) { /* private mode */ }
    return { kind: dj ? "dj" : "crash", who: who, song: d.title, drop: next[0], at: at };
  }
  function jokes(t) {
    var m = plan && plan.mix, d, v, pos, speed, next, left, key;
    if (!$("year").hidden) return wipe();
    if (joke && joke.kind === "call") return verdict();
    if (t === null || !plan || !last || !last.jokes || !last.now || m && t > m.start - 8 && t < m.end) return wipe();
    d = m && t >= m.end && plan.b.s ? plan.b : plan.a;
    if (!d.s || !d.parts) return wipe();
    v = at(d, t); pos = v[0] / 100; speed = v[1] / 10 * d.bar / 240;
    if (!(speed > .4 && speed < 2.5)) speed = 1;
    if (joke) {
      left = (joke.drop - pos) / speed;
      if (d.title !== joke.song || Math.abs(joke.at - t - left) > .7) return wipe();  // a skip, a jump, or no news from the DJ
      if (joke.kind === "crash") {
        if (left <= 0) return wipe();
        if (left <= 8) tell(left > 4 ? "DJ not found. Searching\u2026" : "Still searching\u2026");
      }
      else {
        if (shake && shake.id === joke.id) joke.n = shake.n;
        act(left);
      }
      return;
    }
    if (!(shake && shake.at > t && shake.at - t < 16) && verdict()) return;
    if (near) {
      if (d.title === near[0] && pos >= near[1] && pos < near[1] + .5) glitch(true);
      if (d.title !== near[0] || pos >= near[1]) near = null;
    }
    next = drop(d, pos);
    if (!next || m && t < m.start && next[0] >= m.from) return;
    left = (next[0] - pos) / speed;
    if (left < 1) near = [d.title, next[0]];
    key = d.title + "|" + next[0];
    if (shake && key !== chosen && Math.abs(t + left - shake.at) < 1.5) {
      if (left <= 8.6 && left > 2) { chosen = key; heat = seen = 0; joke = { kind: "shake", id: shake.id, n: 0, song: d.title, drop: next[0], at: t + left }; }
      return;
    }
    if (left > 12 || key === chosen || m && t < m.start && t + left + 6 > m.start - 8) return;
    chosen = key;
    joke = called && called.state === "wait" ? null : pick(d, next, t + left);
    if (joke && left < (joke.kind === "dj" ? 9 : 7)) joke = null;  // this TV came too late for it
    if (joke && joke.kind === "dj") wanted = joke.who;
  }

  // ---- the energy of the song that plays, 0 to 1: how loud it is, how fast, and which part. The title glitches and the edges
  // of the screen light up on its beats: never in a calm song, once or twice a bar in a wild drop
  var energy = 0, glow = 0, beaten = null, beatAt = 0, parted = "", glitched = 0, struck = -9, edge = document.body.insertBefore(el("div"), box),
    PUSH = { drop: 1, full: .85, build: .8, body: .65, outro: .4, breakdown: .3, "break": .3, intro: .3 };
  edge.id = "edge";
  function part01(x) { return Math.max(0, Math.min(1, x)); }
  function pulse(t, dt) {
    var goal = 0, m, d = null, v, pos, i, sum = 0, part = "", b = null, now = time(), dim = quiet();
    if (t !== null && last && last.now) {
      m = plan.mix; d = m && plan.b.s && t >= (m.swap > m.start ? m.swap : m.end) ? plan.b : plan.a;
      if (!d.s || !d.parts) d = null;
    }
    if (d) {
      v = at(d, t); pos = v[0] / 100;
      for (i = 0; i < BANDS; i++) sum += high[i] / BANDS;
      for (i = 0; i < d.parts.length; i++) if (d.parts[i][0] <= pos + .05) part = d.parts[i][2];
      if (sum > .02) goal = (PUSH[part] || .6) * (.25 + .4 * part01((sum - .15) / .4) + .35 * part01(((d.clear ? v[1] / 10 : 110) - 90) / 50));
      if (part === "drop" && parted !== d.title + "|drop" && parted.indexOf(d.title + "|") === 0) glitch(true);
      parted = d.title + "|" + part;
      if (d.clear && d.bar) b = Math.floor((pos - d.first) / d.bar * 4);
    }
    energy += (goal - energy) * (1 - Math.exp(-dt / .7));
    glow = dim ? 0 : glow * Math.exp(-dt * 5);
    if (b !== null && beaten !== null && b !== beaten && now - beatAt > .34 && !dim) {  // never more than three a second
      beatAt = now;
      if (energy > .35) glow = Math.min(.85, (energy - .3) * 1.2) * (b % 4 ? .6 : 1);
      if (energy > .25 && Math.random() < .42 * Math.pow((energy - .25) / .65, 2)) glitch(false);
    }
    beaten = b;
    if (glow < .01) glow = 0;
    v = glow.toFixed(2);
    if (edge.style.opacity !== v) edge.style.opacity = v;
  }
  function glitch(hard) {  // hard: a drop starts
    var t = time(), e = $("desk").hidden ? $("title") : $("mx-name"), wild = hard || energy > .7 && Math.random() < .6, all, some = [], i;
    if (quiet() || $("now").className || t - (hard ? struck : glitched) < (hard ? 1.5 : .5)) return;
    all = document.querySelectorAll("#artist, #lead, #party h2, #next b, .deck .t");
    for (i = 0; i < all.length; i++) if (all[i].offsetWidth && all[i].textContent) some.push(all[i]);
    if (hard) { struck = t; for (i = playing.length - 1; i >= 0; i--) if (playing[i][0] === e) rest(playing[i]); }
    glitched = t;
    i = some[Math.floor(Math.random() * some.length)];
    if (hard) kick(i, "g2", 420); else if (i && Math.random() < .4) e = i;
    kick(e, (wild ? "w" : "g") + (hard ? 1 : 1 + Math.floor(Math.random() * 4)), 420);
  }

  // ---- what the guests throw at this screen, and the burst when they shook their phones: on a canvas over everything.
  // A short question every 1.5 s, only while guests are here. Without news of its own the full one brings the shaking too
  var THINGS = { pizza: "\uD83C\uDF55", dance: "\uD83D\uDC83", chicken: "\uD83D\uDC14", tomato: "\uD83C\uDF45", shoe: "\uD83D\uDC5F", party: "\uD83C\uDF89" },
    fx = $("fx"), flying = [], bits = [], since = -1, asking = false, flown = 0, COLORS = ["#ff7a4d", "#fff0ea", "#ff9a77", "#ffc2ab", "#c43a14"];
  function quick() {
    var r, body = { lite: 1 };
    if (asking || document.hidden || !last || !last.busy || $("party").hidden) return;
    if (since >= 0) body.since = since;
    if (wanted) body.call = wanted;
    wanted = "";
    asking = true;
    r = new XMLHttpRequest();
    r.open("POST", "/api/tv");
    r.setRequestHeader("Content-Type", "application/json");
    r.timeout = 6000;
    r.onload = function () {
      var s = null, i;
      asking = false;
      try { s = JSON.parse(r.responseText); } catch (e) { /* not the DJ */ }
      if (r.status !== 200 || !s || !s.ok || $("party").hidden) return;
      since = s.n; felt(s.shake); called = s.call || null;
      for (i = 0; i < s.throws.length; i++) fling(s.throws[i], i * 1.3 / s.throws.length);
    };
    r.onerror = r.ontimeout = function () { asking = false; };
    r.send(JSON.stringify(body));
  }
  function start() { if (fx.hidden) { fx.hidden = false; flown = time(); requestAnimationFrame(fly); } }
  function fling(x, wait) {  // it lands anywhere but on the QR code
    var w = innerWidth, h = innerHeight, q = $("card").getBoundingClientRect(), px = Math.min(w, h) * .16, side = px * Math.max(1, .1 + .06 * (x.name || "").length), i, a, b;
    if (!THINGS[x.what] || flying.length >= 30) return;
    for (i = 0; i < 12; i++) {
      a = w * (.1 + .8 * Math.random()); b = h * (.15 + .6 * Math.random());
      if (a < q.left - side || a > q.right + side || b < q.top - px || b > q.bottom + px) break;
    }
    flying.push({ e: THINGS[x.what], name: x.name || "", at: time() + wait, x0: w * Math.random(), x: a, y: b, turn: (Math.random() - .5) * 9, px: px });
    start();
  }
  function burst(power) {  // power: 0 (nobody shook) to 1 (everybody)
    var n = Math.round(14 + 300 * power), w = innerWidth, h = innerHeight, i, side, up;
    for (i = 0; i < n; i++) {
      side = i % 3; up = (.5 + .5 * Math.random()) * h * (.7 + .9 * power);
      bits.push({ x: side === 0 ? 0 : side === 1 ? w : w / 2, y: h, vx: (side === 0 ? 1 : side === 1 ? -1 : (Math.random() - .5) * 2) * w * (.1 + .45 * Math.random()), vy: -up * 1.3,
        s: Math.min(w, h) * (.01 + .016 * Math.random()), r: Math.random() * 6, vr: (Math.random() - .5) * 14, c: COLORS[i % COLORS.length], left: 3 + 2 * Math.random() });
    }
    start();
  }
  function fly() {
    var g = fx.getContext("2d"), w = innerWidth, h = innerHeight, t = time(), dt = Math.min(.05, t - flown), i, f, p, k, x, y, half;
    flown = t;
    if (fx.width !== w || fx.height !== h) { fx.width = w; fx.height = h; }
    g.clearRect(0, 0, w, h);
    for (i = bits.length - 1; i >= 0; i--) {
      f = bits[i]; f.vy += h * 1.1 * dt; f.vx *= 1 - .6 * dt; f.x += f.vx * dt; f.y += f.vy * dt; f.r += f.vr * dt; f.left -= dt;
      if (f.left < 0 || f.y > h + 40 && f.vy > 0) { bits.splice(i, 1); continue; }
      g.save(); g.translate(f.x, f.y); g.rotate(f.r); g.fillStyle = hue(f.c); g.fillRect(-f.s, -f.s / 2, f.s * 2, f.s); g.restore();
    }
    g.textAlign = "center"; g.textBaseline = "middle";
    for (i = flying.length - 1; i >= 0; i--) {
      f = flying[i]; p = t - f.at;
      if (p < 0) continue;
      if (p > 3.6) { flying.splice(i, 1); continue; }
      if (p < .8) { k = p / .8; x = f.x0 + (f.x - f.x0) * k; y = h * 1.1 + (f.y - h * 1.1) * k - Math.sin(Math.PI * k) * h * .2; k = 2 - k; }  // on its way, smaller and smaller
      else { x = f.x; k = 1 + .35 * Math.exp(-(p - .8) * 9) * Math.cos((p - .8) * 26); y = f.y + (p > 2.7 ? Math.pow(p - 2.7, 2) * h * 1.4 : 0); }  // it hits the glass, sticks and slides off
      g.save(); g.translate(x, y); g.save();
      g.rotate(p < .8 ? f.turn * (.8 - p) : 0); g.scale(k, k);
      g.font = Math.round(f.px) + "px sans-serif"; g.fillStyle = hue("#fff0ea"); g.fillText(f.e, 0, 0); g.restore();
      if (f.name && p > .8 && p < 2.7) {
        g.font = "600 " + Math.round(f.px * .24) + "px Barlow, sans-serif"; half = g.measureText(f.name).width / 2 + f.px * .1;
        k = Math.max(half - x + 4, Math.min(0, w - half - x - 4));
        g.fillStyle = hue("#22090d"); g.fillRect(k - half, f.px * .62, half * 2, f.px * .36);
        g.fillStyle = hue("#fff0ea"); g.fillText(f.name, k, f.px * .81);
      }
      g.restore();
    }
    if (flying.length || bits.length) requestAnimationFrame(fly); else fx.hidden = true;
  }

  // ---- the New Year countdown: the last minute, then confetti. The DJ sends the seconds left; this screen's own clock isn't used
  var year = null, yearT = 0, popped = 0, yearBye = 0;
  function count12(y, half) {
    year = y ? { at: half + y["in"], n: y.year } : null;
    if (year && !yearT) { popped = 0; yearT = setInterval(midnight, 100); }
  }
  function midnight() {
    var left = year ? year.at - time() : -99, soon = left <= 300 && left > 290, on = (soon || left <= 60) && left > -12, h = innerHeight, w = innerWidth, y = $("year"), n;
    if (on && (y.hidden || yearBye)) { clearTimeout(yearBye); yearBye = 0; y.hidden = false; y.className = ""; cover("year", true, y); }
    if (!on && !y.hidden && !yearBye) { cover("year", false); y.className += " bye"; yearBye = setTimeout(function () { yearBye = 0; y.hidden = true; }, 480); }
    if (!on) { if (left <= -12) { clearInterval(yearT); yearT = 0; } return; }
    y.className = left > 0 ? "" : "new";
    write($("yr-top"), soon ? "5 minutes to go" : left > 0 ? year.n + " starts in" : "Happy New Year!");
    n = String(left > 0 && !soon ? Math.ceil(left) : year.n);
    if ($("yr-n").textContent !== n) { write($("yr-n"), n); if (left <= 10) $("yr-n").className = $("yr-n").className === "pop" ? "pop2" : "pop"; }  // the last ten land hard
    write($("yr-low"), soon ? "Grab a drink and get everyone here." : "");
    $("yr-top").style.fontSize = Math.round(Math.min(w * .1, h * .17)) + "px";
    $("yr-n").style.fontSize = Math.round(Math.min(w * .36, h * .55)) + "px";
    $("yr-low").style.fontSize = Math.round(h * .05) + "px";
    if (left > 0) popped = 0;
    else if (popped < 6 && -left >= popped * 1.5) burst(popped++ ? .6 : 1);
  }

  // ---- the 3D view: a sphere for each song that plays. orb.js loads when it is chosen; a slow TV goes back to the bars
  var orb = null, spot = null, pale = 0, slow = 0, shown = 0, notes = [], held = {}, noted = 0, VIEW = "tvView";
  function choose(on, keep) {
    if (on && !window.Orb) {
      var j = document.createElement("script"); j.src = "/orb.js"; j.onload = function () { choose(true, keep); }; document.body.appendChild(j);
      return;
    }
    if (on && !orb) { try { orb = window.Orb($("orb")); } catch (e) { orb = null; } } else if (!on) orb = null;
    $("orb").hidden = !orb || $("party").hidden; shown = slow = 0;
    write($("view"), orb ? "Bars view" : "3D view");
    if (keep) try { localStorage.setItem(VIEW, orb ? "3d" : "bars"); } catch (e) { /* private mode */ }
    size();
  }
  function place() {  // the sphere goes in the room between the two columns
    if (!orb) return;
    var c = $("orb"), box = c.getBoundingClientRect(), k = Math.min(1, (TV ? 1280 : 1600) / Math.max(1, box.width)), px = parseFloat(root.style.fontSize),
      a = $("left").getBoundingClientRect(), b = $("right").getBoundingClientRect(), thin = lap && innerWidth < 900, w = Math.round(box.width * k), h = Math.round(box.height * k), wide, high;
    if (c.width !== w || c.height !== h) { c.width = w; c.height = h; }
    wide = thin ? box.width : b.left - a.right; high = thin ? 3.5 * px : box.height - (lap ? 1.7 : 2.3) * px;
    spot = [(thin ? box.width / 2 : (a.right + b.left) / 2 - box.left) * k, (thin ? 2.45 * px : box.height * .5 - (lap ? .1 : .15) * px) * k, Math.min(wide, high) / 2 / 1.88 * k];
  }
  function round(t, dt, mixed) {
    var m = plan && plan.mix, a = null, b = null, balls = [], CORAL = tone("#ff6b40"), LIGHT = tone("#ffe0cc"), full = [0, 0, 100, 100, 100, 100], pa = 1, pb = 0;
    if (mixed !== null) {
      if (m && plan.b.s && mixed < m.end) { a = at(plan.a, mixed); b = at(plan.b, mixed); }
      if (b) { pa = (a[2] * 2 + a[3] + a[4] + a[5]) / 500; pb = (b[2] * 2 + b[3] + b[4] + b[5]) / 500; pale = 1; }
      else pale *= Math.exp(-dt / 1.2);  // after the mix the new song takes the colour of the one that plays
    }
    function ball(v, size, alpha, col, seed) { return { size: size, a: alpha, col: col, low: v[3] / 100, mid: v[4] / 100, high: v[5] / 100, seed: seed }; }
    if (b) { balls.push(ball(a, 1 + .34 * pb, Math.pow(pa, 1.4), CORAL, 0)); balls.push(ball(b, .28 + .72 * pb, Math.min(1, pb * 2.5), LIGHT, 3)); }
    else { balls.push(ball(full, 1, mixed === null ? .5 : 1, CORAL.map(function (x, i) { return x + (LIGHT[i] - x) * pale; }), 0)); }
    if (spot) orb.draw(t, dt, high, spot[0], spot[1], spot[2], balls);
    if (mixed !== null) follow(mixed, a, b, m);
    if (orb.lost()) return choose(false);
    shown += dt; slow += dt > .045 ? dt : 0;  // under 22 pictures a second for most of 5 seconds: too much for this screen
    if (shown > 5) { if (slow > 3 && !document.hidden && !window.keep3d) choose(false); shown = slow = 0; }
  }
  function note(id, value, text) { if (held[id] === value) return; if (held[id] !== undefined && text) notes.push(text); held[id] = value; }
  function follow(t, a, b, m) {  // what the DJ just did, read from the same levels that move the bars
    var d, i, pos, lead, to, turned = [], part = null, n = notes.length, box = $("log");
    if (t < noted - 1 || t > noted + 15) { notes = []; held = {}; n = -1; }
    noted = t;
    d = m && t >= m.end && plan.b.s ? plan.b : plan.a; pos = at(d, t)[0] / 100;
    for (i = 0; i < d.parts.length; i++) if (d.parts[i][0] <= pos + .05) part = d.parts[i][2];
    note("mix", !!b && t > m.start, b ? m.name + " starts" : "The mix is done");
    for (i = 0; i < 3; i++) if (b) {
      lead = b[3 + i] > a[3 + i];
      if (held["eq" + i] !== undefined && held["eq" + i] !== lead) turned.push(ROWS[i]);
      held["eq" + i] = lead; to = lead ? "B" : "A";
    }
    if (turned.length === 3) notes.push("Cut to " + to);
    else if (turned.length) notes.push(turned.length > 1 ? turned[0] + " and " + turned[1].toLowerCase() + " go to " + to : turned[0] + (turned[0] === "Bass" ? " goes to " : " go to ") + to);
    if (!b) note("part", d.title + part, d.title === held.title ? (PART[part] || part) : "");
    held.title = d.title;
    if (n === notes.length) return;
    notes = notes.slice(-3); box.textContent = "";
    for (i = 0; i < notes.length; i++) box.appendChild(el("p", notes[i]));
  }
  $("view").addEventListener("click", function () { choose(!orb, true); });
  (function () {  // with a mouse or a finger the sphere can be thrown round
    var from = null, c = $("orb");
    c.addEventListener("pointerdown", function (e) { from = [e.clientX, e.clientY]; if (c.setPointerCapture) c.setPointerCapture(e.pointerId); });
    c.addEventListener("pointermove", function (e) { if (from && orb) { orb.push((e.clientX - from[0]) * .4, (e.clientY - from[1]) * .4); from = [e.clientX, e.clientY]; } });
    c.addEventListener("pointerup", function () { from = null; }); c.addEventListener("pointercancel", function () { from = null; });
  })();

  // ---- the sound: this screen plays the DJ's stream itself. Browsers want a press first, so it never starts alone.
  // It only joins a set that runs: the DJ page starts one
  var audio = $("audio"), want = false, sid = "", anchor = null, base = null, heardAt = 0, late = 0, learned = false, turns = 0, again = 0, retry = 0, tries = 0, stuck = 0, parked = false;  // parked: it played, and waits for the next set
  var LEAD = "tvLead", lead = .5;  // seconds from asking to sound on this device, remembered for the next start
  try { lead = Math.min(3, Math.max(0, parseFloat(localStorage.getItem(LEAD)))) || .5; } catch (e) { /* private mode */ }
  function button(text, icon, go) { $("play-t").textContent = text; $("play-d").setAttribute("d", icon); $("play").className = go ? "go" : ""; }
  function idle() { button("Play here", "M4 1.500v17L18 10z", true); }
  function connect() {
    var p;
    clearTimeout(retry); clearTimeout(stuck); retry = 0;
    sid = Math.random().toString(36).slice(2, 12) + Date.now().toString(36);
    anchor = base = null; heardAt = late = 0; learned = false;
    button("Connecting", "M3 3h14v14H3z");
    audio.src = "/tv/sound?sid=" + sid + "&lead=" + lead.toFixed(2);
    p = audio.play();
    if (p && p.catch) p.catch(function (e) { if (e && e.name === "NotAllowedError") stop(); });
    stuck = setTimeout(lost, 25000);
  }
  function play() { want = true; hush = parked = false; tries = 0; connect(); if (last) fill(last); }
  function stop() {
    if (!want) return;
    want = parked = false; clearTimeout(retry); clearTimeout(stuck); retry = 0;
    anchor = base = null; late = 0;
    audio.pause(); audio.removeAttribute("src"); audio.load();
    idle();
  }
  function main() { return $("play").hidden ? $("tune") : $("play"); }  // the button that OK presses
  function joins(set) {
    if (want && !set && retry) { parked = true; clearTimeout(retry); retry = 0; heardAt = 0; idle(); }
    else if (parked && set) { parked = false; tries = 0; connect(); }
    var hide = !set && (!want || parked), b = document.activeElement, free = !b || b === document.body || b === $("play") || b === $("tune");
    if ($("play").hidden === hide) return;
    $("play").hidden = hide;
    if (free && (TV || isFull())) setTimeout(function () { main().focus(); }, 0);
  }
  function lost() {  // the stream broke: try again, less often each time
    if (!want) return;
    clearTimeout(retry); clearTimeout(stuck);
    button("Connecting", "M3 3h14v14H3z");
    anchor = base = null; late = 0;
    retry = setTimeout(connect, Math.min(10, 1.5 * Math.pow(1.6, tries++)) * 1000);
  }
  audio.addEventListener("loadedmetadata", function () { if (base === null) base = audio.currentTime; });
  audio.addEventListener("playing", function () {
    if (!want) return;
    clearTimeout(stuck); tries = 0; heardAt = heardAt || time(); tunes("");
    if (base === null) base = audio.currentTime;
    button("Stop", "M3 3h14v14H3z");
    clearTimeout(again); setTimeout(ask, 300);  // where in the mix does this stream start?
  });
  audio.addEventListener("waiting", function () { if (want && heardAt) { clearTimeout(stuck); stuck = setTimeout(lost, 12000); } });
  audio.addEventListener("error", function () { if (want && audio.getAttribute("src")) lost(); });
  audio.addEventListener("ended", lost);
  audio.addEventListener("pause", function () { if (want && heardAt && !audio.ended && !audio.error) setTimeout(function () { if (want && audio.paused && !audio.ended && !audio.error) { hush = true; stop(); } }, 300); });  // paused from outside: a media key, or the TV itself
  function heard() {  // the mix time this device plays now, null when it can't be measured
    if (!want || anchor === null || base === null || audio.paused || audio.readyState < 2 || time() - heardAt < 3) return null;
    var t = anchor + audio.currentTime - base, off = t - (time() - clock);
    if (!levels || Math.abs(off) > 30) return null;  // this player's clock doesn't describe the stream
    late += (off - late) * (Math.abs(off - late) > .5 ? 1 : .05);
    if (!learned && time() - heardAt > 8) {
      learned = true; lead = Math.min(3, Math.max(0, lead - late));
      try { localStorage.setItem(LEAD, lead.toFixed(2)); } catch (e) { /* private mode */ }
    }
    return t;
  }
  $("play").addEventListener("click", function () { if (want) { hush = true; stop(); } else play(); awake(); });

  // ---- the intro music: over and over while nothing plays. Only a screen that was allowed is told its name
  var intro = $("intro"), tune = "", on = false, hush = false, fading = 0, later = 0, blocked = false;  // hush: somebody stopped the sound on this screen. blocked: the browser wants a press first
  function press() { return blocked && tune && !hush ? TV ? "Press OK on the remote for some music." : "Click anywhere for some music." : ""; }
  function label() {
    var text = press();
    if (last && !last.now && !last.set && $("artist").textContent !== text) { put("artist", text); fit(); }
    $("tune").className = text ? "go" : "";
    $("tune").textContent = on ? "Stop intro" : "Play intro"; $("tune").hidden = !on && !tune;
    if (!$("tune").hidden && $("play").hidden && document.activeElement === document.body && (TV || isFull())) $("tune").focus();
  }
  function tunes(name) {
    if (!name && want && !parked && !heardAt) return;  // Play was pressed: until the DJ's stream sounds
    tune = want && heardAt || time() < later ? "" : name;
    if (tune && !hush) begin(); else soften();
    label();
  }
  function begin() {  // a browser that wants a click first says no: the next answer tries again
    var src = "/tv/sound?intro=" + tune, p;
    clearInterval(fading); fading = 0; intro.volume = .8;
    if (on && intro.getAttribute("src") === src) return;
    if (intro.getAttribute("src") !== src) intro.src = src;
    on = true;
    p = intro.play();
    if (p && p.catch) p.then(function () { blocked = false; label(); }, function (e) { if (e && e.name === "NotAllowedError") { on = false; blocked = true; label(); } });
  }
  function soften(now) {  // out in 2 s, or at once
    var n = now ? 0 : 20;
    function less() { if (n > 0) { intro.volume = .04 * --n; return; } clearInterval(fading); fading = 0; intro.pause(); }
    if (on || now && fading) { on = false; clearInterval(fading); fading = setInterval(less, 100); less(); }
    label();
  }
  intro.addEventListener("pause", function () { if (on && !intro.error) { on = false; hush = true; label(); } });  // paused from outside
  intro.addEventListener("error", function () { if (intro.getAttribute("src")) { on = false; tune = ""; later = time() + 30; intro.removeAttribute("src"); label(); } });
  document.addEventListener("click", function (e) { if (blocked && tune && !on && !hush && e.target !== $("tune")) begin(); });
  $("tune").addEventListener("click", function () { hush = on; if (on) soften(); else begin(); label(); awake(); });

  // ---- full screen needs a key or a click; the screen stays awake where the browser can do that
  var FULL = root.requestFullscreen || root.webkitRequestFullscreen, still = 0;
  function full() {
    var p;
    if (real()) { p = document.exitFullscreen || document.webkitExitFullscreen; p = p && p.call(document); }
    else if (FULL) p = FULL.call(root);
    if (p && p.catch) p.catch(function () { /* the browser said no */ });
    awake();
  }
  function awake() { if (navigator.wakeLock && !document.hidden) navigator.wakeLock.request("screen").catch(function () { /* not allowed */ }); }
  $("full").hidden = !FULL;
  $("full").addEventListener("click", full);
  $("msg").addEventListener("click", function () { if (!real()) full(); });
  addEventListener("keydown", function (e) {
    var k = e.keyCode, party = !$("party").hidden, b = document.activeElement;
    if (!party) { if (k === 13 && !real()) full(); return; }
    if (k === 37 || k === 39) {
      k = [$("play"), $("tune"), $("view"), $("full")].filter(function (x) { return !x.hidden; }).concat(k);
      b = k.pop() === 37 ? k.indexOf(b) - 1 : k.indexOf(b) + 1;
      k[Math.max(0, Math.min(k.length - 1, b))].focus(); e.preventDefault();
    }
    else if (k === 13 && b !== $("play") && b !== $("tune") && b !== $("full") && b !== $("view")) { b = main(); b.focus(); if (TV && !b.hidden && (b === $("play") || !on)) b.click(); e.preventDefault(); }
    else if (k === 415 || k === 179 || k === 10252 || k === 413 || k === 19) {  // the remote's own play, pause and stop keys
      b = k !== 413 && k !== 19 || want ? main() : $("tune");
      party = b === $("play") ? want : on;  // does it sound now?
      if (!b.hidden && (k === 415 ? !party : party || k !== 413 && k !== 19)) b.click();
      e.preventDefault();
    }
  });
  function moved() { root.className = root.className.replace(/ ?idle/, ""); clearTimeout(still); still = setTimeout(function () { if (!lap) root.className += " idle"; }, 3000); }
  addEventListener("mousemove", moved);
  document.addEventListener("visibilitychange", awake);
  setInterval(function () {  // a still picture for hours can mark some screens, so it moves a few pixels
    var n = Math.floor(Date.now() / 90000) % 4;
    $("stage").style.transform = "translate(" + [0, .05, 0, -.05][n] + "rem," + [-.05, 0, .05, 0][n] + "rem)";
  }, 90000);

  addEventListener("resize", size);
  if (document.fonts && document.fonts.ready) document.fonts.ready.then(fit);
  document.addEventListener("fullscreenchange", size); document.addEventListener("webkitfullscreenchange", size);
  idle(); size(); moved(); awake(); draw(); ask();
  var beats = 0;
  setInterval(function () { if (++beats % 3 === 0 || joke && joke.kind === "shake" && !joke.done) quick(); }, 500);  // faster while phones shake
  try { if (localStorage.getItem(VIEW) === "3d") choose(true); } catch (e) { /* private mode */ }
})();
