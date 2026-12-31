"""The DJ's decisions: which song next, and how to mix into it.
Transitions start on 8-bar phrases, tempos are matched (pitch kept), never two basslines at once, volumes by LUFS."""
from __future__ import annotations

import bisect
import logging
import math
import os
import random
import re
from functools import lru_cache

from . import config
from . import genres as G
from .mixer import Play, Segment

log = logging.getLogger("dj.planner")

MAX_STRETCH = 0.06        # +-6 % tempo change at most
BEAT_CONF = 0.55          # grid confidence needed to beat-match
TARGET_LUFS = -9.0
GLIDE_PER_BAR = 0.0025    # tempo glide back to a song's own BPM after a mix
KILL_DB = -26.0


# ---------------------------------------------------------------- helpers

def bar_len(a: dict) -> float:
    return 4 * 60.0 / a["bpm"]


def bar_src(a: dict, j: float) -> float:
    return a["downbeat"] + j * bar_len(a)


def trim_for(a: dict) -> float:
    return max(-8.0, min(6.0, TARGET_LUFS - a.get("lufs", TARGET_LUFS)))


@lru_cache(maxsize=None)
def camelot_score(k1: str | None, k2: str | None) -> float:
    if not k1 or not k2:
        return 0.5
    n1, l1 = int(k1[:-1]), k1[-1]
    n2, l2 = int(k2[:-1]), k2[-1]
    d = min((n1 - n2) % 12, (n2 - n1) % 12)
    if d == 0 and l1 == l2:
        return 1.0
    if d == 0 or (d == 1 and l1 == l2):
        return 0.85  # relative major/minor, or one step on the wheel
    if d == 2 and l1 == l2:
        return 0.5  # energy boost
    if d == 1:
        return 0.4
    return 0.12


@lru_cache(maxsize=None)
def keys_ok(k1: str | None, k2: str | None) -> bool:
    """Same Camelot number or one step either way (either letter). Unknown keys pass."""
    if not k1 or not k2:
        return True
    d = min((int(k1[:-1]) - int(k2[:-1])) % 12, (int(k2[:-1]) - int(k1[:-1])) % 12)
    return d <= 1


@lru_cache(maxsize=None)
def _genre_sim(fa, sa, fb, sb) -> float:
    """1 = same style, 0.8 = same family, 0.4 = both dance families, 0 otherwise / unknown."""
    if not fa or not fb or "unknown" in (fa, fb):
        return 0.3
    if fa == fb:
        return 1.0 if (not sa or not sb or sa == sb) else 0.8
    return 0.4 if (G.FAMILIES.get(fa, {}).get("dance") and G.FAMILIES.get(fb, {}).get("dance")) else 0.0


# moves that rated badly or sound weak: never picked (render.py --type can still force one). Add a name to switch it off
KEY_SHIFT = os.environ.get("KEY_SHIFT", "1") == "1"  # play a song a semitone up or down when that makes clashing keys fit

SOUND_W = 0.2             # share of the next-song score that comes from how alike two songs sound


VERSION_WORDS = {"remix", "mix", "edit", "version", "extended", "radio", "original", "club", "remaster", "remastered",
                 "instrumental", "acoustic", "unplugged", "reprise", "lofi", "vip", "bootleg", "mashup"}


@lru_cache(maxsize=16384)
def _title_key(title: str) -> str:
    s = re.sub(r"[(\[{].*?[)\]}]", " ", title.lower())
    w = re.findall(r"\w+", re.split(r"\s[-\u2013]\s|\b(?:feat|ft|featuring)\b", s)[0])
    while len(w) > 1 and w[-1] in VERSION_WORDS:
        w.pop()
    return " ".join(w)


def _base_title(t: dict) -> str:
    """The title without its version: "Epic (Above & Beyond Remix)" and "Epic - Radio Edit" are both "epic"."""
    return _title_key(t.get("title") or "")


def _sound_scores(pool: list[dict], cur: dict, sims: dict[int, float] | None) -> dict[int, float]:
    """0..1 per song: rank in the pool by likeness to the playing one (raw likeness bunches up inside a genre).
    Another version of the same song gets 0.5; songs without a fingerprint are left out."""
    if not sims:
        return {}
    known = sorted((t for t in pool if t["id"] in sims), key=lambda t: sims[t["id"]])
    if len(known) < 2:
        return {}
    title = _base_title(cur)
    return {t["id"]: 0.5 if title and _base_title(t) == title else i / (len(known) - 1)
            for i, t in enumerate(known)}


def energy_target(mode: str, cur_energy: float, set_tracks: int) -> float:
    if mode == "warmup":
        return min(0.68, 0.45 + 0.015 * set_tracks)
    if mode == "peak":
        return 0.82
    if mode == "cooldown":
        return 0.35
    return max(0.25, min(0.9, cur_energy + random.uniform(-0.04, 0.07)))


# ---------------------------------------------------------------- picking

def _calm_start(pool: list[dict]) -> dict:
    """The first song of a warm-up: among the calmest of the pool, with a clear beat and a tempo a bit below its middle."""
    es, bs = (sorted(t["a"][k] for t in pool) for k in ("energy", "bpm"))
    n = max(1, len(pool) - 1)

    def miss(t):
        a = t["a"]
        e, b = bisect.bisect_left(es, a["energy"]) / n, bisect.bisect_left(bs, a["bpm"]) / n
        return abs(e - OPENING[0]) + max(0.0, b - 0.4) + max(0.0, 0.2 - b) + 0.3 * (1 - a["bpm_conf"]) + random.random() * 0.1
    return random.choice(sorted(pool, key=miss)[:8])


