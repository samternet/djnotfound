"""Listen to a planned mix before it plays: render it off the air and look for silence and sudden loudness jumps."""
from __future__ import annotations

import os
import threading
import time

import numpy as np

from .analysis import _k_weight
from .mixer import BLOCK, SR, Mixer, Play

BEFORE_S, AFTER_S = 3.0, 5.0  # heard around the mix
MAX_S = 60.0                  # a longer mix is heard around its handover and its end only
HOP_S = 0.25
GAP_DB, GAP_S = -20.0, 1.5    # this far under the level around it for this long: "it went silent"
JUMP_DB = 12.0                # the second after against the two before: "B came in very hard"
BUSY = 0.35                   # share of one core it may use


def windows(t0: float, t_swap: float, t1: float) -> list[tuple[float, float]]:
    a, b = t0 - BEFORE_S, t1 + AFTER_S
    if b - a <= MAX_S:
        return [(a, b)]
    s = min(max(t_swap, a + 15), b - 15)
    if b - s <= 35:
        return [(s - 15, b)]
    return [(s - 15, s + 15), (b - 15, b)]


class Unreadable(Exception):
    """The file of a song, given by its id, can't be read."""


def _ready(m: Mixer, end: float, stop) -> bool:
    """Wait for the decoders: a slow decode must not pass for silence."""
    m._ensure_decoders(m.t)
    for p in m.plays:
        decks = [s.decoder for s in p.segments if s.decoder and s.out_start < end and s.out_start + p.seg_len(s) > m.t]
        rng = p.stem_out_range()
        if p.stem_dec and rng and rng[0] < end and rng[1] > m.t:
            decks += list(p.stem_dec.values())
        for d in decks:
            t0 = time.monotonic()
            while d.buffered < 2 * BLOCK and not d.done:
                if stop() or time.monotonic() - t0 > 20:
                    return False
                time.sleep(0.05)
            if d.failed:
                if any(s.decoder is d for s in p.segments):
                    raise Unreadable(p.track["id"])
                return False
    return True


def levels(plays: list[Play], t0: float, t1: float, stop=lambda: False, busy: float = BUSY) -> np.ndarray | None:
    """Loudness (dB) of the mix every HOP_S from t0 to t1; None when it could not be heard. Uses up the plays given."""
    m = Mixer()
    m.pos = int(max(0.0, t0) * SR)
    for p in plays:
        if p.out_start < t1 and p.out_end + p.tail_s > t0:
            if p.out_end > t1 + 0.1:
                p.truncate(t1 + 0.1)  # decode no further than needed
            m.add(p)
    out = []
    try:
        while m.t < t1:
            if stop() or not _ready(m, m.t + BLOCK / SR, stop):
                return None
            c = time.thread_time()
            x = m.render().mean(axis=1)
            out.append(x.reshape(-1, 4).mean(axis=1))
            c = time.thread_time() - c
            time.sleep(c * (1 / busy - 1) if busy < 1 else 0)
    finally:
        m.reset()
    fs = SR // 4
    z = _k_weight(np.concatenate(out).astype(np.float64), fs) ** 2
    n = int(HOP_S * fs)
    k = len(z) // n
    return 10 * np.log10(z[:k * n].reshape(k, n).mean(axis=1) + 1e-9)


def judge(lv: np.ndarray) -> tuple[str | None, float, float]:
    """(what is wrong or None, longest silence in s, biggest jump in dB)."""
    if len(lv) < 16:
        return None, 0.0, 0.0
    ref = float(np.percentile(lv, 75))
    run = gap = 0
    for q in lv < ref + GAP_DB:
        run = run + 1 if q else 0
        gap = max(gap, run)
    pw = 10 ** (lv / 10)
    a, b = int(2 / HOP_S), int(1 / HOP_S)
    jump = max(float(10 * np.log10(pw[i:i + b].mean() / pw[i - a:i].mean())) for i in range(a, len(pw) - b + 1))
    gap *= HOP_S
    bad = f"silent for {gap:.1f} s" if gap >= GAP_S else f"{jump:.0f} dB louder at once" if jump >= JUMP_DB else None
    return bad, gap, jump


def check(plays_of, info: dict, stop=lambda: False, busy: float = BUSY) -> dict:
    """plays_of(): fresh copies of the decks of the mix, per window. {"bad", "gap", "jump", "wall", "cpu"}; bad is None
    when it sounds fine or could not be heard."""
    try:
        os.setpriority(os.PRIO_PROCESS, threading.get_native_id(), 10)  # this thread and its decoders: after the live mix
    except (AttributeError, OSError):
        pass
    w0, c0, r = time.monotonic(), time.thread_time(), {"bad": None, "gap": 0.0, "jump": 0.0, "heard": 0.0}
    for a, b in windows(info["t_start"], info.get("t_swap") or info["t_end"], info["t_end"]):
        try:
            lv = levels(plays_of(), a, b, stop, busy)
        except Unreadable as e:
            r.update(bad="its file can't be read", dead=e.args[0])
            break
        if lv is None:
            r["heard"] = 0.0
            break
        bad, gap, jump = judge(lv)
        r.update(bad=r["bad"] or bad, gap=max(r["gap"], gap), jump=max(r["jump"], jump), heard=r["heard"] + b - a)
    r.update(wall=time.monotonic() - w0, cpu=time.thread_time() - c0)
    return r
