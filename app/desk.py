"""What the DJ's decks do, for the party screen: levels, tempo, beats and song parts, from the plan the mixer plays."""
from __future__ import annotations

import os
from bisect import bisect_right

from . import planner as P

STEP, AHEAD_S, SHOW_S = 0.1, 6.0, 20.0  # samples; the incoming song's are sent this long before the mix
BACK_S, FORTH_S = 9.0, 14.0              # the beats around now
ECHO, FILTER, LOOP, SPIN, RISER = 1, 2, 4, 8, 16
CURVES = ("gain", "low", "mid", "high", "hp", "lp")


def _unit(x: float) -> float:
    return max(0.0, min(1.0, x))


def _bands(p, t: float) -> tuple[float, ...]:
    """How much of the bass, mids and highs this deck lets through at mix time t: EQ and both filters."""
    lo, mi, hi, hp, lp = (getattr(p, k).at(t) for k in CURVES[1:])
    out = []
    for f, db in ((90.0, lo), (1000.0, mi), (6000.0, hi)):
        h, w = (f / max(hp, 1.0)) ** 2, (f / max(lp, 1.0)) ** 2
        out.append(_unit(10 ** (db / 20)) * h / (1 + h * h) ** 0.5 / (1 + w * w) ** 0.5)
    return tuple(out)


def _loops(p) -> list:
    """The helper decks that loop a part of this song (another one may play a noise riser)."""
    return [x for x in p.extras if x.track is p.track and any(k in os.path.basename(x.path) for k in ("vocals", "other"))]


def _riser(p, t: float) -> int:
    loops = _loops(p) if p.extras else []
    return RISER if any(x.out_start <= t < x.out_end and x.gain.at(t) > 0.01 for x in p.extras if x not in loops) else 0


def _playing(p, t: float):
    """The deck that sounds for this song at t: its own, or the loop of it that the mix teases in before."""
    if p.out_start <= t < p.out_end:
        return p
    return next((x for x in _loops(p) if x.out_start <= t < x.out_end), None)


def sample(p, t: float) -> list[int]:
    """[song position in 1/100 s, tempo in 1/10 BPM, volume, bass, mids, highs, drums, vocals (0-100), effects] at mix time t."""
    a, x = p.track["a"], _playing(p, t)
    if x is None:
        src = p.src_time(min(max(t, p.out_start), p.out_end))
        return [round(src * 100), round(a["bpm"] * p.ratio_at(src) * 10), 0, 0, 0, 0, 0, 0,
                ECHO if p.echo.pts and p.out_end <= t < p.out_end + p.tail_s else _riser(p, t)]
    src, g, parts = x.src_time(t), _unit(x.gain.at(t)), [1.0] * 4
    rng = x.stem_out_range()
    if rng and rng[0] <= t < rng[1]:
        w = _unit(x.stem_w.at(t))
        parts = [w * _unit(c.at(t)) + 1 - w for c in (x.drums_g, x.bass_g, x.other_g, x.vox)]
    elif x is not p:  # the loop plays one part of the song only
        name = os.path.basename(x.path)
        parts = [0, 0, 0, 1] if "vocals" in name else [0, 0, 1, 0]
    bass, mid, high = _bands(x, t)
    drums, low, other, vox = parts
    rest = max(other, vox)
    fx = (ECHO if x.echo.pts and x.echo.at(t) > 0.05 else 0) | (FILTER if x.hp.at(t) > 60 or x.lp.at(t) < 12000 else 0) \
        | (LOOP if x is not p or len(x.segments) > 1 and x.seg_at(t) > 0 else 0) \
        | (SPIN if x.spin and x.spin[0] <= t < x.spin[0] + x.spin[1] else 0) | _riser(p, t)
    return [round(src * 100), round(a["bpm"] * x.ratio_at(src) * 10),
            *(round(100 * g * v) for v in (1.0, bass * low, mid * rest, high * max(rest, drums), drums, vox)), fx]


def beats(p, wave: dict | None, t: float) -> list[list]:
    """[mix time, loudness as the deck sends it (0-100), 1 on the first beat of a bar] for the beats around t."""
    a, out = p.track["a"], []
    beat, first = 60.0 / a["bpm"], a["downbeat"]
    for x in (*_loops(p), p):
        for i, s in enumerate(x.segments):
            if s.out_start > t + FORTH_S or s.out_start + x.seg_len(s) < t - BACK_S:
                continue
            k = int(-(-(s.src_start - first - 0.01) // beat))
            while (src := first + k * beat) < s.src_end:
                at = x.out_time(src, i)
                if at > t + FORTH_S:
                    break
                if at >= t - BACK_S:
                    v = wave["v"][max(0, bisect_right(wave["t"], src + 0.05) - 1)] if wave and wave["v"] else 50
                    out.append([round(at, 2), round(v * _unit(x.gain.at(at))), int(k % 4 == 0)])
                k += 1
    return sorted(out)


def deck(p, wave: dict | None, t: float, full: bool) -> dict:
    a = p.track["a"]
    clear = a["bpm_conf"] >= P.BEAT_CONF
    out = {"title": p.track.get("title"), "key": a.get("key"), "clear": clear}
    if not full:
        return out
    n, dur = 120, a["duration"]
    shape = [0] * n
    for at, v in zip(wave["t"], wave["v"]) if wave else ():
        k = min(n - 1, max(0, int(at / dur * n)))
        shape[k] = max(shape[k], v)
    for k in range(1, n):  # a slow song has fewer beats than columns
        shape[k] = shape[k] or shape[k - 1]
    return {**out, "dur": round(dur, 1), "bar": round(P.bar_len(a), 3), "first": round(a["downbeat"], 3), "shape": shape,
            "parts": [[round(P.bar_src(a, x["bar"]), 1), round(P.bar_src(a, x["bar"] + x["bars"]), 1), x.get("label", "body")]
                      for x in (a.get("sections") or a["phrases"])],
            "s": [sample(p, t + k * STEP) for k in range(int(AHEAD_S / STEP) + 1)], "beats": beats(p, wave, t) if clear else []}


def pair(line: list[tuple], t: float) -> tuple:
    """(song, next song, its mix) at mix time t. line: [(play, how it is mixed in)], in playing order."""
    for (a, _), (b, info) in zip(line, line[1:]):
        if info["t_end"] > t and a.out_end > info["t_start"]:
            return a, b, info
    return (line[-1][0] if line else None), None, None


def view(line: list[tuple], waves: dict, t: float) -> dict | None:
    a, b, info = pair(line, t)
    if a is None:
        return None
    near = b is not None and info["t_start"] - t < SHOW_S
    out = {"at": round(t, 3), "step": STEP, "a": deck(a, waves.get(a.track["id"]), t, True),
           "b": deck(b, waves.get(b.track["id"]), t, near) if b else None, "mix": None}
    if b:
        parts = any((r := p.stem_out_range()) and r[1] > info["t_start"] and r[0] < info["t_end"] for p in (a, b)) \
            or bool(_loops(b))
        out["mix"] = {"type": info.get("type"), "name": P.NAMES.get(info.get("type")) or "Mix", "desc": info.get("desc") or "", "parts": parts,
                      "from": round(a.src_time(min(max(info["t_start"], a.out_start), a.out_end)), 1),
                      "start": round(info["t_start"], 2), "swap": round(info.get("t_swap", info["t_start"]), 2), "end": round(info["t_end"], 2)}
    return out
