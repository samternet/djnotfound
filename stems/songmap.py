"""Song map: a beat-accurate map of a song and of each of its parts, built from the full mix, the four
separated parts (drums, bass, other, vocals), a beat tracker's beats/downbeats and, when available, the
drum kit split into kick / snare / toms / hi-hat / cymbals.

Pure numpy, so it can be tested without a GPU. Everything time-based is on the beat grid:

  beats[i]              beat times (s); bars are lists of beat indices (odd bars allowed)
  feat[name][i]         one value per beat (dB, or 0..100 strengths)
  bars[k]               {"b": first beat, "n": beats in bar}
  sections              segments with an EDM label (intro/groove/build/drop/breakdown/outro) or a song
                        label (intro/verse/build/chorus/bridge/break/outro), confidence, parts, key
  drops                 exact drop times (beat precise), risers, impacts, rolls, fills
  parts                 per-part maps: presence per bar, loops, cleanliness, stereo width
  vocal                 phrases, repeated hooks, chop onsets, acapella windows
"""
from __future__ import annotations

import math

import numpy as np

MAP_VERSION = 4
SR = 44100
PARTS = ("drums", "bass", "other", "vocals")
DRUM_PARTS = ("kick", "snare", "toms", "hihat", "cymbals")
CAMELOT_MAJOR = {0: "8B", 7: "9B", 2: "10B", 9: "11B", 4: "12B", 11: "1B", 6: "2B", 1: "3B", 8: "4B", 3: "5B",
                 10: "6B", 5: "7B"}
CAMELOT_MINOR = {9: "8A", 4: "9A", 11: "10A", 6: "11A", 1: "12A", 8: "1A", 3: "2A", 10: "3A", 5: "4A", 0: "5A",
                 7: "6A", 2: "7A"}
KK_MAJOR = np.array([6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88])
KK_MINOR = np.array([6.33, 2.68, 3.52, 5.38, 2.60, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17])


# ---------------------------------------------------------------- spectra, reduced on the fly

def _mono(x: np.ndarray) -> np.ndarray:
    return (x.mean(axis=0) if x.ndim == 2 else x).astype(np.float32, copy=False)


def _spec_reduce(y: np.ndarray, sr: float, nfft: int, hop: int, mats: list, logmats: list | None = None,
                 chunk: int = 1024):
    """Power spectrogram of y (mean-square scaled, so a band sum is that band's mean square), computed in
    chunks of frames and reduced at once: P @ M for each M in mats, log(P) @ L for each L in logmats.
    Returns (outs, logouts, frame times)."""
    if len(y) < nfft:
        y = np.pad(y, (0, nfft - len(y)))
    win = np.hanning(nfft).astype(np.float32)
    scale = 2.0 / (nfft * float((win ** 2).sum()))
    view = np.lib.stride_tricks.sliding_window_view(y, nfft)[::hop]
    nfr = view.shape[0]
    outs = [np.zeros((nfr, M.shape[1]), np.float32) for M in mats]
    louts = [np.zeros((nfr, L.shape[1]), np.float32) for L in (logmats or [])]
    for s in range(0, nfr, chunk):
        e = min(nfr, s + chunk)
        P = np.abs(np.fft.rfft(view[s:e] * win, axis=1)).astype(np.float32)
        P *= P
        P *= scale
        for o, M in zip(outs, mats):
            o[s:e] = P @ M
        if logmats:
            LP = np.log(P + 1e-12)
            for o, L in zip(louts, logmats):
                o[s:e] = LP @ L
    t = (np.arange(nfr) * hop + nfft / 2) / sr
    return outs, louts, t


def _freqs(sr: float, nfft: int) -> np.ndarray:
    return np.fft.rfftfreq(nfft, 1.0 / sr)


def _bands(f: np.ndarray, bands: list[tuple[float, float]]) -> np.ndarray:
    M = np.zeros((len(f), len(bands)), np.float32)
    for j, (lo, hi) in enumerate(bands):
        M[(f >= lo) & (f < hi), j] = 1.0
    return M


def _chroma_mat(f: np.ndarray, lo: float, hi: float) -> np.ndarray:
    M = np.zeros((len(f), 12), np.float32)
    sel = (f >= lo) & (f <= hi)
    pc = ((np.round(12 * np.log2(np.maximum(f[sel], 1e-3) / 440.0)) + 9) % 12).astype(int)
    M[np.nonzero(sel)[0], pc] = 1.0
    return M


def _db(p) -> np.ndarray:
    return 10.0 * np.log10(np.maximum(np.asarray(p, dtype=np.float64), 1e-10))


# ---------------------------------------------------------------- frames -> beats

class _Beats:
    """Frame values averaged (or maxed) over each beat interval."""

    def __init__(self, edges: np.ndarray):
        self.edges = edges  # len(beats) + 1 boundaries (s)

    def mean(self, t: np.ndarray, v: np.ndarray) -> np.ndarray:
        v = np.asarray(v, dtype=np.float64)
        cs = np.concatenate([np.zeros((1,) + v.shape[1:]), np.cumsum(v, axis=0)])
        lo = np.searchsorted(t, self.edges[:-1])
        hi = np.searchsorted(t, self.edges[1:])
        hi = np.maximum(hi, np.minimum(lo + 1, len(t)))
        lo = np.minimum(lo, len(t) - 1)
        n = np.maximum(hi - lo, 1)
        sl = (slice(None),) + (None,) * (v.ndim - 1)
        return (cs[hi] - cs[lo]) / n[sl]

    def window_max(self, t: np.ndarray, v: np.ndarray, centers: np.ndarray, before, after, fn=np.max):
        lo = np.searchsorted(t, centers - before)
        hi = np.maximum(np.searchsorted(t, centers + after), lo + 1)
        out = np.empty(len(centers))
        for i, (a, b) in enumerate(zip(lo, hi)):
            a = min(a, len(v) - 1)
            out[i] = fn(v[a:max(b, a + 1)])
        return out


# ---------------------------------------------------------------- beat grid and bars

def make_grid(beats, downbeats, duration: float, beat_prob=None):
    """Cleans the tracker's beats (gap filling, extension to the song's start and end) and turns its
    downbeats into bars. A change of bar phase is accepted only when the next downbeat confirms it, so a
    single wrong downbeat never breaks the grid; a confirmed change makes a short (odd) bar."""
    b = np.unique(np.round(np.asarray(beats, dtype=np.float64), 4))
    b = b[(b >= 0) & (b <= duration)]
    if len(b) < 8:
        raise ValueError("too few beats")
    prob = None
    if beat_prob is not None and len(beat_prob) == len(beats):
        prob = np.interp(b, np.asarray(beats, float), np.asarray(beat_prob, float))
    med = float(np.median(np.diff(b)))
    real = np.ones(len(b), bool)
    # fill gaps where beats were missed (> 1.6 local intervals)
    out_b, out_r, out_p = [b[0]], [True], [prob[0] if prob is not None else 1.0]
    for i in range(1, len(b)):
        gap = b[i] - b[i - 1]
        k = int(round(gap / med))
        if k >= 2 and gap > 1.6 * med:
            for j in range(1, k):
                out_b.append(b[i - 1] + gap * j / k)
                out_r.append(False)
                out_p.append(0.0)
        out_b.append(b[i])
        out_r.append(True)
        out_p.append(prob[i] if prob is not None else 1.0)
    b, real, p = np.array(out_b), np.array(out_r), np.array(out_p)
    # extend to the start and end of the audio (silent intros/tails the tracker skipped)
    head = []
    t = b[0] - med
    while t > -0.5 * med:
        head.append(max(t, 0.0))
        t -= med
    tail = []
    t = b[-1] + med
    while t < duration - 0.25 * med:
        tail.append(t)
        t += med
    b = np.concatenate([head[::-1], b, tail])
    real = np.concatenate([np.zeros(len(head), bool), real, np.zeros(len(tail), bool)])
    p = np.concatenate([np.zeros(len(head)), p, np.zeros(len(tail))])
    b = np.unique(b)
    if len(b) != len(real):  # a head beat collided at 0
        real = real[-len(b):]
        p = p[-len(b):]

    di = []
    for d in np.asarray(downbeats, dtype=np.float64):
        k = int(np.argmin(np.abs(b - d)))
        if abs(b[k] - d) < 0.3 * med:
            di.append(k)
    di = sorted(set(di))
    meter = 4
    if len(di) >= 4:
        dd = np.diff(di)
        vals, cnt = np.unique(dd[(dd >= 2) & (dd <= 7)], return_counts=True)
        if len(vals):
            meter = int(vals[np.argmax(cnt)])
            if meter not in (3, 4):
                meter = 4
    nb = len(b)
    if not di:
        starts = list(range(0, nb, meter))
    else:
        # accepted downbeats: phase changes need confirmation by the next downbeat
        acc = [di[0]]
        for k in range(1, len(di)):
            g = di[k] - acc[-1]
            if g % meter == 0:
                acc.append(di[k])
                continue
            nxt = di[k + 1] if k + 1 < len(di) else None
            if nxt is not None and (nxt - di[k]) % meter == 0 and g >= 2:
                acc.append(di[k])  # confirmed: odd bar before it
        starts = []
        s0 = acc[0]
        first = s0 % meter
        if first:
            starts.append(0)  # pickup bar
        starts.extend(range(first, s0, meter))
        for a, z in zip(acc, acc[1:] + [nb]):
            starts.extend(range(a, z, meter))
        starts = sorted(set(starts))
    bars = []
    for i, s in enumerate(starts):
        e = starts[i + 1] if i + 1 < len(starts) else nb
        if e > s:
            bars.append((s, e - s))
    return b, real, p, bars, meter