def pick_next(cands: list[dict], cur: dict | None, cur_ratio: float, mode: str, history: list[dict],
              set_tracks: int, beat_only: bool, ranked: int = 0, sims: dict[int, float] | None = None,
              arc: tuple[float, dict[int, float]] | None = None, liked: dict[int, float] | None = None, opening: bool = False):
    """history: recently played [{id, artist_key}], oldest first. sims: id -> sound likeness to cur.
    liked: id -> 0.3..1, songs you tend to skip count less.
    arc: (place the energy arc asks for, every song's place in the pool); places, as raw energies bunch up."""
    recent = {h["id"] for h in history[-80:]}
    recent_artists = {h.get("artist_key") for h in history[-3:]} - {None, ""}
    pool = [t for t in cands if t["id"] not in recent and (not cur or t["id"] != cur["id"])]
    if beat_only:
        pool = [t for t in pool if t["a"]["bpm_conf"] >= BEAT_CONF]
    if not pool:
        pool = [t for t in cands if not cur or t["id"] != cur["id"]]
    title = _base_title(cur) if cur else ""
    if title:  # never straight into another version of the same song
        pool = [t for t in pool if _base_title(t) != title] or pool
    if not pool:
        return None
    if cur is None and opening:
        return _calm_start(pool)
    if cur is None:
        tgt = energy_target(mode, 0.55, 0)
        pool.sort(key=lambda t: abs(t["a"]["energy"] - tgt) - 0.3 * t["a"]["bpm_conf"] + random.random() * 0.15
                  - (0.5 if (is_house(t) or is_trance(t)) and four_stems(t) else 0.0))
        return random.choice(pool[:8])

    a = cur["a"]
    play_bpm = a["bpm"] * cur_ratio
    w_e = 0.17 if arc is None else ARC_W
    w_o = (1 - w_e) / 0.83  # the other parts keep their proportions
    tgt = energy_target(mode, a["energy"], set_tracks)
    fA, sA = cur.get("family"), cur.get("style")
    keyA, tranceA, climbs = a.get("key"), is_trance(cur), mode != "cooldown"
    snd = _sound_scores(pool, cur, sims)
    exp, rnd = math.exp, random.random
    scored = []
    # a warm-up speeds up from song to song until it is at the pool's usual tempo
    lift = CLIMB if opening and play_bpm * 1.02 < sorted(t["a"]["bpm"] for t in pool)[len(pool) // 2] else 1.0
    for t in pool:
        b, fam, key, artist = t["a"], t.get("family"), t["a"].get("key"), t.get("artist_key")
        bpm = b["bpm"]
        d = abs(play_bpm / bpm - 1)
        s_t = exp(-(((bpm / play_bpm - lift) / 0.02) ** 2)) if lift > 1 else exp(-((d / 0.035) ** 2))
        if d > MAX_STRETCH:
            s_t *= 0.3
        if mode == "peak" and bpm < play_bpm * 0.98 or mode == "cooldown" and bpm > play_bpm * 1.02:
            s_t *= 0.8
        s_k = camelot_score(keyA, key)
        if arc is None:
            s_e = exp(-(((b["energy"] - tgt) / 0.15) ** 2))
        else:
            s_e = exp(-(((arc[1].get(t["id"], 0.5) - arc[0]) / ARC_TOL) ** 2))
        s_g = _genre_sim(fA, sA, fam, t.get("style"))
        fit = w_o * (0.38 * s_t + 0.25 * s_k + 0.1 * s_g + 0.1 * b["bpm_conf"]) + w_e * s_e
        if snd:
            fit = (1 - SOUND_W) * fit + SOUND_W * snd.get(t["id"], 0.5)
        score = fit * (0.5 if artist and artist in recent_artists else 1.0) + 0.06 * rnd()
        if arc and d > MAX_STRETCH:
            score *= TEMPO_MISS
        if liked:
            score *= liked.get(t["id"], 1.0)
        if fam in ("house", "trance") and four_stems(t):
            score *= 1.6  # songs already in 4 parts first (the stem moves need them); the rest when none fit
        if b.get("grid_src") == "map" and is_dance(t):
            score *= 1.5  # beat grid from its song map (on the kicks): beat-matching it is reliable
        if tranceA and fam == "trance" and climbs:
            # a trance set climbs: the same tempo or a little faster next, rarely slower
            dbpm = bpm - play_bpm
            score *= (1.06 if -0.6 <= dbpm <= 4.5 and s_k >= 0.85 else 1.0) * (0.9 if dbpm < -2.0 else 1.0)
            if not keys_ok(keyA, key):
                score *= 0.75  # trance is melody on melody: the next song should be in key
        scored.append((score, t))
    scored.sort(key=lambda x: x[0], reverse=True)
    if ranked:
        return scored[:ranked]
    top = scored[:5]
    w = [max(1e-3, s) ** 4 for s, _ in top]
    return random.choices([t for _, t in top], weights=w)[0]


# ---------------------------------------------------------------- planning several songs ahead
# A small beam search over chains of AHEAD songs, each step aimed at the set's energy arc: a song that fits
# now but leads nowhere good loses to one that opens a better run.

AHEAD = 4                          # the next song + 3 after it
AHEAD_W = (1.0, 0.7, 0.5, 0.35)    # a later song counts less: the plan can still change before it plays
BEAM = 6                           # chains kept per step, at most 2 starting with the same song
ARC_W = 0.25                       # share of the fit that comes from energy when following the arc (else 0.17)
ARC_TOL = 0.18                     # how far from the arc a song can sit (place in the pool) and still fit well
TEMPO_MISS = 0.6                   # the arc must not win over a tempo that can't be beat-matched
ARC_STEP = 0.2                     # the arc never asks for a bigger jump than this from one song to the next
# energy asked for, song by song, as a place in the pool (0 = its calmest song, 1 = its most energetic one)
ARCS = {"flow": (0.40, 0.48, 0.56, 0.64, 0.72, 0.80, 0.87, 0.90, 0.72, 0.54),  # a wave of 10 songs, repeated
        "peak": (0.80, 0.86, 0.92, 0.95, 0.88, 0.80)}                          # stays high, with small breathers


# a set begun with Start DJ warms up first: calm, slower songs, each a little livelier; then the mode's own arc
OPENING = (0.08, 0.18, 0.30, 0.42, 0.54)
CLIMB = 1.04                       # and each next song is about this much faster


def arc_place(mode: str, n: int, prev: float, opening: bool = False) -> float:
    """The place in the pool's energy that song number n of the set (0 = first) should have, after a song at prev."""
    if opening and n < len(OPENING):
        return max(prev - ARC_STEP, min(prev + ARC_STEP, OPENING[n]))
    if mode == "cooldown":
        return max(0.1, prev - 0.08)
    if mode == "warmup":
        want = min(0.65, 0.25 + 0.035 * n)
    else:
        arc = ARCS.get(mode, ARCS["flow"])
        want = arc[n % len(arc)]
    return max(prev - ARC_STEP, min(prev + ARC_STEP, want))


def plan_ahead(cands: list[dict], cur: dict, cur_ratio: float, mode: str, history: list[dict], set_tracks: int,
               beat_only: bool, sims_of=None, keep: int = BEAM, depth: int = AHEAD,
               liked: dict[int, float] | None = None, opening: bool = False) -> list[tuple[float, list[dict]]]:
    """Best chains after cur, best first, each starting with a different song: [(score, [next, ...])].
    sims_of(id): the sound likeness to that song."""
    es = sorted(t["a"]["energy"] for t in cands)
    if not es:
        return []

    def place(e: float) -> float:
        return min(1.0, bisect.bisect_left(es, e) / max(1, len(es) - 1))

    places = {t["id"]: place(t["a"]["energy"]) for t in cands}
    by_len: dict[int, list] = {}
    beams = [(0.0, [])]
    for k in range(depth):
        grown = []
        for tot, path in beams:
            last = path[-1] if path else cur
            q = arc_place(mode, set_tracks + k, place(last["a"]["energy"]), opening)
            hist = history + [{"id": t["id"], "artist_key": t.get("artist_key")} for t in path]
            ranked = pick_next(cands, last, 1.0 if path else cur_ratio, mode, hist, set_tracks + k, beat_only,
                               ranked=12 if not path else 8, sims=sims_of(last["id"]) if sims_of else None,
                               arc=(q, places), liked=liked, opening=opening)
            used = {t["id"] for t in path} | {cur["id"]}
            titles = {_base_title(t) for t in path + [cur]} - {""}
            for sc, t in ranked or []:
                if path and (t["id"] in used or _base_title(t) in titles):
                    continue  # no song twice in a plan, in any version
                grown.append((tot + AHEAD_W[k] * math.log(max(1e-3, sc)), path + [t]))
        if not grown:
            break
        grown.sort(key=lambda x: x[0], reverse=True)
        beams, starts = [], {}
        for g in grown:
            f = g[1][0]["id"]
            if starts.get(f, 0) < (1 if k == 0 else 2):
                starts[f] = starts.get(f, 0) + 1
                beams.append(g)
                if len(beams) == BEAM:
                    break
        by_len[k + 1] = beams
    if not by_len:
        return []
    n = max(by_len)
    w = sum(AHEAD_W[:n])
    out, seen = [], set()
    for tot, path in by_len[n]:
        if path[0]["id"] not in seen:
            seen.add(path[0]["id"])
            out.append((math.exp(tot / w), path))
    return out[:keep]


# ---------------------------------------------------------------- plays

def first_play(track: dict, out_t: float) -> Play:
    a = track["a"]
    start = max(0.0, a["audible_start"] - 0.02)
    p = Play(track=track, path=track["path"], ratio=1.0, out_start=out_t,
             segments=[Segment(start, a["audible_end"] + 0.3)], trim_db=trim_for(a))
    p.gain.ramp(out_t, out_t + 0.4, 0.0, 1.0)
    p.main_from = start
    p.stem_paths = track.get("stems")
    return p


def _eq_power(curve, t0, t1, rising: bool, steps: int = 8):
    for i in range(steps + 1):
        x = i / steps
        v = math.sin(x * math.pi / 2) if rising else math.cos(x * math.pi / 2)
        curve.add(t0 + (t1 - t0) * x, v)


def _fade_in_db(curve, t0, t1, db0: float = -36.0, db1: float = 0.0, steps: int = 16):
    """Fade in from silence, linear in dB: rises evenly to the ear (a gain curve jumps in, then creeps)."""
    curve.add(t0 - 0.01, 0.0 if db0 <= -36 else 10 ** (db0 / 20))
    for i in range(steps + 1):
        x = i / steps
        db = db0 + (db1 - db0) * x
        curve.add(t0 + (t1 - t0) * x, 10 ** (db / 20) if (i > 0 or db0 > -36) else 0.0)


def _log_sweep(curve, t0, t1, f0, f1, steps: int = 10):
    for i in range(steps + 1):
        x = i / steps
        curve.add(t0 + (t1 - t0) * x, f0 * (f1 / f0) ** x)


def _phrase_starts(a: dict) -> list[int]:
    pph = a.get("phrase_phase", 0)
    return sorted(({p["bar"] for p in a["phrases"]} | set(range(pph, a["bars"], 8))) - ({0} if pph else set()))


# ---------------------------------------------------------------- transition planning
# Each song is the main one for about `length` seconds; then an exit on A and an entry on B that suit the move:
#   eq_blend      B's intro under A with its bass killed, bass swap on a downbeat (B's drop if inside), A fades
#   filter_blend  B rises out of a high-pass, A sinks into a low-pass
#   long_blend    faders only, quiet sections only
#   drop_mix      A builds, cut where it would drop, B lands on its own drop
#   echo_out      for songs that won't blend: A cut a bar before its phrase ends, that bar is echo, B on the phrase
#   cut_mix       both at their drops, 8 bars of crossfader cuts
#   filter_fade / fade   tempos too far apart / no usable beat

LENGTHS = {"short": 95.0, "medium": 150.0, "long": 210.0, "full": 1e9}
TYPE_W = {"trance_swap": 1.0, "breakdown_mix": 0.35, "drop_skip": 1.0, "acapella_blend": 0.85, "hook_tease": 0.9, "vocal_tease": 0.8, "kick_roll": 0.8, "trance_blend": 1.0, "drum_swap": 0.9, "seamless_blend": 1.0, "eq_swap": 0.8, "eq_blend": 1.0, "filter_blend": 0.8, "drop_mix": 0.6, "long_blend": 0.55, "echo_out": 0.5,
          "acapella_handover": 0.45, "half_time": 0.5, "spinback": 0.12, "vinyl_brake": 0.2,
          "cut_mix": 0.3, "filter_fade": 0.6, "fade": 0.3}
NAMES = {"trance_swap": "Breakdown swap", "breakdown_mix": "Breakdown mix", "drop_skip": "Drop skip", "acapella_blend": "Acapella blend",
         "hook_tease": "Hook tease", "vocal_tease": "Vocal tease", "kick_roll": "Kick roll",
         "trance_blend": "Trance blend", "drum_swap": "Drum swap", "seamless_blend": "Seamless blend", "eq_swap": "EQ swap", "eq_blend": "EQ blend", "filter_blend": "Filter blend", "long_blend": "Long blend", "drop_mix": "Drop mix",
         "echo_out": "Echo out", "cut_mix": "Cut mix", "filter_fade": "Filter fade", "fade": "Crossfade",
         "acapella_handover": "Acapella handover", "half_time": "Half-time switch",
         "spinback": "Spinback", "vinyl_brake": "Vinyl brake",
         "start": "Set start"}
QUIET = {"intro", "outro", "breakdown", "body"}


def _phrase_at(a: dict, j: int) -> dict | None:
    for p in a["phrases"]:
        if p["bar"] <= j < p["bar"] + p["bars"]:
            return p
    return None


def _label(a: dict, j: int) -> str:
    p = _phrase_at(a, j)
    return p["label"] if p else "body"


def _drops(a: dict) -> list[int]:
    """Bars where the song drops (half a phrase early when the drop lands mid-phrase)."""
    return [p.get("drop_at", p["bar"]) for p in a["phrases"] if p["label"] == "drop" or p.get("drop_at") is not None]


def _intro_entry(b: dict) -> int:
    """B's intro entry on its phrase grid. A song starting part-way into a phrase enters at a negative bar
    (it starts late), so its first phrase line lands on A's."""
    pph = b.get("phrase_phase", 0)
    return pph - 8 if pph > 0 else b.get("mix_in_bar", 0)


def _intro_len(b: dict, entry: int) -> int:
    for p in b["phrases"]:
        if p["bar"] > entry and p["label"] != "intro":
            return p["bar"] - entry
    return 0


def _b_entry_list(b: dict, min_left_bars: int) -> list[tuple[int, str]]:
    """Every phrase start of B it could come in on (bar, label), keeping enough song after it."""
    end = b.get("audible_end_bar", b["bars"])
    out = [(_intro_entry(b), "intro")]
    # B enters by its first drop at most, and never past 40% of the song
    drops = [d for d in _drops(b) if d >= 4]
    cap = min(int(0.4 * end), max(drops[0] if drops else 0, b.get("intro_bars", 0) + 8, 16))
    for p in b["phrases"]:
        if p["bar"] <= 0 or p["bar"] < b.get("phrase_phase", 0) or p["bar"] > cap:
            continue
        if end - p["bar"] >= min_left_bars and p["bar"] != out[0][0]:
            out.append((p["bar"], p["label"]))
    # B's first breakdown and the phrase where its vocal comes in are good doors too, even past the cap
    seen = {x[0] for x in out}
    bds = [p["bar"] for p in b["phrases"] if p["label"] == "breakdown" and p["bar"] >= 8]
    for x in (bds[0] if bds else None, _vocal_entry(b)):
        if x is not None and x not in seen and x <= 0.6 * end and end - x >= min_left_bars:
            out.append((x, _label(b, x)))
            seen.add(x)
    return out


def _vocal_entry(b: dict) -> int | None:
    """The phrase start where B's vocal first comes in (held for 2+ bars), in its first 60 %."""
    vs = b.get("vocals") or []
    end = b.get("audible_end_bar", b["bars"])
    for k in range(max(0, b.get("phrase_phase", 0)), min(len(vs) - 1, int(0.6 * end))):
        if vs[k] >= VOCAL_ON and vs[k + 1] >= VOCAL_ON:
            p = _phrase_at(b, k)
            return p["bar"] if p and p["bar"] >= 0 else None
    return None


def _b_entries(b: dict) -> dict:
    """Where B can come in: its intro, a breakdown (builds into a drop), its first drop."""
    e = {"intro": _intro_entry(b)}
    bds = [p["bar"] for p in b["phrases"] if p["label"] == "breakdown" and p["bar"] >= 8]
    if bds:
        e["breakdown"] = bds[0]
    drops = [d for d in _drops(b) if d >= 4]
    if drops:
        e["drop"] = drops[0]
    return e


def _next_drop_after(b: dict, bar: int) -> int | None:
    for d in _drops(b):
        if d > bar:
            return d
    return None


def _new_b(B: dict, ratio: float, out_start: float, entry_bar: int, n_glide_after: int,
           breakdown_glide: bool = False) -> Play:
    """breakdown_glide (trance): a tempo change over 1.5% waits for B's next breakdown, where nobody notices."""
    b = B["a"]
    if entry_bar < 0:  # phrase starts before the file: B comes in -entry_bar bars later, at its bar 0
        out_start += -entry_bar * bar_len(b) / ratio
        entry_bar = 0
    start = max(0.0, bar_src(b, entry_bar))
    Bp = Play(track=B, path=B["path"], ratio=ratio, out_start=out_start,
              segments=[Segment(start, b["audible_end"] + 0.3)], trim_db=trim_for(b))
    Bp.stem_paths = B.get("stems")
    steps = int(math.ceil(abs(1.0 - ratio) / GLIDE_PER_BAR)) if abs(ratio - 1) > 1e-4 else 0
    per_bar = 1.0
    if steps and breakdown_glide and abs(ratio - 1) > 0.015:
        after = entry_bar + n_glide_after
        bd = next((p for p in b["phrases"] if p["bar"] >= after and p["label"] == "breakdown"
                   and p["bar"] - after <= 64), None)
        if bd is not None and bd["bar"] + 16 > b.get("audible_end_bar", b["bars"]) - 40:
            bd = None  # too late in B: the next mix would have to wait for it
        if bd is not None:
            run = 0  # the quiet stretch from there (breakdown and build) before the next drop
            for p in b["phrases"]:
                if p["bar"] >= bd["bar"]:
                    if p["label"] not in ("breakdown", "build", "body"):
                        break
                    run += p["bars"]
            span = max(4, min(16, run - 2))  # the whole change inside the breakdown
            n_glide_after = bd["bar"] - entry_bar + 1
            per_bar = span / steps
    if steps:
        g0 = start + n_glide_after * bar_len(b)
        knots = [(-1e9, ratio)] + [(g0 + (i - 1) * per_bar * bar_len(b), ratio + (1.0 - ratio) * i / steps)
                                   for i in range(1, steps + 1)]
        Bp.set_tempo(knots)
    return Bp


# ---------------------------------------------------------------- vocals (maps from dj-stems)
# a["vocals"][bar] = share of the bar with singing (0..1). Moves are scored by the bars two voices would be
# heard at once, weighted by how audible each deck is.

VOCAL_ON = 0.3


def _v(a: dict, j: int) -> float:
    vs = a.get("vocals")
    if not vs or j < 0 or j >= len(vs):
        return 0.0
    return vs[j]


def _bar(a: dict, key: str, j: int, default: float = -60.0) -> float:
    vs = a.get(key) or []
    return vs[j] if 0 <= j < len(vs) else default


def has_vocal_map(a: dict) -> bool:
    return bool(a.get("vocals"))


def _clash(a: dict, b: dict, kind: str, j: int, eb: int, n: int = 0, swap: int = 0) -> float:
    """Bars of two vocals heard at once (0 when either song has no vocal map)."""
    if not (has_vocal_map(a) and has_vocal_map(b)):
        return 0.0
    tot = 0.0
    if kind in ("seamless_blend", "eq_swap", "trance_blend"):
        kind = "eq_blend"
    if kind in ("eq_blend", "filter_blend", "long_blend"):
        rise = max(1.0, (swap or n // 2) * 0.75) if kind != "long_blend" else 0.6 * n
        a_out = 0.85 * n if kind != "long_blend" else 0.7 * n
        for k in range(n):
            wa = 1.0 if k < a_out else 0.35
            wb = min(1.0, (k + 1) / rise)
            tot += min(_v(a, j + k) * wa, _v(b, eb + k) * wb)
    elif kind == "drop_mix":
        for k in range(1, 9):
            tot += min(_v(a, j - k), _v(b, eb - k) * (1 - k / 9))
    elif kind == "cut_mix":
        tot = 0.4 * sum(min(_v(a, j + k), _v(b, eb + k)) for k in range(8))
    elif kind == "echo_out":
        tot = 0.4 * min(_v(a, j - 2), _v(b, eb)) + 0.2 * min(_v(a, j - 2), _v(b, eb + 1))
    elif kind == "filter_fade":
        tot = 0.5 * sum(min(_v(a, j + k), _v(b, b.get("mix_in_bar", 0) + k)) for k in range(4))
    return tot


def _vfactor(clash: float) -> float:
    return math.exp(-clash / 1.5)


STEM_FIXABLE = ("trance_blend", "eq_blend", "filter_blend", "long_blend", "drop_mix", "seamless_blend", "eq_swap")


def is_house(t: dict) -> bool:
    """House by the library's genre families (tags, album/artist votes, the genre model's listening)."""
    return t.get("family") == "house"


def is_trance(t: dict) -> bool:
    return t.get("family") == "trance"


def is_dance(t: dict) -> bool:
    """Club music (house, techno, trance...) rather than open-format songs (pop, hip-hop, rock...)."""
    return bool(G.FAMILIES.get(t.get("family") or "", {}).get("dance"))


SHORT_S = 210.0  # under 3.5 minutes: a radio edit / short version (little or no DJ intro and outro)


def is_short(a: dict) -> bool:
    return a.get("duration", 999) < SHORT_S


def no_intro(b: dict) -> bool:
    """B starts straight into the song: less than 8 bars of intro to mix over."""
    return _intro_len(b, _intro_entry(b)) < 8


def _late_pen(b: dict, eb: int) -> float:
    """Penalty for a late entry: B plays less of itself, which a short song can't spare."""
    b_end = max(1, b.get("audible_end_bar", b["bars"]))
    return 1.0 - (0.8 if is_short(b) else 0.45) * min(1.0, max(0, eb) / b_end)


def _eff_clash(clash: float, kind: str, A_track: dict, B: dict) -> float:
    """With stems the overlap can be removed (vocal held back / dropped): it barely counts then."""
    if clash > 0 and kind in STEM_FIXABLE and (B.get("stems") or A_track.get("stems")):
        return clash * 0.15
    return clash


def _dip_bar(a: dict, b: dict, j: int, eb: int, n: int) -> int | None:
    """First bar of the mix where both sing: the outgoing song's mids are dipped there."""
    if not (has_vocal_map(a) and has_vocal_map(b)):
        return None
    for k in range(n):
        if _v(a, j + k) >= VOCAL_ON and _v(b, eb + k) >= VOCAL_ON:
            return k
    return None


def _mean(a: dict, key: str, j: int, n: int) -> float:
    """Average of a per-bar map over bars j..j+n-1 (0 where the map is missing)."""
    vs = a.get(key) or []
    xs = [vs[k] for k in range(max(0, j), j + n) if 0 <= k < len(vs)]
    return sum(xs) / n if xs else 0.0


def four_stems(t: dict) -> bool:
    return bool(t.get("stems")) and "drums" in t["stems"] and bool(t["a"].get("sb_drums"))


def _exit_struct(a: dict, j: int) -> float:
    """Exit quality by structure: not inside a sung line; best right after one, or where A's melody drops out."""
    f = 1.0
    if has_vocal_map(a):
        if _v(a, j - 1) >= VOCAL_ON and _v(a, j) >= VOCAL_ON:
            f *= 0.75  # mid-line
        elif _v(a, j - 1) >= VOCAL_ON > _v(a, j):
            f *= 1.1   # the line just ended
    so = a.get("sb_other")
    if so and 0 < j < len(so) and so[j - 1] >= 0.5 > so[j]:
        f *= 1.1       # the melody drops out here
    return f


def _gap_bar(a: dict, lo: int, hi: int) -> int | None:
    """Bar after a stop (a beat 12 dB under its bar, at the end of a bar in lo..hi-1), else None."""
    bd = a.get("beat_db")
    if not bd:
        return None
    best = None
    for k in range(max(0, lo), hi):
        beats = bd[4 * k: 4 * k + 4]
        if len(beats) < 4:
            break
        ref = sorted(beats)[2]  # the bar's level, ignoring the quiet beat itself
        for i in (3, 2):
            if beats[i] <= ref - 12 and all(beats[x] <= ref - 12 for x in range(i, 4)):
                if best is None:
                    best = k + 1
                break
    return best


def _pitched(a: dict, j: int) -> bool:
    """Bar j carries a melody or a voice (from the stem maps): the parts that have a key."""
    return _bar(a, "sb_other", j, 0.0) >= 0.5 or _v(a, j) >= VOCAL_ON


def _melody_overlap(a: dict, b: dict, j: int, eb: int, n: int, a_out: int, b_in: int = 1) -> int | None:
    """Bars where both melodies or voices are heard (keys only clash there). None: no stem maps."""
    if not (a.get("sb_other") and b.get("sb_other")):
        return None
    return sum(1 for k in range(b_in, min(n, a_out)) if _pitched(a, j + k) and _pitched(b, eb + k))


HOT_DB = -3.0  # a bar this close to the song's loudest is a high-energy bar (drop, full chorus)
MAX_HOT_BARS = 4  # the rule: two songs are never both at high energy for this many bars while both are heard


def _hot(a: dict, j: int) -> bool:
    return _bar(a, "bar_energy", j, -60.0) >= HOT_DB


def _energy_clash(a: dict, b: dict, j: int, eb: int, n: int, a_out: int, b_in: int = 2) -> int:
    """Bars both songs are audible at high energy, which no EQ can fix. A is heard until bar a_out, B from b_in."""
    return sum(1 for k in range(b_in, min(n, a_out)) if _hot(a, j + k) and _hot(b, eb + k))


def _lvl(a: dict, j: int, n: int) -> float:
    """Average loudness of bars j..j+n-1 relative to the song's loudest (dB, 0 = peak)."""
    xs = [_bar(a, "bar_energy", k, -60.0) for k in range(max(0, j), j + n)]
    xs = [x for x in xs if x > -59]
    return sum(xs) / len(xs) if xs else -12.0


AFTER_BARS = {"drum_swap": 16, "echo_out": 0, "drop_mix": 0,
              "cut_mix": 8, "filter_fade": 8, "acapella_handover": 8, "spinback": 0, "vinyl_brake": 0}


def _energy_flow(a: dict, b: dict, kind: str, j: int, eb: int, n: int, mode: str) -> float:
    """Energy carried through the move: A's level going in against B's in the 8 bars after, shaped by the mode."""
    before = _lvl(a, j - 4, 4)
    end = AFTER_BARS.get(kind, n)
    after = _lvl(b, eb + end, 8)
    d = after - before  # dB: + = the set lifts, - = it drops
    if mode == "peak":
        f = math.exp(min(0.0, d + 1.0) / 3.0)          # keep it high
    elif mode == "warmup":
        f = math.exp(-max(0.0, -d - 1.0) / 4.0) * (1.05 if 0 <= d <= 4 else 1.0)  # gentle rises
    elif mode == "cooldown":
        f = math.exp(-max(0.0, d - 1.0) / 4.0) * (1.05 if -4 <= d <= 0 else 1.0)  # gentle drops
    else:
        f = math.exp(-max(0.0, -d - 2.0) / 4.0) * math.exp(-max(0.0, d - 6.0) / 6.0)  # steady
    # a dead patch: both songs quiet for more than 8 bars of the mix
    dead = sum(1 for k in range(n) if max(_bar(a, "bar_energy", j + k, -60.0), _bar(b, "bar_energy", eb + k, -60.0)) < -9.0)
    if dead > 8:
        f *= math.exp(-(dead - 8) / 6.0)
    return f


def _quiet_loop(a: dict, end_bar: int, min_end: int) -> tuple[int, int]:
    """The section of A to loop for room: 8 (or 4) bars, stripped back, as late as possible, never ending before
    min_end. Returns (start bar, length)."""
    best, best_sc = None, -1e9
    for lb in (8, 4):
        for r1 in range(end_bar, max(min_end, end_bar - 24, lb) - 1, -1):
            r0 = r1 - lb
            if r0 < 0 or (r0 - a.get("phrase_phase", 0)) % 4:
                continue
            voc = max((_v(a, k) for k in range(r0, r1)), default=0.0)
            sc = -3.0 * voc - 0.04 * (end_bar - r1) - (0.3 if lb == 4 else 0.0)
            sc -= 1.0 * sum(1 for k in range(r0, r1) if _hot(a, k)) / lb  # a quieter stretch loops better
            if a.get("sb_other"):
                sc -= 1.5 * _mean(a, "sb_other", r0, lb)
                sc += 0.5 * _mean(a, "sb_drums", r0, lb)
            if sc > best_sc:
                best, best_sc = (r0, lb), sc
    return best or (end_bar - 8, 8)


def _roll_bar(A: Play, j: int) -> bool:
    """Loop roll on A's last bar before j: 1 beat, half, quarter; A is cut at j."""
    if len(A.segments) != 1:
        return False
    a = A.track["a"]
    s0 = bar_src(a, j - 1)
    beat = bar_len(a) / 4
    if s0 <= A.segments[0].src_start + beat:
        return False
    A.segments[0].src_end = s0
    for start, unit, reps in ((s0, beat, 2), (s0 + 2 * beat, beat / 2, 2), (s0 + 3 * beat, beat / 4, 4)):
        for _ in range(reps):
            A.segments.append(Segment(start, start + unit))
    A.layout()
    return True



# ---------------------------------------------------------------- trance, the way trance DJs mix it
# One melody, one kick, one bassline at a time: B enters on its breakdown or build as A's last melody phrase ends,
# or now and then B's drums ride A's breakdown.

MEL_OTHER_DB = -6.0    # the music part within 7 dB of its loud level = melody playing
MEL_VOX_DB = -9.0


def _runs_clean(x: list[bool], min_run: int = 4) -> list[bool]:
    """Keep melodic runs of 4 bars or more: shorter ones are effects, not the melody."""
    y = [False] * len(x)
    k = 0
    while k < len(x):
        if x[k]:
            s = k
            while k < len(x) and x[k]:
                k += 1
            if k - s >= min_run:
                y[s:k] = [True] * (k - s)
        else:
            k += 1
    return y


def _mel(a: dict) -> list[bool]:
    """Per bar: is a melody (lead, chords, voice) playing?"""
    c = a.get("_mel")
    if c is not None and len(c) == a["bars"]:
        return c
    n = a["bars"]
    if a.get("mb_other") and len(a["mb_other"]) >= n:
        mo, mv, va = a["mb_other"], a.get("mb_vocals"), a.get("mb_vabs")
        x = [mo[k] >= MEL_OTHER_DB or bool(mv and va and mv[k] >= MEL_VOX_DB and va[k] >= -42) for k in range(n)]
    else:
        so, sv = a.get("sb_other") or [], a.get("vocals") or []
        x = [(k < len(so) and so[k] >= 0.75) or (k < len(sv) and sv[k] >= VOCAL_ON) for k in range(n)]
        if not so:
            be = a.get("bar_energy") or []
            x = [k < len(be) and be[k] > -6 for k in range(n)]  # no maps: loud = melody (cautious)
    x = _runs_clean(x)
    a["_mel"] = x
    return x


def _on(a: dict, key: str, sb: str, k: int, db: float = -10.0) -> bool:
    v = a.get(key)
    if v and 0 <= k < len(v):
        return v[k] >= db
    s = a.get(sb)
    if s and 0 <= k < len(s):
        return s[k] >= 0.5
    return True


def _kick(a: dict, k: int) -> bool:
    """A kick in this bar: kick hits on at least half its beats (from the song map), else the old maps."""
    ko = a.get("mb_kon")
    if ko and 0 <= k < len(ko):
        return ko[k] >= 0.5
    v, d = a.get("mb_kick"), a.get("sb_drums")
    if v and 0 <= k < len(v):
        return v[k] >= -20 or (bool(d) and k < len(d) and d[k] >= 0.6 and v[k] >= -26)
    return _on(a, "mb_kick", "sb_drums", k)


def _melody_end(a: dict, end_bar: int) -> int:
    """First bar after A's last melodic bar (its outro starts there)."""
    m = _mel(a)
    for k in range(min(end_bar, len(m)) - 1, -1, -1):
        if m[k]:
            return k + 1
    return 0


def _melody_start(b: dict, eb: int) -> int:
    m = _mel(b)
    for k in range(max(0, eb), len(m)):
        if m[k]:
            return k
    return len(m)


def _has_parts(t: dict) -> bool:
    s = t.get("stems")
    return bool(s and "drums" in s and "bass" in s)


def _trance_candidates(A: Play, B: dict, earliest: float, min_src: float, rB: float, end_bar: int) -> list:
    a, b = A.track["a"], B["a"]
    out = []
    steady = A.steady_from - 1e-6

    def ok_j(j):
        return 0 <= j < end_bar and bar_src(a, j) >= steady and A.out_time(bar_src(a, j), 0) >= earliest

    cs = camelot_score(a.get("key"), b.get("key"))
    keyf = 0.8 + 0.2 * cs
    eb = _intro_entry(b)  # may be negative: B starts late so its phrases line up with A's
    iB = _melody_start(b, max(eb, 0))
    b_end = b.get("audible_end_bar", b["bars"])
    if iB >= b_end - 24:
        return []  # no melodic body found in B: not a song to mix this way
    kb_nat = next((k - eb for k in range(max(eb, 0), iB + 1) if _kick(b, k)), iB - eb)
    oA = _melody_end(a, end_bar)
    # A plays out: B enters on its breakdown or build as A's last melody phrase ends, then builds to its drop.
    # One melody at a time; A's drums-only tail fades.
    if end_bar - oA < 8:  # (not for an A with a real outro)
        b_drops = [d for d in _drops(b) if d >= 8]
        lim = int(0.45 * b_end)
        cands_b = []
        # exact map sections when B has them: an 8-bar phrase can start a bar or two inside the section before
        segs = b.get("sections") or b["phrases"]
        bd = next((p["bar"] for p in segs if p["label"] == "breakdown" and 8 <= p["bar"] <= lim
                   and any(p["bar"] < d <= p["bar"] + 64 for d in b_drops)), None)
        if bd is not None:
            cands_b.append((bd, "breakdown", 1.0))
        bu = next((p["bar"] for p in segs if p["label"] == "build" and 4 <= p["bar"] <= lim), None)
        if bu is not None and (bd is None or bu < bd):
            cands_b.append((bu, "build", 0.95))
        S = oA if end_bar - oA <= 8 else end_bar  # where A's melody stops
        beB, beA = b.get("bar_energy") or [], a.get("bar_energy") or []
        a_lvl = sum(beA[max(0, S - 4):S]) / max(1, len(beA[max(0, S - 4):S])) if beA else 0.0

        def lively(E0: int) -> int:
            """Entry in B's breakdown: the first phrase within 7 dB of A's level, else at most 16 bars before the drop."""
            d = next((x for x in b_drops if x > E0), None)
            if d is None or not beB:
                return E0
            for k in range(E0, d - 7):
                if (k - E0) % 4 == 0 and sum(beB[k:k + 4]) / 4 >= a_lvl - 7:
                    return k
            k = max(E0, d - 16)
            return E0 + ((k - E0) // 4) * 4  # stays on the breakdown's own 4-bar lines, never before it
        cands_b = [(lively(E) if what == "breakdown" else E, what, w) for E, what, w in cands_b]
        for E, what, w in cands_b:
            lead_ = 4 if a_lvl >= -5 else 2
            if what == "breakdown" and any(_kick(b, k) for k in range(E, E + lead_ + 2)):
                continue  # B's kick would play under A's: not a breakdown entry
            # B's pads start under A's last bars and swell (longer when A is still loud)
            lead = 4 if a_lvl >= -5 else 2
            if not ok_j(S - lead):
                continue
            sc = 0.95 * w * keyf
            out.append((sc, "trance_swap", S - lead, {"eb": E, "rB": rB, "n": max(0, end_bar - S), "what": what,
                                                       "lead": lead, "entry": what, "clash": 0.0}))
    # energy carries through: B's 8 bars after taking over, against A just before
    beA_, beB_ = a.get("bar_energy") or [], b.get("bar_energy") or []
    if beA_ and beB_:
        def lvl(be, x, y):
            seg = be[max(0, x):max(0, y)]
            return sum(seg) / len(seg) if seg else 0.0
        rescored = []
        for sc, kind, j, prm in out:
            dip = lvl(beA_, j - 4, j) - lvl(beB_, prm["eb"], prm["eb"] + 8)
            rescored.append((sc * max(0.5, 1.0 - 0.04 * max(0.0, dip - 5.0)), kind, j, prm))
        out = rescored
    # breakdown mix (now and then, keys in tune): B's drums under A's breakdown, its melody where A would drop
    if cs >= 0.8 and iB - eb >= 16 and kb_nat <= 2 and oA > 0:
        k = 8
        while k < min(oA, end_bar) - 8:
            if not _kick(a, k) and not _kick(a, k + 1):
                s = k
                while k < end_bar and not _kick(a, k):
                    k += 1
                D = k  # A's kick returns here: its drop
                if D - s >= 12 and D < oA - 8 and D in set(_phrase_starts(a)):
                    for L in (32, 24, 16):
                        if L > iB - eb or L > D - s + 2:
                            continue
                        j = D - L
                        if not ok_j(j) or bar_src(a, j) < min_src:
                            continue
                        if any(_mel(b)[q] for q in range(max(eb, 0), eb + L)):
                            continue
                        sc = 0.32 * keyf * (0.8 + 0.2 * L / 32)
                        out.append((sc, "breakdown_mix", j, {"eb": eb, "rB": rB, "n": L, "D": L, "Li": iB - eb,
                                                             "entry": "intro", "clash": 0.0}))
                        break
            k += 1
    return out


def _fade_db(curve, t0: float, t1: float, db0: float, db1: float, steps: int = 16, off_at_end: bool = False):
    """A level change linear in dB (heard as even); off_at_end: silence after the last step."""
    for i in range(steps + 1):
        x = i / steps
        curve.add(t0 + (t1 - t0) * x, 10 ** ((db0 + (db1 - db0) * x) / 20))
    if off_at_end:
        curve.add(t1 + 0.02, 0.0)


def _eq_db_cross(curve, t0: float, t1: float, rising: bool, floor: float = KILL_DB, steps: int = 12):
    """An EQ band (in dB) crossing like an equal-power fader: two kicks handing over never dip or pile up."""
    for i in range(steps + 1):
        x = i / steps
        g = math.sin(x * math.pi / 2) if rising else math.cos(x * math.pi / 2)
        curve.add(t0 + (t1 - t0) * x, max(floor, 20 * math.log10(max(g, 1e-4))))


def _kick_attacks(P: Play, t0: float, dur: float, beat: float):
    """Attack time (set seconds) of the kick nearest each beat in P's drum part, None where unclear."""
    import subprocess
    import numpy as np
    sr = 22050
    path = P.stem_paths["drums"] if (P.stem_paths and "drums" in P.stem_paths) else P.path
    seg = P.segments[P.seg_at(t0 + 0.05)]
    seg_end = seg.out_start + P.seg_len(seg)
    dur = min(dur, seg_end - t0 - 0.06)  # a helper loop: stay inside one pass
    if dur < 4 * beat:
        return None
    a0 = t0 - 0.06
    s0 = P.src_time(a0)
    r = P.ratio_at(s0)
    raw = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-ss", f"{max(0.0, s0):.4f}", "-t", f"{(dur + 0.12) * r:.3f}",
                          "-i", path, "-ac", "1", "-ar", str(sr), "-f", "f32le", "-"], capture_output=True, timeout=20).stdout
    y = np.frombuffer(raw, np.float32)
    if len(y) < sr:
        return None
    hop, nfft = 16, 512
    fr = np.lib.stride_tricks.sliding_window_view(y, nfft)[::hop] * np.hanning(nfft)
    Pw = np.abs(np.fft.rfft(fr, axis=1)) ** 2
    f = np.fft.rfftfreq(nfft, 1 / sr)
    low = 10 * np.log10(Pw[:, (f > 35) & (f < 140)].sum(1) + 1e-10)
    lag = 6  # rise over ~4 ms: a kick's attack
    on = np.maximum(low - np.concatenate([np.full(lag, low[0]), low[:-lag]]), 0)
    t = a0 + (np.arange(len(on)) * hop + nfft / 2 - lag * hop / 2) / sr / r + (max(0.0, -s0)) / r
    out = []
    k = 0
    while t0 + k * beat < t0 + dur:
        b = t0 + k * beat
        m = (t > b - 0.045) & (t < b + 0.045)
        if m.sum() > 4 and on[m].max() >= 2.5:
            out.append(float(t[m][int(np.argmax(on[m]))]))  # the steepest rise: where the ear hears the hit
        else:
            out.append(None)
        k += 1
    return out


def _hit_offset(ks: list | None, t0: float, beat: float):
    """A deck's kick offset from the beat grid (s) and the share of kicks that agree (ignores stray hits)."""
    import numpy as np
    if not ks:
        return None
    d = np.array([x - (t0 + i * beat) for i, x in enumerate(ks) if x is not None])
    if len(d) < 6:
        return None
    best = max(d, key=lambda c: int(np.sum(np.abs(d - c) <= 0.004)))
    inl = d[np.abs(d - best) <= 0.006]
    if len(inl) < max(6, 0.4 * len(d)):
        return None
    return float(np.median(inl)), len(inl) / len(ks)


def _kick_offset(A: Play, ta: float, Bdeck: Play, dur: float, beat: float = 0.0):
    """How late B's kicks land behind A's over [ta, ta+dur] (s) and how sure (0..1); (0, 0) when unsure.
    Catches the 10-25 ms some song grids are off."""
    try:
        if beat <= 0:
            return 0.0, 0.0
        oa = _hit_offset(_kick_attacks(A, ta, dur, beat), ta, beat)
        ob = _hit_offset(_kick_attacks(Bdeck, ta, dur, beat), ta, beat)
        if oa is None or ob is None or abs(ob[0] - oa[0]) > 0.045:
            return 0.0, 0.0
        return ob[0] - oa[0], min(oa[1], ob[1])
    except Exception:  # noqa: BLE001
        return 0.0, 0.0


def _kick_lag(ref: Play, probe: Play, T_end: float, bar: float, t_lo: float, after: bool,
              sure: list | None = None) -> float:
    """B's kick lag just before the handover at T_end, from 4-bar looks; the cleanest wins unless they agree."""
    looks = []
    for t0 in (T_end - 4 * bar, T_end - 8 * bar) + ((T_end,) if after else ()):
        if t0 < t_lo - 0.01:
            continue
        lag, q = _kick_offset(ref, t0, probe, 4 * bar, bar / 4)
        if q > 0:
            looks.append((lag, q))
    if not looks:
        return 0.0
    for i in range(len(looks)):  # two looks that agree settle it (the one nearest the handover first)
        for k in range(i + 1, len(looks)):
            if abs(looks[i][0] - looks[k][0]) <= 0.005:
                if sure is not None:
                    sure.append(True)  # two looks agree: the grids hold steady across the blend
                return (looks[i][0] + looks[k][0]) / 2
    # no two agree: trust a lone reading only when small (a big one is likely a hat or a fill)
    best = max(looks, key=lambda x: x[1])[0]
    return best if abs(best) <= 0.010 else 0.0


def _shift(P: Play, dt: float):
    P.out_start += dt
    P.layout()


# B's kicks are lined up with A's before every beat-matched overlap, and what is left is logged
SYNC_SKIP = {"echo_out", "cut_mix", "fade", "filter_fade", "drop_mix", "spinback", "vinyl_brake"}
NO_OVERLAP_W = 0.35  # what such a move counts when the next song is chosen
SYNC_BAD_MS = 18.0  # still this far apart after the fix: the DJ plans the mix again without an overlap
SYNC_WARN_MS = 10.0


def _b_drums(Bp: Play, t0: float, t1: float) -> Play | None:
    """The deck that carries B's drums over [t0, t1]: B itself (read as its drums stem) or a helper drums deck."""
    drums = (Bp.track.get("stems") or {}).get("drums")
    for d in [Bp] + list(Bp.extras or []):
        if d.out_start > t0 + 0.01 or d.out_end < t1 - 0.01:
            continue
        if d is Bp:
            if not (Bp.stem_paths and "drums" in Bp.stem_paths):
                return Bp  # not in parts: read the whole song (the kick is most of its low end)
            return Play(track=Bp.track, path=Bp.stem_paths["drums"], ratio=Bp.ratio, out_start=Bp.out_start,
                        segments=[Segment(s.src_start, s.src_end) for s in Bp.segments], tempo=list(Bp.tempo))
        if d.track is Bp.track and drums and d.path == drums:
            return d
    return None


def _sync_landing(A: Play, Bp: Play, info: dict) -> None:
    """Moves with little or no overlap: B's first kicks must fall where A's would have. Compares each song's kicks
    with its own beat grid, A before it leaves and B from where it lands, and shifts B by the difference."""
    a, b = A.track["a"], Bp.track["a"]
    T_b = info.get("t_swap")
    if T_b is None or info["type"] in ("fade", "filter_fade") or info.get("a_bar") is None:
        info["sync"] = "no shared beat"
        return
    beat = bar_len(a) / 4 / A.ratio_at(bar_src(a, info["a_bar"]))
    beat_b = bar_len(b) / 4 / Bp.ratio
    if min(abs(beat_b * m / beat - 1) for m in (0.5, 1, 2)) > 0.002:
        info["sync"] = "no shared beat"  # B lands at its own tempo
        return

    def off(P: Play, bars, beat):
        for j in bars:
            s = bar_src(P.track["a"], j)
            if j < 0 or s < P.segments[0].src_start or s + 8 * bar_len(P.track["a"]) > P.segments[0].src_end:
                continue
            t = P.out_time(s, 0)
            r = _hit_offset(_kick_attacks(P, t, 32 * beat, beat), t, beat)
            if r is not None:
                return r[0]
        return None

    ja = int(info["a_bar"])
    jb = max(0, round((Bp.src_time(T_b) - b["downbeat"]) / bar_len(b)))
    oa, ob = off(A, (ja - 10, ja - 18), beat), off(Bp, (jb, jb + 8), beat_b)
    if oa is None or ob is None or abs(ob - oa) > 0.045:
        info["sync"] = "unsure"
        return
    if abs(ob - oa) > 0.002:
        for d in [Bp] + [d for d in (Bp.extras or []) if d.track is Bp.track]:
            _shift(d, oa - ob)
    info.update(kick_off_ms=round((ob - oa) * 1000, 1), kick_left_ms=0.0, sync="landing")


def _sync_kicks(A: Play, Bp: Play, info: dict) -> None:
    """Measure the kick gap before the handover, shift B (and its helper decks) to close it, measure again,
    and log mixes still over SYNC_WARN_MS."""
    try:
        if info.get("type") in SYNC_SKIP or info.get("type") == "acapella_handover":
            return _sync_landing(A, Bp, info)
        T0, Te = info.get("t_start"), info.get("t_swap") or info.get("t_end")
        if T0 is None or Te is None:
            return
        Te = min(Te, A.out_end - 0.05)
        bar = bar_len(A.track["a"]) / A.ratio_at(A.src_time(Te))
        if Te - T0 < 3.99 * bar:
            return _sync_landing(A, Bp, info)  # too short to measure while both play
        probe = _b_drums(Bp, Te - 4 * bar, Te)
        if probe is None:
            return _sync_landing(A, Bp, info)
        off = _kick_lag(A, probe, Te, bar, max(T0, probe.out_start), after=False)
        if abs(off) > 0.045:
            off = 0.0
        if off:
            decks = [Bp] + [d for d in (Bp.extras or []) if d.track is Bp.track]
            for d in decks + ([probe] if probe not in decks else []):
                _shift(d, -off)
        info["kick_off_ms"] = round(off * 1000, 1)
        # second pass for the last few ms: only when two looks agree (or one is small) and the shift stays small
        off2 = _kick_lag(A, probe, Te, bar, max(T0, probe.out_start), after=False)
        if 0.002 < abs(off2) <= 0.03:
            decks = [Bp] + [d for d in (Bp.extras or []) if d.track is Bp.track]
            for d in decks + ([probe] if probe not in decks else []):
                _shift(d, -off2)
            info["kick_off_ms"] = round((info.get("kick_off_ms") or 0) + off2 * 1000, 1)
        lag, q = _kick_offset(A, Te - 4 * bar, probe, 4 * bar, bar / 4)
        info["kick_left_ms"] = round(lag * 1000, 1) if q > 0 else None
        info["sync"] = "checked"
        if q <= 0 and not info.get("kick_off_ms"):  # not clear while both play: compare each song with its own grid
            return _sync_landing(A, Bp, info)
        if q > 0 and abs(lag) * 1000 > SYNC_WARN_MS:
            log.warning("beat sync: %s %s -> %s still %.0f ms apart after a %.0f ms fix", info.get("type"),
                        A.track.get("title"), Bp.track.get("title"), lag * 1000, info.get("kick_off_ms") or 0)
    except Exception:  # noqa: BLE001
        log.debug("beat sync check failed", exc_info=True)


def _trance_swap(A: Play, B: dict, j: int, prm: dict):
    """A plays its last melody phrase out; B's breakdown (or build) swells from under it, without bass, into B's
    drop. A's last beat echoes away, a drums-only tail thins and fades."""
    b = B["a"]
    rB, E, n, lead = prm["rB"], prm["eb"], prm["n"], prm.get("lead", 2)
    T0, bar_out, beat_out = _times(A, j)
    t = lambda k: T0 + k * bar_out  # noqa: E731
    TS = t(lead)  # A's melody ends here
    tail = max(2, n)
    Bp = _new_b(B, rB, T0, E, 24 + lead, breakdown_glide=True)
    # B: from far under A to -12 dB as A's phrase ends, then full over 2 bars; no low end until A is gone
    Bp.gain.add(T0 - 0.01, 0.0)
    _fade_db(Bp.gain, T0, TS - bar_out, -30, -10, steps=12)
    _fade_db(Bp.gain, TS - bar_out, TS, -10, -3, steps=8)  # nearly full as A's phrase ends: no hole
    _fade_db(Bp.gain, TS, TS + bar_out, -3, 0, steps=6)
    Bp.low.add(T0 - 0.01, KILL_DB)
    Bp.low.add(TS - 0.01, KILL_DB)
    _eq_db_cross(Bp.low, TS, TS + bar_out, rising=True)
    if _has_parts(B):
        Bp.stem_win = (bar_src(b, E), bar_src(b, E + lead + tail + 2))
        Bp.stem_w.add(T0 - 0.01, 1.0)
        Bp.bass_g.add(T0 - 0.01, 0.0)
        Bp.bass_g.add(t(lead + n) - 0.01, 0.0)
        _eq_power(Bp.bass_g, t(lead + n), t(lead + n + 1), rising=True, steps=10)
        Bp.stem_w.ramp(t(lead + n + 1) + 0.05, t(lead + n + 1) + 0.1, 1.0, 0.0)
    # A: untouched to its phrase end, last beat echoes over 4 bars, the rest thins and fades
    A.echo_delay, A.echo_fb = beat_out, 0.5
    A.echo.add(TS - beat_out - 0.01, 0.0)
    A.echo.ramp(TS - beat_out, TS - 0.02, 0.0, 0.7)
    A.echo.add(TS + 0.02, 0.0)
    A.echo_hp.add(TS - beat_out, 200.0)
    A.echo_ret.add(TS, 0.7)
    A.echo_ret.ramp(TS, TS + 4 * bar_out, 0.7, 0.0)
    A.gain.add(TS - 0.01, A.gain.at(TS))
    _fade_db(A.gain, TS, TS + tail * bar_out, 0.0, -36.0, steps=14, off_at_end=True)
    A.hp.add(TS, 10.0)
    _log_sweep(A.hp, TS, TS + tail * bar_out, 15.0, 300.0, steps=10)
    A.truncate(TS + tail * bar_out + 0.05)
    A.tail_s = 4 * bar_out + 1.0
    Bp.main_from = Bp.src_time(TS + tail * bar_out)
    what = "its breakdown" if prm.get("what") == "breakdown" else "its build"
    desc = (f"{lead + tail} bars · A plays its last melody phrase out while B's {what[4:]} swells in under it, "
            f"B takes over as A's phrase ends and builds into its drop · A's last beat echoes away")
    return Bp, {"type": "trance_swap", "bars": lead + tail, "t_start": T0, "t_swap": TS, "t_end": TS + tail * bar_out,
                "ratio": rB, "a_bar": j, "vfix": "parts", "desc": desc}


def _breakdown_mix(A: Play, B: dict, j: int, prm: dict):
    """B's drums ride A's kickless breakdown; B's first melodic bar lands where A would drop."""
    b = B["a"]
    rB, L, eb = prm["rB"], prm["n"], prm["eb"]
    T0, bar_out, beat_out = _times(A, j)
    t = lambda k: T0 + k * bar_out  # noqa: E731
    TD = t(L)
    Bp = _new_b(B, rB, T0, eb, L + 8, breakdown_glide=True)
    rise = min(8, L // 2)
    Bp.gain.add(T0 - 0.01, 0.0)
    _fade_db(Bp.gain, T0, t(rise), -36, -6)
    _fade_db(Bp.gain, t(rise), TD, -6, 0, steps=12)
    if _has_parts(B):
        Bp.stem_win = (bar_src(b, eb), bar_src(b, eb + L + 2))
        Bp.stem_w.add(T0 - 0.01, 1.0)
        Bp.bass_g.add(T0 - 0.01, 0.0)
        Bp.bass_g.add(TD - bar_out - 0.01, 0.0)
        _eq_power(Bp.bass_g, TD - bar_out, TD, rising=True, steps=10)
        Bp.stem_w.ramp(TD + bar_out, TD + bar_out + 0.05, 1.0, 0.0)
    else:
        Bp.low.add(T0 - 0.01, -12.0)
        Bp.low.add(TD - bar_out - 0.01, -12.0)
        _eq_db_cross(Bp.low, TD - bar_out, TD, rising=True, floor=-12.0)
    # A: breakdown and build play out, the last 4 bars thin, gone on the line with a high-passed echo
    A.hp.add(t(L - 4), 10.0)
    _log_sweep(A.hp, t(L - 4), TD, 15.0, 220.0, steps=10)
    A.echo_delay, A.echo_fb = beat_out, 0.45
    A.echo.add(TD - beat_out - 0.01, 0.0)
    A.echo.ramp(TD - beat_out, TD - 0.02, 0.0, 0.8)
    A.echo.add(TD + 0.02, 0.0)
    A.echo_hp.add(TD - beat_out, 300.0)
    A.echo_ret.add(TD, 0.8)
    A.echo_ret.ramp(TD, TD + 2 * bar_out, 0.8, 0.0)
    A.gain.add(TD - beat_out / 2 - 0.01, A.gain.at(TD - beat_out / 2))
    _fade_db(A.gain, TD - beat_out / 2, TD + beat_out / 2, 0.0, -30.0, steps=6, off_at_end=True)
    A.truncate(TD + beat_out)
    A.tail_s = 2 * bar_out + 1.0
    Bp.main_from = Bp.src_time(TD)
    return Bp, {"type": "breakdown_mix", "bars": L, "t_start": T0, "t_swap": TD, "t_end": TD, "ratio": rB, "a_bar": j,
                "vfix": "parts",
                "desc": f"{L} bars · B's drums ride A's breakdown, B's melody lands where A would have dropped"}


def _candidates(A: Play, B: dict, earliest: float, length: str, soon: bool, mode: str, last_types: list[str]):
    """All feasible (score, kind, j, params) for mixing A into B."""
    a, b = A.track["a"], B["a"]
    rA = A.ratio_at(A.steady_from)
    play_bpm = a["bpm"] * rA
    rB = play_bpm / b["bpm"]
    beat_ok = a["bpm_conf"] >= BEAT_CONF and b["bpm_conf"] >= BEAT_CONF and abs(rB - 1) <= MAX_STRETCH
    a_grid = a["bpm_conf"] >= 0.4
    end_bar = min(a["audible_end_bar"], int((A.segments[0].src_end - a["downbeat"]) // bar_len(a)))
    L = LENGTHS.get(length, 150.0) * random.uniform(0.85, 1.15)
    main_from = max(A.main_from, A.segments[0].src_start)
    target = min(main_from + L * rA, bar_src(a, end_bar))
    if is_trance(A.track) and is_trance(B) and length != "full":
        # trance mixes take a minute: aim the exit so a 32-bar blend still fits before A's end
        target = max(main_from, min(target, bar_src(a, max(0, end_bar - 36))))
    # the exit window opens at 70% of the chosen length; "full": only A's last 32 bars
    if soon:
        min_src = main_from
    elif length == "full":
        min_src = bar_src(a, end_bar - 32)
    else:
        min_src = min(main_from + 0.7 * L * rA, target)
    # ...and at least 24 bars before A's end, so a late or short song never needs a loop to make room
    min_src = max(main_from, min(min_src, bar_src(a, end_bar - 24)))
    steady = A.steady_from - 1e-6
    if is_trance(A.track) and is_trance(B) and beat_ok and not soon:
        tc = _trance_candidates(A, B, earliest, min_src, rB, end_bar)
        # trance moves leave after A's peak too, not in the middle of it
        tc = [(sc * _peak_exit(a, j, kind, prm.get("n") or 0, end_bar), kind, j, prm) for sc, kind, j, prm in tc]
        if tc:
            return tc, beat_ok, rB

    def out_of(j):
        return A.out_time(bar_src(a, j), 0)

    if soon:  # skip: still only on 32-beat phrase boundaries (the next few)
        js = [j for j in _phrase_starts(a) if j < end_bar and out_of(j) >= earliest and bar_src(a, j) >= steady][:3]
    else:
        js = [j for j in _phrase_starts(a) if j < end_bar and out_of(j) >= earliest and bar_src(a, j) >= steady
              and bar_src(a, j) >= min_src]
    entries = _b_entries(b)
    # house: the classic house moves, steadier pacing (few drop/cut mixes)
    house = is_house(A.track) and is_house(B)
    # trance: long blends in key, one bassline at a time, breakdowns as mix points, few cuts or echoes
    trance = is_trance(A.track) and is_trance(B)
    trance_w = {"trance_blend": 1.5, "eq_blend": 0.5, "long_blend": 1.0, "filter_blend": 0.7, "drop_mix": 0.9,
                "cut_mix": 0.2, "echo_out": 0.3}
    a_short, b_radio = is_short(a), no_intro(b) and (is_short(b) or not is_dance(B))
    open_fmt = not (is_dance(A.track) and is_dance(B))
    a_last_peak = max((k for k in range(1, end_bar) if _label(a, k - 1) in ("drop", "full")
                       and _label(a, k) not in ("drop", "full")), default=None)
    house_w = {"seamless_blend": 1.4 if mode in ("warmup", "cooldown") else 1.1,
               "eq_swap": 1.4 if mode == "peak" else (0.6 if mode in ("warmup", "cooldown") else 1.0),
               "eq_blend": 0.9, "filter_blend": 0.8, "drop_mix": 0.3, "cut_mix": 0.3}
    # B should still have a fair part to play after it comes in
    need = 24 if length == "short" else 40 if length == "medium" else 56
    if trance and length != "short":
        need = max(need, 72)  # trance: a 32-bar blend in, room to play, and a 32-bar blend out
    b_entries = _b_entry_list(b, need)
    out = []

    def fit(j):
        if soon:
            return math.exp(-max(0.0, out_of(j) - earliest) / 20.0)
        if length == "full":
            return 0.5 + 0.5 * max(0.0, 1 - (end_bar - j) / 32)
        return math.exp(-(((bar_src(a, j) - target) / (0.2 * L * rA)) ** 2))

    def exit_short(j):
        """A short song leaves best right after its last big section (its last drop or chorus ends)."""
        if not a_short or a_last_peak is None:
            return 1.0
        return 1.25 if abs(j - a_last_peak) <= 1 else 1.0

    def variety(kind):
        v = 1.0
        if trance and kind in ("trance_blend", "long_blend"):
            return 0.85 if last_types and last_types[-1] == kind else 1.0  # trance sets are blend after blend
        if last_types and last_types[-1] == kind:
            v *= 0.35
        if len(last_types) > 1 and last_types[-2] == kind:
            v *= 0.7
        return v

    phrase_start = set(_phrase_starts(a))
    a_drops = set(_drops(a))
    for j in js:
        on_phrase = j in phrase_start
        lab = _label(a, j)
        prev_lab = _label(a, j - 1) if j > 0 else "intro"
        f = fit(j)
        if f < 0.02:
            continue
        if beat_ok:
            # ---- blends (need room on A): B may come in on any phrase that suits
            kinds = [("eq_blend", 16), ("eq_blend", 32), ("eq_blend", 8), ("filter_blend", 16), ("long_blend", 32),
                     ("long_blend", 16)]
            if house:
                kinds += [("seamless_blend", 16), ("seamless_blend", 32), ("eq_swap", 16)]
            if trance:
                kinds += [("trance_blend", 16), ("trance_blend", 32), ("trance_blend", 64), ("long_blend", 64)]
            for kind, n in kinds:
                if soon and (n > 8 and kind == "eq_blend" or kind in ("long_blend", "seamless_blend", "eq_swap", "trance_blend")):
                    continue
                if soon and kind == "filter_blend":
                    n = 8
                if j + n > end_bar or not on_phrase:
                    continue
                key_clash = not keys_ok(a.get("key"), b.get("key"))
                off16 = trance and n >= 16 and (j - a.get("phrase_phase", 0)) % 16 != 0
                for eb, elab in b_entries:
                    st = 1.0
                    # A leaves best from a quiet part (its breakdown or outro), not from the middle of its peak
                    if lab in ("breakdown", "outro"):
                        st *= 1.35
                    elif lab in ("build", "intro"):
                        st *= 0.55
                    elif lab == "drop":
                        st *= 0.75
                    elif lab == "full":
                        st *= 0.85
                    # B enters early in its song: late entries count less
                    st *= _late_pen(b, eb)
                    # what B does during the mix: quiet entries blend best; never enter on a drop
                    if elab == "drop" or elab == "full":
                        continue
                    st *= {"intro": 1.0, "breakdown": 1.05, "build": 0.9, "body": 0.8, "outro": 0.3}.get(elab, 0.8)
                    nd = _next_drop_after(b, eb)
                    swap = (nd - eb) if nd is not None and 4 <= nd - eb < n else n // 2
                    if nd is not None:
                        dist = nd - eb
                        # B's drop at the bass swap or as A leaves is best, but only if A has gone quiet by then
                        a_quiet_then = dist >= n or not _hot(a, j + dist)
                        if dist in (n // 2, n) and a_quiet_then:
                            st *= 1.3
                        elif dist < n and not a_quiet_then and not (kind == "trance_blend" and dist == swap
                                                                     and n // 4 <= dist and dist % 4 == 0):
                            continue  # B's drop inside the blend on top of A still going: the intro is too short
                            # (a trance blend whose swap is B's drop is fine: A is down to its drums by then)
                        else:
                            st *= 1.05 if dist == swap else (0.9 if dist > n else 0.75)
                    else:
                        st *= 0.6
                    # both songs at high energy at once while both are heard: the clash a listener hears
                    a_out = {"trance_blend": swap + 2, "seamless_blend": n - 4 if n > 12 else n - 2, "eq_blend": int(0.75 * n),
                             "filter_blend": int(0.8 * n)}.get(kind, n)
                    hot_bars = _energy_clash(a, b, j, eb, n, a_out)
                    if hot_bars >= MAX_HOT_BARS:
                        continue  # two peaks on top of each other: never
                    st *= math.exp(-hot_bars / 2.5)
                    # phrasing we can't trust shortens nothing but makes structural bets (drops) count less
                    st *= 0.75 + 0.25 * min(a.get("phrase_conf", 0.5), b.get("phrase_conf", 0.5))
                    a_inside = [d for d in a_drops if j < d < j + n]
                    if a_inside:  # A drops during the mix: only as a double drop on the swap
                        st *= 1.25 if (a_inside == [j + swap] and nd is not None and nd - eb == swap) else 0.3
                    if kind == "long_blend":
                        # faders only: two quiet parts, and B's drop never inside the blend
                        quiet_a = lab in QUIET and (_phrase_at(a, j) or {}).get("bass", 0) < -6
                        quiet_b = (_phrase_at(b, max(eb, 0)) or {}).get("bass", 0) < -6
                        if not quiet_a or (nd is not None and nd - eb < n):
                            continue
                        st *= 1.1 if quiet_b else 0.7
                    if trance:
                        # A leaves from its outro, breakdown or a 16-bar line, not from its peak
                        if n >= 32:  # a long blend may start under A's last drop: B's intro drums ride
                            # it, the leads swap as A reaches its outro (how trance DJs bring the next one in)
                            st *= {"outro": 1.3, "breakdown": 1.2, "body": 1.0, "build": 0.7, "full": 0.95,
                                   "drop": 0.85}.get(lab, 0.9)
                        else:
                            st *= {"outro": 1.3, "breakdown": 1.2, "body": 1.0, "build": 0.6, "full": 0.7,
                                   "drop": 0.45}.get(lab, 0.8)
                        if elab == "breakdown" and lab not in ("outro", "breakdown"):
                            st *= 0.6  # B's pads and melody over A's full melody: two melodies
                        if n == 8:
                            st *= 0.2   # 14 seconds is a cut, not a trance blend
                        if off16:
                            st *= 0.6   # trance melodies run in 16-bar lines: a long blend starts on one
                    if trance and kind == "trance_blend":
                        st *= {16: 0.3, 32: 1.3, 64: 1.35}.get(n, 1.0)  # trance breathes: a minute or more
                    if n >= 32 and trance:
                        # long trance blend: A's quiet part into B's intro or breakdown, B's drop at the swap or after
                        ok = lab in ("breakdown", "outro", "body", "build", "full") and elab in ("intro", "breakdown", "build")
                        st *= (1.15 if n == 32 else 1.0) if ok else 0.4
                    elif n == 32:
                        st *= 1.1 if (lab == "outro" and elab == "intro" and _intro_len(b, eb) >= 32) else 0.45
                    if n == 8 and not soon:
                        st *= 0.6
                    if house:
                        st *= house_w.get(kind, 1.0)
                    if trance:
                        st *= trance_w.get(kind, 1.0)
                    st *= exit_short(j)
                    if length == "full" and elab != "intro":
                        st *= 0.5
                    if trance and kind != "trance_blend":
                        # trance: two leads or voices may overlap only if the stem maps show they never meet
                        mo_t = _melody_overlap(a, b, j, eb, n, a_out)
                        if mo_t is None or mo_t > 0:
                            continue
                    if trance and kind == "trance_blend":
                        st *= _trance_swap_fit(a, b, j, eb, n)
                        if st <= 0:
                            continue
                    keys_note = False
                    if key_clash:
                        # keys only clash where two melodies (or voices) play at once
                        mo = _melody_overlap(a, b, j, eb, n, a_out)
                        if mo is None:  # no stem maps: assume the worst
                            if trance and n > 8:
                                continue  # two trance melodies out of key for more than 8 bars: never
                            st *= 0.35
                        elif mo == 0:
                            keys_note = True  # only drums and bass overlap: the keys never meet
                        elif mo <= 2:
                            st *= 0.5
                        else:
                            if trance and n > 8:
                                continue
                            st *= 0.35  # an echo out does it better
                    st *= _exit_struct(a, j)
                    cl = _clash(a, b, kind, j, eb, n, swap)
                    fk = f
                    if trance and kind == "trance_blend" and not soon:
                        fk = max(f, fit(j + n // 2))  # a long blend is timed by its middle: it may start earlier
                    out.append((TYPE_W[kind] * st * fk * variety(kind) * _vfactor(_eff_clash(cl, kind, A.track, B)), kind, j,
                                {"n": n, "entry": elab, "eb": eb, "rB": rB, "clash": round(cl, 2), "trance": trance,
                                 "keys_note": keys_note}))
            # ---- drum swap (both in 4 parts, keys fit): B's bass and music over A's groove; basses swap on bar 9,
            # drums on B's phrase (bar 17): never two kicks at once
            if (four_stems(A.track) and four_stems(B) and len(A.segments) == 1 and on_phrase and not soon and not trance
                    and j + 16 <= end_bar and keys_ok(a.get("key"), b.get("key"))
                    and _mean(a, "sb_drums", j, 16) >= 0.5):
                for eb, elab in b_entries:
                    if eb < 0 or elab in ("drop", "full", "outro"):
                        continue
                    if _mean(b, "sb_other", eb, 16) + _mean(b, "sb_bass", eb, 16) < 0.5:
                        continue  # B has little music of its own to bring in
                    if _mean(b, "sb_drums", eb + 16, 8) < 0.5:
                        continue  # no drums of B's to swap to
                    hot_bars = _energy_clash(a, b, j, eb, 16, 16)
                    if hot_bars >= MAX_HOT_BARS:
                        continue
                    st = {"intro": 1.0, "breakdown": 1.1, "build": 0.9, "body": 0.8}.get(elab, 0.8)
                    st *= {"breakdown": 1.2, "outro": 1.2, "drop": 0.75, "full": 0.85}.get(lab, 1.0)
                    st *= _late_pen(b, eb)
                    st *= math.exp(-hot_bars / 2.5)
                    nd = _next_drop_after(b, eb)
                    if nd is not None:
                        st *= 1.3 if nd - eb == 16 else (0.5 if nd - eb < 16 else 1.0)  # B drops as its drums land
                    if house or trance:
                        st *= 1.1
                    st *= _exit_struct(a, j) * exit_short(j)
                    out.append((TYPE_W["drum_swap"] * st * f * variety("drum_swap"), "drum_swap", j,
                                {"eb": eb, "rB": rB, "entry": elab, "clash": 0.0}))
            # ---- drop skip: B's intro ends with A's (first) drop; B's breakdown replaces A's second half
            if on_phrase and not soon:
                for jd, L_A, L_B, eb0 in _drop_skip_options(a, b, j, end_bar, need):
                    st = 1.2 if a["duration"] >= 300 else 0.9  # long songs: skip their repeat
                    st *= 1.1 if _label(b, eb0 + L_B) in ("breakdown", "build") else 1.0
                    st *= 1.1 if jd == (_drops(a) or [None])[0] else 0.9
                    a_out = L_B
                    if _energy_clash(a, b, j, eb0, L_B, a_out, 4) >= MAX_HOT_BARS:
                        continue
                    if not keys_ok(a.get("key"), b.get("key")):
                        mo = _melody_overlap(a, b, j, eb0, L_B, a_out)
                        if mo is None or mo > 2:
                            continue
                    st *= 1.1 if trance else (1.0 if house else 0.8)
                    cl = _clash(a, b, "eq_blend", j, eb0, L_B)
                    out.append((TYPE_W["drop_skip"] * st * f * variety("drop_skip") * _vfactor(_eff_clash(cl, "eq_blend", A.track, B)),
                                "drop_skip", j, {"n": L_B, "eb": eb0, "rB": rB, "clash": round(cl, 2), "entry": "intro"}))
            # ---- acapella blend (both in parts, the very same key): B's voice over A's music, then B
            if (on_phrase and not soon and four_stems(A.track) and four_stems(B) and len(A.segments) == 1
                    and j + 12 <= end_bar and _same_key(a.get("key"), b.get("key")) and abs(rB - 1) <= 0.04):
                for eb, elab in b_entries:
                    if eb < 0 or elab == "outro" or _late_pen(b, eb) < 0.6:
                        continue
                    if _mean(b, "vocals", eb, 8) < 0.5 or _mean(a, "sb_other", j, 8) + _mean(a, "sb_drums", j, 8) < 0.8:
                        continue  # B must sing all through, A must have music to sing over
                    if any(j < d < j + 12 for d in a_drops):
                        continue
                    st = 1.0 * _late_pen(b, eb) * exit_short(j) * _exit_struct(a, j)
                    st *= {"full": 1.0, "drop": 0.9, "breakdown": 1.1, "outro": 1.1, "body": 1.0}.get(lab, 0.8)
                    st *= 1.1 if open_fmt else 1.0
                    out.append((TYPE_W["acapella_blend"] * st * f * variety("acapella_blend"), "acapella_blend", j,
                                {"eb": eb, "rB": rB, "entry": elab, "clash": 0.0, "n": 12}))
                    break
            # ---- loop moves: B's hook or vocal teased in on a loop, or A's kick rolled out (B in parts)
            if on_phrase and not soon and len(A.segments) == 1:
                for kind, prm0, sc in _loop_options(A.track, B, j, end_bar, need, a_drops):
                    if trance and kind in ("hook_tease", "vocal_tease"):
                        continue  # a looped hook or voice over a trance lead, then a cut: not trance
                    if kind in ("hook_tease", "vocal_tease") and not keys_ok(a.get("key"), b.get("key")):
                        continue  # a melody or a voice laid over A must be in key
                    fam = 1.4 if trance else (0.5 if house else 0.9)
                    if kind == "hook_tease" and b_radio:
                        fam *= 1.3  # the radio edit without an intro, brought in by its own hook
                    st = sc * fam * exit_short(j) * _exit_struct(a, j)
                    out.append((TYPE_W[kind] * st * f * variety(kind), kind, j, dict(prm0, rB=rB, clash=0.0)))
            # ---- drop mix: A builds into its drop, we cut there and B lands on one of its drops
            if on_phrase and j in a_drops and prev_lab in ("breakdown", "build") and not soon:
                for eb, elab in b_entries:
                    if elab != "drop" or eb < 4 or _label(b, eb - 1) not in ("build", "breakdown", "intro"):
                        continue
                    st = 1.15 if b["energy"] >= a["energy"] - 0.05 else 0.8
                    st *= min(a.get("phrase_conf", 0.5), b.get("phrase_conf", 0.5)) ** 1.5  # needs exact phrasing
                    if house:
                        st *= house_w["drop_mix"]
                    if trance:
                        st *= trance_w["drop_mix"]
                    st *= 1.0 if eb == entries.get("drop") else 0.85  # first drop preferred (more song left)
                    st *= _late_pen(b, eb)
                    cl = _clash(a, b, "drop_mix", j, eb)
                    out.append((TYPE_W["drop_mix"] * st * f * variety("drop_mix") * _vfactor(_eff_clash(cl, "drop_mix", A.track, B)), "drop_mix", j,
                                {"eb": eb, "rB": rB, "clash": round(cl, 2), "trance": trance}))
            # ---- cut mix: both at drops, crossfader chops
            if ("drop" in entries and (on_phrase and (j in a_drops or lab in ("drop", "full"))) and not soon
                    and mode in ("peak", "flow") and a["energy"] >= 0.55 and b["energy"] >= 0.55 and j + 8 <= end_bar):
                pc = min(a.get("phrase_conf", 0.5), b.get("phrase_conf", 0.5)) ** 1.5
                if house:
                    pc *= house_w["cut_mix"]
                if trance:
                    pc *= trance_w["cut_mix"]
                cl = _clash(a, b, "cut_mix", j, entries["drop"])
                out.append((TYPE_W["cut_mix"] * pc * f * variety("cut_mix") * _vfactor(cl), "cut_mix", j,
                            {"eb": entries["drop"], "rB": rB, "clash": round(cl, 2)}))
        # ---- echo out: A leaves one bar before its phrase ends, B drops on the phrase, on a kick
        if a_grid and on_phrase and j >= 3 and out_of(j - 3) >= earliest and bar_src(a, j - 3) >= steady \
                and (soon or bar_src(a, j - 3) >= min_src):
            a_lvl = _bar(a, "bar_energy", j - 2)
            if a_lvl >= -6.0 and lab != "drop":  # not into A's own drop (that is a drop mix)
                key = camelot_score(a.get("key"), b.get("key"))
                b_vin = _vocal_entry(b)
                b_pop = is_short(b) or not is_dance(B)
                cut = _echo_cut(a, j, lambda k: out_of(k - 2) >= earliest and bar_src(a, k - 2) >= steady)

                def _door(eb, elab):
                    if eb < 0:
                        eb += 8
                        elab = _label(b, eb)  # 8 bars on, the "intro" can already be B's main part
                    b_vin_here = eb == b_vin and elab not in ("drop", "full")
                    soft = elab == "breakdown" or b_vin_here  # a breakdown / vocal entry needs sound, not a kick
                    bad = elab == "outro" or (soft and (_bar(b, "bar_energy", eb) < -12 or _bar(b, "bar_energy", eb + 1) < -12)) \
                        or (not soft and (_bar(b, "bar_bass", eb) < -12 or _bar(b, "bar_bass", eb + 1) < -12))
                    return eb, elab, b_vin_here, bad
                # B starts at a beginning (intro, build, breakdown, first vocal), not its drop or main part, if it has one;
                # pop / short songs never on drop or full
                doors = [_door(eb, elab) for eb, elab in b_entries]
                has_soft = any(not d[3] and (d[1] in ("intro", "build", "breakdown") or d[2]) for d in doors)
                for eb, elab, b_vin_here, bad in doors:
                    if bad:
                        continue  # B must come in with a beat: never into silence or a beatless intro
                    if elab in ("drop", "full") and (has_soft or b_pop):
                        continue
                    # B comes in at its intro, build, breakdown or where its vocal starts, not its main part
                    st = {"drop": 0.6, "full": 0.55, "build": 1.15, "intro": 1.1, "breakdown": 1.2, "body": 0.9}.get(elab, 0.8)
                    if b_vin_here:
                        st *= 1.3
                    if b_pop and elab in ("drop", "full"):
                        st *= 0.5  # pop and short songs: intro or build only
                    # an echo out is the tool for pairs that won't blend: keys, tempo, energy, genre
                    if key <= 0.4:
                        st *= 1.6
                    elif key >= 0.85 and beat_ok:
                        st *= 0.6  # they would blend: blend them
                    if not beat_ok:
                        st *= 1.6
                    if abs(b["energy"] - a["energy"]) >= 0.2:
                        st *= 1.25
                    if house and beat_ok:
                        st *= 0.8
                    if trance and beat_ok and key >= 0.85:
                        st *= trance_w["echo_out"]
                    if is_short(b) and eb > 0:
                        st *= _late_pen(b, eb) ** 0.5
                    st *= exit_short(j)
                    a_voc = _last_word(a, cut + 1)  # the word the echo catches, just before the cut
                    b_voc = _v(b, eb) >= VOCAL_ON or _v(b, eb + 1) >= VOCAL_ON
                    if a_voc and not b_voc:
                        st *= 1.4  # A's last word echoes over B's groove: the classic
                    elif a_voc and b_voc:
                        st *= 0.6
                    st *= _exit_ending(a, j, a_voc)
                    cl = _clash(a, b, "echo_out", j, eb)
                    prm = {"entry": elab, "eb": eb, "rB": rB if beat_ok else 1.0, "beat_ok": beat_ok,
                           "clash": round(cl, 2), "a_voc": a_voc, "b_voc": b_voc, "cut": cut}
                    out.append((TYPE_W["echo_out"] * st * f * variety("echo_out") * _vfactor(cl), "echo_out", j, prm))
        # ---- acapella handover: A's singer finishes over B's music
        if (beat_ok and on_phrase and not soon and not trance and four_stems(A.track) and four_stems(B)
                and len(A.segments) == 1 and j + 9 <= end_bar and abs(rB - 1) <= 0.04
                and camelot_score(a.get("key"), b.get("key")) >= 0.85 and _mean(a, "vocals", j, 8) >= 0.5):
            for eb, elab in b_entries:
                if eb < 0 or elab == "outro" or _late_pen(b, eb) < 0.8 or _lvl(a, j, 8) < -10:
                    continue  # B from near its start; a whispered line would drown in its music
                if min(_mean(b, "sb_drums", eb, 8), _mean(b, "sb_other", eb, 8) + _mean(b, "sb_bass", eb, 8)) < 0.5:
                    continue  # B needs a beat and music to carry the voice
                st = _late_pen(b, eb) * exit_short(j) * (1.15 if open_fmt else 1.0)
                st *= {"intro": 1.0, "body": 1.0, "build": 0.8, "breakdown": 0.8}.get(elab, 0.9)
                st *= math.exp(-_mean(b, "vocals", eb, 8))  # little of B's own voice lost
                out.append((TYPE_W["acapella_handover"] * st * f * variety("acapella_handover"), "acapella_handover", j,
                            {"eb": eb, "rB": rB, "entry": elab, "clash": 0.0, "n": 8}))
        # ---- half-time switch: one song at twice the other's tempo, so the beats still line up
        half = _half_ratio(a, b, play_bpm)
        if (half and on_phrase and not soon and j + 8 <= end_bar and four_stems(A.track) and four_stems(B)
                and len(A.segments) == 1 and keys_ok(a.get("key"), b.get("key")) and _mean(a, "sb_drums", j, 8) >= 0.5):
            r2, per = half  # per: bars of B in one bar of A
            n = 8 if play_bpm >= 100 else 4  # about 15 s either way
            # A's kick must run all through it: a breakdown with a few fills leaves a hole
            beat_on = all(_bar(a, "mb_kon", j + k, 0.0) >= 0.5 and (_bar(a, "bar_energy", j + k, -99.0) >= -6) for k in range(n))
            for eb, elab in b_entries if beat_on else ():
                if eb < 0 or elab in ("drop", "full", "outro"):
                    continue
                nb = int(n * per)
                if _mean(b, "sb_other", eb, nb) < 0.4 or min(_bar(b, "sb_drums", eb + nb + k, 0.0) for k in range(4)) < 0.5:
                    continue  # B brings music over A's beat, then a beat of its own to switch to
                both = sum(min(_v(a, j + k), _v(b, eb + int(k * per))) for k in range(n))
                hot = sum(_hot(a, j + k) and _hot(b, eb + int(k * per)) for k in range(1, n))
                if both > 2 or hot >= MAX_HOT_BARS:
                    continue
                st = 2.0 * _late_pen(b, eb) * exit_short(j) * _exit_struct(a, j) * _vfactor(both)
                st *= {"breakdown": 1.2, "outro": 1.2, "drop": 0.7, "full": 0.85}.get(lab, 1.0)
                out.append((TYPE_W["half_time"] * st * f * variety("half_time"), "half_time", j,
                            {"eb": eb, "rB": r2, "per": per, "entry": elab, "clash": round(both, 2), "n": n}))
        # ---- spinback / vinyl brake: a rare stunt before a hard landing, never twice within six mixes
        if (a_grid and on_phrase and j >= 3 and not trance and mode in ("flow", "peak") and a["energy"] >= 0.5
                and not {"spinback", "vinyl_brake"} & set(last_types[-6:])
                and out_of(j - 1) >= earliest and bar_src(a, j - 1) >= steady and (soon or bar_src(a, j - 1) >= min_src)
                and _bar(a, "bar_energy", j - 1) >= -6.0 and lab != "drop"):
            for eb, elab in b_entries:
                if eb < 0 or elab == "outro" or (elab in ("drop", "full") and not is_dance(B)):
                    continue
                if min(_bar(b, "bar_bass", eb), _bar(b, "bar_bass", eb + 1)) < -9 \
                        or min(_bar(b, "bar_energy", eb), _bar(b, "bar_energy", eb + 1)) < -4 \
                        or b.get("sb_drums") and min(_bar(b, "sb_drums", k, 0.0) for k in range(eb, eb + 4)) < 0.5:
                    continue  # B must land with weight, its drums going from the first bar
                st = _late_pen(b, eb) * exit_short(j) * (1.4 if not beat_ok else 0.8)
                st *= 0.5 if _v(a, j - 1) >= VOCAL_ON else 1.0  # not on a sung line
                kind = "vinyl_brake" if b["bpm"] < play_bpm * 0.97 else "spinback"
                out.append((TYPE_W[kind] * st * f * variety(kind), kind, j,
                            {"eb": eb, "rB": rB if beat_ok else 1.0, "beat_ok": beat_ok, "entry": elab, "clash": 0.0, "n": 0}))
        # ---- tempos too far apart: filter fade
        if not beat_ok and a_grid and on_phrase and j + 8 <= end_bar:
            cl = _clash(a, b, "filter_fade", j, 0)
            out.append((TYPE_W["filter_fade"] * f * variety("filter_fade") * _vfactor(cl), "filter_fade", j, {"clash": round(cl, 2)}))
    # energy flow through every move, shaped by the mode; A leaves after its peak, not in the middle of it
    out = [(sc * _energy_flow(a, b, kind, j, prm.get("eb", 0) or 0, prm.get("n", 8), mode)
            * (1.0 if soon else _peak_exit(a, j, kind, prm.get("n") or {"drum_swap": 16}.get(kind, 0), end_bar)), kind, j, prm)
           for sc, kind, j, prm in out]
    return out, beat_ok, rB


PEAK = ("drop", "full")
# how hard each move is held back from leaving A mid-peak: blends and swaps cut its lead mid-line; echo outs
# may leave from a peak; drop and cut mixes are built on A's drop
PEAK_EXIT_PEN = {"echo_out": 0.35, "cut_mix": 0.45, "drop_mix": 1.0,
                 "acapella_handover": 0.5, "spinback": 0.35, "vinyl_brake": 0.35}
PEAK_EXIT_DEFAULT = 0.1
PEAK_END_BONUS = 1.3
PEAK_TAIL_BARS = 16  # a peak that runs (nearly) to A's end: leave in its last 16 bars, not before


def _peak_exit(a: dict, j: int, kind: str, n: int, end_bar: int) -> float:
    """Hold back moves that start inside A's drop or full section while a quieter part is still to come, unless
    the peak ends by mid-move. A small bonus right after a peak."""
    lab = _label(a, j)
    if lab not in PEAK:
        return PEAK_END_BONUS if j > 0 and _label(a, j - 1) in PEAK else 1.0
    k = next((x for x in range(j + 1, end_bar) if _label(a, x) not in PEAK), None)
    if k is None or k + 8 > end_bar:
        # peak to the end (or too short a tail): leave in its last phrases, not halfway
        if j + max(n, 8) >= (k if k is not None else end_bar) - PEAK_TAIL_BARS:
            return 1.0
        return PEAK_EXIT_PEN.get(kind, PEAK_EXIT_DEFAULT) ** 0.5
    if n and k <= j + max(1, n // 2):
        return 1.0  # the peak ends in the first half of the move: A is on its way down as B takes over
    return PEAK_EXIT_PEN.get(kind, PEAK_EXIT_DEFAULT)


def _settle_stems(P: Play):
    """Leave a deck's parts only once all are back at full: they then sum to the original and the switch is
    silent. A part still fading in would jump to full."""
    if not P.stem_win or not P.stem_w.pts:
        return
    seg = P.segments[0]
    t_full = P.out_start
    for c in (P.drums_g, P.bass_g, P.other_g, P.vox):
        if not c.pts:
            continue
        if c.pts[-1][1] < 0.99:  # this part stays down: the deck stays in parts for its whole first segment
            t_full = None
            break
        k = len(c.pts) - 1
        while k > 0 and c.pts[k - 1][1] >= 0.99:
            k -= 1
        t_full = max(t_full, c.pts[k][0])
    pts = P.stem_w.pts
    off = None
    for (t0, v0), (t1, v1) in zip(pts, pts[1:]):
        if v0 > 0.5 and v1 < 0.01:
            off = t0
    if t_full is None:
        if off is not None:
            P.stem_w.pts = [p for p in pts if p[0] < off]
        P.stem_win = (P.stem_win[0], max(P.stem_win[1], seg.src_end))
        return
    if off is not None and off < t_full + 0.02:
        P.stem_w.pts = [p for p in pts if p[0] < off]
        P.stem_w.ramp(t_full + 0.05, t_full + 0.1, 1.0, 0.0)
        off = t_full + 0.05
    t_need = (off if off is not None else t_full) + 0.5
    need = min(seg.src_end, P.src_time(t_need))
    if P.stem_win[1] < need:
        P.stem_win = (P.stem_win[0], need)


# ---- 1.2: never cut a held synth or vocal --------------------------------------------------------
GUARD_OTHER = 0.5    # sb_other at or above this = A's synth/lead is sounding
GUARD_ABRUPT = 0.25  # a drop to silence faster than this (s) is a cut, not a fade


def _abrupt_drop(c, max_s: float = GUARD_ABRUPT):
    """(t_start, t_end) of the last fall of a curve from >=0.9 to <=0.1 that takes at most max_s, else None."""
    pts = c.pts
    hit = None
    for i, (t0, v0) in enumerate(pts):
        if v0 < 0.9:
            continue
        for t1, v1 in pts[i + 1:]:
            if v1 <= 0.1:
                if t1 - t0 <= max_s:
                    hit = (t0, t1)
                break
    return hit


def _held_at(a: dict, A: Play, t: float) -> str | None:
    """'vocal' / 'synth' when A's vocal or lead is still sounding in the bar that ends at output time t."""
    src = A.src_time(t - 0.05)
    bl = bar_len(a)
    j = int((src - a["downbeat"]) / bl) if bl > 0 else -1
    if j < 0:
        return None
    if _v(a, j) >= VOCAL_ON:
        return "vocal"
    if _bar(a, "sb_other", j, 0.0) >= GUARD_OTHER:
        return "synth"
    return None


def _guard_cut(A: Play, info: dict) -> None:
    """If a move cuts A hard while its synth or vocal sounds, let its last beats echo ~2 bars past the cut.
    Skipped when A already has an echo or reverb tail."""
    try:
        a = A.track["a"]
        if A.echo.pts or A.wash.pts or A.echo_delay > 0 or A.spin or info.get("type") == "half_time":
            return
        bar0 = bar_len(a) / A.ratio_at(A.segments[0].src_start)
        found = None
        for c in (A.gain, A.other_g, A.vox):   # A cut, or its lead / vocal stem cut, in under a bar
            d = _abrupt_drop(c, bar0)
            if d and (found is None or d[0] < found[0]):
                found = d
        if found is None:
            return
        t_cut = found[0]
        held = _held_at(a, A, found[1])
        if not held:
            return
        bar_out = bar_len(a) / A.ratio_at(A.src_time(t_cut))
        beat = bar_out / 4
        A.echo_delay, A.echo_fb = beat * 0.75 if held == "synth" else beat, 0.62
        A.echo.add(t_cut - 2 * beat - 0.01, 0.0)
        _eq_power(A.echo, t_cut - 2 * beat, t_cut, rising=True, steps=6)
        A.echo.add(t_cut, 0.8)
        A.echo.add(t_cut + 0.03, 0.8)
        A.echo.add(t_cut + 0.05, 0.0)
        A.echo_hp.add(t_cut - 2 * beat, 150.0)
        A.echo_ret.add(t_cut, 1.0)
        for i in range(1, 9):
            x = i / 8
            A.echo_ret.add(t_cut + 2 * bar_out * x, math.cos(x * math.pi / 2))
        A.wash_rt, A.wash_hp, A.wash_lvl = 1.8, 500.0, 0.5
        A.wash.add(t_cut - 0.01, 0.0)
        A.wash.ramp(t_cut, t_cut + bar_out, 0.0, 0.6)
        A.wash.add(t_cut + 2 * bar_out, 0.0)
        A.tail_s = max(A.tail_s, 2 * bar_out + 2.5)
        info["guard"] = held
        info["desc"] = info.get("desc", "") + f" · A's {held} rings out in an echo instead of being cut"
    except Exception:
        log.exception("guard_cut failed")


def skip_weights(rows, now: float) -> dict[int, float]:
    """rows: (song id, weight 0..1, time). One full early skip: x0.55; halves in 60 days; never under 0.3."""
    tot: dict[int, float] = {}
    for tid, w, at in rows:
        tot[tid] = tot.get(tid, 0.0) + w * 0.5 ** ((now - at) / (60 * 86400))
    return {k: max(0.3, 0.55 ** v) for k, v in tot.items()}


def move_weights(rows) -> dict[str, float]:
    """Move weights from the ratings, oldest first. Good: x1.2 (max 2). Bad: x0.85, two in a row x0.5 (min 0.2)."""
    w: dict[str, float] = {}
    streak: dict[str, int] = {}
    for kind, r in rows:
        if not kind or not r:
            continue
        x = w.get(kind, 1.0)
        if r > 0:
            x, streak[kind] = min(2.0, x * 1.2), 0
        else:
            streak[kind] = streak.get(kind, 0) + 1
            x = max(0.2, x * (0.5 if streak[kind] >= 2 else 0.85))
        w[kind] = x
    return w


def move_summary(rows, now: float, days: float = 7.0) -> list[dict]:
    """rated mixes of the last week per move type, and how each weight moved (rows: type, rating, at)."""
    cut = now - days * 86400
    before = move_weights([(k, r) for k, r, t in rows if (t or 0) < cut])
    after = move_weights([(k, r) for k, r, _ in rows])
    out = []
    for kind in sorted({k for k, r, t in rows if k and r and (t or 0) >= cut}):
        wk = [r for k, r, t in rows if k == kind and r and (t or 0) >= cut]
        was, now_w = before.get(kind, 1.0), after.get(kind, 1.0)
        out.append({"type": kind, "good": sum(r > 0 for r in wk), "bad": sum(r < 0 for r in wk),
                    "was": round(was, 2), "weight": round(now_w, 2), "paused": kind in config.PAUSED_MOVES,
                    "trend": "up" if now_w > was + 0.01 else "down" if now_w < was - 0.01 else "same"})
    out.sort(key=lambda d: d["weight"] - d["was"])
    return out


def _shortlist(A: Play, B: dict, cands: list, avoid=frozenset()) -> list:
    """The candidates that may really play: used to plan a mix and to judge a next song, so both see the same moves."""
    cands = [c for c in cands if c[1] not in config.PAUSED_MOVES and c[1] not in avoid]
    if not (is_trance(A.track) and is_trance(B)):
        return cands
    tm = [c for c in cands if c[1] in ("trance_swap", "breakdown_mix")]
    if tm:
        return tm
    # no clean outro/intro pair: never a melody over a melody (no lead swaps, drop or cut mixes)
    cands = [c for c in cands if c[1] not in ("trance_blend", "drop_mix", "kick_roll", "cut_mix", "long_blend",
                                              "eq_blend", "filter_blend")] or cands
    # trance breathes: a long blend whenever one fits; a cut or echo only when nothing else does
    cands = [c for c in cands if c[1] in ("trance_blend", "drop_skip", "long_blend", "kick_roll")] or cands
    # and the longest that fits well: 32 bars or more (about a minute) whenever one scores close
    big = [c for c in cands if (c[3].get("n") or 0) >= 32]
    return big if big and max(c[0] for c in big) >= 0.4 * max(c[0] for c in cands) else cands


def plan_transition(A: Play, B: dict, earliest: float, force_type: str | None = None, soon: bool = False,
                    length: str = "medium", mode: str = "flow", last_types: list[str] | None = None,
                    weights: dict | None = None, apart: bool = False, avoid: frozenset = frozenset()) -> tuple[Play, dict]:
    """Schedule B against the playing A (A gets automation and is cut). Returns (B play, info).
    apart: only moves whose beats never overlap (the kicks of these two can't be lined up).
    avoid: move types that sounded bad for this pair, in the pre-listen check or to the listener."""
    shift, B0 = 0, B
    if KEY_SHIFT:
        shift, B = _key_shift(A, B, earliest, length, soon, mode, last_types or [])
    cands, beat_ok, rB = _candidates(A, B, earliest, length, soon, mode, last_types or [])
    if force_type:
        cands = [c for c in cands if c[1] == force_type] or cands
    else:
        cands = _shortlist(A, B, cands, avoid)
        if apart:
            cands = [c for c in cands if c[1] in SYNC_SKIP and c[1] != "cut_mix"] or cands
        bm = [c for c in cands if c[1] == "breakdown_mix"]
        if bm and len(bm) < len(cands) and is_trance(A.track) and is_trance(B):
            cands = bm if random.random() < 0.2 else [c for c in cands if c[1] != "breakdown_mix"]
    if weights and not force_type:  # your ratings steer which move wins
        cands = [(c[0] * weights.get(c[1], 1.0),) + tuple(c[1:]) for c in cands]
    if cands:
        # best option per transition type, then a weighted draw: strong options win, but sets stay varied
        best: dict[str, tuple] = {}
        for c in cands:
            if c[1] not in best or c[0] > best[c[1]][0]:
                best[c[1]] = c
        top = sorted(best.values(), key=lambda c: c[0], reverse=True)
        # trance sets want the best blend nearly every time (variety matters less than the long blend)
        keep = 0.6 if (is_trance(A.track) and is_trance(B)) else 0.35
        top = [c for c in top if c[0] >= keep * top[0][0]]
        _, kind, j, prm = random.choices(top, weights=[c[0] ** 2 for c in top])[0]
        builder = {"trance_swap": _trance_swap, "breakdown_mix": _breakdown_mix, "drop_skip": _drop_skip, "acapella_blend": _acapella_blend,
                   "hook_tease": _hook_tease, "vocal_tease": _vocal_tease, "kick_roll": _kick_roll,
                   "trance_blend": _trance_blend, "drum_swap": _drum_swap, "seamless_blend": _seamless_blend, "eq_swap": _eq_swap, "eq_blend": _eq_blend, "filter_blend": _filter_blend, "long_blend": _long_blend,
                   "drop_mix": _drop_mix, "echo_out": _echo_out, "cut_mix": _cut_mix, "filter_fade": _filter_fade,
                   "acapella_handover": _acapella_handover, "half_time": _half_time,
                   "spinback": _spinback, "vinyl_brake": _spinback}[kind]
        prm.setdefault("kind", kind)
        Bp, info = builder(A, B, j, prm)
        _sync_kicks(A, Bp, info)
        info["clash"] = prm.get("clash", 0.0)
        if prm.get("keys_note"):
            info["desc"] += " · keys differ, but only drums and bass overlap"
    elif beat_ok:  # near the end of A with no clean option: blend with a loop to make room
        Bp, info = _eq_blend_loop(A, B, earliest, rB)
    else:
        Bp, info = _crossfade(A, B, earliest, soon)
    _guard_cut(A, info)
    _settle_stems(Bp)
    Bp.pitch = shift
    for d in (Bp.extras or []) + (A.extras or []):  # loops and teases keep the pitch of the song they come from
        if d.path != _noise_file():
            d.pitch = A.pitch if d.track is A.track else shift
    if shift:
        info["key_shift"] = shift
        info["desc"] += f" · B plays a semitone {'up' if shift > 0 else 'down'} ({B0['a']['key']} to {B['a']['key']}) so the keys fit"
    info["name"] = NAMES.get(info["type"], info["type"])
    a, b = A.track["a"], B["a"]
    if has_vocal_map(a) and has_vocal_map(b):
        c = info.get("clash", 0.0)
        vf = info.get("vfix") or ""
        if c < 0.5:
            info["desc"] += " · vocals clear"
        elif not (vf.startswith("B's") or vf.startswith("A's")):
            info["desc"] += f" · vocals overlap ~{c:.0f} bar{'s' if c >= 1.5 else ''}"
    return Bp, info


def _key_shift(A: Play, B: dict, earliest: float, length: str, soon: bool, mode: str, last_types: list[str]):
    """(semitones, B as it will be played): B moved one semitone when the keys clash, that makes them fit and it
    opens a clearly better mix. The copy carries the new key, so the mix after it is planned right."""
    ka, kb = A.track["a"].get("key"), B["a"].get("key")
    if keys_ok(ka, kb) or min(A.track["a"]["bpm_conf"], B["a"]["bpm_conf"]) < BEAT_CONF \
            or abs(A.track["a"]["bpm"] * A.ratio_at(A.steady_from) / B["a"]["bpm"] - 1) > MAX_STRETCH:
        return 0, B
    opts = []
    for s in (1, -1):  # a semitone up is 7 steps on the Camelot wheel
        k = f"{(int(kb[:-1]) - 1 + 7 * s) % 12 + 1}{kb[-1]}"
        if keys_ok(ka, k):
            opts.append((camelot_score(ka, k), s, k))
    if not opts:
        return 0, B
    _, s, k = max(opts)
    B2 = dict(B, a=dict(B["a"], key=k, key_name=None))
    st = random.getstate()
    q0 = transition_quality(A, B, earliest, length, mode, last_types, soon)
    random.setstate(st)
    q1 = transition_quality(A, B2, earliest, length, mode, last_types, soon)
    random.setstate(st)
    return (s, B2) if q1 > 1.25 * q0 else (0, B)


def transition_quality(A: Play, B: dict, earliest: float, length: str = "medium", mode: str = "flow",
                       last_types: list[str] | None = None, soon: bool = False) -> float:
    """Best achievable transition score into B (no side effects): used to choose between next songs.
    A move without a beat-matched overlap counts for less, so songs that really blend win."""
    cands, beat_ok, _ = _candidates(A, B, earliest, length, soon, mode, last_types or [])
    return max((c[0] * (NO_OVERLAP_W if c[1] in SYNC_SKIP else 1.0) for c in _shortlist(A, B, cands)),
               default=0.05 if beat_ok else 0.035)  # nothing clean: a last resort


# ---------------------------------------------------------------- builders

def _vocal_fix(A: Play, Bp: Play, j: int, eb: int, n: int, T0: float, bar_out: float) -> str:
    """Remove a two-vocal overlap in a blend of n bars from A's bar j / B's bar eb: hold B's vocal to its next
    entry after A's last sung bar; else drop A's vocal where B's starts; else dip A's mids there."""
    a, b = A.track["a"], Bp.track["a"]
    k_clash = _dip_bar(a, b, j, eb, n)
    if k_clash is None:
        return ""
    beat = bar_out / 4
    a_audible = int(0.85 * n)
    if Bp.stem_paths:
        last_a = max((k for k in range(min(n, a_audible + 1)) if _v(a, j + k) >= VOCAL_ON), default=-1)
        r = None
        for k in range(last_a + 1, n + 8):
            if _v(b, eb + k) >= VOCAL_ON and _v(b, eb + k - 1) < VOCAL_ON:  # B's singer starts a line here
                r = k
                break
        if r is None:
            r = max(last_a + 1, n)
        t_in = T0 + r * bar_out
        s_from = max(Bp.segments[0].src_start, bar_src(b, max(eb, 0)))
        s_to = Bp.src_time(t_in + 2 * bar_out)
        Bp.stem_win = (s_from, s_to)
        Bp.stem_w.add(Bp.out_start - 0.01, 1.0)
        Bp.stem_w.ramp(t_in + bar_out, t_in + bar_out + 0.05, 1.0, 0.0)
        Bp.vox.add(Bp.out_start - 0.01, 0.0)
        Bp.vox.ramp(t_in - beat / 2, t_in + beat / 2, 0.0, 1.0)
        return f"B's vocal held until bar {r + 1}"
    if A.stem_paths and len(A.segments) == 1:
        t_drop = T0 + k_clash * bar_out
        s_from = A.src_time(max(A.out_start, t_drop - bar_out))
        A.stem_win = (s_from, A.segments[0].src_end)
        A.stem_w.ramp(t_drop - bar_out, t_drop - bar_out + 0.05, 0.0, 1.0)
        A.vox.ramp(t_drop - beat / 2, t_drop + beat / 2, 1.0, 0.0)
        return f"A's vocal dropped on bar {k_clash + 1}"
    _mid_dip(A, Bp.track, j, eb, n, T0, bar_out)
    return f"mid dip on bar {k_clash + 1}"


def _mid_dip(A: Play, B: dict, j: int, eb: int, n: int, T0: float, bar_out: float):
    """Unavoidable vocal overlap: A's mids go down 12 dB over the beat where B's vocal starts."""
    k = _dip_bar(A.track["a"], B["a"], j, eb, n)
    if k is None:
        return
    t = T0 + k * bar_out
    A.mid.ramp(t - bar_out / 8, t + bar_out / 8, 0.0, -12.0)


def _times(A: Play, j: int):
    a = A.track["a"]
    T0 = A.out_time(bar_src(a, j), 0)
    bar_out = bar_len(a) / A.ratio_at(bar_src(a, j))
    return T0, bar_out, bar_out / 4


def _a_fade(A: Play, t0: float, t1: float):
    A.gain.add(t0 - 0.01, A.gain.at(t0))
    _eq_power(A.gain, t0, t1, rising=False)


def _eq_blend(A: Play, B: dict, j: int, prm: dict, looped: int = 0):
    b = B["a"]
    n, eb, rB = prm["n"], prm["eb"], prm["rB"]
    T0, bar_out, beat_out = _times(A, j)
    T_end = T0 + n * bar_out
    nd = _next_drop_after(b, eb)
    swap_bar = (nd - eb) if nd is not None and 4 <= nd - eb < n else n // 2
    gap = None
    if not (nd is not None and 4 <= nd - eb < n):  # not tied to B's drop: swap the basses in A's stop, if any
        g = _gap_bar(A.track["a"], j + swap_bar - 4, j + swap_bar + 3)
        if g is not None and 2 <= g - j <= n - 2:
            gap, swap_bar = g - j, g - j
    Ts = T0 + swap_bar * bar_out
    Bp = _new_b(B, rB, T0, eb, n + 8, breakdown_glide=prm.get("trance", False))
    rise_end = T0 + max(2, swap_bar * 0.75) * bar_out
    Bp.gain.add(T0 - 0.01, 0.0)
    _eq_power(Bp.gain, T0, rise_end, rising=True)
    Bp.low.add(T0, KILL_DB)
    Bp.low.ramp(Ts - beat_out / 2, Ts + beat_out / 2, KILL_DB, 0.0)
    Bp.high.ramp(T0, Ts, -9.0, 0.0)
    drop_at_swap = nd is not None and nd - eb == swap_bar
    if prm.get("trance"):
        # trance: B's mids stay tucked until the swap, then trade places in one bar with the basses
        Bp.mid.add(T0, -8.0)
        Bp.mid.ramp(Ts - bar_out / 2, Ts + bar_out / 2, -8.0, 0.0)
        A.mid.ramp(Ts - bar_out / 2, Ts + bar_out / 2, 0.0, -7.0)
        if drop_at_swap and swap_bar >= 6:
            _build_fx(A, Ts, min(8, swap_bar - 2), beat_out, keep=True)  # A lifts into B's drop
    else:
        Bp.mid.ramp(T0, Ts, -4.0, 0.0)
    A.low.ramp(Ts - beat_out / 2, Ts + beat_out / 2, 0.0, KILL_DB)
    A.high.ramp(Ts, T_end, 0.0, -8.0)
    vfix = _vocal_fix(A, Bp, j, eb, n, T0, bar_out)
    _a_fade(A, Ts + (T_end - Ts) * 0.4, T_end)
    A.truncate(T_end)
    Bp.main_from = Bp.src_time(T_end)
    return Bp, {"type": "eq_blend", "bars": n, "t_start": T0, "t_swap": Ts, "t_end": T_end, "ratio": rB, "a_bar": j,
                "desc": f"{n} bars · bass swap on bar {swap_bar + 1}" + (" (in A's stop)" if gap else "")
                + (f" · {looped}-bar loop of A's quietest part" if looped else "")
                + (" · one melody at a time, A lifts into B's drop" if prm.get("trance") and drop_at_swap and swap_bar >= 6
                   else " · one melody at a time" if prm.get("trance") else "")
                + (f" · B in on its {prm.get('entry')}" if prm.get("entry") not in (None, "intro") else "")
                + (f" · {vfix}" if vfix else ""), "vfix": vfix}


def _drum_swap(A: Play, B: dict, j: int, prm: dict):
    """Drum swap (4-part songs, keys fit), 16 bars of A:
    bars 1-8 B's music rises out of a high-pass; bar 9 the basses swap; bars 9-16 A's music and vocal fade;
    bar 17 the drums swap on B's phrase and B's vocal comes in."""
    b = B["a"]
    eb, rB = prm["eb"], prm["rB"]
    T0, bar_out, beat_out = _times(A, j)
    t = lambda k: T0 + k * bar_out  # noqa: E731
    Bp = _new_b(B, rB, T0, eb, 32)
    beat_b = bar_len(b) / 4 / rB
    Bp.stem_win = (bar_src(b, eb), bar_src(b, eb + 17))
    Bp.stem_w.add(T0 - 0.01, 1.0)
    for g in (Bp.drums_g, Bp.bass_g, Bp.vox):
        g.add(T0 - 0.01, 0.0)
    Bp.gain.add(T0 - 0.01, 0.0)
    _eq_power(Bp.gain, T0, t(4), rising=True)
    _log_sweep(Bp.hp, T0, t(8), 250.0, 20.0)
    Bp.bass_g.ramp(t(8) - 0.01, t(8) + 0.01, 0.0, 1.0)
    Bp.drums_g.ramp(t(16) - 0.01, t(16) + 0.01, 0.0, 1.0)
    Bp.vox.ramp(t(16) - beat_b / 2, t(16), 0.0, 1.0)
    Bp.stem_w.ramp(t(16) + bar_out / 2, t(16) + bar_out / 2 + 0.05, 1.0, 0.0)  # every part at 1 = the original
    # A: in parts from the start (inaudible: all at 1), then hands over part by part
    A.stem_win = (A.src_time(T0), A.segments[0].src_end)
    A.stem_w.add(T0 - 0.01, 0.0)
    A.stem_w.ramp(T0, T0 + 0.05, 0.0, 1.0)
    A.bass_g.ramp(t(8) - 0.01, t(8) + 0.01, 1.0, 0.0)
    A.other_g.add(t(8) - 0.01, 1.0)
    _eq_power(A.other_g, t(8), t(16), rising=False)
    A.vox.add(t(8) - 0.01, 1.0)
    _eq_power(A.vox, t(8), t(15), rising=False)
    A.gain.add(t(16) - 0.02, A.gain.at(t(16) - 0.02))
    A.gain.add(t(16) + 0.01, 0.0)
    A.truncate(t(16) + 0.02)
    Bp.main_from = Bp.src_time(t(16))
    return Bp, {"type": "drum_swap", "bars": 16, "t_start": T0, "t_swap": t(8), "t_end": t(16), "ratio": rB,
                "a_bar": j, "vfix": "parts",
                "desc": "16 bars · B's music over A's groove, bass swap on bar 9, drums swap on bar 17"
                + (f" · B in on its {prm.get('entry')}" if prm.get("entry") not in (None, "intro") else "")}


def _seamless_blend(A: Play, B: dict, j: int, prm: dict):
    """House seamless blend: B comes up with its EQ dipped, then the EQs swap: highs over 4 bars, mids over 4,
    bass over the rest; A's fader goes down over the last 4."""
    n, eb, rB = prm["n"], prm["eb"], prm["rB"]
    T0, bar_out, beat_out = _times(A, j)
    T_end = T0 + n * bar_out
    Bp = _new_b(B, rB, T0, eb, n + 8)
    t = lambda k: T0 + k * bar_out  # noqa: E731
    Bp.gain.add(T0 - 0.01, 0.0)
    _eq_power(Bp.gain, T0, t(2), rising=True)
    Bp.low.add(T0, KILL_DB)
    Bp.mid.add(T0, -6.0)
    Bp.high.add(T0, -6.0)
    Bp.high.ramp(t(0), t(4), -6.0, 0.0)
    A.high.ramp(t(0), t(4), 0.0, -6.0)
    Bp.mid.ramp(t(4), t(8), -6.0, 0.0)
    A.mid.ramp(t(4), t(8), 0.0, -6.0)
    lo_end = n - 4 if n > 12 else n
    # bass: a gradual swap, B rises as A falls (dB curves cross around -6 dB each)
    for i in range(9):
        x = i / 8
        tt = t(8) + (t(lo_end) - t(8)) * x
        Bp.low.add(tt, KILL_DB * (1 - x) ** 2)
        A.low.add(tt, KILL_DB * x ** 2)
    vfix = _vocal_fix(A, Bp, j, eb, n, T0, bar_out)
    _a_fade(A, t(n - 4) if n > 8 else t(n - 2), T_end)
    A.truncate(T_end)
    Bp.main_from = Bp.src_time(T_end)
    return Bp, {"type": "seamless_blend", "bars": n, "t_start": T0, "t_swap": t(8 + (lo_end - 8) // 2), "t_end": T_end,
                "ratio": rB, "a_bar": j,
                "desc": f"{n} bars · highs, then mids, then bass" + (f" · {vfix}" if vfix else ""), "vfix": vfix}


def _trance_swap_fit(a: dict, b: dict, j: int, eb: int, n: int) -> float:
    """Fit of a trance blend from A's bar j: best when A's lead or voice ends at the swap, bad mid-line."""
    h = n // 2
    nd = _next_drop_after(b, eb)
    if nd is not None and n // 4 <= nd - eb <= 3 * n // 4 and (nd - eb) % 4 == 0:
        h = nd - eb
    f = 1.0
    if a.get("sb_other"):
        before, at = _bar(a, "sb_other", j + h - 1, 0.0), _bar(a, "sb_other", j + h, 0.0)
        if before >= 0.5 and at < 0.5:
            f *= 1.5          # A's lead stops right at the swap: the hand-over is invisible
        elif _mean(a, "sb_other", j, h) < 0.3:
            f *= 1.25         # A is rhythm-led here: B's drums under it, nothing to clash
    if has_vocal_map(a):
        if _v(a, j + h - 1) >= VOCAL_ON and _v(a, j + h) >= VOCAL_ON:
            f *= 0.5          # A mid-line at the swap: its voice would be cut (echoed at best)
        elif _v(a, j + h - 1) >= VOCAL_ON > _v(a, j + h):
            f *= 1.2          # A's line ends on the swap
    if has_vocal_map(b) and _mean(b, "vocals", eb, h) >= 0.3 and not b.get("sb_other"):
        f *= 0.6              # B sings before the swap and we can't hold its voice back
    return f


def _trance_blend(A: Play, B: dict, j: int, prm: dict):
    """Trance blend, 16, 32 or 64 bars, one lead at a time. 1st half: B on drums only (no stems: mids and bass
    cut), A keeps its melody. The line: A's melody, voice and bass out, B's in, within a bar (a cut word echoes).
    2nd half: A on drums or highs, fading; B's voice waits for A's last line."""
    a, b = A.track["a"], B["a"]
    n, eb, rB = prm["n"], prm["eb"], prm["rB"]
    T0, bar_out, beat_out = _times(A, j)
    t = lambda k: T0 + k * bar_out  # noqa: E731
    T_end = t(n)
    h = n // 2
    nd = _next_drop_after(b, eb)
    if nd is not None and n // 4 <= nd - eb <= 3 * n // 4 and (nd - eb) % 4 == 0:
        h = nd - eb  # B's drop is the swap
    Ts = t(h)
    drop_on_swap = nd is not None and nd - eb == h
    ease = min(8 if is_trance(B) else 4, max(1, h // 2))  # bars over which A's lead eases out, B's eases in
    Bp = _new_b(B, rB, T0, eb, n + 8, breakdown_glide=True)
    beat_b = bar_len(b) / 4 / rB
    Bp.gain.add(T0 - 0.01, 0.0)
    _eq_power(Bp.gain, T0, t(max(2, min(8, h // 2))), rising=True, steps=12)  # B's drums creep in
    b_parts = bool(Bp.stem_paths and "drums" in Bp.stem_paths and b.get("sb_drums"))
    if b_parts:
        Bp.high.add(T0, -6.0)
        Bp.high.ramp(t(0), t(min(8, h)), -6.0, 0.0)
    else:  # no stems: B is heard through its hats and percussion (highs a touch down), its body and
        # lead far under A (mids at about 9 o'clock), its bass out; the lead rises after the swap
        Bp.high.add(T0, -5.0)
        Bp.high.ramp(t(min(8, h // 2)), Ts, -5.0, 0.0)
    a_parts = bool(A.stem_paths and "drums" in A.stem_paths and a.get("sb_drums") and len(A.segments) == 1)
    a_sings = _v(a, j + h - 1) >= VOCAL_ON
    b_voice_at = h
    if has_vocal_map(a):  # B's voice only after A's last line in the mix has ended
        last_a = max((k for k in range(h, n) if _v(a, j + k) >= VOCAL_ON), default=-1)
        b_voice_at = h if a_parts else max(h, last_a + 1)
    if b_parts:
        Bp.stem_win = (bar_src(b, eb), bar_src(b, eb + max(h, b_voice_at) + 2))
        Bp.stem_w.add(T0 - 0.01, 1.0)
        for g in (Bp.bass_g, Bp.other_g, Bp.vox):
            g.add(T0 - 0.01, 0.0)
        if drop_on_swap:  # B's music and bass rise over the bar into its drop (trance needs the room)
            _fade_in_db(Bp.other_g, Ts - bar_out, Ts)
            _eq_power(Bp.bass_g, Ts - bar_out, Ts, rising=True, steps=8)
        else:
            Bp.other_g.add(t(h - ease) - 0.01, 0.0)
            _fade_in_db(Bp.other_g, t(h - ease), Ts, -36.0, -10.0, steps=12)   # B's lead peeks in (-10 dB)...
            _fade_in_db(Bp.other_g, Ts, t(h + ease), -10.0, 0.0, steps=12)    # ...and takes over after the swap
            _eq_power(Bp.bass_g, Ts - bar_out, Ts, rising=True, steps=8)       # the basses cross over a bar
        Tv = t(b_voice_at)
        Bp.vox.add(Tv - 2 * beat_b - 0.01, 0.0)
        _fade_in_db(Bp.vox, Tv - 2 * beat_b, Tv + 2 * beat_b)  # B's voice over a bar
        Bp.stem_w.ramp(max(Ts, Tv) + bar_out / 2, max(Ts, Tv) + bar_out / 2 + 0.05, 1.0, 0.0)
    else:
        Bp.low.add(T0, KILL_DB)
        Bp.mid.add(T0, -16.0)
        if drop_on_swap:
            for i in range(9):  # B's bass rises over the bar into its drop
                x = i / 8
                Bp.low.add(Ts - bar_out + bar_out * x, KILL_DB * (1 - x) ** 2)
            Bp.mid.ramp(Ts - bar_out, Ts, -16.0, 0.0)
        else:
            for i in range(9):  # the basses cross over the bar before the swap (around -6 dB each)
                x = i / 8
                Bp.low.add(Ts - bar_out + bar_out * x, KILL_DB * (1 - x) ** 2)
            Bp.mid.add(t(h - ease) - 0.01, -16.0)
            Bp.mid.ramp(t(h - ease), Ts, -16.0, -10.0)                        # B's lead peeks in...
            Bp.mid.ramp(Ts, t(h + ease), -10.0, 0.0)                          # ...and takes over
    if a_parts:
        A.stem_win = (A.src_time(t(h - ease - 1)), A.segments[0].src_end)
        A.stem_w.add(t(h - ease - 1) - 0.01, 0.0)
        A.stem_w.ramp(t(h - ease - 1), t(h - ease - 1) + 0.05, 0.0, 1.0)
        A.other_g.add(t(h - ease) - 0.01, 1.0)
        A.other_g.ramp(t(h - ease), Ts, 1.0, 0.32)                          # A's lead eases down (-10 dB)
        A.other_g.ramp(Ts, t(h + 2), 0.32, 0.0)                             # and is gone 2 bars later
        A.vox.ramp(Ts - beat_out / 2, Ts, 1.0, 0.0)
        if a_sings:  # A's last word echoes out instead of being cut off
            A.echo_src = "vox"
            A.echo_delay, A.echo_fb = beat_out * 0.75, 0.5
            A.echo.add(Ts - beat_out - 0.01, 0.0)
            _eq_power(A.echo, Ts - beat_out, Ts, rising=True, steps=4)
            A.echo.add(Ts + 0.03, 1.0)
            A.echo.add(Ts + 0.05, 0.0)
            A.echo_hp.add(Ts - beat_out, 250.0)
            A.echo_ret.add(Ts, 1.0)
            A.echo_ret.ramp(Ts + bar_out, Ts + 3 * bar_out, 1.0, 0.0)
        # the basses cross over the bar before the swap (also into B's drop)
        A.bass_g.add(Ts - bar_out - 0.01, 1.0)
        _eq_power(A.bass_g, Ts - bar_out, Ts, rising=False, steps=8)
    else:
        A.mid.add(t(h - ease) - 0.01, 0.0)
        for i in range(1, 9):  # A's lead eases down to -10 dB before the swap (never a hole)...
            A.mid.add(t(h - ease) + (Ts - t(h - ease)) * i / 8, -10.0 * i / 8)
        A.mid.ramp(Ts, t(h + 2), -10.0, KILL_DB)           # ...and is gone 2 bars after it
        for i in range(9):  # the basses cross over the bar before the swap
            x = i / 8
            A.low.add(Ts - bar_out + bar_out * x, KILL_DB * x ** 2)
        A.hp.add(Ts, A.hp.at(Ts))
        _log_sweep(A.hp, Ts, T_end, 15.0, 400.0, steps=8)  # what is left of A thins out
    if drop_on_swap and h >= 6:
        _build_fx(A, Ts, min(4, h - 2), beat_out, keep=True)  # B drops on the swap: A lifts into it
    _a_fade(A, Ts + bar_out, T_end)
    A.truncate(T_end)
    Bp.main_from = Bp.src_time(T_end)
    how = "in parts" if (a_parts and b_parts) else ("B in parts" if b_parts else ("A in parts" if a_parts else "EQ"))
    return Bp, {"type": "trance_blend", "bars": n, "t_start": T0, "t_swap": Ts, "t_end": T_end, "ratio": rB, "a_bar": j,
                "vfix": "parts",
                "desc": f"{n} bars · B's drums creep in, A's lead eases out, leads cross at low level and basses swap on bar {h + 1}"
                + (" (B's drop)" if nd is not None and nd - eb == h else "") + f", one lead in front at a time ({how})"
                + (" · A's last word echoes" if a_parts and a_sings else "")
                + (f" · B's vocal from bar {b_voice_at + 1}" if b_voice_at > h else "")
                + (f" · B in on its {prm.get('entry')}" if prm.get("entry") not in (None, "intro") else "")}


def _eq_swap(A: Play, B: dict, j: int, prm: dict):
    """House EQ swap: B's fader up at once, EQ dipped; highs swap on bar 5, bass on bar 9, mids on bar 13; A
    leaves sharply at the next phrase."""
    n, eb, rB = 16, prm["eb"], prm["rB"]
    T0, bar_out, beat_out = _times(A, j)
    T_end = T0 + n * bar_out
    t = lambda k: T0 + k * bar_out  # noqa: E731
    Bp = _new_b(B, rB, T0, eb, n + 8)
    Bp.gain.add(T0 - 0.01, 0.0)
    _eq_power(Bp.gain, T0, T0 + beat_out * 2, rising=True, steps=4)
    Bp.low.add(T0, KILL_DB)
    Bp.mid.add(T0, -6.0)
    Bp.high.add(T0, -6.0)
    q = 0.03  # "instant": 30 ms
    Bp.high.ramp(t(4) - q, t(4), -6.0, 0.0)
    A.high.ramp(t(4) - q, t(4), 0.0, -6.0)
    Bp.low.ramp(t(8) - q, t(8), KILL_DB, 0.0)
    A.low.ramp(t(8) - q, t(8), 0.0, KILL_DB)
    Bp.mid.ramp(t(12) - q, t(12), -6.0, 0.0)
    A.mid.ramp(t(12) - q, t(12), 0.0, -6.0)
    vfix = _vocal_fix(A, Bp, j, eb, n, T0, bar_out)
    A.gain.add(T_end - beat_out, A.gain.at(T_end - beat_out))
    A.gain.add(T_end, 0.0)
    A.truncate(T_end + 0.01)
    Bp.main_from = Bp.src_time(T_end)
    return Bp, {"type": "eq_swap", "bars": n, "t_start": T0, "t_swap": t(8), "t_end": T_end, "ratio": rB, "a_bar": j,
                "desc": "16 bars · highs bar 5, bass bar 9, mids bar 13, A out on the phrase" + (f" · {vfix}" if vfix else ""),
                "vfix": vfix}


def _filter_blend(A: Play, B: dict, j: int, prm: dict):
    n, eb, rB = prm["n"], prm["eb"], prm["rB"]
    T0, bar_out, beat_out = _times(A, j)
    T_end = T0 + n * bar_out
    Ts = T0 + (n // 2) * bar_out
    Bp = _new_b(B, rB, T0, eb, n + 8)
    Bp.gain.add(T0 - 0.01, 0.0)
    _eq_power(Bp.gain, T0, T0 + max(1, n // 4) * bar_out, rising=True)
    _log_sweep(Bp.hp, T0, Ts, 900.0, 15.0)       # B rises out of a high-pass
    Bp.hp.add(Ts + 0.05, 10.0)
    A.low.ramp(Ts - beat_out / 2, Ts + beat_out / 2, 0.0, KILL_DB)  # bass swap as B's filter opens
    _log_sweep(A.lp, Ts, T_end, 20000.0, 220.0)  # A sinks into a low-pass
    vfix = _vocal_fix(A, Bp, j, eb, n, T0, bar_out)
    _a_fade(A, Ts + (T_end - Ts) * 0.55, T_end)
    A.truncate(T_end)
    Bp.main_from = Bp.src_time(T_end)
    return Bp, {"type": "filter_blend", "bars": n, "t_start": T0, "t_swap": Ts, "t_end": T_end, "ratio": rB, "a_bar": j,
                "desc": f"{n} bars · B out of a high-pass, A into a low-pass" + (f" · {vfix}" if vfix else ""), "vfix": vfix}


def _long_blend(A: Play, B: dict, j: int, prm: dict):
    n, eb, rB = prm["n"], prm["eb"], prm["rB"]
    T0, bar_out, _ = _times(A, j)
    T_end = T0 + n * bar_out
    Bp = _new_b(B, rB, T0, eb, n + 8, breakdown_glide=prm.get("trance", False))
    Bp.gain.add(T0 - 0.01, 0.0)
    _eq_power(Bp.gain, T0, T0 + 0.6 * n * bar_out, rising=True, steps=16)
    vfix = _vocal_fix(A, Bp, j, eb, n, T0, bar_out)
    _a_fade(A, T0 + 0.4 * n * bar_out, T_end)
    A.truncate(T_end)
    Bp.main_from = Bp.src_time(T_end)
    return Bp, {"type": "long_blend", "bars": n, "t_start": T0, "t_swap": T0 + 0.5 * n * bar_out, "t_end": T_end,
                "ratio": rB, "a_bar": j, "desc": f"{n} bars · volume faders only" + (f" · {vfix}" if vfix else ""), "vfix": vfix}


def _drop_mix(A: Play, B: dict, j: int, prm: dict):
    """B's build plays under A's build, bass cut and high-passed; on the drop A is cut (half-beat echo) and B
    lands with full bass."""
    a, b = A.track["a"], B["a"]
    eb, rB = prm["eb"], prm["rB"]
    T0, bar_out, beat_out = _times(A, j)
    a_build = _phrase_at(a, j - 1)
    b_build = _phrase_at(b, eb - 1)
    k = min(8, a_build["bars"] if a_build else 8, b_build["bars"] if b_build else 8, eb)
    Tp = T0 - k * bar_out
    # B: its build under A's, rising, thin (no bass, high-passed) until the drop
    Bp = _new_b(B, rB, Tp, eb - k, k + 16, breakdown_glide=prm.get("trance", False))
    Bp.gain.add(Tp - 0.01, 0.0)
    _eq_power(Bp.gain, Tp, Tp + (k / 2) * bar_out, rising=True)
    Bp.gain.ramp(Tp + (k / 2) * bar_out, T0 - beat_out, 1.0, 0.85)
    Bp.gain.ramp(T0 - beat_out / 8, T0, 0.85, 1.0)
    Bp.low.add(Tp, KILL_DB)
    if prm.get("trance"):  # trance: B's bass rises over the bar into the drop
        for i in range(9):
            x = i / 8
            Bp.low.add(T0 - bar_out + bar_out * x, KILL_DB * (1 - x) ** 2)
    else:
        Bp.low.ramp(T0 - 0.02, T0, KILL_DB, 0.0)
    _log_sweep(Bp.hp, Tp, T0 - beat_out, 400.0, 90.0)
    if Bp.stem_paths and any(_v(a, j - kk) >= VOCAL_ON and _v(b, eb - kk) >= VOCAL_ON for kk in range(1, k + 1)):
        Bp.stem_win = (Bp.segments[0].src_start, Bp.src_time(T0 + bar_out))
        Bp.stem_w.add(Tp - 0.01, 1.0)
        Bp.stem_w.ramp(T0 + bar_out / 2, T0 + bar_out / 2 + 0.05, 1.0, 0.0)
        Bp.vox.add(Tp - 0.01, 0.0)
        if prm.get("trance"):
            _fade_in_db(Bp.vox, T0 - bar_out, T0)
        else:
            Bp.vox.ramp(T0 - 0.02, T0, 0.0, 1.0)  # B's vocal arrives with its drop
    Bp.hp.add(T0 - 0.02, 90.0)
    Bp.hp.add(T0, 10.0)
    # A thins through its build, half-beat echo on the last beat, cut on the downbeat; often a loop roll before it
    rolled = random.random() < 0.65 and _roll_bar(A, j)
    if rolled:  # the high-pass rises through the build, then faster through the roll
        _log_sweep(A.hp, Tp, T0 - bar_out, 15.0, 300.0)
        _log_sweep(A.hp, T0 - bar_out, T0, 300.0, 1200.0, steps=6)
    else:
        _log_sweep(A.hp, Tp, T0, 15.0, 300.0)
    A.echo_delay, A.echo_fb, A.tail_s = beat_out / 2, 0.45, 4.0
    A.echo.ramp(T0 - beat_out, T0 - beat_out / 2, 0.0, 0.5)
    A.echo.add(T0 + 0.01, 0.0)
    A.gain.add(T0 - 0.03, A.gain.at(T0 - 0.03))
    A.gain.add(T0, 0.0)
    A.truncate(T0 + 0.01)
    Bp.main_from = Bp.src_time(T0)
    riser = _add_riser(Bp, B, T0, k, bar_out)
    return Bp, {"type": "drop_mix", "bars": k, "t_start": Tp, "t_swap": T0, "t_end": T0 + 0.02,
                "ratio": rB, "a_bar": j, "desc": f"{k}-bar builds together, then B's drop"
                + (" · loop roll into the drop" if rolled else "") + (" · noise riser" if riser else "")}


def _build_fx(A: Play, T_drop: float, bars: int, beat_out: float, keep: bool = False):
    """Trance build on A: rising high-pass over `bars` bars and a half-beat echo in the last, cut just before the
    downbeat. keep: A stays, thin, under B after the drop and fades."""
    bar_out = 4 * beat_out
    t0 = T_drop - bars * bar_out
    A.hp.add(t0 - 0.01, A.hp.at(t0 - 0.01))
    _log_sweep(A.hp, t0, T_drop - beat_out / 4, 15.0, 600.0 if not keep else 350.0, steps=12)
    A.echo_delay, A.echo_fb, A.tail_s = beat_out / 2, 0.5, max(A.tail_s, 3.0)
    A.echo_hp.add(t0, 300.0)
    A.echo.add(T_drop - bar_out - 0.01, 0.0)
    A.echo.ramp(T_drop - bar_out, T_drop - beat_out / 2, 0.0, 0.6)
    A.echo.add(T_drop - beat_out / 4, 0.0)   # the send goes before the drop: the repeats die away
    A.echo_ret.add(T_drop, 1.0)
    A.echo_ret.ramp(T_drop, T_drop + bar_out, 1.0, 0.0)
    if not keep:
        A.gain.add(T_drop - beat_out / 4 - 0.02, A.gain.at(T_drop - beat_out / 4 - 0.02))
        A.gain.add(T_drop - beat_out / 8, 0.0)


# ---------------------------------------------------------------- loop moves (stems as a tease)
#   hook_tease   B's drop melody loops under A for 8 bars with an echo, then B's build; drops as A is cut
#   vocal_tease  B's last 2 beats of vocal before its drop loop in over A, then B plays on into the drop
#   kick_roll    B's build over A's drums-only outro; A's kick rolls 1, 1/2, 1/4 beat; cut on B's drop

def _build_len(b: dict, nd: int) -> int | None:
    """Bars of B's run-up into its drop at bar nd (8 or 4): bars that are not a drop or full section."""
    for kb in (8, 4):
        if nd - kb >= 0 and all(_label(b, k) in ("build", "breakdown", "body", "intro") for k in range(nd - kb, nd)):
            return kb
    return None


def _hook(b: dict, nd: int) -> tuple[int, int] | None:
    """B's hook: the melody at the top of its drop (2 bars if it plays through both, else 1)."""
    if _mean(b, "sb_other", nd, 2) >= 0.6:
        return nd, 2
    if _mean(b, "sb_other", nd, 1) >= 0.5:
        return nd, 1
    return None


def _vocal_slice(b: dict, nd: int) -> tuple[int, int] | None:
    """Two sung beats of B from its last 4 bars before the drop (the latest): (bar, first beat 0 or 2)."""
    vb = b.get("vocal_beats")
    if not vb:
        return None
    for rv in range(nd - 1, nd - 5, -1):
        for bv in (2, 0):
            i = rv * 4 + bv
            if rv >= 0 and i + 1 < len(vb) and vb[i] >= 0.5 and vb[i + 1] >= 0.5:
                return rv, bv
    return None


def _drums_only(a: dict, j: int, n: int) -> bool:
    """A plays (almost) only drums over bars j..j+n-1: no melody, no voice (its outro groove)."""
    if a.get("sb_other"):
        return _mean(a, "sb_other", j, n) < 0.3 and _mean(a, "vocals", j, n) < 0.15 and _mean(a, "sb_drums", j, n) >= 0.6
    return all(_label(a, k) == "outro" for k in range(j, j + n))


def _loop_options(A_track: dict, B: dict, j: int, end_bar: int, need: int, a_drops: set) -> list[tuple[str, dict, float]]:
    """(kind, params, structural score) for the three loop moves out of bar j of A."""
    a, b = A_track["a"], B["a"]
    out = []
    if not four_stems(B):
        return out
    end_b = b.get("audible_end_bar", b["bars"])
    for nd in [d for d in _drops(b) if d >= 4][:2]:
        if end_b - nd < need:
            continue
        first = nd == _drops(b)[0]
        kb = _build_len(b, nd)
        # hook tease: 8 bars of B's looped hook over A, then B's build (kb bars), B's drop as A is cut
        hk = _hook(b, nd)
        if (hk and kb and a.get("sb_other") and has_vocal_map(a)
                and _mean(a, "sb_other", j, 8) < 0.3 and _mean(a, "vocals", j, 8 + kb) < 0.15):
            span = 8 + kb
            if j + span <= end_bar and not any(j < d < j + span for d in a_drops):
                sc = {"outro": 1.2, "full": 1.0, "breakdown": 1.1, "body": 1.0, "build": 0.6, "drop": 0.6}.get(_label(a, j), 0.8)
                sc *= 1.0 if first else 0.7
                if _energy_clash(a, b, j + 8, nd - kb, kb, kb) >= MAX_HOT_BARS:
                    sc = 0.0
                if sc:
                    out.append(("hook_tease", {"nd": nd, "kb": kb, "hb": hk[0], "hn": hk[1], "eb": nd - kb, "n": kb}, sc))
        # vocal tease: B's 2 sung beats loop for the k bars before B's drop lands on A's bar j+k
        vs = _vocal_slice(b, nd)
        if vs:
            rv, bv = vs
            for k in (8, 4):
                if k < nd - rv + 1 or j + k > end_bar or any(j < d < j + k for d in a_drops):
                    continue
                sc = 1.3 if (j + k) in a_drops and _label(a, j) in ("build", "breakdown") else \
                    {"outro": 1.1, "full": 0.9, "breakdown": 1.0, "body": 0.9}.get(_label(a, j), 0.6)
                if not has_vocal_map(a) or _mean(a, "vocals", j, k) >= 0.15:
                    continue  # A sings there too (or we can't tell): two voices
                sc *= (1.0 if first else 0.7) * (1.0 if k == 8 else 0.8)
                out.append(("vocal_tease", {"nd": nd, "k": k, "rv": rv, "bv": bv, "eb": rv, "n": nd - rv}, sc))
                break
        # kick roll: A's drums-only outro under B's build
        for k in (8, 16):
            eb = nd - k
            if eb < 0 or j + k > end_bar or any(j < d <= j + k for d in a_drops):
                continue
            if not _drums_only(a, j, k):
                continue
            if any(_label(b, x) not in ("intro", "build", "breakdown", "body") for x in range(eb, nd)):
                continue
            sc = (1.0 if first else 0.7) * (1.0 if k == 8 else 0.9)
            out.append(("kick_roll", {"nd": nd, "k": k, "eb": eb, "n": k}, sc))
            break
    return out


def _tease_play(B: dict, part: str, s0: float, loop_src: float, reps: int, rB: float, out_start: float) -> Play:
    """A helper deck: `reps` repeats of B's `part` stem from source s0 (loop_src seconds long)."""
    b = B["a"]
    X = Play(track=B, path=B["stems"][part], ratio=rB, out_start=out_start,
             segments=[Segment(s0, s0 + loop_src) for _ in range(max(1, reps))], trim_db=trim_for(b))
    X.gain.add(out_start - 0.01, 0.0)
    return X


def _b_from(B: dict, rB: float, out_start: float, src: float, bar: int, glide_after: int, trance: bool) -> Play:
    """B from source time src (inside its bar `bar`), starting at out_start."""
    Bp = _new_b(B, rB, out_start, bar, glide_after, breakdown_glide=trance)
    Bp.segments[0].src_start = src
    Bp.out_start = out_start
    Bp.layout()
    return Bp


def _hold_b_vocal(A: Play, Bp: Play, a: dict, b: dict, j0: int, n: int, T_on: float, beat_b: float, s_to: float):
    """If A sings in its bars j0..j0+n, B's vocal (stems) waits for T_on."""
    if not (Bp.stem_paths and "vocals" in Bp.stem_paths and has_vocal_map(a)):
        return
    if _mean(a, "vocals", j0, n) < 0.15:
        return
    Bp.stem_win = (Bp.segments[0].src_start, s_to)
    Bp.stem_w.add(Bp.out_start - 0.01, 1.0)
    Bp.vox.add(Bp.out_start - 0.01, 0.0)
    Bp.vox.ramp(T_on - beat_b / 2, T_on, 0.0, 1.0)
    Bp.stem_w.ramp(T_on + beat_b * 2, T_on + beat_b * 2 + 0.05, 1.0, 0.0)


def _hook_tease(A: Play, B: dict, j: int, prm: dict):
    a, b = A.track["a"], B["a"]
    nd, kb, hb, hn, rB = prm["nd"], prm["kb"], prm["hb"], prm["hn"], prm["rB"]
    T0, bar_out, beat_out = _times(A, j)
    t = lambda k: T0 + k * bar_out  # noqa: E731
    Tj, TL = t(8), t(8 + kb)
    bl = bar_len(b)
    X = _tease_play(B, "other", bar_src(b, hb), hn * bl, 8 // hn, rB, T0)
    _eq_power(X.gain, T0, t(6), rising=True, steps=10)
    X.gain.ramp(t(6), Tj - beat_out / 2, 1.0, 0.75)
    X.hp.add(T0, 220.0)                                   # thin: the hook, not a second bassline
    X.echo_delay, X.echo_fb, X.tail_s = beat_out / 2, 0.4, 3.0
    X.echo.ramp(t(2), t(7), 0.1, 0.35)
    X.echo.add(Tj - beat_out / 4, 0.0)
    X.echo_ret.ramp(Tj, Tj + bar_out, 1.0, 0.0)
    A.mid.add(t(4), 0.0)
    A.mid.ramp(t(4), t(8), 0.0, -3.0)                     # room for the hook
    # B: straight to its build on the line (the hot cue jump), bass held until its drop
    Bp = _new_b(B, rB, Tj, nd - kb, kb + 16, breakdown_glide=is_trance(B))
    beat_b = bl / 4 / rB
    Bp.gain.add(Tj - 0.01, 0.0)
    Bp.gain.ramp(Tj, Tj + beat_b / 4, 0.0, 1.0)
    Bp.low.add(Tj, KILL_DB)
    Bp.low.ramp(TL - 0.02, TL, KILL_DB, 0.0)
    _hold_b_vocal(A, Bp, a, b, j + 8, kb, TL, beat_b, bar_src(b, nd + 1))
    _build_fx(A, TL, min(8, kb), beat_out)
    A.truncate(TL + 0.01)
    Bp.main_from = Bp.src_time(TL)
    Bp.extras = [X]
    riser = _add_riser(Bp, B, TL, min(8, kb), bar_out)
    return Bp, {"type": "hook_tease", "bars": 8 + kb, "t_start": T0, "t_swap": Tj, "t_end": TL, "ratio": rB, "a_bar": j,
                "vfix": "parts",
                "desc": f"B's hook loops in under A ({hn}-bar loop, half-beat echo), B jumps to its build on bar 9, "
                        f"drops on bar {9 + kb} as A is cut" + (" · noise riser" if riser else "")}


def _vocal_tease(A: Play, B: dict, j: int, prm: dict):
    b = B["a"]
    nd, k, rv, bv, rB = prm["nd"], prm["k"], prm["rv"], prm["bv"], prm["rB"]
    T0, bar_out, beat_out = _times(A, j)
    TL = T0 + k * bar_out
    bl = bar_len(b)
    s_v = bar_src(b, rv) + bv * bl / 4
    loop = 2 * bl / 4
    T_rel = TL - ((nd - rv) * bl - bv * bl / 4) / rB          # where s_v plays if B's drop lands on TL
    reps = max(1, round((T_rel - T0) / (loop / rB)))
    X = _tease_play(B, "vocals", s_v, loop, reps, rB, T_rel - reps * loop / rB)
    if reps >= 3:
        # the last bar (two 2-beat loops) winds up: 1, 1, 1/2, 1/2, then four 1/4-beat loops
        beat_src = bl / 4
        X.segments = X.segments[:-2] + [Segment(s_v, s_v + u) for u in
                                        [beat_src] * 2 + [beat_src / 2] * 2 + [beat_src / 4] * 4]
        X.layout()
    X0 = X.out_start
    _eq_power(X.gain, X0, X0 + (T_rel - X0) * 0.5, rising=True, steps=8)
    X.hp.add(X0, 150.0)
    _log_sweep(X.lp, X0, T_rel - beat_out, 400.0, 18000.0, steps=12)  # out of the low-pass, open by the release
    X.lp.add(T_rel - beat_out / 2, 20000.0)
    Bp = _b_from(B, rB, T_rel, s_v, rv, nd - rv + 16, is_trance(B))
    beat_b = bl / 4 / rB
    Bp.gain.add(T_rel - 0.01, 0.0)
    Bp.gain.ramp(T_rel, T_rel + beat_b / 8, 0.0, 1.0)
    Bp.low.add(T_rel, KILL_DB)
    Bp.low.ramp(TL - 0.02, TL, KILL_DB, 0.0)
    _build_fx(A, TL, min(4, max(2, k // 2)), beat_out)
    A.truncate(TL + 0.01)
    Bp.main_from = Bp.src_time(TL)
    Bp.extras = [X]
    riser = _add_riser(Bp, B, TL, min(4, k), bar_out)
    return Bp, {"type": "vocal_tease", "bars": k, "t_start": X0, "t_swap": T_rel, "t_end": TL, "ratio": rB, "a_bar": j,
                "vfix": "parts",
                "desc": f"B's vocal loops (2 beats, shrinking to 1/4 beat in its last bar) out of a low-pass over A "
                        f"for {k} bars, let go on the beat, B plays into its drop as A is cut" + (" · noise riser" if riser else "")}


def _kick_roll(A: Play, B: dict, j: int, prm: dict):
    a = A.track["a"]
    k, eb, rB = prm["k"], prm["eb"], prm["rB"]
    T0, bar_out, beat_out = _times(A, j)
    t = lambda x: T0 + x * bar_out  # noqa: E731
    TL = t(k)
    Bp = _new_b(B, rB, T0, eb, k + 16, breakdown_glide=is_trance(B))
    Bp.gain.add(T0 - 0.01, 0.0)
    _eq_power(Bp.gain, T0, t(2), rising=True)
    Bp.low.add(T0, KILL_DB)
    if is_trance(B):  # trance: B's bass rises over the bar into its drop
        for i in range(9):
            x = i / 8
            Bp.low.add(TL - bar_out + bar_out * x, KILL_DB * (1 - x) ** 2)
    else:
        Bp.low.ramp(TL - 0.02, TL, KILL_DB, 0.0)
    Bp.echo_delay, Bp.echo_fb = beat_out / 2, 0.4
    Bp.echo.add(TL - bar_out - 0.01, 0.0)
    Bp.echo.ramp(TL - bar_out, TL - beat_out / 2, 0.0, 0.4)
    Bp.echo.add(TL - beat_out / 4, 0.0)                   # echo off before the drop
    Bp.echo_hp.add(T0, 300.0)
    Bp.echo_ret.ramp(TL, TL + bar_out, 1.0, 0.0)
    # A: its groove, then the last 2 bars roll on the kick: 4 x 1 beat, 4 x 1/2, 8 x 1/4
    s_roll = bar_src(a, j + k - 2)
    beat_src = bar_len(a) / 4
    first = A.segments[0]
    first.src_end = s_roll
    A.segments = [first]
    for unit, reps in ((beat_src, 4), (beat_src / 2, 4), (beat_src / 4, 8)):
        for _ in range(reps):
            A.segments.append(Segment(s_roll, s_roll + unit))
    A.layout()
    Tr = t(k - 2)
    A.lp.add(Tr - 0.01, A.lp.at(Tr - 0.01))
    A.lp.add(Tr, 700.0)                                   # into the low-pass as the roll starts
    _log_sweep(A.lp, Tr + bar_out, TL - beat_out / 4, 700.0, 18000.0, steps=10)  # and back up before the cut
    A.gain.add(TL - 0.03, A.gain.at(TL - 0.03))
    A.gain.add(TL, 0.0)
    A.truncate(TL + 0.01)
    Bp.main_from = Bp.src_time(TL)
    riser = _add_riser(Bp, B, TL, 4, bar_out)
    return Bp, {"type": "kick_roll", "bars": k, "t_start": T0, "t_swap": Tr, "t_end": TL, "ratio": rB, "a_bar": j,
                "desc": f"B's build under A's outro groove for {k} bars, A's kick rolls (1, 1/2, 1/4 beat) "
                        f"out of a low-pass, cut on B's drop" + (" · noise riser" if riser else "")}


def _same_key(k1: str | None, k2: str | None) -> bool:
    """The very same key (an acapella over another song's music needs it, not just a neighbour)."""
    return bool(k1) and k1 == k2


def _drop_skip_options(a: dict, b: dict, j: int, end_bar: int, need: int) -> list[tuple[int, int, int, int]]:
    """Drop skip from bar j: A's drop run of L_A bars starts at jd with more song after it; B's intro of L_B bars
    (8..L_A) ends with it. Returns [(jd, L_A, L_B, eb)]."""
    out = []
    for jd in _drops(a):
        if jd > j:
            break
        L_A = 0
        while _label(a, jd + L_A) in ("drop", "full") and jd + L_A < end_bar:
            L_A += 1
        if L_A < 8 or end_bar - (jd + L_A) < 24:
            continue  # no real drop, or no second half left to skip
        eb0 = max(0, _intro_entry(b))
        L_B = _intro_len(b, eb0)
        L_B -= L_B % 4
        if not 8 <= L_B <= L_A or j != jd + L_A - L_B:
            continue
        if _label(b, eb0 + L_B) in ("outro",):
            continue  # B goes on into its breakdown (best) or straight into its groove
        if b.get("audible_end_bar", b["bars"]) - (eb0 + L_B) < need:
            continue
        out.append((jd, L_A, L_B, eb0))
    return out


def _drop_skip(A: Play, B: dict, j: int, prm: dict):
    """Drop skip: B's intro under the end of A's drop (bass out, highs and mids tucked), handover top down in its
    last 8 bars; B's first breakdown instead of A's second."""
    n, eb, rB = prm["n"], prm["eb"], prm["rB"]
    T0, bar_out, beat_out = _times(A, j)
    t = lambda k: T0 + k * bar_out  # noqa: E731
    T_end = t(n)
    h0 = max(0, n - 8)
    Bp = _new_b(B, rB, T0, eb, n + 8, breakdown_glide=is_trance(B))
    Bp.gain.add(T0 - 0.01, 0.0)
    _eq_power(Bp.gain, T0, t(2), rising=True)
    Bp.low.add(T0, KILL_DB)
    Bp.mid.add(T0, -8.0)
    Bp.high.add(T0, -6.0)
    Bp.high.ramp(t(h0), t(h0 + 2), -6.0, 0.0)
    A.high.ramp(t(h0), t(h0 + 2), 0.0, -6.0)
    Bp.mid.ramp(t(h0 + 2), t(h0 + 4), -8.0, 0.0)
    A.mid.ramp(t(h0 + 2), t(h0 + 4), 0.0, -8.0)
    for i in range(9):  # bass over the last 4 bars, crossing around -6 dB each
        x = i / 8
        tt = t(h0 + 4) + (t(n - 1) - t(h0 + 4)) * x
        Bp.low.add(tt, KILL_DB * (1 - x) ** 2)
        A.low.add(tt, KILL_DB * x ** 2)
    vfix = _vocal_fix(A, Bp, j, eb, n, T0, bar_out)
    _a_fade(A, t(n - 3), T_end)
    A.truncate(T_end)
    Bp.main_from = Bp.src_time(T_end)
    return Bp, {"type": "drop_skip", "bars": n, "t_start": T0, "t_swap": t(n - 2), "t_end": T_end, "ratio": rB,
                "a_bar": j, "vfix": vfix,
                "desc": f"{n} bars · B's intro under the end of A's drop, hand-over in the last 8, "
                        f"B's breakdown replaces A's second half" + (f" · {vfix}" if vfix else "")}


def _acapella_blend(A: Play, B: dict, j: int, prm: dict):
    """Acapella blend (both in parts, same key), 12 bars: B's voice alone over A's music; on bar 9 B's music comes
    in and the basses swap; bars 9-12 A's music fades."""
    b = B["a"]
    eb, rB = prm["eb"], prm["rB"]
    T0, bar_out, beat_out = _times(A, j)
    t = lambda k: T0 + k * bar_out  # noqa: E731
    Bp = _new_b(B, rB, T0, eb, 24)
    beat_b = bar_len(b) / 4 / rB
    Bp.stem_win = (bar_src(b, eb), bar_src(b, eb + 10))
    Bp.stem_w.add(T0 - 0.01, 1.0)
    for g in (Bp.drums_g, Bp.bass_g, Bp.other_g):
        g.add(T0 - 0.01, 0.0)
    Bp.gain.add(T0 - 0.01, 0.0)
    Bp.gain.ramp(T0, T0 + beat_b, 0.0, 1.0)
    Bp.hp.add(T0, 120.0)                       # the voice only: no rumble from its stem
    Bp.hp.add(t(8) - 0.01, 120.0)
    Bp.hp.add(t(8), 10.0)
    _fade_in_db(Bp.other_g, t(8) - 2 * beat_b, t(8))
    Bp.drums_g.ramp(t(8) - 0.01, t(8) + 0.01, 0.0, 1.0)
    Bp.bass_g.ramp(t(8) - 0.01, t(8) + 0.01, 0.0, 1.0)
    Bp.stem_w.ramp(t(9), t(9) + 0.05, 1.0, 0.0)
    # A: its voice goes as B's starts; its music carries B's voice, then hands over
    A.stem_win = (A.src_time(T0 - bar_out), A.segments[0].src_end)
    A.stem_w.add(T0 - bar_out - 0.01, 0.0)
    A.stem_w.ramp(T0 - bar_out, T0 - bar_out + 0.05, 0.0, 1.0)
    A.vox.add(T0 - beat_out - 0.01, 1.0)
    A.vox.ramp(T0 - beat_out, T0, 1.0, 0.0)
    A.mid.ramp(T0, t(1), 0.0, -2.0)            # a little room for the voice
    A.bass_g.ramp(t(8) - 0.01, t(8) + 0.01, 1.0, 0.0)
    _a_fade(A, t(8), t(12))
    A.truncate(t(12))
    Bp.main_from = Bp.src_time(t(12))
    return Bp, {"type": "acapella_blend", "bars": 12, "t_start": T0, "t_swap": t(8), "t_end": t(12), "ratio": rB,
                "a_bar": j, "vfix": "parts",
                "desc": "12 bars · B's voice alone over A's music (same key), B's music on bar 9, A fades out"}


def _acapella_handover(A: Play, B: dict, j: int, prm: dict):
    """Acapella handover (both in parts, keys fit), 8 bars: B's music takes over under A's voice, which sings its line
    to the end and echoes out; then B's own voice may come in."""
    a, b = A.track["a"], B["a"]
    eb, rB = prm["eb"], prm["rB"]
    T0, bar_out, beat = _times(A, j)
    t = lambda k: T0 + k * bar_out  # noqa: E731
    sung = [k for k in range(9) if _v(a, j + k) >= VOCAL_ON]
    # A's line ends in its first quiet bar after 4 bars, else on bar 9
    m = next((k for k in range(4, 9) if _v(a, j + k) < VOCAL_ON), 8)
    m = max(4, min(m, (sung[-1] + 1) if sung else 8, 8))
    # A: its drums and bass stop as B's start, its music fades over the bar before; its voice sings on
    s0 = A.src_time(T0 - 2 * bar_out)
    A.stem_win = (s0, A.segments[0].src_end)
    A.stem_w.add(T0 - 2 * bar_out - 0.01, 0.0)
    A.stem_w.ramp(T0 - 2 * bar_out, T0 - 2 * bar_out + 0.05, 0.0, 1.0)
    _fade_db(A.other_g, T0 - bar_out, T0 + beat, 0.0, -30.0, off_at_end=True)
    A.drums_g.ramp(T0 - 0.01, T0 + 0.005, 1.0, 0.0)
    A.bass_g.ramp(T0 - 0.01, T0 + 0.005, 1.0, 0.0)
    A.hp.add(T0 - 0.01, 10.0)
    A.hp.add(T0, 120.0)
    lift = 10 ** (min(5.0, max(0.0, -3.0 - _lvl(a, j, m))) / 20)  # a softly sung line comes up over B's music
    if lift > 1.01:
        A.gain.ramp(T0 - 0.01, T0 + beat, 1.0, lift)
    A.echo_delay, A.echo_fb, A.echo_src = beat, 0.6, "vox"
    A.echo.add(t(m) - 2 * beat - 0.01, 0.0)
    _eq_power(A.echo, t(m) - 2 * beat, t(m), rising=True, steps=6)
    A.echo.add(t(m) + 0.03, 0.0)
    A.echo_hp.add(T0, 250.0)
    A.echo_ret.add(t(m), 0.8)
    A.echo_ret.ramp(t(m), t(m + 2), 0.8, 0.0)
    A.gain.add(t(m) - beat / 2, A.gain.at(t(m) - beat / 2))
    A.gain.add(t(m), 0.0)
    A.truncate(t(m) + 0.05)
    A.tail_s = 2 * bar_out + 0.5
    # B: everything but its voice from bar 1; its music comes up over the first beats; its voice at its next line
    Bp = _new_b(B, rB, T0, eb, 16)
    v = next((k for k in range(m, m + 9) if _v(b, eb + k) >= VOCAL_ON > _v(b, eb + k - 1)), m)
    Bp.stem_win = (bar_src(b, eb), bar_src(b, eb + v + 3))
    Bp.stem_w.add(T0 - 0.01, 1.0)
    Bp.stem_w.ramp(t(v + 1), t(v + 1) + 0.05, 1.0, 0.0)
    Bp.vox.add(T0 - 0.01, 0.0)
    Bp.vox.ramp(t(v) - beat, t(v) - beat / 2, 0.0, 1.0)
    Bp.gain.add(T0 - 0.01, 0.0)
    Bp.gain.add(T0, 1.0)
    Bp.mid.add(T0, -4.0)                       # room for A's voice
    Bp.mid.ramp(t(m), t(m + 1), -4.0, 0.0)
    Bp.main_from = Bp.src_time(t(m))
    return Bp, {"type": "acapella_handover", "bars": m, "t_start": T0 - bar_out, "t_swap": T0, "t_end": t(m) + 0.05,
                "ratio": rB, "a_bar": j, "vfix": "parts",
                "desc": f"A's singer finishes over B's music for {m} bars (keys fit), then echoes out"}


def _half_ratio(a: dict, b: dict, play_bpm: float) -> tuple[float, float] | None:
    """(B's tempo ratio, bars of B per bar of A) when one song runs at twice the other's tempo, else None."""
    if min(a["bpm_conf"], b["bpm_conf"]) < BEAT_CONF:
        return None
    for per in (0.5, 2.0):
        r = play_bpm * per / b["bpm"]
        if abs(r - 1) <= MAX_STRETCH:
            return r, per
    return None


def _half_time(A: Play, B: dict, j: int, prm: dict):
    """Half-time switch (both in parts): B at half or double A's tempo, on the same beat. For 8 bars of A (4 when it
    is slow) its beat carries B's music while its own music leaves; then B's drums and bass take over at once: one clear switch."""
    a, b = A.track["a"], B["a"]
    eb, r, per, n = prm["eb"], prm["rB"], prm["per"], prm["n"]
    T0, bar_out, beat = _times(A, j)
    Ts = T0 + n * bar_out
    nb = int(n * per)
    Bp = _new_b(B, r, T0, eb, nb + 8)
    Bp.stem_win = (bar_src(b, eb), bar_src(b, eb + nb + 3))
    Bp.stem_w.add(T0 - 0.01, 1.0)
    Bp.stem_w.ramp(Ts + bar_out, Ts + bar_out + 0.05, 1.0, 0.0)
    for g in (Bp.drums_g, Bp.bass_g):
        g.add(T0 - 0.01, 0.0)
        g.ramp(Ts - 0.01, Ts + 0.005, 0.0, 1.0)
    Tm = T0 + n / 2 * bar_out
    Bp.other_g.add(T0 - 0.01, 0.0)
    _eq_power(Bp.other_g, T0, Tm, rising=True)
    b_sings = any(_v(b, eb + k) >= VOCAL_ON for k in range(nb))
    if b_sings:  # B's voice waits for its own beat
        Bp.vox.add(T0 - 0.01, 0.0)
        Bp.vox.ramp(Ts - beat, Ts, 0.0, 1.0)
    A.stem_win = (A.src_time(T0 - bar_out), A.segments[0].src_end)
    A.stem_w.add(T0 - bar_out - 0.01, 0.0)
    A.stem_w.ramp(T0 - bar_out, T0 - bar_out + 0.05, 0.0, 1.0)
    for g in (A.other_g, A.vox):                # A's music and voice cross over to B's in the first half
        _eq_power(g, T0, Tm, rising=False)
    A.gain.add(Ts - 0.01, A.gain.at(Ts - 0.01))
    A.gain.add(Ts, 0.0)
    A.truncate(Ts + 0.02)
    Bp.main_from = Bp.src_time(Ts)
    return Bp, {"type": "half_time", "bars": n, "t_start": T0, "t_swap": Ts, "t_end": Ts + 0.05, "ratio": r, "a_bar": j,
                "vfix": "parts", "desc": f"B's music over A's beat for {n} bars, then B's beat takes over: "
                                         f"{b['bpm'] * r / per:.0f} to {b['bpm'] * r:.0f} BPM on the same beat"}


def _spinback(A: Play, B: dict, j: int, prm: dict):
    """Spinback or vinyl brake: A's record is thrown back (or stopped by hand) over its last 2 beats, B lands on the
    phrase."""
    kind = prm.get("kind", "spinback")
    Tp, _, _, beat_a = _exit_times(A, j)
    D = min(1.2, max(0.8, 2 * beat_a))
    A.spin = (Tp - D, D, "brake" if kind == "vinyl_brake" else "back")
    A.gain.add(Tp - 0.01, A.gain.at(Tp - 0.01))
    A.gain.add(Tp, 0.0)
    A.truncate(Tp + 0.02)
    Bp = _b_lands(B, prm, Tp)
    Bp.gain.add(Tp - 0.01, 0.0)
    Bp.gain.add(Tp, 1.0)
    Bp.main_from = Bp.segments[0].src_start
    return Bp, {"type": kind, "bars": 1, "t_start": Tp - D, "t_swap": Tp, "t_end": Tp + 0.05, "ratio": Bp.ratio, "a_bar": j,
                "desc": ("A's record is stopped by hand" if kind == "vinyl_brake" else "A's record is spun back")
                        + f" · B lands on its {prm['entry']}"}


# ---------------------------------------------------------------- white-noise riser (step 5)

def _noise_file() -> str:
    return os.path.join(config.DATA_DIR, "fx", "noise.wav")


def _noise_path() -> str | None:
    """A 16-second stereo white-noise file for risers (made once, in the data folder)."""
    import wave
    p = _noise_file()
    if os.path.exists(p):
        return p
    try:
        import numpy as np
        os.makedirs(os.path.dirname(p), exist_ok=True)
        sr = 44100
        x = (np.random.default_rng(7).standard_normal((16 * sr, 2)) * 0.12).clip(-1, 1)
        tmp = p + ".tmp"
        with wave.open(tmp, "wb") as w:
            w.setnchannels(2)
            w.setsampwidth(2)
            w.setframerate(sr)
            w.writeframes((x * 32767).astype("<i2").tobytes())
        os.replace(tmp, p)
        return p
    except Exception:  # noqa: BLE001
        return None


def _noise_riser(B: dict, T_drop: float, bars: int, bar_out: float, level: float = 0.5) -> Play | None:
    """White noise rising out of a high-pass over the bars before a drop, cut a moment before it."""
    path = _noise_path()
    if not path or bars < 2:
        return None
    t0 = T_drop - bars * bar_out
    reps = int(math.ceil(bars * bar_out / 16.0)) + 1
    X = Play(track=B, path=path, ratio=1.0, out_start=t0, segments=[Segment(0.0, 16.0) for _ in range(reps)])
    X.gain.add(t0 - 0.01, 0.0)
    for i in range(11):
        x = i / 10
        X.gain.add(t0 + (T_drop - bar_out / 16 - t0) * x, level * x ** 2)
    X.gain.add(T_drop - bar_out / 32, 0.0)
    _log_sweep(X.hp, t0, T_drop - bar_out / 16, 400.0, 7000.0, steps=12)
    X.truncate(T_drop)
    return X


def _add_riser(Bp: Play, B: dict, T_drop: float, bars: int, bar_out: float, chance: float = 0.7) -> bool:
    if random.random() >= chance:
        return False
    X = _noise_riser(B, T_drop, bars, bar_out)
    if X is None:
        return False
    Bp.extras = list(Bp.extras) + [X]
    return True


def _last_word(a: dict, j: int) -> bool:
    """Someone sings in the 2 beats the echo catches (the last 2 beats of bar j-2)."""
    vb = a.get("vocal_beats")
    if vb:
        k = (j - 2) * 4 + 2
        return 0 <= k and k + 1 < len(vb) and (vb[k] + vb[k + 1]) / 2 >= 0.4
    return _v(a, j - 2) >= VOCAL_ON


def _exit_ending(a: dict, j: int, a_voc: bool) -> float:
    """How much A's echoed bar (j-2) sounds like an ending: a vocal line ending, a section or energy change."""
    f = 1.0
    if a_voc and _v(a, j - 1) < VOCAL_ON:
        f *= 1.3
    if _label(a, j) != _label(a, j - 1):
        f *= 1.2
    if abs(_bar(a, "bar_energy", j, 0.0) - _bar(a, "bar_energy", j - 2, 0.0)) >= 2.0:
        f *= 1.15
    return f if (f > 1.0 or a_voc) else 0.7


def _lead_in(a: dict, b: dict, eb: int, a_voc: bool) -> bool:
    """B's bar before its entry is a riser / build (bass lower, not silent): play it under the echo."""
    if eb < 1:
        return False
    if _bar(b, "bar_bass", eb - 1) > _bar(b, "bar_bass", eb) - 2.5 or _bar(b, "bar_energy", eb - 1) < -15:
        return False
    if a_voc and _v(b, eb - 1) >= VOCAL_ON:
        return False
    return _label(b, eb - 1) in ("build", "intro", "breakdown", "body")


def _echo_cut(a: dict, j: int, ok) -> int:
    """The bar A is cut on in an echo out, 1 to 4 bars before the phrase end at j: right after its last sung line,
    2 bars before when nothing is sung, the last bar when A sings into it. ok(k): bar k is still ahead."""
    if has_vocal_map(a):
        sung = [k for k in range(j - 5, j) if k >= 0 and _v(a, k) >= VOCAL_ON]
        if sung:
            k = sung[-1]
            if k <= j - 3 and ok(k + 1):
                return k + 1
            if k >= j - 2:
                return j - 1
    return j - 2 if ok(j - 2) else j - 1


def _exit_times(A: Play, j: int):
    """A's exit for echo/loop out: Tc = start of the last bar of the phrase ending at bar j."""
    a = A.track["a"]
    Tp = A.out_time(bar_src(a, j), 0)
    Tc = A.out_time(bar_src(a, j - 1), 0)
    bar_a = Tp - Tc
    return Tp, Tc, bar_a, bar_a / 4


def _thin_a(A: Play, Tc: float, bar_a: float):
    """The two bars before the exit: A's bass eases down and it thins a little, so the exit is signalled."""
    A.low.add(Tc - 2 * bar_a, A.low.at(Tc - 2 * bar_a))
    A.low.ramp(Tc - 2 * bar_a, Tc, 0.0, -8.0)
    _log_sweep(A.hp, Tc - 2 * bar_a, Tc, 15.0, 120.0, steps=8)


def _b_lands(B: dict, prm: dict, T_b: float) -> Play:
    """B drops at full on its entry bar (a phrase start with a kick): no fade, no filter."""
    if prm.get("beat_ok"):
        return _new_b(B, prm["rB"], T_b, prm["eb"], 16)
    return _new_b(B, 1.0, T_b, prm["eb"], 0)


def _echo_out(A: Play, B: dict, j: int, prm: dict):
    """Echo out: the echo rises 2 beats before the cut, A is cut, the last bar is echo only (no bass) and B drops on
    the phrase. Tempos close: the echo runs at B's beat and ducks under B over 2 bars. Big jump: it keeps A's
    beat and turns into a reverb wash where B lands. Keys clash: the tail is thinned. Tempo change and B has a
    riser before its entry: it plays quietly under the echo bar."""
    a, b = A.track["a"], B["a"]
    Tp, Tc, bar_a, beat_a = _exit_times(A, j)
    # A is cut 1 to 4 bars before its phrase end (after its last sung line), and the echo fills the rest
    cut = min(j - 1, max(j - 4, prm.get("cut", j - 1)))
    E = j - cut
    Tc = A.out_time(bar_src(a, cut), 0)
    beat_ok = bool(prm.get("beat_ok"))
    jump = not beat_ok and abs(b["bpm"] * beat_a / 60.0 - 1) > MAX_STRETCH
    key_clash = camelot_score(a.get("key"), b.get("key")) <= 0.4
    beat_e = beat_a if (beat_ok or jump) else bar_len(b) / 4   # echo delay
    T_b = Tc + 4 * E * beat_e
    ratio_b = prm["rB"] if beat_ok else 1.0
    beat_b = bar_len(b) / 4 / ratio_b                           # B's beat as played
    bar_b = 4 * beat_b
    eb = prm["eb"]
    # B's riser as a lead-in for tempo changes only; beat-matched, the echo bar already counts B in
    lead = not beat_ok and _lead_in(a, b, eb, bool(prm.get("a_voc")))
    if lead:  # B starts one bar early, its riser quiet and thin under the echo
        Bp = _new_b(B, ratio_b, T_b - bar_b, eb - 1, 17 if beat_ok else 0)
        T0b = T_b - bar_b
        Bp.gain.add(T0b - 0.01, 0.0)
        Bp.gain.ramp(T0b, T0b + beat_b / 2, 0.0, 0.35)
        Bp.gain.ramp(T0b + beat_b / 2, T_b - 0.02, 0.35, 0.75)
        Bp.gain.ramp(T_b - 0.02, T_b, 0.75, 1.0)
        _log_sweep(Bp.hp, T0b, T_b - 0.03, 300.0, 40.0, steps=8)
        Bp.hp.add(T_b - 0.02, 40.0)
        Bp.hp.add(T_b, 10.0)
        Bp.low.add(T0b, -12.0)
        Bp.low.ramp(T_b - 0.02, T_b, -12.0, 0.0)  # the bass slams in on the drop
        Bp.main_from = bar_src(b, eb)
    else:
        Bp = _b_lands(B, prm, T_b)
        Bp.main_from = Bp.segments[0].src_start
    vox = bool(prm.get("a_voc") and A.stem_paths and len(A.segments) == 1 and not prm.get("b_voc"))
    key_clash = key_clash and not vox  # a vocal-only echo is thin enough to sit over another key briefly
    _thin_a(A, Tc, bar_a)
    # echo: on 2 beats before the cut, rising; it records A's last 2 beats
    A.echo_delay, A.echo_fb = beat_e, 0.78  # longer repeats: the echo carries 2 to 4 bars
    peak = 1.0 if vox else 0.8
    # A's voice plays on past the cut to the end of its line, and the echo catches the line's last bar
    Tv = Tc
    if vox and has_vocal_map(a):
        sung = [k for k in range(cut, j) if _v(a, k) >= VOCAL_ON]
        if sung:
            Tv = max(Tc, min(A.out_time(bar_src(a, sung[-1] + 1), 0), T_b - beat_b))
    rise = bar_a if Tv > Tc else 2 * beat_a
    A.echo.add(Tv - rise - 0.01, 0.0)
    _eq_power(A.echo, Tv - rise, Tv, rising=True, steps=6)
    A.echo.add(Tv, peak)
    A.echo.add(Tv + 0.03, peak)
    A.echo.add(Tv + 0.05, 0.0)
    if vox:  # only A's vocal goes into the echo: its last word repeats over B's beat, clean
        A.echo_src = "vox"
        s0 = A.src_time(Tc - 2 * bar_a)
        A.stem_win = (s0, A.segments[0].src_end)
        A.stem_w.add(Tc - 2 * bar_a - 0.01, 0.0)
        A.stem_w.ramp(Tc - 2 * bar_a, Tc - 2 * bar_a + 0.05, 0.0, 1.0)
    hp0 = 220.0 if vox else 150.0
    A.echo_hp.add(Tc - 2 * beat_a, hp0)
    A.echo_ret.add(Tc, 1.0)
    if lead:  # make room for B's riser
        A.echo_ret.ramp(Tc + beat_e, T_b - 0.02, 1.0, 0.6 if not jump else 0.45)
    lvl = A.echo_ret.at(T_b - 0.02)
    tb = max(2, 4 - E)  # bars the echo runs on under B: 2 to 4 bars of echo in all
    tail = tb * bar_b
    # when B starts singing within the tail, the echo is gone just before B's first word
    kv = next((k for k in range(eb, eb + tb) if _v(b, k) >= VOCAL_ON), None) if has_vocal_map(b) else None
    if kv is not None:
        tail = max(beat_b, (kv - eb) * bar_b - beat_b / 2)
    if jump:
        # the repeats (at A's beat) go into a reverb over the last beat and stop as B lands: a wash
        A.wash_rt, A.wash_hp, A.wash_lvl = 2.0, 900.0 if key_clash else 500.0, 0.8
        A.wash.add(T_b - beat_e - 0.01, 0.0)
        A.wash.ramp(T_b - beat_e, T_b, 0.0, 1.0)
        A.wash.add(T_b + 0.03, 1.0)
        A.wash.add(T_b + 0.05, 0.0)
        A.echo_hp.add(T_b - beat_e, hp0)
        A.echo_ret.add(T_b - 0.02, lvl)
        A.echo_ret.add(T_b + 0.02, 0.0)
        A.echo.add(T_b, 0.0)
        tail = A.wash_rt + 0.5
        how = "echo at A's beat, washes out as B lands"
    elif key_clash:
        # different keys: the tail thins and is gone within a bar of B
        tk = min(bar_b, tail)
        A.echo_hp.add(T_b - beat_b / 2, hp0)
        _log_sweep(A.echo_hp, T_b - beat_b / 2, T_b + tk, hp0, 2500.0, steps=8)
        A.echo_ret.add(T_b - 0.02, lvl)
        A.echo_ret.ramp(T_b - 0.02, T_b + beat_b / 2, lvl, 0.5 * lvl)
        A.echo_ret.ramp(T_b + beat_b / 2, T_b + tk, 0.5 * lvl, 0.0)
        tail = tk
        how = "thin 1-bar tail (keys clash)"
    else:
        # return: low-cut, then out of B's way: -3 dB when B lands, gone 2 bars later
        A.echo_hp.add(T_b - beat_b, hp0)
        _log_sweep(A.echo_hp, T_b - beat_b, T_b + tail, hp0, 700.0, steps=8)
        A.echo_ret.add(T_b - 0.02, lvl)
        A.echo_ret.ramp(T_b - 0.02, T_b + beat_b, lvl, 0.7 * lvl)
        for i in range(1, 9):
            x = i / 8
            A.echo_ret.add(T_b + beat_b + (tail - beat_b) * x, 0.7 * lvl * math.cos(x * math.pi / 2))
        how = ""
    # the cut: on the downbeat, click-free (A's voice, when it sings on, ends with its line)
    if Tv > Tc:
        for g in (A.drums_g, A.bass_g, A.other_g):
            g.add(Tc - 0.008, 1.0)
            g.add(Tc + 0.004, 0.0)
    A.gain.add(Tv - 0.008, A.gain.at(Tv - 0.008))
    A.gain.add(Tv + 0.004, 0.0)
    A.truncate(Tv + 0.02)
    A.tail_s = (T_b - Tv) + tail + 0.5
    what = ("A's whole last line" if Tv > Tc else "A's last vocal line") if vox else \
        ("A's last word" if prm.get("a_voc") else "A's last 2 beats")
    bits = [f"echo on {what}", f"{E} bar{'s' if E > 1 else ''} of echo" + (" + B's lead-in" if lead else "") +
            (f", {tail / bar_b:.0f} more under B" if not (jump or key_clash) and tail >= bar_b else ""),
            f"B drops on its {prm['entry']}"]
    if kv is not None and not jump:
        bits.append("echo gone before B sings")
    if how:
        bits.append(how)
    elif not beat_ok:
        bits.append(f"echo at B's {60 / beat_e:.0f} BPM")
    return Bp, {"type": "echo_out", "bars": E, "t_start": Tc - 2 * bar_a, "t_echo": Tc - 2 * beat_a, "t_cut": Tc,
                "t_swap": T_b, "t_end": T_b + tail, "ratio": Bp.ratio, "a_bar": j,
                "desc": " · ".join(bits)}


def _cut_mix(A: Play, B: dict, j: int, prm: dict):
    eb, rB = prm["eb"], prm["rB"]
    T0, bar_out, beat_out = _times(A, j)
    Bp = _new_b(B, rB, T0, eb, 16)
    # who is on, per step: 2 bars of 2-beat cuts, 2 bars of 1-beat cuts, 2 bars of half-beat cuts, then B
    steps = []
    for unit, beats in ((2.0, 16), (1.0, 8), (0.5, 8)):
        k = 0
        while k * unit < beats:
            steps.append((unit, "A" if k % 2 == 0 else "B"))
            k += 1
    t = T0
    r = 0.008  # 8 ms ramps: hard cuts without clicks
    A.gain.add(T0 - 0.01, A.gain.at(T0 - 0.01))
    Bp.gain.add(T0 - 0.01, 0.0)
    for unit, who in steps:
        dur = unit * beat_out
        ga, gb = (1.0, 0.0) if who == "A" else (0.0, 1.0)
        A.gain.add(t + r, ga)
        A.gain.add(t + dur - r, ga)
        Bp.gain.add(t + r, gb)
        Bp.gain.add(t + dur - r, gb)
        t += dur
    T_end = T0 + 8 * bar_out  # one full 32-beat phrase, B takes over on the next phrase
    A.gain.add(T_end + r, 0.0)
    Bp.gain.add(T_end + r, 1.0)
    A.truncate(T_end + 0.05)
    Bp.main_from = Bp.src_time(T_end)
    return Bp, {"type": "cut_mix", "bars": 8, "t_start": T0, "t_swap": T0 + 4 * bar_out, "t_end": T_end, "ratio": rB,
                "a_bar": j, "desc": "both drops · 32 beats of crossfader cuts (2 → 1 → ½ beat)"}


def _filter_fade(A: Play, B: dict, j: int, prm: dict):
    a, b = A.track["a"], B["a"]
    T0, bar_out, _ = _times(A, j)
    D = min(14.0, max(7.0, 8 * bar_out * 0.75))
    T_end = T0 + D
    _log_sweep(A.hp, T0, T0 + 0.75 * D, 20.0, 1400.0)
    _a_fade(A, T0 + 0.45 * D, T_end)
    A.truncate(T_end)
    Tb = T0 + 0.3 * D
    Bp = _new_b(B, 1.0, Tb, b.get("mix_in_bar", 0), 0)
    Bp.gain.add(Tb - 0.01, 0.0)
    _eq_power(Bp.gain, Tb, Tb + 0.35 * D, rising=True)
    _log_sweep(Bp.lp, Tb, T_end + 0.5, 300.0, 20000.0)
    Bp.main_from = Bp.src_time(T_end)
    return Bp, {"type": "filter_fade", "t_start": T0, "t_swap": Tb, "t_end": T_end, "ratio": 1.0,
                "desc": f"{D:.0f} s · tempos {a['bpm'] * A.ratio_at(A.steady_from):.0f}→{b['bpm']:.0f}"}


def _eq_blend_loop(A: Play, B: dict, earliest: float, rB: float):
    """No clean exit left: blend at the next phrase/bar, looping A's last bars to make room."""
    a, b = A.track["a"], B["a"]
    n = 16 if _intro_len(b, _intro_entry(b)) >= 12 and not is_short(a) else 8
    end_bar = min(a["audible_end_bar"], int((A.segments[0].src_end - a["downbeat"]) // bar_len(a)))
    j0 = max(0, math.ceil((A.src_time(earliest) - a["downbeat"]) / bar_len(a)))
    j0 = max(j0, math.ceil((A.steady_from - a["downbeat"]) / bar_len(a)) if A.steady_from > 0 else 0)
    later = [p for p in _phrase_starts(a) if p >= j0 and p < end_bar]
    j = later[0] if later else j0
    eb = _intro_entry(b)
    # both loud together: A echoes out instead; trance never falls back on a plain blend
    trance = is_trance(A.track) and is_trance(B)
    if j >= 3 and (trance or _energy_clash(a, b, j, max(0, eb), n, int(0.75 * n)) >= MAX_HOT_BARS):
        return _echo_out(A, B, j, {"entry": "intro", "eb": max(0, eb), "rB": rB, "beat_ok": True, "clash": 0.0,
                                   "a_voc": _last_word(a, j), "b_voc": _v(b, max(0, eb)) >= VOCAL_ON})
    if j + n > end_bar and n > 8:
        n = 8
    # looping to stretch A is the last resort, 8 bars at most: a short song echoes out instead
    if j + n - end_bar > 8 or (is_short(a) and j + n > end_bar):
        jj = j if j <= end_bar else max(p for p in [3] + _phrase_starts(a) if p <= end_bar)
        if jj >= 3:
            big = next((p["bar"] for p in b["phrases"] if p["label"] in ("drop", "full")), None)
            eb2 = big if (no_intro(b) and big is not None) else max(0, eb)
            return _echo_out(A, B, jj, {"entry": _label(b, eb2), "eb": eb2, "rB": rB, "beat_ok": True, "clash": 0.0,
                                        "a_voc": _last_word(a, jj), "b_voc": _v(b, eb2) >= VOCAL_ON})
    looped = 0
    if j + n > end_bar:
        looped = _loop_tail(A, end_bar, j, n)
    return _eq_blend(A, B, j, {"n": n, "eb": eb, "rB": rB, "entry": "intro"}, looped)


def _crossfade(A: Play, B: dict, earliest: float, soon: bool = False):
    a, b = A.track["a"], B["a"]
    D = 6.0
    a_end = min(A.out_end, A.out_time(a["audible_end"], 0))
    T0 = earliest if soon else max(earliest, min(a_end - D, A.out_time(A.main_from, 0) + LENGTHS["medium"]))
    T_end = T0 + D
    _a_fade(A, T0, T_end)
    A.truncate(T_end)
    Bp = _new_b(B, 1.0, T0, 0, 0)
    Bp.segments[0].src_start = max(0.0, b["audible_start"] - 0.02)
    Bp.layout()
    Bp.gain.add(T0 - 0.01, 0.0)
    _eq_power(Bp.gain, T0, T_end, rising=True)
    Bp.main_from = Bp.src_time(T_end)
    return Bp, {"type": "fade", "t_start": T0, "t_swap": T0 + D / 2, "t_end": T_end, "ratio": 1.0,
                "desc": f"{D:.0f} s equal-power"}


def _loop_tail(A: Play, end_bar: int, j: int, n: int) -> int:
    """Make room for an n-bar blend from bar j: loop a stripped-back section of A's last bars."""
    a = A.track["a"]
    r0, lb = _quiet_loop(a, end_bar, j + 1)
    s0, s1 = bar_src(a, r0), bar_src(a, r0 + lb)
    first = A.segments[0]
    first.src_end = min(first.src_end, s1)
    A.segments = [first]
    reps = math.ceil((j + n - (r0 + lb)) / lb)
    for _ in range(reps):
        A.segments.append(Segment(s0, s1))
    A.layout()
    return reps * lb
