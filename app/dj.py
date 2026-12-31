"""The DJ session: two decks, transitions planned a song ahead, rendered in real time into one MP3 stream
shared by all listeners (it keeps playing on a locked iPhone; Web Audio would not)."""
from __future__ import annotations

import asyncio
import copy
import json
import logging
import math
import os
import random
import subprocess
import threading
import time
from collections import deque

import numpy as np

from . import config, desk
from . import genres as G
from . import planner as P
from . import prefs, prelisten
from .bands import Bands
from .library import Library
from .mixer import SR, DeckDSP, Mixer, Play, Segment, has_rubberband
from .party import Party

log = logging.getLogger("dj")

LEAD_S = 6.0     # render this far ahead of the wall clock (2.1: was 3, more cushion when the PC is busy)
BURST_S = 14.0   # audio every new listener gets at once (Safari wants a few seconds before it plays; 2.1: was 8)
DELAY_S = BURST_S - LEAD_S  # listeners hear the mix this much behind the render clock
ENC_DELAY_S = 0.015  # measured: audio decoded from byte N of the MP3 stream is mix time N/bps minus ~15 ms
PLAN_MARGIN_S = 12.0
END_TAIL_S = 4.0  # after the last song, before the set stops: echoes ring out and slow players catch up
QUIET_S = 15.0    # a speaker that reconnects by itself this soon after Stop DJ starts no new set
BROKEN_S = 600.0  # a song whose file can't be read is left out this long


LISTENING_FILE = os.path.join(config.DATA_DIR, "listening")


def _listening(on: bool):
    """Heartbeat file for the stems worker: while fresh, someone is listening and it leaves CPU and GPU alone."""
    try:
        if on:
            with open(LISTENING_FILE, "w") as f:
                f.write(str(time.time()))
        elif os.path.exists(LISTENING_FILE):
            os.remove(LISTENING_FILE)
    except OSError:
        pass


def _bytes_per_s(bitrate: str) -> int:
    b = bitrate.lower().rstrip("k")
    return int(float(b) * 1000 / 8)


def _vocal_spans(a: dict) -> list[list[float]]:
    """Vocal sections in source seconds (bars with vocals >= 30 % of the time, merged)."""
    v = a.get("vocals")
    if not v:
        return []
    bl = P.bar_len(a)
    spans: list[list[float]] = []
    for j, lv in enumerate(v):
        if lv < 0.3:
            continue
        s, e = a["downbeat"] + j * bl, a["downbeat"] + (j + 1) * bl
        if spans and abs(spans[-1][1] - s) < 0.02:
            spans[-1][1] = round(e, 2)
        else:
            spans.append([round(s, 2), round(e, 2)])
    return spans


def _levels(p: Play, t: float) -> list[float]:
    """The deck's fader and each part's level at mix time t, 0..1 (parts include the fader)."""
    if not (p.out_start <= t < p.out_end):
        return [0.0] * 5
    g = max(0.0, min(1.0, p.gain.at(t)))
    rng = p.stem_out_range()
    w = max(0.0, min(1.0, p.stem_w.at(t))) if rng and rng[0] <= t < rng[1] else 0.0
    parts = [g * (w * max(0.0, min(1.0, c.at(t))) + 1 - w) for c in (p.drums_g, p.bass_g, p.other_g, p.vox)]
    return [round(x, 2) for x in [g] + parts]



_mixlog = None


def _mix_log(rec: dict):
    """One JSON line in data/logs/mixes.log (daily, a week kept): a planned mix, or an "event" (skip, prelisten)."""
    global _mixlog
    if _mixlog is None:
        from logging.handlers import TimedRotatingFileHandler
        lg = logging.getLogger("dj.mixes")
        lg.propagate = False
        lg.setLevel(logging.INFO)
        d = os.path.join(config.DATA_DIR, "logs")
        os.makedirs(d, exist_ok=True)
        h = TimedRotatingFileHandler(os.path.join(d, "mixes.log"), when="D", interval=1, backupCount=7, encoding="utf-8")
        h.setFormatter(logging.Formatter("%(message)s"))
        lg.addHandler(h)
        _mixlog = lg
    _mixlog.info(json.dumps(rec, ensure_ascii=False))


def _mix_event(event: str, **kw):
    try:
        _mix_log({"event": event, "at": time.strftime("%Y-%m-%d %H:%M:%S"), **kw})
    except Exception:  # noqa: BLE001
        log.debug("mix event failed", exc_info=True)


def _mix_record(A, Bp, info: dict):
    try:
        a, b = A.track["a"], Bp.track["a"]
        eb = round((Bp.segments[0].src_start - b["downbeat"]) / P.bar_len(b))
        rec = {"mix_id": info.get("mix_id"), "at": time.strftime("%Y-%m-%d %H:%M:%S"), "a_id": A.track["id"],
               "b_id": Bp.track["id"],
               "a": A.track.get("title"), "b": Bp.track.get("title"),
               "a_family": A.track.get("family"), "b_family": Bp.track.get("family"),
               "type": info.get("type"), "bars": info.get("bars"), "desc": info.get("desc"),
               "a_bar": info.get("a_bar"), "b_bar": eb, "a_label": P._label(a, info.get("a_bar") or 0),
               "b_label": P._label(b, eb), "secs": round(info["t_end"] - info["t_start"], 1),
               "key_a": a.get("key"), "key_b": b.get("key"), "bpm_a": a.get("bpm"), "bpm_b": b.get("bpm"),
               "ratio": info.get("ratio"), "a_stems": bool(A.track.get("stems")), "b_stems": bool(Bp.track.get("stems")),
               "h": info.get("h"), "kick_off_ms": info.get("kick_off_ms"), "kick_left_ms": info.get("kick_left_ms"),
               "sync": info.get("sync"), "key_shift": info.get("key_shift"),
               "grid_a": a.get("grid_src"), "grid_b": b.get("grid_src")}
        info["rec"] = rec
        _mix_log(rec)
    except Exception:  # noqa: BLE001
        log.debug("mix record failed", exc_info=True)

PRELISTEN = os.environ.get("PRELISTEN", "1") == "1"  # hear each planned mix off the air and plan again if it sounds wrong
KEEP_PLAN = 1.15  # how much better another chain must be before a planned song is dropped