def track_grid(beats, act_beat, act_down, fps: float, duration: float):
    """A clean beat grid from Beat This!'s beats and frame activations. The tracker's own peak picking
    fires everywhere in drumless breakdowns; here only beats that form a tempo-consistent chain are
    kept (a small dynamic programme, like a beat-tracking DBN), the gaps are filled at the local tempo,
    and the bar phase is decoded with a Viterbi pass over the downbeat activation, so one stray downbeat
    never moves the bars but a sustained change does (odd bar)."""
    b = np.asarray(beats, dtype=np.float64)
    ab = np.asarray(act_beat, dtype=np.float64)
    ad = np.asarray(act_down, dtype=np.float64)
    nfr = len(ab)

    def at(act, t, w=2):
        i = np.clip(np.round(np.asarray(t) * fps).astype(int), 0, nfr - 1)
        lo = np.clip(i - w, 0, nfr - 1)
        hi = np.clip(i + w + 1, 1, nfr)
        return np.array([act[a:z].max() for a, z in zip(lo, hi)])

    if len(b) < 8:
        raise ValueError("too few beats")
    p = at(ab, b)
    ib = np.diff(b)
    w = np.minimum(p[:-1], p[1:])
    sel = (ib > 0.25) & (ib < 1.6)
    hist, edges = np.histogram(ib[sel], bins=np.arange(0.25, 1.61, 0.01), weights=w[sel])
    hs = np.convolve(hist, [1, 2, 1], mode="same")
    pk = (edges[np.argmax(hs)] + edges[np.argmax(hs) + 1]) / 2
    # the period from straight-line fits over runs of regular beats (single intervals are quantised to
    # the tracker's 20 ms frames, so their median is off by up to 4%)
    reg = sel & (np.abs(ib - pk) < 0.12 * pk)
    runs = []
    i = 0
    while i < len(reg):
        if reg[i]:
            j = i
            while j < len(reg) and reg[j]:
                j += 1
            if j - i >= 8:
                k_ = np.arange(i, j + 1)
                c = np.polyfit(k_ - i, b[i:j + 1], 1)
                runs.append(((b[i] + b[j]) / 2, float(c[0]), j - i))
            i = j
        else:
            i += 1
    if runs:
        rt = np.array([r[0] for r in runs])
        rp = np.array([r[1] for r in runs])
        rw = np.array([r[2] for r in runs], dtype=float)
        o = np.argsort(rp)
        cw = np.cumsum(rw[o])
        P0 = float(rp[o][np.searchsorted(cw, cw[-1] / 2)])
    else:
        rt = rp = rw = np.zeros(0)
        P0 = float(pk)

    def ploc(t):
        if len(rp) == 0:
            return P0
        wt = rw * np.exp(-np.abs(rt - t) / 40.0)
        wt = wt * (np.abs(rp - P0) < 0.15 * P0)
        return float((wt * rp).sum() / wt.sum()) if wt.sum() > 1e-6 else P0

    # candidates: confident beats
    good = np.nonzero(p >= 0.35)[0]
    g = b[good]
    gp = p[good]
    n = len(g)
    score = gp.copy()
    prev = -np.ones(n, int)
    for j in range(n):
        Pj = ploc(g[j])
        best = gp[j]
        for i in range(j - 1, max(-1, j - 200), -1):
            gap = g[j] - g[i]
            if gap > 130 * Pj:
                break
            k = int(round(gap / Pj))
            if k < 1:
                continue
            if abs(gap - k * Pj) <= (0.07 + 0.002 * k) * Pj:
                sc = score[i] + gp[j] - 0.1 * min(k - 1, 8)
                if sc > best:
                    best, prev[j] = sc, i
        score[j] = best
    j = int(np.argmax(score))
    chain = []
    while j >= 0:
        chain.append(j)
        j = prev[j]
    anchors = g[chain[::-1]]
    # also chains before/after the best one (a song that stops and restarts): extend greedily
    out, real = [anchors[0]], [True]
    for a, z in zip(anchors[:-1], anchors[1:]):
        Pm = ploc((a + z) / 2)
        k = max(1, int(round((z - a) / Pm)))
        for q in range(1, k):
            out.append(a + (z - a) * q / k)
            real.append(False)
        out.append(z)
        real.append(True)
    head = []
    t = out[0] - ploc(out[0])
    while t > -0.25 * P0:
        head.append(max(t, 0.0))
        t -= ploc(out[0])
    tail = []
    t = out[-1] + ploc(out[-1])
    while t < duration - 0.25 * P0:
        tail.append(t)
        t += ploc(out[-1])
    grid = np.array(head[::-1] + out + tail)
    real = np.array([False] * len(head) + real + [False] * len(tail))
    # smooth the anchor jitter (50 fps frames) with a local line through +-8 beats
    sm = grid.copy()
    idx = np.arange(len(grid))
    for i in range(len(grid)):
        a, z = max(0, i - 8), min(len(grid), i + 9)
        m = real[a:z]
        if m.sum() >= 6:
            c = np.polyfit(idx[a:z][m], grid[a:z][m], 1)
            sm[i] = c[0] * i + c[1]
    grid = np.maximum.accumulate(np.clip(sm, 0, duration))
    keep = np.r_[True, np.diff(grid) > 0.05]
    grid, real = grid[keep], real[keep]
    # steady tempo (most electronic music): one straight line through the confident beats is the grid
    # beat numbers come from the times (not the chain), so a miscounted breakdown cannot shift them
    at_ = grid[real]
    if len(at_) >= 32:
        Pc = P0
        ph = np.angle(np.exp(2j * np.pi * at_ / Pc).mean()) / (2 * np.pi) * Pc
        t0 = float(ph)
        use = np.ones(len(at_), bool)
        for _ in range(5):
            k = np.round((at_ - t0) / Pc)
            res = at_ - (t0 + Pc * k)
            use = np.abs(res) < 0.04
            if use.sum() < 16:
                break
            c = np.polyfit(k[use], at_[use], 1)
            Pc, t0 = float(c[0]), float(c[1])
        span = (at_[use].max() - at_[use].min()) if use.sum() else 0.0
        if use.mean() >= 0.65 and use.sum() >= 16 and span >= 0.6 * duration:
            k0 = int(np.floor(-t0 / Pc + 0.25))
            k1 = int(np.ceil((duration - 0.25 * Pc - t0) / Pc))
            newg = t0 + Pc * np.arange(k0, k1 + 1)
            newg = newg[(newg >= -0.25 * Pc) & (newg < duration)]
            newg = np.maximum(newg, 0.0)
            near = np.abs(at_[use][:, None] - newg[None, :]) < 0.04  # beats the tracker confirmed
            real = near.any(axis=0)
            grid = newg
    bprob = np.where(real, at(ab, grid), 0.0)
    dprob = at(ad, grid)
    # bar phase: Viterbi over position-in-bar, 3/4 vs 4/4 by likelihood (4/4 favoured)
    best_m = None
    for meter, prior in ((4, 0.0), (3, -8.0)):
        pos, ll = _viterbi_phase(dprob, meter)
        if best_m is None or ll + prior > best_m[1]:
            best_m = (pos, ll + prior, meter)
    pos, _, meter = best_m
    starts = [i for i in range(len(grid)) if pos[i] == 0]
    if not starts or starts[0] != 0:
        starts = [0] + starts
    bars = []
    for i, s0 in enumerate(starts):
        e = starts[i + 1] if i + 1 < len(starts) else len(grid)
        if e > s0:
            bars.append((s0, e - s0))
    return grid, real, bprob, bars, meter


def refine_steady(b: np.ndarray, real: np.ndarray, kick_on: np.ndarray, fps: float, duration: float):
    """A steady grid fitted to the tracker's beats can be off by a few hundredths of a BPM (its frames are
    20 ms; a breakdown full of stray beats tilts the line), which drifts ~100 ms over a song. Here the
    tempo and phase are tuned so the grid sits on the kicks themselves: tempo within +-0.15 % of the fit
    plus the nearest whole and half BPM, phase within +-40 ms, best total kick onset at the beats."""
    if len(b) < 64 or kick_on is None or len(kick_on) < 100:
        return b, real
    d = np.diff(b)
    if np.median(np.abs(d - np.median(d))) > 0.003 or np.percentile(np.abs(d - np.median(d)), 95) > 0.006:
        return b, real  # not a straight line: a song with tempo changes keeps the tracker's grid
    P = float(np.median(d[1:-1]))
    bpm = 60.0 / P
    env = np.maximum(kick_on, 0)
    off = 512.0 / 44100  # onset frames are stamped at their centre (half a 1024-sample window)
    # a little tolerance: the max over +-2 frames (~12 ms at 172 fps)
    pad = np.pad(env, 2)
    env = np.max(np.stack([pad[i:i + len(env)] for i in range(5)]), axis=0)
    k = np.arange(len(b)) - len(b) // 2
    tc = b[len(b) // 2]
    cands = set(np.round(bpm * (1 + np.arange(-0.0015, 0.00151, 0.0001)), 4).tolist())
    for snap in (round(bpm), round(bpm * 2) / 2):
        if abs(snap - bpm) / bpm < 0.003:
            cands.add(float(snap))
    best = (-1.0, bpm, 0.0)
    snaps = {float(round(bpm)), float(round(bpm * 2) / 2)}
    scores = {}
    shifts = np.arange(-0.04, 0.0401, 0.002)
    for c in sorted(cands):
        g = tc + k * (60.0 / c)
        idx = np.round((g[None, :] + shifts[:, None] - off) * fps).astype(int)
        ok = (idx >= 0) & (idx < len(env))
        sc = np.where(ok, env[np.clip(idx, 0, len(env) - 1)], 0).sum(axis=1)
        j = int(np.argmax(sc))
        scores[c] = (float(sc[j]), float(shifts[j]))
        if sc[j] > best[0]:
            best = (float(sc[j]), c, float(shifts[j]))
    # dance music is made at whole (or half) BPM: a snapped tempo wins unless clearly worse
    for c in sorted(snaps, key=lambda x: abs(x - bpm)):
        if c in scores and scores[c][0] >= 0.97 * best[0]:
            best = (scores[c][0], c, scores[c][1])
            break
    _, c, sh = best
    P2 = 60.0 / c
    t0 = tc + sh
    k0 = int(np.floor(-t0 / P2 + 0.25))
    k1 = int(np.ceil((duration - 0.25 * P2 - t0) / P2))
    g = t0 + P2 * np.arange(k0, k1 + 1)
    g = g[(g >= -0.25 * P2) & (g < duration)]
    g = np.maximum(g, 0.0)
    real2 = np.interp(g, b, real.astype(float)) > 0.5
    return g, real2


def phase_fine(b: np.ndarray, ksrc: np.ndarray, sr: int) -> np.ndarray:
    """The last few ms: shift a steady grid so its beats sit on the kick attacks (median of the attack
    peaks around each beat, ~1.5 ms resolution). Every song is then aligned by the same definition, so
    two kicks in a mix land together instead of 5-20 ms apart."""
    if ksrc is None or len(b) < 32:
        return b
    y = ksrc[: len(ksrc) // 2 * 2].reshape(-1, 2).mean(axis=1)  # 22.05 kHz is plenty for a kick
    fs = sr / 2
    n, hop = 512, 32
    f = np.fft.rfftfreq(n, 1.0 / fs)
    (e,), _, t = _spec_reduce(y.astype(np.float32), fs, n, hop, [_bands(f, [(30, 130)])])
    on = np.maximum(np.diff(_db(e[:, 0]), prepend=_db(e[:1, 0])), 0)
    d = []
    for x in b:
        i0, i1 = np.searchsorted(t, [x - 0.04, x + 0.04])
        if i1 - i0 < 5:
            continue
        seg = on[i0:i1]
        k = int(np.argmax(seg))
        if seg[k] >= 6.0:
            d.append(t[i0 + k] - x)
    if len(d) < 24:
        return b
    shift = float(np.median(d))
    return b + shift if abs(shift) < 0.04 else b


def _viterbi_phase(d: np.ndarray, m: int):
    n = len(d)
    eps = 0.03
    on = np.log(d + eps)
    off = np.log(1 - d + eps)
    stay = np.log(1 - 1e-5)
    jump = np.log(1e-5 / (m - 1))
    V = np.full(m, -1e9)
    V[:] = np.where(np.arange(m) == 0, on[0], off[0])
    back = np.zeros((n, m), int)
    for i in range(1, n):
        nv = np.empty(m)
        for q in range(m):
            # normal: from position q-1; a phase change: from anything else
            cand = V + jump
            cand[(q - 1) % m] = V[(q - 1) % m] + stay
            k = int(np.argmax(cand))
            back[i, q] = k
            nv[q] = cand[k] + (on[i] if q == 0 else off[i])
        V = nv
    q = int(np.argmax(V))
    ll = float(V[q])
    pos = np.zeros(n, int)
    for i in range(n - 1, -1, -1):
        pos[i] = q
        q = back[i, q]
    return pos, ll


def grid_fit(b: np.ndarray, real: np.ndarray, bars):
    """The constant-tempo grid closest to the beats (what the current mixer can use) and how far off it is."""
    idx = np.nonzero(real)[0]
    if len(idx) < 8:
        idx = np.arange(len(b))
    A = np.vstack([idx, np.ones(len(idx))]).T
    slope, icpt = np.linalg.lstsq(A, b[idx], rcond=None)[0]
    res = b[idx] - (slope * idx + icpt)
    first_bar = bars[0][0] if bars and bars[0][1] >= 3 else (bars[1][0] if len(bars) > 1 else 0)
    return {"bpm": round(60.0 / slope, 4), "t0": round(float(slope * first_bar + icpt), 4),
            "rms_ms": round(float(np.sqrt((res ** 2).mean()) * 1000), 1),
            "max_ms": round(float(np.abs(res).max() * 1000), 1)}


# ---------------------------------------------------------------- key

def _key_of(chroma: np.ndarray):
    c = np.asarray(chroma, dtype=np.float64)
    if c.sum() <= 0:
        return None, 0.0
    c = c / c.sum()
    best = (-2.0, 0, True)
    for tonic in range(12):
        for major, prof in ((True, KK_MAJOR), (False, KK_MINOR)):
            r = np.corrcoef(c, np.roll(prof, tonic))[0, 1]
            if r > best[0]:
                best = (r, tonic, major)
    r, tonic, major = best
    return (CAMELOT_MAJOR if major else CAMELOT_MINOR)[tonic], round(float(r), 3)


# ---------------------------------------------------------------- helpers

def _onset(db_env: np.ndarray, smooth: int = 1) -> np.ndarray:
    d = np.diff(db_env, prepend=db_env[:1])
    d = np.maximum(d, 0.0)
    if smooth > 1:
        d = np.convolve(d, np.ones(smooth) / smooth, mode="same")
    return d


def _peaks(x: np.ndarray, thr: float, dist: int) -> np.ndarray:
    if len(x) < 3:
        return np.zeros(0, int)
    c = (x[1:-1] > x[:-2]) & (x[1:-1] >= x[2:]) & (x[1:-1] > thr)
    idx = np.nonzero(c)[0] + 1
    if dist <= 1 or len(idx) == 0:
        return idx
    keep = []
    for i in idx[np.argsort(-x[idx])]:
        if all(abs(i - j) >= dist for j in keep):
            keep.append(i)
    return np.array(sorted(keep), int)


def _pct(x, q, default=0.0):
    x = np.asarray(x, dtype=np.float64)
    x = x[np.isfinite(x)]
    return float(np.percentile(x, q)) if len(x) else default


def _bar_mean(v: np.ndarray, bars) -> np.ndarray:
    return np.array([float(np.mean(v[s:s + n])) for s, n in bars])


def _ints(v, lo=-99, hi=None):
    a = np.round(np.asarray(v, dtype=np.float64))
    a = np.maximum(a, lo)
    if hi is not None:
        a = np.minimum(a, hi)
    return [int(x) for x in a]


def _smooth(x: np.ndarray, n: int) -> np.ndarray:
    if n <= 1 or len(x) < n:
        return x.copy()
    k = np.ones(n) / n
    p = n // 2
    return np.convolve(np.pad(x, (p, n - 1 - p), mode="edge"), k, mode="valid")


# ---------------------------------------------------------------- the map

def build_map(mix: np.ndarray, parts: dict, beats, downbeats, beat_prob=None, drum_parts: dict | None = None,
              family: str | None = None, dance: bool | None = None, sr: int = SR, act=None) -> dict:
    """mix and parts: (2, n) float32 at sr. drum_parts: mono arrays per DRUM_PARTS (any subset), or None
    to split the drums part by frequency bands."""
    n = mix.shape[-1]
    duration = n / sr
    if act is not None:
        fps, act_b, act_d = act
        b, real, bprob, bars, meter = track_grid(beats, act_b, act_d, fps, duration)
        # tune a steady grid onto the kicks themselves (the kick part, or the drums' lows)
        ksrc = _mono(drum_parts["kick"]) if drum_parts and drum_parts.get("kick") is not None else _mono(parts["drums"])
        fk = _freqs(sr, 1024)
        (ke_,), _, _ = _spec_reduce(ksrc, sr, 1024, 256, [_bands(fk, [(30, 120) if ksrc is not None else (20, 16000)])])
        b2, real2 = refine_steady(b, real, _onset(_db(ke_[:, 0]), 2), sr / 256, duration)
        if len(b2) >= 3 and np.ptp(np.diff(b2[1:])) < 1e-6:  # steady: put the beats on the kick attacks
            b2 = phase_fine(b2, ksrc, sr)
        if len(b2) != len(b) or np.abs(b2 - b).max() > 1e-6:
            # bars and beat confidence follow the moved beats (same bar phase, by nearest beat)
            first_bar_t = b[bars[1][0]] if len(bars) > 1 else b[bars[0][0]]
            bprob = np.interp(b2, b, bprob)
            b, real = b2, real2
            k1 = int(np.argmin(np.abs(b - first_bar_t)))
            starts = sorted(set([0] + list(range(k1 % meter, len(b), meter))))
            bars = [(s0, (starts[i + 1] if i + 1 < len(starts) else len(b)) - s0) for i, s0 in enumerate(starts)]
            bars = [x for x in bars if x[1] > 0]
    else:
        b, real, bprob, bars, meter = make_grid(beats, downbeats, duration, beat_prob)
    nb = len(b)
    ib = np.diff(b)
    med = float(np.median(ib[real[1:]])) if real[1:].sum() > 4 else float(np.median(ib))
    edges = np.concatenate([b, [min(duration, b[-1] + med)]])
    B = _Beats(edges)
    bar_start = np.array([s for s, _ in bars])
    nbar = len(bars)
    beat_bar = np.zeros(nb, int)
    for k, (s, c) in enumerate(bars):
        beat_bar[s:s + c] = k
    feat: dict[str, list] = {}

    # ---- mix bands
    m = _mono(mix)
    f = _freqs(sr, 2048)
    mb = [(20, 60), (60, 250), (250, 2000), (2000, 6000), (6000, 16000), (20, 16000)]
    (mxb,), _, tm = _spec_reduce(m, sr, 2048, 1024, [_bands(f, mb)])
    mxb_beat = B.mean(tm, mxb)
    names = ("sub", "low", "mid", "high", "air", "mix")
    mixdb = {k: _db(mxb_beat[:, j]) for j, k in enumerate(names)}
    for k in names:
        feat[k] = _ints(mixdb[k])
    mix_ref = _pct(mixdb["mix"], 95, -10.0)

    # ---- time-domain levels and stereo width per part (and the mix)
    def td(x):
        x = x.astype(np.float64, copy=False)
        mid = (x[0] + x[1]) * 0.5 if x.ndim == 2 else x
        side = (x[0] - x[1]) * 0.5 if x.ndim == 2 else np.zeros_like(x)
        cm = np.concatenate([[0.0], np.cumsum(mid * mid)])
        cs = np.concatenate([[0.0], np.cumsum(side * side)])
        i0 = np.clip((edges[:-1] * sr).astype(int), 0, len(mid))
        i1 = np.clip((edges[1:] * sr).astype(int), 0, len(mid))
        ln = np.maximum(i1 - i0, 1)
        pm = (cm[i1] - cm[i0]) / ln
        ps = (cs[i1] - cs[i0]) / ln
        return _db(pm + ps), ps / np.maximum(pm + ps, 1e-12)

    lvl, width = {}, {}
    for k in PARTS:
        lvl[k], width[k] = td(parts[k])
        feat[k] = _ints(lvl[k])

    # ---- part presence per beat: loud enough against the mix and against the part's own peak
    rel = {"drums": -16.0, "bass": -16.0, "other": -15.0, "vocals": -15.0}
    pres = {}
    for k in PARTS:
        top = _pct(lvl[k], 95, -30.0)
        pres[k] = ((lvl[k] - mixdb["mix"]) >= rel[k]) & (lvl[k] >= max(top - 20.0, -55.0))

    # ---- drums: kick / snare / toms / hi-hat / cymbals
    dm = _mono(parts["drums"])
    hop_d = 256
    fr_d = sr / hop_d
    envs = {}
    if drum_parts:
        for k in DRUM_PARTS:
            if k in drum_parts and drum_parts[k] is not None:
                y = _mono(drum_parts[k])
                fd = _freqs(sr, 1024)
                (e,), _, td_t = _spec_reduce(y, sr, 1024, hop_d, [_bands(fd, [(20, 16000)])])
                envs[k] = _db(e[:, 0])
        drum_src = "larsnet"
    if len(envs) < 4:
        fd = _freqs(sr, 1024)
        db_ = [(30, 120), (1200, 5000), (120, 350), (7000, 16000), (4000, 16000)]
        (e,), _, td_t = _spec_reduce(dm, sr, 1024, hop_d, [_bands(fd, db_)])
        E = _db(e)
        envs = {"kick": E[:, 0], "snare": E[:, 1], "toms": E[:, 2], "hihat": E[:, 3], "cymbals": E[:, 4]}
        drum_src = "bands"
    w_on = 0.045
    drum = {}
    for k, env in envs.items():
        on = _onset(env, 2)
        hit = B.window_max(td_t, on, b, w_on, w_on)                      # onset at the beat
        off = B.window_max(td_t, on, b + np.r_[ib, med] / 2, w_on, w_on)  # onset on the off-beat
        lv = B.mean(td_t, 10 ** (env / 10))
        lv = _db(lv)
        # onsets inside each beat (rolls)
        top_on = _pct(on, 99, 1.0)
        pk = _peaks(on, max(3.0, 0.35 * top_on), int(0.05 * fr_d))
        cnt = np.zeros(nb, int)
        if len(pk):
            bi = np.searchsorted(edges, td_t[pk], side="right") - 1
            bi = bi[(bi >= 0) & (bi < nb)]
            np.add.at(cnt, bi, 1)
        drum[k] = {"hit": hit, "off": off, "lvl": lv, "cnt": cnt, "on": on}
    # kick: a pulse on the beat (peak just after it against the valley just before it)
    ke = envs["kick"]
    ib_full = np.r_[ib, med]
    k_peak = B.window_max(td_t, ke, b, 0.02, 0.07)
    k_val = B.window_max(td_t, ke, b, 0.4 * ib_full, -0.03, fn=np.min)
    k_pulse = k_peak - k_val
    drum["kick"]["hit"] = np.maximum(k_pulse, 0)
    kick_on = (k_pulse >= 6.0) & (k_peak >= _pct(k_peak, 95, -20.0) - 18.0) & pres["drums"]
    for k in ("kick", "snare", "toms", "hihat", "cymbals"):
        ref = max(_pct(drum[k]["hit"], 95, 1.0), 1.0)
        feat[k] = _ints(100 * np.clip(drum[k]["hit"] / ref, 0, 1), 0, 100)
    feat["kick_on"] = [int(x) for x in kick_on]
    hat_ref = _pct(drum["hihat"]["lvl"], 95, -30.0)
    hat_on = (drum["hihat"]["lvl"] >= hat_ref - 15.0) & pres["drums"]
    feat["hat_lvl"] = _ints(drum["hihat"]["lvl"])
    feat["rolls"] = [int(x) for x in np.minimum(drum["snare"]["cnt"], 9)]

    # ---- bass: level from the part, root note per beat (harmonic sum on a decimated signal)
    bm = _mono(parts["bass"])
    dec = 16
    if len(bm) > dec * 4096:
        k_ = np.ones(dec) / dec
        bl = np.convolve(bm, np.convolve(k_, k_), mode="same")[::dec]
    else:
        bl = bm[::dec]
    srb = sr / dec
    fb = _freqs(srb, 4096)
    cand = np.arange(24, 56)  # MIDI C1 .. G3
    W = np.zeros((len(fb), len(cand)), np.float32)
    for j, mnote in enumerate(cand):
        f0 = 440.0 * 2 ** ((mnote - 69) / 12)
        for h, wgt in ((1, 1.0), (2, 0.8), (3, 0.5), (4, 0.35)):
            fh = f0 * h
            if fh > srb / 2 - 10:
                continue
            d = 12 * np.log2(np.maximum(fb, 1e-3) / fh)
            W[:, j] += wgt * np.exp(-0.5 * (d / 0.25) ** 2) * (fb > 20)
    (S,), _, tb = _spec_reduce(bl, srb, 4096, 256, [W])
    S_beat = B.mean(tb, S)
    best = np.argmax(S_beat, axis=1)
    srt = np.sort(S_beat, axis=1)
    prom = srt[:, -1] / np.maximum(srt[:, -2], 1e-12)
    note = (cand[best] % 12).astype(int)
    bass_note = np.where(pres["bass"] & (prom > 1.15), note, -1)
    feat["bass_note"] = [int(x) for x in bass_note]

    # ---- other: brightness, noise (risers), high band, chroma
    om = _mono(parts["other"])
    fo = _freqs(sr, 2048)
    tot_o = _bands(fo, [(20, 16000)])
    cen_o = (fo * (fo < 16000))[:, None].astype(np.float32)
    hi_o = _bands(fo, [(4000, 16000)])
    flat_sel = ((fo >= 2000) & (fo <= 12000)).astype(np.float32)[:, None]
    flat_mean = flat_sel / flat_sel.sum()
    ch_o = _chroma_mat(fo, 55, 4000)
    (to, co, ho, am, cho), (lm,), t_o = _spec_reduce(om, sr, 2048, 1024, [tot_o, cen_o, hi_o, flat_mean, ch_o],
                                                     [flat_mean])
    o_tot = B.mean(t_o, to)[:, 0]
    bright = B.mean(t_o, co)[:, 0] / np.maximum(o_tot, 1e-12)
    o_hi = _db(B.mean(t_o, ho)[:, 0])
    flat = B.mean(t_o, np.exp(lm[:, 0]) / np.maximum(am[:, 0], 1e-12))
    feat["bright"] = _ints(bright / 100.0, 0)          # centroid in units of 100 Hz
    feat["noise"] = _ints(100 * np.clip(flat, 0, 1), 0, 100)
    feat["other_hi"] = _ints(o_hi)
    chroma_o = B.mean(t_o, cho)

    # ---- vocals: fine-grained level for phrases, onsets for chops, chroma for hooks
    vm = _mono(parts["vocals"])
    fv = _freqs(sr, 2048)
    vb = _bands(fv, [(200, 8000), (300, 4000)])
    ch_v = _chroma_mat(fv, 100, 2000)
    (ve, chv), _, t_v = _spec_reduce(vm, sr, 2048, 512, [vb, ch_v])
    v_db = _db(ve[:, 0])
    v_on = _onset(_db(ve[:, 1]), 1)
    chroma_v = B.mean(t_v, chv)

    # ---- harmonic chroma for keys (other + vocals + bass notes)
    bass_hist = np.zeros((nb, 12))
    for i, nt in enumerate(bass_note):
        if nt >= 0:
            bass_hist[i, nt] = 1.0
    def _nrm(c):
        s = c.sum(axis=1, keepdims=True)
        return c / np.maximum(s, 1e-12)
    harm = _nrm(np.sqrt(np.maximum(chroma_o, 0))) + 0.6 * _nrm(np.sqrt(np.maximum(chroma_v, 0))) * \
        pres["vocals"][:, None] + 0.4 * bass_hist
    key_all, key_r = _key_of(harm.sum(axis=0))

    # ---------------------------------------------------------------- per bar
    def pb(x):
        return _bar_mean(np.asarray(x, dtype=np.float64), bars)

    P = {k: pb(pres[k]) for k in PARTS}
    P["kick"] = pb(kick_on)
    P["hihat"] = pb(hat_on)
    bar_mix = pb(mixdb["mix"]) - mix_ref
    bar_low = pb(np.maximum(mixdb["sub"], mixdb["low"])) - _pct(np.maximum(mixdb["sub"], mixdb["low"]), 95, -15)
    bar_bright = pb(bright)
    bar_roll = pb(np.minimum(drum["snare"]["cnt"], 6))
    bar_noise = pb(flat)
    bar_ohi = pb(o_hi)
    e = 0.45 * np.clip((bar_mix + 24) / 24, 0, 1) + 0.2 * P["kick"] + 0.15 * P["bass"] + 0.1 * P["hihat"] + \
        0.1 * np.clip(bar_bright / max(_pct(bar_bright, 95, 1.0), 1.0), 0, 1)
    energy = np.clip(100 * e, 0, 100)

    four_otf = float((P["kick"] >= 0.75).mean()) if nbar else 0.0
    if dance is None:
        dance = four_otf >= 0.35
    mode = "edm" if dance else "song"

    # ---------------------------------------------------------------- boundaries
    chb = np.array([harm[s:s + c].mean(axis=0) for s, c in bars]) if nbar else np.zeros((0, 12))
    chb = chb / np.maximum(np.linalg.norm(chb, axis=1, keepdims=True), 1e-9)
    X = np.column_stack([P["drums"], P["kick"], P["bass"], P["other"], P["vocals"], P["hihat"],
                         np.clip((bar_mix + 30) / 30, 0, 1), np.clip(bar_low / 20 + 1, 0, 1),
                         np.clip(bar_bright / max(_pct(bar_bright, 95, 1.0), 1.0), 0, 1), chb * 0.6])
    nov = _novelty(X, 4) + 0.6 * _novelty(X, 8)
    nov = nov / max(_pct(nov, 98, 1.0), 1e-9)
    ev = np.zeros(nbar)
    wts = {"kick": 1.0, "bass": 1.0, "vocals": 0.6, "other": 0.5, "hihat": 0.3}
    for k, wgt in wts.items():
        v = P[k]
        for i in range(1, nbar):
            a = v[max(0, i - 2):i].mean()
            z = v[i:i + 2].mean()
            if (a >= 0.5) != (z >= 0.5) and abs(a - z) >= 0.4:
                ev[i] += wgt * min(1.0, abs(a - z) / 0.7)
    for i in range(1, nbar):
        de = bar_mix[i:i + 2].mean() - bar_mix[max(0, i - 2):i].mean()
        if abs(de) >= 4:
            ev[i] += 0.6 * min(1.0, abs(de) / 8)
    score = nov + ev
    phase = 0
    if nbar >= 8:
        phase = int(np.argmax([score[r::4].sum() for r in range(4)]))
    cands = sorted(range(1, nbar), key=lambda i: -(score[i] + (0.15 if (i - phase) % 4 == 0 else 0)))
    chosen = [0]
    pickup = bool(bars) and bars[0][1] < meter
    for i in cands:
        if pickup and i == 1:
            continue
        s_ = score[i] + (0.15 if (i - phase) % 4 == 0 else 0)
        if s_ < 0.55:
            break
        gap = 2 if ev[i] >= 1.4 else 4
        if all(abs(i - j) >= gap for j in chosen) and nbar - i >= 2:
            chosen.append(i)
    chosen = sorted(chosen)
    segs = [(a, z) for a, z in zip(chosen, chosen[1:] + [nbar])]

    # ---------------------------------------------------------------- labels
    def seg_stats(a, z):
        sl = slice(a, z)
        return {"kick": float(P["kick"][sl].mean()), "bass": float(P["bass"][sl].mean()),
                "drums": float(P["drums"][sl].mean()), "other": float(P["other"][sl].mean()),
                "vocals": float(P["vocals"][sl].mean()), "hihat": float(P["hihat"][sl].mean()),
                "mix": float(bar_mix[sl].mean()), "low": float(bar_low[sl].mean()),
                "energy": float(energy[sl].mean())}

    st = [seg_stats(a, z) for a, z in segs]
    labels = [""] * len(segs)
    conf = [0.5] * len(segs)
    if mode == "edm":
        labels, conf, segs, st = _label_edm(segs, st, P, bar_mix, bar_low, bar_roll, bar_noise, bar_ohi,
                                            seg_stats)
    else:
        labels, conf = _label_song(segs, st, chb, P)

    # ---------------------------------------------------------------- exact drops, risers, impacts
    low_b = np.maximum(mixdb["sub"], mixdb["low"])
    drops = []
    for (a, z), lab in zip(segs, labels):
        if lab not in ("drop", "chorus"):
            continue
        s0 = bars[max(0, a - 1)][0]
        s1 = bars[min(nbar - 1, a + 1)][0] + bars[min(nbar - 1, a + 1)][1]
        # the drop is the first beat from which bass, lows (and kick) hold the section's own level
        sec_b = slice(bars[a][0], bars[min(z, a + 4) - 1][0] + bars[min(z, a + 4) - 1][1])
        tb_ = float(np.median(lvl["bass"][sec_b]))
        tl_ = float(np.median(low_b[sec_b]))
        tk_ = float(np.mean(kick_on[sec_b]))
        best_j = None
        for j in range(max(2, s0), min(nb - 4, s1)):
            if (lvl["bass"][j:j + 4] >= tb_ - 4).all() and (low_b[j:j + 4] >= tl_ - 4).all() and \
                    (tk_ < 0.5 or kick_on[j:j + 4].mean() >= 0.5):
                best_j = j
                break
        if best_j is None:
            best_j = bars[a][0]
        best_d = float(low_b[best_j:best_j + 4].mean() - low_b[max(0, best_j - 4):best_j].mean()) \
            if best_j >= 1 else 0.0
        if not bars[beat_bar[best_j]][0] == best_j and best_j + 1 < nb and \
                bars[beat_bar[best_j + 1]][0] == best_j + 1 and lvl["bass"][best_j] < tb_ - 2:
            best_j += 1  # one beat early on a ramp: the drop is the downbeat right after
        drops.append({"bar": int(beat_bar[best_j]), "beat": int(best_j), "t": round(float(b[best_j]), 3),
                      "on_downbeat": bool(best_j == bars[beat_bar[best_j]][0]),
                      "jump_db": round(float(best_d), 1), "label": lab})

    # a section that holds a drop starts on the drop's bar
    for d in drops:
        for i, (a, z) in enumerate(segs):
            if labels[i] == d["label"] and abs(a - d["bar"]) <= 2 and d["bar"] != a and i > 0:
                pa, pz = segs[i - 1]
                if pa < d["bar"] < z:
                    segs[i - 1] = (pa, d["bar"])
                    segs[i] = (d["bar"], z)
                break
    rb = _riser_curve(flat, o_hi, bright, drum["snare"]["cnt"], drum["cymbals"]["lvl"])
    rbar = pb(rb)
    risers = []
    sec_en = [float(energy[a:z].mean()) for a, z in segs]
    for si, ((a, z), lab) in enumerate(zip(segs, labels)):
        if a < 4 or not (lab in ("drop", "build", "chorus") or (si and sec_en[si] >= sec_en[si - 1] + 10)):
            continue
        for L in (16, 8, 4):
            if a - L < 0:
                continue
            w = rbar[a - L:a]
            sl = np.polyfit(np.arange(L), w, 1)[0]
            rise = w[-2:].mean() - w[:2].mean()
            mono = float((np.diff(w) > -0.05).mean())
            if sl > 0 and rise >= 0.9 and mono >= 0.6:
                risers.append({"end_bar": int(a), "bars": L, "rise": round(float(rise), 2), "into": lab})
                break
    cym = drum["cymbals"]["hit"]
    cref = max(_pct(cym, 97, 1.0), 1.0)
    impacts = [int(k) for k, (s, c) in enumerate(bars) if cym[s] >= 0.6 * cref and
               (k == 0 or bar_mix[k] - bar_mix[k - 1] >= 3 or k in [a for a, _ in segs])]

    rolls = []
    cnt = drum["snare"]["cnt"]
    i = 0
    while i < nb:
        if cnt[i] >= 3:
            j = i
            while j < nb and cnt[j] >= 2:
                j += 1
            if j - i >= 2:
                rolls.append({"beat": int(i), "bar": int(beat_bar[i]), "beats": int(j - i),
                              "peak": int(cnt[i:j].max())})
            i = j
        else:
            i += 1

    # ---------------------------------------------------------------- per-part maps: loops, fills
    sixteenth = {}
    don = np.maximum.reduce([drum[k]["on"] for k in drum])
    sixteenth["drums"] = _grid16(td_t, don, b, bars, "max")
    sixteenth["bass"] = _grid16(tb, np.log(S.sum(axis=1) + 1e-12), b, bars, "mean")
    sixteenth["other"] = _grid16(t_o, _db(to[:, 0]), b, bars, "mean")
    sixteenth["vocals"] = _grid16(t_v, v_db, b, bars, "mean")
    chord = {"other": np.array([chroma_o[s:s + c].mean(axis=0) for s, c in bars]),
             "vocals": np.array([chroma_v[s:s + c].mean(axis=0) for s, c in bars])}
    fills = []
    g = sixteenth["drums"]
    for k in range(3, nbar):
        if P["drums"][k] < 0.5:
            continue
        if _corr(g[k - 1], g[k - 2]) >= 0.75 and _corr(g[k], g[k - 1]) < 0.45:
            fills.append(int(k))
    part_maps = {}
    for k in PARTS:
        vec = sixteenth[k]
        if k in chord:
            cv = chord[k] / np.maximum(np.linalg.norm(chord[k], axis=1, keepdims=True), 1e-9)
            vec = np.column_stack([vec, cv * 3])
        on_lv = lvl[k][pres[k]]
        off_lv = lvl[k][~pres[k]]
        clean = 1.0
        if len(on_lv) > 8 and len(off_lv) > 8:
            clean = float(np.clip((np.median(on_lv) - np.median(off_lv)) / 30.0, 0, 1))
        part_maps[k] = {"on": [int(round(100 * x)) for x in P[k]],
                        "loops": _loops(vec, P[k], bars),
                        "clean": round(clean, 2),
                        "width": [int(round(100 * x)) for x in pb(width[k])]}
    part_maps["kick"] = {"on": [int(round(100 * x)) for x in P["kick"]]}
    part_maps["hihat"] = {"on": [int(round(100 * x)) for x in P["hihat"]]}

    # ---------------------------------------------------------------- vocals
    vocal = _vocal_map(t_v, v_db, v_on, mixdb["mix"], edges, chroma_v_frames=(t_v, chv), b=b, bars=bars,
                       beat_bar=beat_bar, pres=pres["vocals"])

    # ---------------------------------------------------------------- sections out
    sections = []
    for (a, z), lab, c in zip(segs, labels, conf):
        ch = harm[bars[a][0]:bars[z - 1][0] + bars[z - 1][1]].sum(axis=0)
        k_, kr = _key_of(ch)
        s_ = seg_stats(a, z)
        sections.append({"bar": int(a), "bars": int(z - a), "beat": int(bars[a][0]),
                         "t": round(float(b[bars[a][0]]), 3), "label": lab, "conf": round(float(c), 2),
                         "energy": int(round(s_["energy"])),
                         "parts": {p: int(round(100 * s_[p])) for p in ("drums", "kick", "bass", "other",
                                                                          "vocals", "hihat")},
                         "key": k_, "key_r": kr})

    # mix-in / mix-out candidates (DJ-friendly = drums with little melody and no voice)
    mix_in, mix_out = [], []
    for s in sections:
        pp = s["parts"]
        friendly = (pp["kick"] / 100) * (1 - pp["vocals"] / 100) * (1 - 0.5 * pp["other"] / 100)
        if s["label"] in ("intro", "groove", "breakdown", "drop", "verse", "chorus", "build"):
            mix_in.append({"bar": s["bar"], "label": s["label"], "friendly": round(friendly, 2)})
        if s["label"] in ("outro", "breakdown", "groove", "break", "bridge") and s["bar"] > nbar * 0.4:
            mix_out.append({"bar": s["bar"], "label": s["label"], "friendly": round(friendly, 2)})

    fit = grid_fit(b, real, bars)
    bar_conf = pb(bprob) if bprob is not None else np.ones(nbar)
    return {
        "version": MAP_VERSION, "mode": mode, "family": family, "duration": round(duration, 3),
        "meter": meter, "four_on_floor": round(four_otf, 2), "drum_split": drum_src,
        "beats": [round(float(x), 3) for x in b], "beat_real": [int(x) for x in real],
        "bars": [[int(s), int(c)] for s, c in bars], "bar_conf": [int(round(100 * x)) for x in bar_conf],
        "fit": fit, "bpm": fit["bpm"], "phrase_phase": phase,
        "key": key_all, "key_r": key_r,
        "feat": feat, "energy": [int(round(x)) for x in energy],
        "novelty": [int(round(100 * min(1.5, x))) for x in score],
        "sections": sections, "drops": drops, "risers": risers, "impacts": impacts, "rolls": rolls,
        "fills": fills, "parts": part_maps, "vocal": vocal, "mix_in": mix_in, "mix_out": mix_out,
    }


def _corr(a, b) -> float:
    a = np.asarray(a, float)
    b = np.asarray(b, float)
    if a.std() < 1e-9 or b.std() < 1e-9:
        return 1.0 if np.allclose(a, b, atol=1e-6) else 0.0
    return float(np.corrcoef(a, b)[0, 1])


def _novelty(X: np.ndarray, w: int) -> np.ndarray:
    n = len(X)
    if n < 2 * w + 1:
        return np.zeros(n)
    Z = (X - X.mean(axis=0)) / np.maximum(X.std(axis=0), 1e-6)
    Z = Z / np.maximum(np.linalg.norm(Z, axis=1, keepdims=True), 1e-9)
    S = Z @ Z.T
    g = np.exp(-0.5 * ((np.arange(-w, w) + 0.5) / (w * 0.6)) ** 2)
    K = np.outer(g, g) * np.outer(np.r_[-np.ones(w), np.ones(w)], np.r_[-np.ones(w), np.ones(w)])
    Sp = np.pad(S, w, mode="edge")
    out = np.zeros(n)
    for i in range(n):
        out[i] = (Sp[i:i + 2 * w, i:i + 2 * w] * K).sum()
    return np.maximum(out, 0)


def _grid16(t, v, b, bars, how) -> np.ndarray:
    """Each bar as a vector of 16 steps (a 16th note each in 4/4) of the frame values."""
    out = np.zeros((len(bars), 16))
    bn = np.concatenate([b, [b[-1] + (b[-1] - b[-2])]])
    for k, (s, c) in enumerate(bars):
        t0, t1 = bn[s], bn[min(s + c, len(bn) - 1)]
        st = np.linspace(t0, t1, 17)
        lo = np.searchsorted(t, st[:-1])
        hi = np.maximum(np.searchsorted(t, st[1:]), lo + 1)
        for j in range(16):
            a = min(lo[j], len(v) - 1)
            seg = v[a:max(hi[j], a + 1)]
            out[k, j] = seg.max() if how == "max" else seg.mean()
    return out


def _loops(vec: np.ndarray, pres: np.ndarray, bars, top: int = 8) -> list:
    """Loopable spans of a part: [bar, length in bars, score] where the part plays throughout and the
    span is repeated right after it (so a loop of it sounds like the track itself)."""
    nbar = len(bars)
    cands = []
    for L in (1, 2, 4, 8):
        for i in range(0, nbar - 2 * L + 1):
            if pres[i:i + 2 * L].min() < 0.75:
                continue
            if any(c != 4 for _, c in bars[i:i + 2 * L]):
                continue
            a = vec[i:i + L].ravel()
            z = vec[i + L:i + 2 * L].ravel()
            sc = _corr(a, z)
            if sc >= 0.8:
                cands.append((sc + 0.02 * L, i, L, sc))
    cands.sort(reverse=True)
    out, used = [], np.zeros(nbar, bool)
    for _, i, L, sc in cands:
        if used[i:i + L].any():
            continue
        used[i:i + L] = True
        out.append([int(i), int(L), round(float(sc), 2)])
        if len(out) >= top:
            break
    return sorted(out)


def _riser_curve(flat, o_hi, bright, snare_cnt, cym_lvl) -> np.ndarray:
    def z(x):
        x = np.asarray(x, float)
        return (x - np.median(x)) / max(np.std(x), 1e-6)
    r = z(flat) + 0.8 * z(o_hi) + 0.5 * z(bright) + 0.4 * z(np.minimum(snare_cnt, 6)) + 0.3 * z(cym_lvl)
    return _smooth(r, 4)


def _label_edm(segs, st, P, bar_mix, bar_low, bar_roll, bar_noise, bar_ohi, seg_stats):
    """EDM labels from what each part does. full = kick and bass playing with the song near its loudest."""
    n = len(segs)

    def is_full(s):
        return s["kick"] >= 0.5 and s["bass"] >= 0.5 and s["mix"] >= -4.5

    def is_quiet(s):
        return s["kick"] < 0.3 or (s["bass"] < 0.3 and s["mix"] < -7)

    full = [is_full(s) for s in st]
    quiet = [is_quiet(s) for s in st]
    labels = []
    for i, s in enumerate(st):
        if full[i]:
            prev_full = i > 0 and full[i - 1]
            labels.append("groove" if prev_full or i == 0 else "drop")
        elif quiet[i]:
            labels.append("breakdown")
        else:
            labels.append("groove")
    # intro: everything before the first full section that is not itself a breakdown with no drums
    first_full = next((i for i in range(n) if full[i]), None)
    if first_full is not None:
        for i in range(first_full):
            labels[i] = "intro"
    elif n:
        labels[0] = "intro"
    # outro: after the last full section, the remaining non-full sections
    last_full = max((i for i in range(n) if full[i]), default=None)
    if last_full is not None:
        for i in range(last_full + 1, n):
            labels[i] = "outro"
        # a long last full section that thins out (vocals/other leave) near the end
    # builds: the section right before a drop, if it rises (energy, riser noise, snare rolls) or is short
    out_segs, out_labels, out_conf = [], [], []
    for i, (a, z) in enumerate(segs):
        lab = labels[i]
        nxt = labels[i + 1] if i + 1 < n else None
        if nxt == "drop" and lab in ("breakdown", "groove", "intro") and z - a >= 2:
            L = z - a
            noise_rise = bar_noise[z - min(L, 4):z].mean() - bar_noise[a:a + min(L, 4)].mean()
            mix_rise = bar_mix[z - min(L, 2):z].mean() - bar_mix[a:a + min(L, 2)].mean()
            roll = bar_roll[max(a, z - 4):z].max() >= 2
            hi_rise = bar_ohi[z - min(L, 4):z].mean() - bar_ohi[a:a + min(L, 4)].mean()
            rising = roll or noise_rise > 0.03 or mix_rise > 2 or hi_rise > 3
            if rising and L >= 12:
                # split the riser off the end of a long breakdown (on a 4-bar line from the end)
                start = z - 8 if L >= 16 else z - 4
                bstart = _rise_start(bar_ohi, bar_noise, bar_roll, a, z) or start
                bstart = max(a + 4, min(bstart, z - 2))
                out_segs += [(a, bstart), (bstart, z)]
                out_labels += [lab, "build"]
                out_conf += [0.6, 0.6]
                continue
            if (rising or L <= 8) and (i > 0 or L <= 4):
                lab = "build"
        out_segs.append((a, z))
        out_labels.append(lab)
        out_conf.append(0.6)
    # confidences from contrast with the neighbours
    st2 = [seg_stats(a, z) for a, z in out_segs]
    for i, lab in enumerate(out_labels):
        s = st2[i]
        p = st2[i - 1] if i > 0 else None
        if lab == "drop" and p is not None:
            c = (s["low"] - p["low"]) / 12 + (s["kick"] - p["kick"])
            out_conf[i] = float(np.clip(0.4 + 0.4 * c, 0.3, 0.98))
        elif lab == "breakdown":
            out_conf[i] = float(np.clip(0.5 + 0.5 * (1 - s["kick"]) - 0.2 * s["bass"], 0.3, 0.95))
        elif lab == "build":
            out_conf[i] = 0.7 if (i + 1 < len(out_labels) and out_labels[i + 1] == "drop") else 0.5
        elif lab in ("intro", "outro"):
            out_conf[i] = float(np.clip(0.5 + 0.4 * s["kick"] * (1 - s["vocals"]), 0.4, 0.9))
        else:
            out_conf[i] = float(np.clip(0.4 + 0.5 * min(s["kick"], s["bass"]), 0.3, 0.9))
    return out_labels, out_conf, out_segs, st2


def _rise_start(bar_ohi, bar_noise, bar_roll, a, z):
    """Where the rise toward the drop starts: the last bar from which highs/noise only go up."""
    L = z - a
    if L < 6:
        return None
    sig = (bar_ohi[a:z] - bar_ohi[a:z].mean()) / max(bar_ohi[a:z].std(), 1e-6) + \
        (bar_noise[a:z] - bar_noise[a:z].mean()) / max(bar_noise[a:z].std(), 1e-6) + 0.5 * bar_roll[a:z]
    sig = _smooth(sig, 2)
    k = L - 1
    while k > 0 and sig[k - 1] <= sig[k] + 0.15:
        k -= 1
    if L - k < 4:
        return None
    k = a + k
    # snap to a 4-bar line counted back from the drop
    return z - int(round((z - k) / 4.0)) * 4


def _label_song(segs, st, chb, P):
    """Song labels: repeated, louder vocal sections are choruses; other vocal sections verses."""
    n = len(segs)
    labels = [""] * n
    conf = [0.5] * n
    if not n:
        return labels, conf
    vecs = []
    for a, z in segs:
        c = chb[a:z].mean(axis=0)
        vecs.append(c / max(np.linalg.norm(c), 1e-9))
    rep = np.zeros(n)
    for i in range(n):
        for j in range(n):
            if i != j and float(vecs[i] @ vecs[j]) > 0.93:
                rep[i] += 1
    voc = [s["vocals"] >= 0.4 for s in st]
    en = np.array([s["energy"] for s in st])
    voc_en = en[np.array(voc)] if any(voc) else en
    hi = np.median(voc_en) if len(voc_en) else 50
    first_voc = next((i for i in range(n) if voc[i]), n)
    last_voc = max((i for i in range(n) if voc[i]), default=-1)
    for i in range(n):
        if i < first_voc:
            labels[i] = "intro"
            conf[i] = 0.7
        elif i > last_voc:
            labels[i] = "outro"
            conf[i] = 0.7
        elif not voc[i]:
            labels[i] = "break"
            conf[i] = 0.6
        elif rep[i] >= 1 and en[i] >= hi:
            labels[i] = "chorus"
            conf[i] = float(np.clip(0.5 + 0.1 * rep[i], 0.5, 0.9))
        else:
            labels[i] = "verse"
            conf[i] = 0.55
    for i in range(n):
        a, z = segs[i]
        if labels[i] == "verse" and rep[i] == 0 and i > 0.6 * n and "chorus" in labels:
            labels[i] = "bridge"
        if labels[i] in ("verse", "break") and i + 1 < n and labels[i + 1] == "chorus" and z - a <= 8 and \
                en[i] < en[i + 1]:
            labels[i] = "build"
    return labels, conf


def _vocal_map(t_v, v_db, v_on, mix_beat_db, edges, chroma_v_frames, b, bars, beat_bar, pres):
    """Vocal phrases (s), groups of repeated phrases (hooks), chop onsets, acapella windows (bars)."""
    top = _pct(v_db, 97, -20.0)
    act = v_db >= max(top - 24.0, -50.0)
    # the vocal must matter against the mix too (beat resolution -> frames)
    bi = np.clip(np.searchsorted(edges, t_v, side="right") - 1, 0, len(pres) - 1)
    act &= pres[bi] | (v_db >= top - 10)
    phrases = []
    i, nf = 0, len(act)
    dt = float(t_v[1] - t_v[0]) if nf > 1 else 0.0116
    while i < nf:
        if act[i]:
            j = i
            gap = 0
            k = i
            while k < nf and gap * dt < 0.3:
                if act[k]:
                    j = k
                    gap = 0
                else:
                    gap += 1
                k += 1
            if (j - i) * dt >= 0.4:
                phrases.append([float(t_v[i]), float(t_v[j])])
            i = k
        else:
            i += 1
    # hooks: phrases with the same pitch content and length
    tc, chv = chroma_v_frames
    vecs = []
    for t0, t1 in phrases:
        a, z = np.searchsorted(tc, [t0, t1])
        c = chv[a:max(z, a + 1)].sum(axis=0)
        vecs.append(c / max(np.linalg.norm(c), 1e-9))
    group = [-1] * len(phrases)
    gid = 0
    for i in range(len(phrases)):
        if group[i] >= 0:
            continue
        li = phrases[i][1] - phrases[i][0]
        members = [i]
        for j in range(i + 1, len(phrases)):
            if group[j] >= 0:
                continue
            lj = phrases[j][1] - phrases[j][0]
            if 0.75 <= lj / max(li, 1e-3) <= 1.33 and float(vecs[i] @ vecs[j]) >= 0.92:
                members.append(j)
        if len(members) >= 3:
            for j in members:
                group[j] = gid
            gid += 1
    counts = {}
    for g in group:
        if g >= 0:
            counts[g] = counts.get(g, 0) + 1
    main = max(counts, key=counts.get) if counts else -1
    # chops: vocal onsets inside phrases
    thr = max(2.0, _pct(v_on, 98, 3.0) * 0.3)
    pk = _peaks(v_on, thr, max(1, int(0.08 / dt)))
    chops = []
    pi = 0
    for p in pk:
        t = float(t_v[p])
        while pi < len(phrases) and phrases[pi][1] < t:
            pi += 1
        if pi < len(phrases) and phrases[pi][0] - 0.05 <= t <= phrases[pi][1]:
            j = int(np.searchsorted(b, t, side="right") - 1)
            j = max(0, min(j, len(b) - 2))
            pos = j + (t - b[j]) / max(b[j + 1] - b[j], 1e-3)
            chops.append([round(t, 3), round(float(pos), 2), int(min(99, 100 * v_on[p] / max(thr * 3, 1e-6)))])
    # acapella windows: bars with voice throughout, 2 bars or longer
    vb = np.array([pres[s:s + c].mean() for s, c in bars])
    acap = []
    k = 0
    while k < len(vb):
        if vb[k] >= 0.6:
            j = k
            while j < len(vb) and vb[j] >= 0.6:
                j += 1
            if j - k >= 2:
                acap.append([int(k), int(j - k)])
            k = j
        else:
            k += 1
    return {"phrases": [[round(a, 2), round(z, 2), g] for (a, z), g in zip(phrases, group)],
            "hook_group": main, "chops": chops[:600], "acapella": acap,
            "on": [int(round(100 * x)) for x in vb]}