class DJ:
    def __init__(self, lib: Library):
        self.lib = lib
        lib.imports.dj = self
        with lib.lock:
            lib.db.execute("CREATE TABLE IF NOT EXISTS skips (track_id INTEGER, kind TEXT, w REAL, at REAL)")
            lib.db.commit()
        self.lock = threading.RLock()
        self.mixer = Mixer()
        self.cur: Play | None = None
        self.nxt: Play | None = None
        self.nxt_info: dict | None = None
        self.cur_info: dict | None = None
        self.snapshot = None
        self._plan_job: dict | None = None  # the next mix being worked out in the plan thread
        self._plan_gen = 0
        self._heard: dict | None = None  # the pre-listen check of the next mix
        # the songs meant to follow the next one: (the next song's id, settings they were planned under, tracks)
        self.ahead: tuple[int, str, list[dict]] | None = None
        self._lag_logged = 0.0
        self._listen_beat = 0.0
        self.timeline: deque = deque(maxlen=12)  # (play, info) recently on air, for the UI
        self.set_tracks = 0
        self.history: list[dict] = lib.recent_plays()
        self.cut: list[int] = []    # songs the last set stopped in the middle of
        self.queue: list[int] = []  # songs the listener queued (track ids), played next in this order
        self.pinned: set[int] = set()  # queued songs put in their place by hand: not reordered by tempo
        self.mode = lib.get_setting("mode", "flow")
        self.pool_spec = {"type": "all"}  # every set starts on the whole library; a genre pick lasts for that set
        self.beat_only = lib.get_setting("beat_only", False)
        self.length = lib.get_setting("length", "medium")
        self.last_types: list[str] = []
        self._skips: dict[int, float] | None = None  # read again after each skip
        self._ids: tuple = (None, {}, None)
        self.message = ""
        # streaming
        self.broken: dict[int, float] = {}  # songs whose file can't be read -> when to try them again
        self._misses, self._next_try = 0, 0.0  # such songs in a row; no fresh pick before this
        self._instead: dict | None = None  # the song to go on with when the one on air breaks off
        self.running = False
        self.opening = False   # this set was begun with Start DJ: it warms up first
        self.closing = False   # Stop DJ was pressed: the song on air is the last one
        self._last_t: float | None = None  # mix time at which that song was over
        self.ended_at = float("-inf")  # when Stop DJ last ended a set
        self.thread: threading.Thread | None = None
        self.encoder: subprocess.Popen | None = None
        self.t0 = 0.0
        self.listeners: dict[int, tuple[asyncio.AbstractEventLoop, asyncio.Queue]] = {}
        self._lid = 0
        self.burst: deque[tuple[int, bytes]] = deque()  # (byte position in the set, chunk)
        self.burst_bytes = 0
        self.enc_bytes = 0  # MP3 bytes produced since the set started (byte N = mix time N / bps)
        self.anchors: dict[str, tuple] = {}  # stream id -> (mix time of its first byte, connection no, set)
        self.set_id = f"{random.getrandbits(32):08x}-0"  # changes when the DJ restarts or a new set starts
        self.bps = _bytes_per_s(config.MP3_BITRATE)
        self.last_listener_at = 0.0
        self.bands = Bands()
        self.party = Party(self)
        has_rubberband()

    # ------------------------------------------------------------ listeners
    def subscribe(self, loop: asyncio.AbstractEventLoop, sid: str | None = None, lead: float | None = None, start_set: bool = True,
                  begin: str | None = None):
        """None if no set runs and this listener may not start one. Only Start DJ (begin: the last set_id its page saw, so an
        old address asked for again doesn't count) and a speaker with the stream key (start_set) may."""
        with self.lock:
            pressed = begin == self.set_id
            if not self.running and not pressed and not (start_set and time.monotonic() - self.ended_at > QUIET_S):
                return None
            self._lid += 1
            q: asyncio.Queue = asyncio.Queue(maxsize=700)
            self.listeners[self._lid] = (loop, q)
            if not self.running:
                self._start(pressed)
            # A new player gets the last BURST_S seconds at once. A repeat connection of the same player (iOS opens
            # two) starts at the same byte, so both carry the same timeline.
            prev = self.anchors.get(sid) if sid else None
            chunks = list(self.burst)
            start = None
            if prev and prev[2] == self.set_id:
                at = next((k for k, (g, _) in enumerate(chunks) if g == prev[3]), None)
                if at is not None:
                    start = at
            if start is None and lead is not None and chunks and self.running:
                # Start where this player is in sync as it begins to play: what everyone hears now plus its start-up
                # time. A player that can't adjust its speed (iPhone) then needs no correction.
                want = (time.monotonic() - self.t0) - DELAY_S + min(max(lead, 0.0), 3.0) + ENC_DELAY_S
                newest_ok = max(0, len(chunks) - 1 - int(1.5 * self.bps / max(1, len(chunks[-1][1]))))
                start = next((k for k, (g, _) in enumerate(chunks) if g / self.bps >= want), newest_ok)
                start = min(start, newest_ok)
                if start > 0 and want - chunks[start - 1][0] / self.bps < chunks[start][0] / self.bps - want:
                    start -= 1  # the nearer chunk boundary
            if start is None:
                start, total = len(chunks), 0
                while start > 0 and total < BURST_S * self.bps:
                    start -= 1
                    total += len(chunks[start][1])
            burst = b"".join(c for _, c in chunks[start:])
            start_g = chunks[start][0] if start < len(chunks) else self.enc_bytes
            if sid:
                # currentTime 0 of this player is this mix time. If a browser reconnects after this history is gone,
                # the start moves; the page sees it and opens a fresh stream.
                n = (prev[1] if prev else 0) + 1
                self.anchors[sid] = (start_g / self.bps - ENC_DELAY_S, n, self.set_id, start_g)
                while len(self.anchors) > 64:
                    self.anchors.pop(next(iter(self.anchors)))
            return self._lid, q, burst

    def anchor(self, sid: str) -> tuple[float, int, str, int] | None:
        with self.lock:
            return self.anchors.get(sid) if self.running else None

    def unsubscribe(self, lid: int):
        with self.lock:
            self.listeners.pop(lid, None)
            self.last_listener_at = time.monotonic()

    def _fanout(self, data: bytes, enc=None):
        with self.lock:
            if enc is not None and enc is not self.encoder:  # the end of a set that is over
                return
            self.burst.append((self.enc_bytes, data))
            self.burst_bytes += len(data)
            self.enc_bytes += len(data)
            # keep 4 s more than a burst, so a player's second connection can start where its first did
            while self.burst_bytes - len(self.burst[0][1]) > (BURST_S + 4) * self.bps:
                self.burst_bytes -= len(self.burst.popleft()[1])
            items = list(self.listeners.items())
        for lid, (loop, q) in items:
            def put(q=q, lid=lid):
                if q.full():  # far behind: drop this listener (its player reconnects)
                    while not q.empty():
                        q.get_nowait()
                    q.put_nowait(None)
                    self.listeners.pop(lid, None)
                else:
                    q.put_nowait(data)
            try:
                loop.call_soon_threadsafe(put)
            except RuntimeError:
                self.listeners.pop(lid, None)

    # ------------------------------------------------------------ lifecycle
    def _start(self, opening: bool = False):
        log.info("set starting%s", " with a warm-up" if opening else "")
        self.opening, self.closing, self._last_t = opening, False, None
        # guests' requests first, then YouTube songs
        self.queue.sort(key=lambda i: 0 if self.party.of(i) else 1 if i in self.lib.imports.songs else 2)
        self.running = True
        self.mixer.reset()
        self.bands = Bands()
        self.cur = self.nxt = None
        self._plan_job = None
        self.nxt_info = self.cur_info = None
        self.timeline.clear()
        self.set_tracks = 0
        self.burst.clear()
        self.burst_bytes = 0
        self.enc_bytes = 0
        self.anchors.clear()
        self.set_id = f"{random.getrandbits(32):08x}-{int(time.time())}"
        self.encoder = subprocess.Popen(
            ["ffmpeg", "-nostdin", "-v", "error", "-f", "s16le", "-ar", str(SR), "-ac", "2", "-i", "-",
             "-c:a", "libmp3lame", "-b:a", config.MP3_BITRATE, "-f", "mp3", "-flush_packets", "1", "-"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0)
        threading.Thread(target=self._read_encoder, args=(self.encoder,), daemon=True, name="enc-read").start()
        # start "BURST - LEAD" seconds in the past, so the first burst is rendered at once
        self.t0 = time.monotonic() - DELAY_S
        self.last_listener_at = time.monotonic()
        self.thread = threading.Thread(target=self._run, args=(self.encoder,), daemon=True, name="mix")
        self.thread.start()

    def _stop(self):
        """Under the lock from start to end: somebody who arrives meanwhile starts a new set after it, not in it."""
        with self.lock:
            log.info("set stopped%s", "" if self.listeners else " (no listeners)")
            self.running = False
            _listening(False)
            enc, self.encoder = self.encoder, None
            if enc:
                try:
                    enc.stdin.close()
                except Exception:  # noqa: BLE001
                    pass
                enc.kill()
            heard, tl = self._heard_t(), [p for p, _ in self.timeline]
            on = max((i for i, p in enumerate(tl) if p.out_start <= heard), default=0)
            self.cut = [p.track["id"] for p in tl[on:] if p.out_end > heard]
            self.mixer.reset()
            self.cur = self.nxt = None
            self._plan_job = None
            self.nxt_info = None
            self.pool_spec = {"type": "all"}
            if self.closing:
                self.closing, self.ended_at = False, time.monotonic()
                if self.party.info:
                    self.party.end()

    def finish(self) -> dict:
        """Stop DJ: the song on air (or the one being mixed in) plays to its end, then the set and the party are over."""
        with self.lock:
            if not self.running:
                return {"ok": False, "reason": "not playing"}
            if not self.closing:
                log.info("last song of the set")
                self.closing, self._last_t = True, None
                self._plan_job = self._heard = self._instead = None
                self._cancel_next()
            return {"ok": True}

    def keep_playing(self) -> dict:
        """Takes Stop DJ back while the last song plays."""
        with self.lock:
            if not self.closing:
                return {"ok": False, "reason": "The set is already over"}
            self.closing, self._last_t = False, None
            return {"ok": True}

    def _closing_view(self, heard: float) -> dict | None:
        if not self.closing:
            return None
        p = self.nxt or self.cur or (self.timeline[-1][0] if self.timeline else None)
        end = self._last_t if self._last_t is not None else p.out_end if p else heard
        return {"title": p.track.get("title") if p else None, "in": round(max(0.0, end - heard), 1)}

    def _read_encoder(self, enc: subprocess.Popen):
        while True:
            data = enc.stdout.read(4096) if enc.stdout else b""
            if not data:
                break
            self._fanout(data, enc)
        with self.lock:
            if self.encoder not in (None, enc):  # a new set is on: its listeners stay
                return
            for loop, q in self.listeners.values():
                try:
                    loop.call_soon_threadsafe(q.put_nowait, None)
                except Exception:  # noqa: BLE001
                    pass

    def _run(self, enc):
        """Mixes one set, for as long as enc is the encoder in use."""
        try:
            while self.running and self.encoder is enc:
                with self.lock:
                    if not self.listeners and time.monotonic() - self.last_listener_at > config.IDLE_STOP_S:
                        if self.encoder is enc:
                            self._stop()
                        return
                    if self.closing and self._last_t is not None and time.monotonic() - self.t0 - DELAY_S > self._last_t + END_TAIL_S:
                        if self.encoder is enc:
                            self._stop()
                        return
                if time.monotonic() - self._listen_beat > 5:
                    self._listen_beat = time.monotonic()
                    _listening(True)  # the stems worker pauses its GPU work while this is fresh
                target = (time.monotonic() - self.t0 + LEAD_S) * SR
                behind = (target - self.mixer.pos) / SR
                # listeners hold about BURST_S s of audio; warn only when that cushion gets thin
                if self.mixer.pos > 0 and behind > BURST_S - 6.0 and time.monotonic() - self._lag_logged > 10:
                    self._lag_logged = time.monotonic()
                    log.warning("mix is %.1f s behind (the PC is busy): about %.1f s of audio left for listeners",
                                behind, BURST_S - behind)
                while self.mixer.pos < target and self.running and self.encoder is enc:
                    with self.lock:
                        if self.encoder is not enc:
                            return
                        self._housekeeping()
                        block = self.mixer.render()
                    pcm = (np.clip(block, -1, 1) * 32767).astype("<i2").tobytes()
                    try:
                        enc.stdin.write(pcm)
                    except Exception:  # noqa: BLE001
                        log.warning("encoder gone")
                        return
                    self.bands.add(block)
                time.sleep(0.02)
        except Exception:  # noqa: BLE001
            log.exception("mixer loop crashed")
        finally:
            with self.lock:
                if self.encoder is enc:
                    self._stop()

    # ------------------------------------------------------------ decisions
    def _pool(self) -> list[dict]:
        pool = self.lib.pool(self.pool_spec)
        self.broken = {k: t for k, t in self.broken.items() if t > time.monotonic()}
        if self.broken:
            pool = [t for t in pool if t["id"] not in self.broken]
        if len(pool) < 3:
            if pool is not self.lib.candidates():
                self.message = "Too few analysed songs in that source; playing from the whole library"
            pool = self.lib.candidates()
        else:
            self.message = ""
        return pool

    def _housekeeping(self):
        t = self.mixer.t
        if self.cur is None and self.closing:
            if self._last_t is None:
                self._last_t = t
            return
        if self.cur is None:
            if not self.lib.ready:  # the song list is still being built (start-up): wait without blocking
                self.message = "Getting your library ready…"
                return
            self.party.sync()  # after a restart: the requests come back first
            if time.monotonic() < self._next_try:
                return
            again, self._instead = self._instead, None
            first = self._queued() or again or P.pick_next(self._pool(), None, 1.0, self.mode, self.history, 0, self.beat_only,
                                                              opening=self._warming() and not self.set_tracks)
            if first is None:
                self.message = "Waiting for analysed songs…"
                return
            if not os.path.isfile(first["path"]):
                self._break(first, "its file is missing")
                return
            self.cur = self.mixer.add(P.first_play(first, t))
            self.cur_info = {"type": "start", "t_start": t, "t_end": t, "desc": "Set start"}
            self._on_air(self.cur, self.cur_info)
        if self.cur is not None:
            self._check_decks(t)
        if self.nxt is None and self.cur is not None and not self.closing:
            self._poll_plan()
        if self._heard is not None:
            self._poll_heard()
        if self.nxt is not None and self.nxt_info and t >= self.nxt_info["t_end"]:
            self.cur, self.cur_info = self.nxt, self.nxt_info
            self.nxt, self.nxt_info, self.snapshot = None, None, None
            self._on_air(self.cur, self.cur_info)
        if self.cur is not None and self.nxt is None and t > self.cur.out_end:
            self.cur = None  # nothing could be planned: start over with a fresh pick (or the last song is over)

    def _warming(self) -> bool:
        return self.opening and self.mode != "cooldown"

    def _break(self, track: dict, why: str):
        """Leave out a song that can't be read. When several fail in a row the whole folder may be away: slow down."""
        log.warning("left out, %s: %s", why, track.get("title"))
        self.broken[track["id"]] = time.monotonic() + BROKEN_S
        self._misses += 1
        if self._misses >= 5:
            self.message = "Songs can't be read. Is the music folder there?"
            self._next_try = time.monotonic() + 3.0
        if track["id"] in self.queue:
            self.queue.remove(track["id"])
        self.party.failed(track["id"])

    def _check_decks(self, t: float):
        """A deck whose file breaks off: another song takes its place, so no silence is left."""
        n = self.nxt
        if n is not None and self.mixer.silent(n):
            self._break(n.track, "its file can't be read")
            if self._cancel_next():
                self._plan(earliest=t + 2.0, exclude={n.track["id"]})
            else:  # the mix into it is on: end both
                self._fresh([n, *n.extras, self.cur])
            return
        if (n is None or t < n.out_start) and self.mixer.silent(self.cur):
            self._break(self.cur.track, "its file breaks off")
            self._instead = n.track if n is not None else None
            self._fresh([self.cur, *([n, *n.extras] if n is not None else [])])

    def _fresh(self, over: list):
        """These decks are over at once, and the next block starts a song on an empty desk."""
        for p in over:
            p.truncate(self.mixer.t)
            self.mixer.remove(p)
        self.cur = self.nxt = self.nxt_info = self.snapshot = self._plan_job = None

    def _on_air(self, play: Play, info: dict):
        self._misses = 0
        self.set_tracks += 1
        if play.track["id"] in self.queue:  # not always first: a song that got ready during the mix may be ahead of it
            self.queue.remove(play.track["id"])
        self.party.on_air(play.track["id"])
        self.history.append({"id": play.track["id"], "artist_key": play.track.get("artist_key")})
        self.history = self.history[-200:]
        prev = self.timeline[-1][0] if self.timeline else None  # decks stay put: songs alternate A, B, A, B
        play.side = "B" if prev is not None and getattr(prev, "side", "A") == "A" else "A"
        self.timeline.append((play, info))
        if info.get("type") not in (None, "start"):
            self.last_types = (self.last_types + [info["type"]])[-6:]
        try:
            self.lib.log_play(play.track["id"], info.get("type", ""))
            if info.get("rec") and info.get("mix_id"):
                self.lib.log_mix(info["rec"])
        except Exception:  # noqa: BLE001
            log.exception("log_play")

    SNAP_CURVES = ("gain", "low", "mid", "high", "hp", "lp", "echo", "echo_ret", "echo_hp", "wash", "stem_w", "vox",
                   "drums_g", "bass_g", "other_g")
    SNAP_VALUES = ("echo_delay", "echo_fb", "tail_s", "echo_src", "wash_rt", "wash_hp", "wash_lvl", "stem_win", "spin")

    def _snap(self, A: Play):
        """Everything a transition plan changes on A, so a cancelled plan leaves no trace."""
        return ([(s.src_start, s.src_end) for s in A.segments],
                {k: copy.deepcopy(getattr(A, k).pts) for k in self.SNAP_CURVES},
                {k: getattr(A, k) for k in self.SNAP_VALUES})

    def _restore(self, A: Play, snap):
        segs, curves, values = snap
        first = A.segments[0]
        dec = first.decoder
        new = []
        for i, (a, b) in enumerate(segs):
            if i == 0:
                first.src_end = b  # the first segment's decoder keeps going (it was cut with -t, so reopen if it ended early)
                new.append(first)
            else:
                new.append(Segment(a, b))
        for s in A.segments[1:]:
            if s.decoder:
                s.decoder.close()
        A.segments = new
        A.layout()
        # the decoder of the first segment was started with the old (shorter) end: restart it lazily
        if dec is not None and dec.src_end < first.src_end - 0.01:
            dec.close()
            first.decoder = None
        for k, pts in curves.items():
            getattr(A, k).pts = pts
        for k, v in values.items():
            setattr(A, k, v)
        A.fx = A.verb = A.spin_fx = None  # effects are built lazily with the planned settings

    def fit_scores(self) -> tuple[dict | None, dict[int, float]]:
        """How well each song would follow the last one lined up: the DJ's own score without dice, cached briefly."""
        by_id = self._by_id()
        chain = []
        if self.cur is not None:
            chain.append(self.cur.track["id"])
        if self.nxt is not None and self.nxt.track["id"] not in chain:
            chain.append(self.nxt.track["id"])
        chain += [q for q in self.queue if q not in chain]
        chain = [c for c in chain if c in by_id]
        if not chain:
            return None, {}
        key = (tuple(chain), self.mode, len(by_id))
        c = getattr(self, "_fit_cache", None)
        if c and c[0] == key and time.time() - c[1] < 30:
            return c[2], c[3]
        anchor = by_id[chain[-1]]
        ratio = self.cur.ratio_at(self.cur.steady_from) if len(chain) == 1 and self.cur is not None else 1.0
        pool = [t for t in self.lib.candidates() if t["id"] not in chain]
        st = random.getstate()
        random.seed(anchor["id"])
        try:
            ranked = P.pick_next(pool, anchor, ratio, self.mode, self.history, self.set_tracks + len(chain) - 1,
                                 False, ranked=len(pool), sims=self._sound_sims(anchor["id"])) or []
        finally:
            random.setstate(st)
        top = ranked[0][0] if ranked else 1.0
        scores = {t["id"]: round(s / top, 3) for s, t in ranked}
        self._fit_cache = (key, time.time(), anchor, scores)
        return anchor, scores

    def _sound_sims(self, tid: int) -> dict[int, float] | None:
        """Sound likeness of every song to this one (id -> cosine of fingerprints, library average removed).
        None until the genre sorting has read the fingerprints."""
        sig = self.lib._genre_sig
        if sig is None:
            return None
        c = getattr(self, "_sound_mat", None)
        if c is None or c[0] != sig:
            items = list(self.lib._sound_cache.items())
            if not items:
                return None
            m = np.stack([v[2] for _, v in items])
            m -= m.mean(axis=0)
            m /= np.linalg.norm(m, axis=1, keepdims=True) + 1e-9
            c = self._sound_mat = (sig, [k for k, _ in items], {k: i for i, (k, _) in enumerate(items)}, m)
            log.info("match by sound: %d fingerprints ready", len(items))
        _, ids, idx, m = c
        if tid not in idx:
            return None
        return dict(zip(ids, (m @ m[idx[tid]]).tolist()))

    def _by_id(self) -> dict[int, dict]:
        """id -> song, rebuilt only when the song list is a new one."""
        c, im = self.lib.candidates(), self.lib.imports.songs  # imports: only for the queue, never picked
        if self._ids[0] is not c or self._ids[2] is not im:
            self._ids = (c, {**{t["id"]: t for t in c}, **im}, im)
        return self._ids[1]

    # ------------------------------------------------------------ YouTube imports (app/imports.py)
    def _heard_t(self) -> float:
        """The point of the mix listeners hear, or heard when the last one left."""
        return (time.monotonic() if self.listeners else self.last_listener_at) - self.t0 - DELAY_S

    def take_cut(self) -> list[int]:
        with self.lock:
            cut, self.cut = self.cut, []
            return cut

    def on_deck(self, tid: int) -> bool:
        """The song is playing or lined up as the next one, or listeners still hear it."""
        with self.lock:
            if not self.running:
                return False
            if any(p is not None and p.track["id"] == tid for p in (self.cur, self.nxt)):
                return True
            heard = self._heard_t()
            return any(p.track["id"] == tid and heard < p.out_end for p, _ in self.timeline)

    def import_use(self, tid: int) -> str | None:
        if self.on_deck(tid):
            return "deck"
        return "queue" if tid in self.queue else None

    def has_played(self, tid: int) -> bool:
        with self.lock:
            return self.running and any(p.track["id"] == tid for p, _ in self.timeline)

    def _queued(self) -> dict | None:
        """The first song of the listener's queue that can be played next (drops ones no longer in the library)."""
        if not self.queue:
            return None
        by_id = self._by_id()
        cur_id = self.cur.track["id"] if self.cur is not None else None
        while self.queue:
            t = by_id.get(self.queue[0])
            if t is not None and t["id"] != cur_id:
                if os.path.isfile(t["path"]):
                    return t
                self._break(t, "its file is missing")
                continue
            self.queue.pop(0)
        return None

    def _by_tempo(self) -> dict | None:
        """The next queued song. When it is from a Random playlist, the closest in tempo to the song on air goes first."""
        head = self._queued()
        pl = self.lib.imports.random_list(head["id"]) if head else None
        if pl is None or self.cur is None:
            return head
        by_id, run = self._by_id(), []
        for tid in self.queue:
            if tid in self.pinned or self.lib.imports.random_list(tid) != pl:
                break
            if tid in by_id and tid != self.cur.track["id"]:
                run.append(by_id[tid])
        bpm = self.cur.track["a"]["bpm"] * self.cur.ratio_at(self.cur.steady_from)

        def gap(t):
            return abs(math.log(t["a"]["bpm"] / bpm)) + (t["a"]["bpm_conf"] < P.BEAT_CONF)  # no clear beat: last
        best = min(run, key=gap, default=head)
        if best is not head:
            self.queue.remove(best["id"])
            self.queue.insert(self.queue.index(head["id"]), best["id"])
        return best

    # ------------------------------------------------------------ planning (off the audio thread)
    # Planning can take seconds, so it runs on a copy of the playing song in its own thread; the mixer keeps
    # playing and applies the finished plan between two blocks.
    def _plan(self, earliest: float, soon: bool = False, exclude: set | None = None, tries: int = 0,
              redo: dict | None = None):
        """redo: after a bad pre-listen, {"song": keep this next song (id) or None, "avoid": move types, "n": round}."""
        A = self.cur
        if A is None or self.closing:
            return
        self._plan_gen += 1
        job = {"gen": self._plan_gen, "A": A, "done": False, "result": None, "error": False,
               "earliest": earliest, "soon": soon, "exclude": exclude, "tries": tries, "redo": redo, "t0": time.monotonic()}
        self._plan_job = job
        A2 = self._clone(A)
        queued = self._by_tempo() or (self._by_id().get(redo["song"]) if redo else None)
        pool = self._pool()
        key = self._ahead_key()
        warm = self._warming()
        ctx = {"mode": self.mode, "opening": warm, "moves": "warmup" if warm and self.set_tracks < len(P.OPENING) else self.mode, "history": list(self.history), "set_tracks": self.set_tracks,
               "beat_only": self.beat_only, "length": self.length, "last_types": list(self.last_types),
               "now": self.mixer.t, "key": key, "chain": len(self.queue) <= 1,
               "avoid": frozenset(redo["avoid"]) if redo else frozenset(),
               "kept": self.ahead[2] if self.ahead and self.ahead[:2] == (A.track["id"], key) else []}

        def run():
            try:
                job["result"] = self._compute_plan(A2, queued, pool, earliest, soon, exclude, ctx)
                if job["result"] and not os.path.isfile(job["result"][1]["path"]):
                    job["gone"], job["result"] = job["result"][1], None
            except Exception:  # noqa: BLE001
                log.exception("planning failed (%s)", A.track.get("title"))
                job["error"] = True
            finally:
                job["done"] = True
        threading.Thread(target=run, daemon=True, name="plan").start()

    def _ahead_key(self) -> str:
        return json.dumps([self.mode, self.pool_spec, self.beat_only], sort_keys=True)

    def _clone(self, A: Play) -> Play:
        """A copy of A that the planner may change freely: own segments (no decoders), curves and values."""
        A2 = copy.copy(A)
        A2.segments = [copy.copy(s) for s in A.segments]
        for s in A2.segments:
            s.decoder = None
        for k in self.SNAP_CURVES:
            setattr(A2, k, copy.deepcopy(getattr(A, k)))
        A2.extras = []
        A2.fx = A2.verb = A2.spin_fx = None
        A2.stem_dec = None
        return A2

    def _compute_plan(self, A: Play, B: dict | None, pool: list | None, earliest: float, soon: bool,
                      exclude: set | None, ctx: dict):
        """(A with the plan's changes, B play, info), or None when nothing can follow. Runs in the plan thread."""
        now = ctx["now"]
        if B is None:
            pool = [t for t in pool if not exclude or t["id"] not in exclude]
            ranked = self._chains(pool, A.track, A.ratio_at(A.steady_from), ctx, ctx["history"], ctx["set_tracks"])
            # the song planned here last time stays a candidate, with a head start: the plan shown should hold
            by_id = {t["id"]: t for t in pool}
            kept = [by_id[t["id"]] for t in ctx["kept"] if t["id"] in by_id]
            if ranked and kept and kept[0]["id"] == ctx["kept"][0]["id"]:
                same = [r for r in ranked if r[1][0]["id"] == kept[0]["id"]]
                ranked = [r for r in ranked if r not in same]
                ranked.insert(0, (max([KEEP_PLAN * r[0] for r in ranked + same]), same[0][1] if same else kept))
            if not ranked:
                return None
            # of the best next songs, take the one that can be mixed in most cleanly (vocals, phrasing)
            e = max(now + 1.5, min(earliest, A.out_end - 16.0))
            best = None
            for sc, path in ranked:
                cand = path[0]
                q = P.transition_quality(A, cand, e, length=ctx["length"], mode=ctx["moves"],
                                         last_types=ctx["last_types"], soon=soon)
                tot = sc * q * random.uniform(0.9, 1.1)
                if best is None or tot > best[0]:
                    best = (tot, path)
            B, after = best[1][0], best[1][1:]
        elif ctx["chain"]:  # the last song you queued: plan what follows it
            nx = self._chains(pool, B, 1.0, ctx, ctx["history"] + [{"id": B["id"], "artist_key": B.get("artist_key")}],
                              ctx["set_tracks"] + 1, P.AHEAD - 1)
            after = nx[0][1] if nx else []
        else:
            after = []
        # never plan past the end of A (a late re-plan would leave a gap): pull earliest in, keep 1.5 s to decode
        earliest = max(now + 1.5, min(earliest, A.out_end - 16.0))
        clean = self._clone(A)
        kw = dict(soon=soon, length=ctx["length"], mode=ctx["moves"], last_types=ctx["last_types"], weights=self._move_weights(),
                  avoid=ctx.get("avoid", frozenset()) | self._disliked(A.track, B))
        Bp, info = P.plan_transition(A, B, earliest, **kw)
        if abs(info.get("kick_left_ms") or 0) > P.SYNC_BAD_MS:
            log.info("beat sync: %s dropped, kicks %.0f ms apart; mixing without an overlap", info["type"], info["kick_left_ms"])
            A = clean
            Bp, info = P.plan_transition(A, B, earliest, apart=True, **kw)
        return A, B, Bp, info, after

    def _chains(self, pool: list, cur: dict, ratio: float, ctx: dict, history: list, n: int, depth: int = P.AHEAD):
        t0 = time.monotonic()
        out = P.plan_ahead(pool, cur, ratio, ctx["mode"], history, n, ctx["beat_only"], self._sound_sims, depth=depth,
                           liked=self._skip_weights(), opening=ctx.get("opening", False))
        log.info("planned %d songs ahead in %.1f s", depth, time.monotonic() - t0)
        return out

    def _disliked(self, a: dict, b: dict) -> frozenset:
        """Moves you rated bad, or left a note on without a Good, for this same pair (by title too: a YouTube song
        gets a new id each time it is added)."""
        try:
            with self.lib.lock:
                rows = self.lib.db.execute(
                    "SELECT DISTINCT type FROM mixes WHERE ((a_id=? AND b_id=?) OR (a_title=? AND b_title=?)) "
                    "AND (rating < 0 OR (COALESCE(rating, 0) = 0 AND TRIM(COALESCE(note, '')) != ''))",
                    (a["id"], b["id"], a.get("title"), b.get("title"))).fetchall()
            return frozenset(r[0] for r in rows)
        except Exception:  # noqa: BLE001
            log.exception("disliked moves failed")
            return frozenset()

    def _skip_weights(self) -> dict[int, float]:
        """song id -> 0.3..1 from your skips: an early skip counts most, and it fades over months."""
        if self._skips is None:
            try:
                with self.lib.lock:
                    rows = [tuple(r) for r in self.lib.db.execute("SELECT track_id, w, at FROM skips WHERE at > ?",
                                                                  (time.time() - 365 * 86400,))]
                self._skips = P.skip_weights(rows, time.time())
            except Exception:  # noqa: BLE001
                log.exception("skip weights failed")
                self._skips = {}
        return self._skips

    def _log_skip(self, kind: str, next_id: int | None):
        """Remember what you skipped: the song you were hearing ("skip"), or the next one turned down ("next")."""
        try:
            tid, w, on = next_id, 0.35, self.timeline[-1] if self.timeline else None
            if kind == "skip":
                heard = time.monotonic() - self.t0 - DELAY_S
                p = next((p for p, _ in reversed(self.timeline) if p.out_start <= heard), self.cur)
                want = min(P.LENGTHS.get(self.length, 150.0), p.track["a"]["duration"])
                tid, w = p.track["id"], max(0.0, 1.0 - max(0.0, heard - p.out_start) / max(1.0, want))
            _mix_event("skip", kind=kind, track_id=tid, w=round(w, 2), mix_id=on[1].get("mix_id") if on else None)
            if tid is not None and w > 0.05:
                with self.lib.lock:
                    self.lib.db.execute("INSERT INTO skips(track_id, kind, w, at) VALUES(?,?,?,?)",
                                        (tid, kind, round(w, 2), time.time()))
                    self.lib.db.commit()
                self._skips = None
        except Exception:  # noqa: BLE001
            log.exception("log_skip")

    def _move_weights(self) -> dict:
        """move weights from the mixes you rated, re-read whenever a rating changes."""
        rev = getattr(self, "notes_rev", 0)
        if getattr(self, "_mw_rev", None) != rev:
            try:
                with self.lib.lock:
                    rows = self.lib.db.execute("SELECT type, rating FROM mixes WHERE rating != 0 "
                                               "ORDER BY COALESCE(note_at, played_at)").fetchall()
                self._mw = P.move_weights([(r[0], r[1]) for r in rows])
                log.info("move weights from %d ratings: %s", len(rows),
                         ", ".join(f"{k} {v:.2f}" for k, v in sorted(self._mw.items(), key=lambda kv: kv[1])))
            except Exception:
                log.exception("move weights failed")
                self._mw = {}
            self._mw_rev = rev
        return self._mw

    def _first_change(self, A: Play, A2: Play) -> float:
        """Output time of the first thing the plan changes on A (inf if nothing)."""
        first = float("inf")
        for k in self.SNAP_CURVES:
            old = set(getattr(A, k).pts)
            for t, v in getattr(A2, k).pts:
                if (t, v) not in old:
                    first = min(first, t)
                    break
        for i, s2 in enumerate(A2.segments):
            if i >= len(A.segments) or abs(A.segments[i].src_end - s2.src_end) > 1e-6:
                first = min(first, s2.out_start + A2.seg_len(s2) if i < len(A.segments) else s2.out_start)
                break
        if A2.stem_win != A.stem_win and A2.stem_win:
            first = min(first, A.out_time(A2.stem_win[0]))
        return first

    def _apply(self, A: Play, A2: Play):
        """Put the planned copy's changes on the playing A, keeping the decoders that are playing."""
        new, kept = [], set()
        for i, s2 in enumerate(A2.segments):
            if i < len(A.segments) and abs(A.segments[i].src_start - s2.src_start) < 1e-6:
                s = A.segments[i]
                s.src_end = s2.src_end
                if s.decoder is not None and s.decoder.src_end < s.src_end - 0.01:  # opened for a shorter run
                    s.decoder.close()
                    s.decoder = None
                new.append(s)
                kept.add(i)
            else:
                new.append(Segment(s2.src_start, s2.src_end))
        for i, s in enumerate(A.segments):
            if i not in kept and s.decoder:
                s.decoder.close()
        A.segments = new
        A.layout()
        for k in self.SNAP_CURVES:
            getattr(A, k).pts = list(getattr(A2, k).pts)
        for k in self.SNAP_VALUES:
            setattr(A, k, getattr(A2, k))
        if A.fx is not None and A.fx.level <= 1e-4:
            A.fx = None
        if A.verb is not None and A.verb.level <= 1e-5:
            A.verb = None

    def _poll_plan(self):
        """In the mixer loop: start planning when nothing is lined up, and put a finished plan in place."""
        job = self._plan_job
        t = self.mixer.t
        if job is None or job["A"] is not self.cur:
            self._plan(earliest=t + PLAN_MARGIN_S)
            return
        if not job["done"]:
            return
        took = time.monotonic() - job["t0"]
        if took > 3.0:
            log.info("planning took %.1f s (the mix played on)", took)
        if job.get("gone") and self._misses < 5:
            self._break(job["gone"], "its file is missing")
            self._plan(earliest=t + 2.0, soon=job["soon"], exclude=job["exclude"])
            return
        if job["error"] or job["result"] is None:
            if time.monotonic() - job["t0"] > 3.0:  # try again now and then, not on every block
                self._plan(earliest=t + PLAN_MARGIN_S, redo=job["redo"])
            return
        A = self.cur
        A2, B, Bp, info, after = job["result"]
        first = min(self._first_change(A, A2), info["t_start"], Bp.out_start)
        if first < t + 0.3:  # the plan was overtaken while it was worked out: plan again from here
            self._plan_job = None
            if job["tries"] < 3:
                self._plan(earliest=max(job["earliest"], t + 2.0 + took), soon=job["soon"], exclude=job["exclude"],
                           tries=job["tries"] + 1, redo=job["redo"])
            return
        self._plan_job = None
        self.snapshot = self._snap(A)
        self._apply(A, A2)
        self.nxt, self.nxt_info = self.mixer.add(Bp), info
        self.ahead = (B["id"], self._ahead_key(), after)
        for x in Bp.extras:  # a tease deck (B's looped vocal or melody) plays alongside
            self.mixer.add(x)
        log.info("next: %s — %s | %s at %.1f s", B.get("artist"), B.get("title"), info["desc"], info["t_start"])
        info["mix_id"] = f"{int(time.time() * 1000)}-{A.track['id']}-{B['id']}"
        _mix_record(A, Bp, info)
        if PRELISTEN and not job["soon"] and info["t_start"] - t > 30:
            self._hear(A, Bp, info, job)

    # ------------------------------------------------------------ pre-listen
    def _hear(self, A: Play, Bp: Play, info: dict, job: dict):
        """Play the planned mix off the air in a background thread; the live mix always comes first."""
        src = [self._deck_copy(p) for p in [A, Bp, *Bp.extras]]
        h = self._heard = {"B": Bp, "job": job, "done": False, "res": None}

        def stop():
            late = (time.monotonic() - self.t0 + LEAD_S) - self.mixer.t
            while late > 1.0 and self.running and self._heard is h:  # the live mix is catching up: step aside
                time.sleep(0.5)
                late = (time.monotonic() - self.t0 + LEAD_S) - self.mixer.t
            return self._heard is not h or not self.running

        def run():
            try:
                h["res"] = prelisten.check(lambda: [self._deck_copy(p) for p in src], dict(info), stop)
            except Exception:  # noqa: BLE001
                log.exception("pre-listen failed")
            finally:
                h["done"] = True
        threading.Thread(target=run, daemon=True, name="prelisten").start()

    def _deck_copy(self, p: Play) -> Play:
        c = self._clone(p)
        c.dsp = DeckDSP()  # the filters of the deck on air keep their own state
        for s in c.segments:
            s.pos = 0
        return c

    def _poll_heard(self):
        """In the mixer loop: a mix that sounded wrong is planned again, first with another move, then another song."""
        h = self._heard
        if self.nxt is not h["B"]:
            self._heard = None
            return
        if not h["done"]:
            return
        self._heard = None
        r, info, job = h["res"], self.nxt_info, h["job"]
        if not r:
            return
        log.info("pre-listen: %s %s (%.0f s heard in %.0f s, %.1f s CPU; quiet %.1f s, jump %.0f dB)", info["type"],
                 r["bad"] or "ok", r["heard"], r["wall"], r["cpu"], r["gap"], r["jump"])
        _mix_event("prelisten", mix_id=info.get("mix_id"), type=info["type"], bad=r["bad"], gap=round(r["gap"], 2),
                   jump=round(r["jump"], 1), heard=round(r["heard"], 1))
        if r.get("dead") == self.nxt.track["id"]:
            B = self.nxt.track
            if self._cancel_next():
                self._break(B, "its file can't be read")
                self._plan(earliest=self.mixer.t + 2.0, exclude={*(job["exclude"] or ()), B["id"]})
            return
        old = job["redo"] or {"avoid": set(), "n": 0}
        t, tid = self.mixer.t, self.nxt.track["id"]
        if not r["bad"] or old["n"] >= 2 or info["t_start"] - t < PLAN_MARGIN_S + 8 or not self._cancel_next():
            return
        if old["n"] == 0 or self._queued():
            redo = {"song": tid, "avoid": old["avoid"] | {info["type"]}, "n": old["n"] + 1}
            exclude = job["exclude"]
        else:
            redo = {"song": None, "avoid": set(), "n": old["n"] + 1}
            exclude = (job["exclude"] or set()) | {tid}
        self._plan(earliest=max(job["earliest"], t + PLAN_MARGIN_S), exclude=exclude, redo=redo)

    def _notes_for(self, ids: list) -> dict:
        """Notes on the mixes in the set list (cached: the state goes out several times a second)."""
        key = tuple(ids)
        c = getattr(self, "_notes_cache", None)
        if c and c[0] == key and c[1] == getattr(self, "notes_rev", 0) and time.time() - c[2] < 5:
            return c[3]
        try:
            n = self.lib.mix_notes(list(ids))
        except Exception:  # noqa: BLE001
            n = {}
        self._notes_cache = (key, getattr(self, "notes_rev", 0), time.time(), n)
        return n

    def _cancel_next(self) -> bool:
        """Undo the planned transition if it hasn't started yet."""
        if self.nxt is None:
            return True
        if self.mixer.t >= self.nxt_info["t_start"] - 1.0 or self.mixer.t >= self.nxt.out_start - 1.0:
            return False
        for x in self.nxt.extras:
            self.mixer.remove(x)
        self.mixer.remove(self.nxt)
        if self.snapshot:
            self._restore(self.cur, self.snapshot)
        self.nxt, self.nxt_info, self.snapshot = None, None, None
        return True

    # ------------------------------------------------------------ controls
    def skip(self) -> dict:
        with self.lock:
            if not self.running or self.cur is None:
                return {"ok": False, "reason": "not playing"}
            if self.closing:
                return {"ok": False, "reason": "This is the last song"}
            old = self.nxt.track["id"] if self.nxt else None
            if not self._cancel_next():
                return {"ok": False, "reason": "already mixing"}
            self._log_skip("skip", old)
            self._plan(earliest=self.mixer.t + 2.5, soon=True, exclude={old} if old else None)
            return {"ok": True, "next": None}

    def reshuffle(self) -> dict:
        """Pick a different next song (same timing rules)."""
        with self.lock:
            if not self.running or self.cur is None:
                return {"ok": False, "reason": "not playing"}
            if self.closing:
                return {"ok": False, "reason": "This is the last song"}
            old = self.nxt.track["id"] if self.nxt else None
            if old is not None and self.party.of(old):
                return {"ok": False, "reason": "The next song is a guest's request. Remove it from the party list instead."}
            if not self._cancel_next():
                return {"ok": False, "reason": "already mixing"}
            self._log_skip("next", old)
            if old is not None and self.queue and self.queue[0] == old:
                self.queue.pop(0)  # "different next song" on a queued one: it leaves the queue
            self._plan(earliest=self.mixer.t + PLAN_MARGIN_S, exclude={old} if old else None)
            return {"ok": True}

    def queue_op(self, op: str, tid: int | None = None, index: int | None = None) -> dict:
        """add / remove / move (to index) / clear / sort (guests' requests). Plans the next mix again if its song changed and it hasn't started."""
        with self.lock:
            head = self.queue[0] if self.queue else None
            if op == "add" and index is None and tid is not None and (at := self.party.slot(tid)) is not None:
                if tid in self.queue:
                    self.queue.remove(tid)
                    at = self.party.slot(tid)
                self.queue.insert(at, tid)
            elif op == "add" and tid is not None and tid not in self.queue:
                if index is None or not 0 <= index <= len(self.queue):
                    self.queue.append(tid)
                else:
                    self.queue.insert(index, tid)
                    self.pinned.add(tid)
            elif op == "remove" and tid in self.queue:
                self.queue.remove(tid)
                self.party.removed(tid)
            elif op == "move" and tid in self.queue and index is not None:
                self.queue.remove(tid)
                self.queue.insert(max(0, min(index, len(self.queue))), tid)
                self.pinned.add(tid)
                self.party.moved()
            elif op == "clear":  # guests' requests stay
                self.queue[:] = [q for q in self.queue if self.party.of(q)]
            elif op == "sort":
                self.party.sort(self.queue)
            self.queue = self.queue[:200]
            self.pinned &= set(self.queue)
            if op == "add" and self.running:
                self._by_tempo()  # a playlist song that just got ready may fit better than the one lined up
            note = ""
            new_head = self.queue[0] if self.queue else None
            if new_head != head and self.running and self.cur is not None and self.nxt is not None \
                    and self.nxt.track["id"] != new_head and (new_head is not None or head == self.nxt.track["id"]):
                if self._cancel_next():
                    self._plan(earliest=self.mixer.t + PLAN_MARGIN_S)
                else:
                    note = "already mixing: your queue starts after this mix"
            elif new_head != head and self.running and self.cur is not None and self.nxt is None \
                    and self._plan_job is not None:
                self._plan(earliest=self.mixer.t + PLAN_MARGIN_S)  # the plan being worked out is for the old queue
            return {"ok": True, "queue": list(self.queue), "note": note}

    def configure(self, mode: str | None = None, pool: dict | None = None, beat_only: bool | None = None,
                  length: str | None = None) -> dict:
        with self.lock:
            if length in P.LENGTHS:
                self.length = length
                self.lib.set_setting("length", length)
            if mode in ("flow", "warmup", "peak", "cooldown"):
                self.mode = mode
                self.lib.set_setting("mode", mode)
            if pool is not None:
                self.pool_spec = pool
            if beat_only is not None:
                self.beat_only = bool(beat_only)
                self.lib.set_setting("beat_only", self.beat_only)
            # re-pick the next song under the new rules, if it hasn't started
            if self.running and self.cur is not None and self._cancel_next():
                self._plan(earliest=self.mixer.t + PLAN_MARGIN_S)
            return {"ok": True}

    # ------------------------------------------------------------ state for the UI
    def _deck(self, p: Play | None, heard: float) -> dict | None:
        if p is None:
            return None
        t, a = p.track, p.track["a"]
        src = p.src_time(min(max(heard, p.out_start), p.out_end)) if heard >= p.out_start else a["audible_start"]
        bl = P.bar_len(a)
        r = p.ratio_at(src)
        if p.view[0] is not a:  # the same for the whole song, and the state goes out every second
            p.view = (a, [{"s": round(P.bar_src(a, ph["bar"]), 2), "e": round(P.bar_src(a, ph["bar"] + ph["bars"]), 2),
                           "l": ph.get("label", "body")} for ph in (a.get("sections") or a["phrases"])], _vocal_spans(a))
        return {
            "id": t["id"], "title": t.get("title"), "artist": t.get("artist"), "album": t.get("album"),
            "genre": t.get("genre"), "family": t.get("family"), "style": t.get("style"),
            "genre_label": G.label(t.get("family"), t.get("style")), "genre_src": t.get("genre_src"),
            "bpm": round(a["bpm"], 2), "play_bpm": round(a["bpm"] * r, 2),
            "pitch": round((r - 1) * 100, 2), "gliding": len(p.tempo) > 1 and src < p.steady_from, "key": a.get("key"), "key_name": a.get("key_name"),
            "energy": a.get("energy"), "conf": a.get("bpm_conf"), "duration": a["duration"],
            "pos": round(src, 2), "entry": round(p.src_time(p.out_start), 2), "looping": len(p.segments) > 1 and p.seg_at(heard) > 0,
            "on_air": p.out_start <= heard < p.out_end,
            "starts_in": round(p.out_start - heard, 1), "ends_in": round(p.out_end - heard, 1),
            # the sections the DJ uses: the song map's (exact bars) when there is one, else the 8-bar phrases
            "phrases": p.view[1],
            "bar_len": round(bl, 4),
            # 32-beat phrase counter: beat (1-32) within the phrase and phrase number at the heard position
            "beat_in_phrase": int(((src - a["downbeat"]) / (bl / 4) - a.get("phrase_phase", 0) * 4) // 1 % 32) + 1,
            "phrase_no": int(((src - a["downbeat"]) / bl - a.get("phrase_phase", 0)) // 8) + 1,
            "beat_s": round(bl / 4 / r, 4), "downbeat": a["downbeat"], "phrase_phase": a.get("phrase_phase", 0),
            "phrase_conf": a.get("phrase_conf"),
            "vocals": p.view[2], "has_vocal_map": "vocals" in a, "four_parts": bool(a.get("sb_drums")),
            # what the deck sends to the mix: [fader, drums, bass, others, vocal] every 0.25 s for 3 s from now
            "levels": [_levels(p, heard + k * 0.25) for k in range(13)],
        }

    def _ahead_view(self) -> list[dict]:
        """The songs planned after the next one. Empty while your queue decides, or when the plan is out of date."""
        if not self.running or self.closing or not self.ahead or self.ahead[1] != self._ahead_key():
            return []
        nid, _, tracks = self.ahead
        if [q for q in self.queue if q != nid]:
            return []
        if self.nxt is not None:
            if self.nxt.track["id"] != nid:
                return []
        elif self.cur is None or self.cur.track["id"] != nid:
            return []
        return [{"id": t["id"], "title": t.get("title"), "artist": t.get("artist"), "bpm": round(t["a"]["bpm"], 1),
                 "key": t["a"].get("key"), "energy": round(t["a"]["energy"], 2)} for t in tracks]

    def _queue_view(self) -> list[dict]:
        if not self.queue or not self.lib.ready:
            return []
        by_id = self._by_id()
        out = []
        for tid in self.queue:
            t = by_id.get(tid)
            if t:
                out.append({"id": tid, "title": t.get("title"), "artist": t.get("artist"),
                            "bpm": round(t["a"]["bpm"], 1), "key": t["a"].get("key"), "duration": t["a"]["duration"], "youtube": t.get("youtube", False),
                            "request": (r["name"] or "Guest") if (r := self.party.of(tid)) else None})
        return out

    def now_playing(self, off: float = 0.0) -> dict | None:
        """Title and artist of the song listeners hear. off: one listener's measured offset, as in state()."""
        with self.lock:
            if not self.running:
                return None
            heard = self._heard_t() + off
            on = [p for p, _ in self.timeline if p.out_start <= heard < p.out_end]
            p = max(on, key=lambda p: p.out_start) if on else self.cur
            return {"id": p.track["id"], "title": p.track.get("title"), "artist": p.track.get("artist"),
                    "at": round(p.out_start, 1)} if p else None

    def can_skip(self, now: dict) -> bool:
        """Whether a skip would end the song listeners hear: not when the mix out of it has begun."""
        with self.lock:
            c = self.cur
            if not self.running or self.closing or c is None or (c.track["id"], round(c.out_start, 1)) != (now["id"], now["at"]):
                return False
            return self.nxt is None or self.mixer.t < min(self.nxt_info["t_start"], self.nxt.out_start) - 1.0

    def mix(self) -> dict | None:
        """The next mix listeners will hear, or the one they hear now: its songs, its times from now and its tempos."""
        with self.lock:
            if not self.running or not self.listeners:
                return None
            heard = self._heard_t()
            line = [*self.timeline, *([(self.nxt, self.nxt_info)] if self.nxt is not None and self.nxt_info else [])]
            for (a, _), (b, info) in zip(line, line[1:]):
                if info["t_end"] > heard and a.out_end > info["t_start"]:  # the first song of a set isn't mixed in
                    out = {"from": a.track.get("title"), "to": b.track.get("title"), "in": round(info["t_start"] - heard, 1),
                           "end": round(info["t_end"] - heard, 1), "how": P.NAMES.get(info.get("type"))}
                    ta, tb = a.track["a"], b.track["a"]
                    if min(ta["bpm_conf"], tb["bpm_conf"]) >= P.BEAT_CONF:  # no clear beat: no number
                        out["bpm"] = [round(t["bpm"] * p.ratio_at(p.steady_from)) for t, p in ((ta, a), (tb, b))]
                    return out
            return None

    def equaliser(self, off: float = 0.0) -> dict | None:
        """The mix's levels for the next 8 s that listeners hear. None while nobody listens."""
        if not self.running or not self.listeners:
            return None
        return self.bands.view(self._heard_t() + off, 8.0)

    def desk(self, off: float = 0.0) -> dict | None:
        """What the decks do for the next seconds, for the party screen. None while nobody listens."""
        def line():
            return [*self.timeline, *([(self.nxt, self.nxt_info)] if self.nxt is not None and self.nxt_info else [])]
        with self.lock:
            if not self.running or not self.listeners:
                return None
            ids = [p.track["id"] for p in desk.pair(line(), self._heard_t() + off)[:2] if p]
        waves = {i: self.lib.wave(i) for i in ids}  # may read a file, so not under the lock
        with self.lock:
            return desk.view(line(), waves, self._heard_t() + off) if self.running else None

    def coming(self) -> list[dict]:
        """The songs that are certain to follow it: mixed but not heard yet, and the next one lined up."""
        with self.lock:
            if not self.running:
                return []
            heard = self._heard_t()
            ps = sorted((p for p, _ in self.timeline if p.out_start > heard), key=lambda p: p.out_start)
            return [p.track for p in (*ps, self.nxt) if p is not None]

    def state(self, off: float = 0.0) -> dict:
        """UI state at the mix time a listener hears. off: that listener's measured offset from the nominal delay."""
        off = min(max(float(off or 0.0), -60.0), DELAY_S + LEAD_S) if off == off else 0.0
        with self.lock:
            heard = (time.monotonic() - self.t0) - DELAY_S + off if self.running else 0.0
            # decks: what is audible now (from the timeline) and what comes next
            tl = sorted(self.timeline, key=lambda x: x[0].out_start)
            onair = [(p, i) for p, i in tl if p.out_start <= heard < p.out_end]
            pending = [(p, i) for p, i in tl if p.out_start > heard]
            cur = onair[0][0] if onair else (self.cur if self.running else None)
            nxt_p, nxt_i = None, None
            if len(onair) >= 2:
                nxt_p, nxt_i = onair[1]
            elif pending:
                nxt_p, nxt_i = pending[0]
            elif self.nxt is not None and self.nxt is not cur:
                nxt_p, nxt_i = self.nxt, self.nxt_info
            transition = None
            info = nxt_i
            if info:
                transition = {k: info.get(k) for k in ("type", "name", "desc", "bars")}
                transition.update({"starts_in": round(info["t_start"] - heard, 1),
                                   "swap_in": round(info.get("t_swap", info["t_start"]) - heard, 1),
                                   "ends_in": round(info["t_end"] - heard, 1)})
            hist = []
            for p, i in list(self.timeline)[::-1]:
                if p.out_start <= heard:
                    hist.append({"title": p.track.get("title"), "artist": p.track.get("artist"), "id": p.track["id"],
                                 "at": round(max(0.0, p.out_start), 1),
                                 "bpm": round(p.track["a"]["bpm"] * p.ratio), "key": p.track["a"].get("key"),
                                 "via": P.NAMES.get(i.get("type"), i.get("type")), "mix_id": i.get("mix_id"),
                                 "desc": i.get("desc") if i.get("mix_id") else None,
                                 "mixing": heard < i.get("t_end", 0)})
                    if len(hist) >= 30:
                        break
            notes = self._notes_for([h["mix_id"] for h in hist if h.get("mix_id")])
            for h in hist:
                n = notes.get(h.get("mix_id"))
                if n:
                    h["note"], h["rating"] = n["note"], n["rating"]
            da, db = self._deck(cur, heard), self._deck(nxt_p, heard)
            if da:
                da["side"] = getattr(cur, "side", None) or "A"
            if db:
                db["side"] = getattr(nxt_p, "side", None) or ("B" if not da or da["side"] == "A" else "A")
            return {
                "running": self.running, "closing": self._closing_view(heard), "set_id": self.set_id,
                "listeners": len(self.listeners),
                "heard": round(heard, 3), "off": round(off, 3),
                "deck_a": da, "deck_b": db,  # playing song first; each carries the deck it sits on ("side")
                "queue": self._queue_view(), "ahead": self._ahead_view(),
                "imports": self.lib.imports.view() if self.lib.imports.on else None,
                "party": self.party.view(),
                "transition": transition, "history": hist,
                "settings": {"mode": self.mode, "pool": self.pool_spec, "beat_only": self.beat_only, "length": self.length},
                "hue": prefs.load(self.lib)["colour"], "library": self.lib.stats(), "loading": self.lib.loading(), "message": self.message,
                "set_tracks": self.set_tracks, "rubberband": has_rubberband(),
            }
