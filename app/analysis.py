"""Track analysis: tempo, beat grid, downbeats, phrases, key, loudness, energy map (numpy/scipy, cached in SQLite).
Assumes a constant tempo; `bpm_conf` says how well the track holds it (low: not beat-matched)."""
from __future__ import annotations

import math
import subprocess

import numpy as np
from scipy import signal

ANALYSIS_VERSION = 4
SR = 22050
HOP = 256
NFFT = 1024
FR = SR / HOP  # onset-envelope frame rate (~86 Hz)

CAMELOT_MAJOR = {0: "8B", 7: "9B", 2: "10B", 9: "11B", 4: "12B", 11: "1B", 6: "2B", 1: "3B", 8: "4B", 3: "5B", 10: "6B", 5: "7B"}
CAMELOT_MINOR = {9: "8A", 4: "9A", 11: "10A", 6: "11A", 1: "12A", 8: "1A", 3: "2A", 10: "3A", 5: "4A", 0: "5A", 7: "6A", 2: "7A"}
NOTE = ["C", "C#", "D", "Eb", "E", "F", "F#", "G", "Ab", "A", "Bb", "B"]
# Krumhansl-Kessler key profiles
KK_MAJOR = np.array([6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88])
KK_MINOR = np.array([6.33, 2.68, 3.52, 5.38, 2.60, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17])


class AnalysisError(Exception):
    pass


def decode_mono(path: str, sr: int = SR, timeout: int = 180) -> np.ndarray:
    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-i", path, "-vn", "-ac", "1", "-ar", str(sr), "-f", "f32le", "-"]
    p = subprocess.run(cmd, capture_output=True, timeout=timeout)
    if p.returncode != 0:
        raise AnalysisError(p.stderr.decode(errors="replace").strip()[-300:] or "ffmpeg failed")
    y = np.frombuffer(p.stdout, dtype=np.float32)
    if y.size < sr * 20:
        raise AnalysisError("shorter than 20 s")
    return y


# ---------------------------------------------------------------- spectral features

def _stft_mag(y: np.ndarray, nfft: int, hop: int, chunk: int = 4096):
    win = np.hanning(nfft).astype(np.float32)
    n = 1 + max(0, (len(y) - nfft) // hop)
    out = np.empty((n, nfft // 2 + 1), dtype=np.float32)
    for i in range(0, n, chunk):
        m = min(chunk, n - i)
        idx = (np.arange(m)[:, None] + i) * hop + np.arange(nfft)[None, :]
        out[i:i + m] = np.abs(np.fft.rfft(y[idx] * win, axis=1))
    return out


def _onset_features(y: np.ndarray):
    mag = _stft_mag(y, NFFT, HOP)
    freqs = np.fft.rfftfreq(NFFT, 1 / SR)
    logm = np.log1p(100.0 * mag)
    flux = np.maximum(0.0, np.diff(logm, axis=0, prepend=logm[:1]))
    full = flux[:, (freqs > 30) & (freqs < 8000)].sum(axis=1)
    low = flux[:, (freqs > 30) & (freqs < 150)].sum(axis=1)
    # frame energies for loudness maps
    p = (mag ** 2)
    rms_all = p[:, freqs > 30].sum(axis=1)
    rms_low = p[:, (freqs > 30) & (freqs < 150)].sum(axis=1)
    return full.astype(np.float64), low.astype(np.float64), rms_all, rms_low


def _norm_env(x: np.ndarray) -> np.ndarray:
    # remove slow trend, keep positive part
    w = int(FR * 1.0) | 1
    trend = np.convolve(x, np.ones(w) / w, mode="same")
    e = np.maximum(0.0, x - trend)
    s = e.std()
    return e / s if s > 0 else e


# ---------------------------------------------------------------- tempo + grid

def _tempo_candidates(env: np.ndarray):
    n = len(env)
    f = np.fft.rfft(env - env.mean(), 2 * n)
    acf = np.fft.irfft(np.abs(f) ** 2)[:n]
    acf /= acf[0] if acf[0] > 0 else 1
    bpms = np.arange(60.0, 200.0, 0.5)
    lags = 60.0 * FR / bpms

    def at(l):
        l = np.clip(l, 1, n - 2)
        i = np.floor(l).astype(int)
        fr = l - i
        return acf[i] * (1 - fr) + acf[i + 1] * fr

    score = at(lags) + 0.5 * at(2 * lags) + 0.25 * at(4 * lags)
    prior = np.exp(-0.5 * (np.log2(bpms / 122.0) / 0.55) ** 2)
    total = score * (0.35 + prior)
    order = np.argsort(total)[::-1]
    cands = []
    for i in order:
        b = bpms[i]
        if all(abs(b - c) > 2.0 for c in cands):
            cands.append(b)
        if len(cands) >= 4:
            break
    return cands


def _fold(env: np.ndarray, period: float, bins: int = 96):
    t = np.arange(len(env))
    ph = ((t % period) / period * bins).astype(int) % bins
    h = np.bincount(ph, weights=env, minlength=bins)
    # circular smoothing (~1 bin each side)
    h = 0.5 * h + 0.25 * np.roll(h, 1) + 0.25 * np.roll(h, -1)
    return h


def _sharpness(h: np.ndarray) -> float:
    m = h.mean()
    return float(h.max() / m) if m > 0 else 0.0


def _refine(env: np.ndarray, bpm0: float):
    best = (0.0, bpm0)
    for step, span in ((0.05, 0.03), (0.005, 0.0006)):
        centre = best[1]
        lo, hi = centre * (1 - span), centre * (1 + span)
        for b in np.arange(lo, hi + 1e-9, step):
            s = _sharpness(_fold(env, 60.0 * FR / b))
            if s > best[0]:
                best = (s, float(b))
    bpm = best[1]
    period = 60.0 * FR / bpm
    h = _fold(env, period, bins=192)
    k = int(np.argmax(h))
    # parabolic peak interpolation for sub-bin phase
    a, b_, c = h[(k - 1) % 192], h[k], h[(k + 1) % 192]
    d = 0.5 * (a - c) / (a - 2 * b_ + c) if (a - 2 * b_ + c) != 0 else 0.0
    phase_frames = ((k + d) / 192.0) * period
    return bpm, best[0], phase_frames


def _local_offsets(env: np.ndarray, period: float, phase_frames: float, beats_per_win: int = 16):
    """Per-window beat offset (frames) from the global grid, with weights; skips beatless windows."""
    win = int(period * beats_per_win)
    rows = []
    bins = 96
    for s in range(0, len(env) - win, max(1, win // 2)):
        seg = env[s:s + win]
        t = np.arange(s, s + win)
        ph = (((t - phase_frames) % period) / period * bins).astype(int) % bins
        hh = np.bincount(ph, weights=seg, minlength=bins)
        hh = 0.5 * hh + 0.25 * np.roll(hh, 1) + 0.25 * np.roll(hh, -1)
        sharp = _sharpness(hh)
        if sharp < 1.6:  # breakdown / no rhythm: no vote
            continue
        k = int(np.argmax(hh))
        a, b_, c = hh[(k - 1) % bins], hh[k], hh[(k + 1) % bins]
        den = a - 2 * b_ + c
        d = 0.5 * (a - c) / den if den != 0 else 0.0
        off = ((k + d) / bins) * period
        if off > period / 2:
            off -= period
        rows.append((s + win / 2, off, sharp * seg.sum()))
    return np.array(rows) if rows else np.zeros((0, 3))


def _fit_grid(env: np.ndarray, period: float, phase_frames: float):
    """Refine tempo and phase by a weighted line fit of local beat offsets; returns (period, phase, stability)."""
    for _ in range(2):
        r = _local_offsets(env, period, phase_frames)
        if len(r) < 3:
            return period, phase_frames, 0.0
        t, off, w = r[:, 0], r[:, 1], r[:, 2]
        med = np.median(off)
        mad = np.median(np.abs(off - med)) + 0.5
        ok = np.abs(off - med) < 4 * mad
        if ok.sum() < 3:
            break
        A = np.stack([np.ones(ok.sum()), t[ok]], axis=1)
        W = w[ok]
        c0, c1 = np.linalg.lstsq(A * W[:, None] ** 0.5, off[ok] * W ** 0.5, rcond=None)[0]
        if abs(c1) > 0.02:
            break
        phase_frames = phase_frames * (1 + c1) + c0
        period = period * (1 + c1)
    r = _local_offsets(env, period, phase_frames)
    if len(r) == 0:
        return period, phase_frames, 0.0
    tol = max(1.5, 0.025 * FR)  # ~25 ms
    good = np.abs(r[:, 1]) <= tol
    stab = float((r[good, 2]).sum() / r[:, 2].sum())
    return period, phase_frames % period, stab


def _choose_octave(bpm: float, env: np.ndarray, low_env: np.ndarray) -> float:
    """Pick between bpm/2, bpm, 2*bpm: DJ convention ranges, then evidence of off-beats."""
    opts = [b for b in (bpm / 2, bpm, bpm * 2) if 68 <= b <= 200]
    if not opts:
        return bpm

    def comb(b):
        return _sharpness(_fold(env, 60.0 * FR / b))

    # prefer the 85-180 window (house 120-130, hard bass 150-165, DnB 170-175, hip hop 85-100)
    best = None
    for b in opts:
        s = comb(b)
        bonus = 1.0 if 85 <= b < 181 else 0.75
        sc = s * bonus
        if best is None or sc > best[0] * 1.08:  # favour the first (slower) unless clearly better
            best = (sc, b)
    return best[1]


# ---------------------------------------------------------------- key

def _key(y: np.ndarray):
    nfft, hop = 8192, 4096
    mag = _stft_mag(y, nfft, hop, chunk=256)
    freqs = np.fft.rfftfreq(nfft, 1 / SR)
    sel = (freqs >= 100) & (freqs <= 5000)
    pc = ((np.round(12 * np.log2(freqs[sel] / 440.0)) + 9) % 12).astype(int)
    m = mag[:, sel]
    # spectral peaks only (tonal partials), square-rooted, each frame normalised
    pk = (m[:, 1:-1] > m[:, :-2]) & (m[:, 1:-1] > m[:, 2:])
    mm = np.zeros_like(m)
    mm[:, 1:-1] = m[:, 1:-1] * pk
    m = np.sqrt(mm)
    m = m / (m.sum(axis=1, keepdims=True) + 1e-9)
    chroma = np.array([m[:, pc == c].sum() for c in range(12)])
    chroma /= chroma.sum() + 1e-12
    best = (-2.0, 0, True)
    for tonic in range(12):
        for major, prof in ((True, KK_MAJOR), (False, KK_MINOR)):
            r = np.corrcoef(chroma, np.roll(prof, tonic))[0, 1]
            if r > best[0]:
                best = (r, tonic, major)
    r, tonic, major = best
    camelot = (CAMELOT_MAJOR if major else CAMELOT_MINOR)[tonic]
    name = f"{NOTE[tonic]} {'major' if major else 'minor'}"
    return camelot, name, float(r)


def _beat_chroma(y: np.ndarray, beat_times: np.ndarray):
    """Chroma per beat (for downbeat detection)."""
    nfft = 4096
    hop = 1024
    mag = _stft_mag(y, nfft, hop, chunk=512)
    freqs = np.fft.rfftfreq(nfft, 1 / SR)
    sel = (freqs >= 65) & (freqs <= 2100)
    pc = ((np.round(12 * np.log2(freqs[sel] / 440.0)) + 9) % 12).astype(int)
    m = mag[:, sel]
    C = np.zeros((mag.shape[0], 12), dtype=np.float32)
    for c in range(12):
        C[:, c] = m[:, pc == c].sum(axis=1)
    frame_t = (np.arange(mag.shape[0]) * hop + nfft / 2) / SR
    idx = np.searchsorted(frame_t, beat_times)
    out = []
    for a, b in zip(idx[:-1], idx[1:]):
        v = C[a:max(b, a + 1)].mean(axis=0)
        out.append(v / (np.linalg.norm(v) + 1e-9))
    return np.array(out)


# ---------------------------------------------------------------- loudness (BS.1770, mono)

def _k_weight(y: np.ndarray, fs: int) -> np.ndarray:
    # coefficients as in pyloudnorm (high shelf + high pass), recomputed for fs
    G, Q, fc = 3.999843853973347, 0.7071752369554196, 1681.974450955533
    A = 10 ** (G / 40.0)
    w0 = 2.0 * math.pi * (fc / fs)
    alpha = math.sin(w0) / (2.0 * Q)
    b0 = A * ((A + 1) + (A - 1) * math.cos(w0) + 2 * math.sqrt(A) * alpha)
    b1 = -2 * A * ((A - 1) + (A + 1) * math.cos(w0))
    b2 = A * ((A + 1) + (A - 1) * math.cos(w0) - 2 * math.sqrt(A) * alpha)
    a0 = (A + 1) - (A - 1) * math.cos(w0) + 2 * math.sqrt(A) * alpha
    a1 = 2 * ((A - 1) - (A + 1) * math.cos(w0))
    a2 = (A + 1) - (A - 1) * math.cos(w0) - 2 * math.sqrt(A) * alpha
    y = signal.lfilter([b0 / a0, b1 / a0, b2 / a0], [1, a1 / a0, a2 / a0], y)
    Q2, fc2 = 0.5003270373238773, 38.13547087602444
    w0 = 2.0 * math.pi * (fc2 / fs)
    alpha = math.sin(w0) / (2.0 * Q2)
    b0, b1, b2 = 1.0, -2.0, 1.0
    a0 = 1 + alpha
    a1 = -2 * math.cos(w0)
    a2 = 1 - alpha
    return signal.lfilter([b0 / a0, b1 / a0, b2 / a0], [1, a1 / a0, a2 / a0], y)


def _lufs(y: np.ndarray, fs: int) -> float:
    z = _k_weight(y.astype(np.float64), fs) ** 2
    blk, step = int(0.4 * fs), int(0.1 * fs)
    n = 1 + (len(z) - blk) // step
    cs = np.concatenate([[0.0], np.cumsum(z)])
    ms = (cs[np.arange(n) * step + blk] - cs[np.arange(n) * step]) / blk
    l = -0.691 + 10 * np.log10(ms + 1e-12)
    g = ms[l > -70]
    if g.size == 0:
        return -70.0
    rel = -0.691 + 10 * np.log10(g.mean()) - 10
    g2 = ms[(l > -70) & (l > rel)]
    # +3 dB: a mono downmix of stereo reads ~3 LU lower than the stereo measurement
    return float(-0.691 + 10 * np.log10(g2.mean()) + 3.0)


# ---------------------------------------------------------------- structure

def _db(x):
    return 10 * np.log10(np.maximum(x, 1e-12))


def analyze(path: str) -> dict:
    y = decode_mono(path)
    duration = len(y) / SR
    full, low, rms_all, rms_low = _onset_features(y)
    env = _norm_env(full)
    low_env = _norm_env(low)
    frame_t = lambda f: (f * HOP + NFFT / 2) / SR  # noqa: E731

    # audible region
    edb = _db(rms_all)
    loud_ref = np.percentile(edb, 95)
    audible = np.where(edb > loud_ref - 45)[0]
    a_start = float(frame_t(audible[0])) if audible.size else 0.0
    a_end = float(frame_t(audible[-1])) if audible.size else duration

    # tempo
    combined = env + 0.5 * low_env
    best = None
    for c in _tempo_candidates(combined):
        bpm, sharp, ph = _refine(combined, c)
        if best is None or sharp > best[1]:
            best = (bpm, sharp, ph)
    bpm, sharp, _ = best
    bpm = _choose_octave(bpm, combined, low_env)
    bpm, sharp, phase_frames = _refine(combined, bpm)
    period = 60.0 * FR / bpm
    period, phase_frames, stab = _fit_grid(combined, period, phase_frames)
    bpm = 60.0 * FR / period
    # confidence: grid sharpness and stability across the track
    conf = float(np.clip((sharp - 1.3) / 1.7, 0, 1) * stab)

    beat_period_s = 60.0 / bpm
    first_beat = frame_t(phase_frames) - NFFT / 4 / SR  # flux peaks slightly after the onset
    first_beat = first_beat % beat_period_s
    beats = np.arange(first_beat, duration, beat_period_s)

    # ---- phrase grid: dance music changes every 32 beats, on beat 1 of a phrase. Bass/kick changes are the
    # anchors, harmonic changes a weaker fallback. One offset (0..31 beats) gives downbeat and phrase.
    ft = frame_t(np.arange(len(rms_all)))
    bi = np.clip(np.searchsorted(ft, np.append(beats, beats[-1] + beat_period_s)), 0, len(rms_all) - 1)

    def per_beat(x):
        return _db(np.array([x[a:max(b, a + 1)].mean() for a, b in zip(bi[:-1], bi[1:])]))

    be, fe = per_beat(rms_low), per_beat(rms_all)
    nb = len(beats)
    anchors = []  # (beat index, weight)
    for k in range(4, nb - 4):
        e_in = be[k:k + 4].mean() - be[k - 4:k].mean()
        f_in = fe[k:k + 4].mean() - fe[k - 4:k].mean()
        anchors.append((k, e_in, f_in))
    A_ = np.array(anchors) if anchors else np.zeros((0, 3))
    votes = np.zeros(32)
    total = 0.0
    for col, thr, w, sign in ((1, 7.0, 1.0, 1), (1, 7.0, 0.6, -1), (2, 4.0, 0.5, 1)):
        if not len(A_):
            break
        v = sign * A_[:, col]
        for i in range(len(v)):
            if v[i] < thr:
                continue
            lo, hi = max(0, i - 2), min(len(v), i + 3)
            if v[i] < v[lo:hi].max():  # local peak only
                continue
            k = int(A_[i, 0])
            wt = w * float(v[i])
            total += wt
            votes[k % 32] += wt
            votes[(k + 16) % 32] += 0.3 * wt  # half-phrase partial credit
    # harmonic-change downbeat evidence (weak): which beat of the bar chords change on
    bc = _beat_chroma(y, beats)
    nov = np.zeros(nb)
    if len(bc) > 1:
        nov[1:len(bc)] = 1 - np.sum(bc[1:] * bc[:-1], axis=1)
    dvote = np.array([nov[p::4].mean() for p in range(4)])
    dvote = (dvote - dvote.min()) / (dvote.max() - dvote.min() + 1e-9)
    for ph in range(32):
        votes[ph] += 0.04 * max(total, 10.0) * dvote[ph % 4]
    phase32 = int(np.argmax(votes))
    phrase_conf = float(votes[phase32] / (votes.sum() + 1e-9) * 32 / 8)  # ~1 when anchors agree
    phrase_conf = float(np.clip(phrase_conf, 0, 1))
    dphase = phase32 % 4
    downbeat0 = float(beats[dphase]) if nb > dphase else first_beat
    pphase = (phase32 // 4) % 8
    bar_s = 4 * beat_period_s
    n_bars = int((duration - downbeat0) // bar_s)
    if n_bars < 8:
        raise AnalysisError("too few bars")

    # per-bar energy
    bar_starts = downbeat0 + np.arange(n_bars + 1) * bar_s
    bi = np.clip(np.searchsorted(ft, bar_starts), 0, len(rms_all) - 1)
    bar_rms = np.array([rms_all[a:max(b, a + 1)].mean() for a, b in zip(bi[:-1], bi[1:])])
    bar_low = np.array([rms_low[a:max(b, a + 1)].mean() for a, b in zip(bi[:-1], bi[1:])])
    bar_db = _db(bar_rms)
    low_db = _db(bar_low)
    ref = np.percentile(bar_db, 90)
    lref = np.percentile(low_db, 90)
    if total < 12:  # no clear anchors: fall back to where bar-level energy changes most
        feat = np.stack([bar_db - ref, low_db - lref], axis=1)
        bnov = np.zeros(n_bars)
        for j in range(1, n_bars):
            bnov[j] = np.abs(feat[max(0, j - 4):j].mean(axis=0) - feat[j:min(n_bars, j + 4)].mean(axis=0)).sum()
        pscores = [float(bnov[p::8].mean()) if len(bnov[p::8]) else 0.0 for p in range(8)]
        pphase = int(np.argmax(pscores)) if max(pscores) >= 1.15 * (np.mean(pscores) + 1e-9) else 0
        phrase_conf = 0.3

    bounds = list(range(pphase, n_bars, 8))
    if pphase > 0:
        bounds = [0] + bounds
    phrases = []
    for i, s in enumerate(bounds):
        e = bounds[i + 1] if i + 1 < len(bounds) else n_bars
        if e <= s:
            continue
        en = float(np.mean(bar_db[s:e]) - ref)
        ln = float(np.mean(low_db[s:e]) - lref)
        phrases.append({"bar": s, "bars": e - s, "energy": round(en, 2), "bass": round(ln, 2)})

    def is_full(p):
        return p["energy"] > -4.5 and p["bass"] > -6

    full_idx = [i for i, p in enumerate(phrases) if is_full(p)]
    for i, p in enumerate(phrases):
        if not full_idx:
            p["label"] = "body"
        elif i < full_idx[0]:
            p["label"] = "intro"
        elif i > full_idx[-1]:
            p["label"] = "outro"
        elif is_full(p):
            # a full phrase right after a quiet one is a drop
            p["label"] = "drop" if i > 0 and not is_full(phrases[i - 1]) else "full"
        else:
            p["label"] = "breakdown" if p["bass"] < -9 else "build"

    bar_time = lambda j: downbeat0 + j * bar_s  # noqa: E731
    audible_end_bar = int((a_end - downbeat0) // bar_s)
    # mix in: first phrase boundary at or after audible start (no more than 8 bars in)
    mix_in_bar = 0
    for p in phrases:
        if bar_time(p["bar"]) >= a_start - 0.05:
            mix_in_bar = p["bar"]
            break
    if mix_in_bar > 8:
        mix_in_bar = max(0, int(math.ceil((a_start - downbeat0) / bar_s)))
    intro_bars = 0
    for p in phrases:
        if p["bar"] < mix_in_bar:
            continue
        if p["label"] == "intro":
            intro_bars += p["bars"]
        else:
            break
    # mix out: start of the outro (first phrase after the last full one)
    outro_bar = None
    for p in phrases:
        if p["label"] == "outro":
            outro_bar = p["bar"]
            break
    if outro_bar is None:
        outro_bar = max(mix_in_bar + 8, audible_end_bar - 16)
    outro_bars = max(0, audible_end_bar - outro_bar)

    drops = [bar_time(p["bar"]) for p in phrases if p["label"] == "drop"]
    camelot, key_name, key_strength = _key(y)
    lufs = _lufs(y, SR)
    energy = float(np.clip((np.mean(bar_db[bar_db > ref - 12]) - ref + 12) / 12, 0, 1))
    # energy score mixes loudness density, tempo and onset density
    onset_rate = float(np.mean(combined > 1.0))
    energy_score = float(np.clip(0.45 * energy + 0.3 * np.clip((bpm - 80) / 90, 0, 1) + 0.25 * np.clip(onset_rate / 0.35, 0, 1), 0, 1))

    return {
        "version": ANALYSIS_VERSION,
        "duration": round(duration, 3),
        "bpm": round(bpm, 4),
        "bpm_conf": round(conf, 3),
        "grid_sharpness": round(sharp, 3),
        "grid_stability": round(stab, 3),
        "first_beat": round(float(first_beat), 4),
        "downbeat": round(downbeat0, 4),
        "bars": n_bars,
        "phrase_phase": pphase,
        "phrase_conf": round(phrase_conf, 3),
        "phrases": phrases,
        "bar_energy": [round(float(v - ref), 1) for v in bar_db],
        "bar_bass": [round(float(v - lref), 1) for v in low_db],
        "audible_start": round(a_start, 3),
        "audible_end": round(a_end, 3),
        "mix_in_bar": mix_in_bar,
        "intro_bars": intro_bars,
        "outro_bar": outro_bar,
        "outro_bars": outro_bars,
        "audible_end_bar": audible_end_bar,
        "drops": [round(d, 3) for d in drops],
        "key": camelot,
        "key_name": key_name,
        "key_strength": round(key_strength, 3),
        "lufs": round(lufs, 2),
        "energy": round(energy_score, 3),
    }


# ---------------------------------------------------------------- section labels
# Labels each 8-bar phrase from the stored per-bar loudness and bass, in 4-bar halves (a section can arrive half
# a phrase early). Runs on every load, so better rules reach all songs. Optional: genre family, stem maps.
FULL_E, FULL_B, QUIET_B = -4.5, -6.0, -9.0


def _half_state(e: list[float], b: list[float]) -> str:
    """F full (kick and bass at full level), Q quiet (no bass: a breakdown), M in between."""
    if not e:
        return "M"
    core = sorted(range(len(e)), key=lambda i: e[i])[1:] if len(e) >= 3 else range(len(e))  # a 1-bar fill is no section
    E = sum(e[i] for i in core) / len(core)
    B = sum(b[i] for i in core) / len(core)
    if E > FULL_E and B > FULL_B:
        return "F"
    if B < QUIET_B or E < -8.0:
        return "Q"
    return "M"


TEMPO_DOUBT_CONF = 0.5  # under the planner's BEAT_CONF (0.55): echo outs and fades only


def regrid(a: dict, m: dict) -> bool:
    """Move a song's grid onto its song map (on the kicks) and rebuild every field that hangs on it. The old
    onset-based grid can sit up to ~170 ms late, which makes kicks flam. Steady-tempo songs only."""
    fit = m.get("fit") or {}
    if (m.get("map_version") or 0) < 2 or fit.get("rms_ms", 99) > 20 or abs(m["duration"] - a["duration"]) > 2:
        return False
    mb = np.asarray(m["beats"], dtype=float)
    F = m.get("feat") or {}
    if len(mb) < 32 or "mix" not in F:
        return False
    bpm = float(fit["bpm"])
    # the trackers must agree on the pulse (same, double or half tempo); on a 3:2 or 4:3 disagreement the tempo is
    # unknown and the song is never beat-matched
    old_bpm = float(a.get("bpm") or 0)
    tempo_doubt = old_bpm > 0 and not any(abs(bpm / old_bpm - k) <= 0.03 * k for k in (0.5, 1.0, 2.0))
    beat = 60.0 / bpm
    bar_s = 4 * beat
    t0 = float(fit["t0"])
    # which beat is "one": the phase most of the map's 4-beat bars agree on
    votes = np.zeros(4)
    for s0, c in m["bars"]:
        if c == 4 and s0 < len(mb):
            votes[int(round((mb[s0] - t0) / beat)) % 4] += 1
    t1 = t0 + int(np.argmax(votes)) * beat
    downbeat0 = t1 - math.floor((t1 + 0.02) / bar_s) * bar_s
    if downbeat0 < -0.02:
        downbeat0 += bar_s
    downbeat0 = max(0.0, downbeat0)
    duration = a["duration"]
    n_bars = int((duration - downbeat0) // bar_s)
    if n_bars < 8:
        return False
    # per-bar loudness of the whole mix and of its lows, from the map's per-beat values
    mix = 10 ** (np.asarray(F["mix"], dtype=float) / 10)
    low = 10 ** (np.maximum(np.asarray(F["sub"], dtype=float), np.asarray(F["low"], dtype=float)) / 10)
    starts = downbeat0 + np.arange(n_bars + 1) * bar_s
    bi = np.clip(np.searchsorted(mb, starts - 0.05), 0, len(mb))
    bar_db = np.array([_db(mix[x:max(y, x + 1)].mean()) if x < len(mix) else -99.0 for x, y in zip(bi[:-1], bi[1:])])
    low_db = np.array([_db(low[x:max(y, x + 1)].mean()) if x < len(low) else -99.0 for x, y in zip(bi[:-1], bi[1:])])
    ref = np.percentile(bar_db, 90)
    lref = np.percentile(low_db, 90)
    # phrase lines: where the map's sections start (drops count double), else bar 0
    secs = m.get("sections") or []
    score = np.zeros(8)
    for sc in secs:
        j = int(round((sc["t"] - downbeat0) / bar_s))
        if 0 < j < n_bars:
            score[j % 8] += 2.0 if sc["label"] in ("drop", "chorus") else 1.0
    pphase = int(np.argmax(score)) if score.max() > 0 else 0
    bounds = list(range(pphase, n_bars, 8))
    if pphase > 0:
        bounds = [0] + bounds
    phrases = []
    for i, s0 in enumerate(bounds):
        e = bounds[i + 1] if i + 1 < len(bounds) else n_bars
        if e > s0:
            phrases.append({"bar": s0, "bars": e - s0, "energy": round(float(np.mean(bar_db[s0:e]) - ref), 2),
                            "bass": round(float(np.mean(low_db[s0:e]) - lref), 2), "label": "body"})
    a_start, a_end = a.get("audible_start", 0.0), a.get("audible_end", duration)
    audible_end_bar = int((a_end - downbeat0) // bar_s)
    mix_in_bar = 0
    for p in phrases:
        if downbeat0 + p["bar"] * bar_s >= a_start - 0.05:
            mix_in_bar = p["bar"]
            break
    if mix_in_bar > 8:
        mix_in_bar = max(0, int(math.ceil((a_start - downbeat0) / bar_s)))
    # per-bar level of each part (dB under its loud level; the voice's absolute level)
    bts = np.asarray(m["beats"], dtype=float)
    bstart = np.clip(np.searchsorted(bts, starts - 0.05), 0, len(bts))
    for key in ("other", "vocals", "kick", "bass", "hihat"):
        if key not in F or len(F[key]) != len(bts):
            continue
        v = np.asarray(F[key], dtype=float)
        per = np.array([v[x:max(y, x + 1)].mean() if x < len(v) else -99.0 for x, y in zip(bstart[:-1], bstart[1:])])
        top = float(np.percentile(per, 90))
        a["mb_" + key] = [int(round(max(-60.0, x - top))) for x in per]
        if key == "vocals":
            a["mb_vabs"] = [int(round(max(-99.0, x))) for x in per]
    if "kick_on" in F and len(F["kick_on"]) == len(bts):  # share of the bar's beats with a kick hit
        ko = np.asarray(F["kick_on"], dtype=float)
        a["mb_kon"] = [round(float(ko[x:max(y, x + 1)].mean()), 2) if x < len(ko) else 0.0
                       for x, y in zip(bstart[:-1], bstart[1:])]
    a.update({"bpm": round(bpm, 4), "first_beat": round(downbeat0 % beat, 4), "downbeat": round(downbeat0, 4),
              "bars": n_bars, "phrase_phase": pphase, "phrases": phrases,
              "bar_energy": [round(float(v - ref), 1) for v in bar_db],
              "bar_bass": [round(float(v - lref), 1) for v in low_db],
              "mix_in_bar": mix_in_bar, "audible_end_bar": audible_end_bar,
              "outro_bar": max(mix_in_bar + 8, audible_end_bar - 16), "intro_bars": 0,
              "grid_src": "map", "bpm_conf": max(a.get("bpm_conf", 0), 0.9)})
    if tempo_doubt:
        a.update({"bpm_conf": min(a.get("bpm_conf", 0), TEMPO_DOUBT_CONF), "tempo_doubt": round(old_bpm, 2)})
    return True


def relabel(a: dict, family: str | None = None) -> dict:
    be, bb, ph = a.get("bar_energy"), a.get("bar_bass"), a.get("phrases")
    if not be or not bb or not ph:
        return a
    nb = len(be)
    halves = []  # (start bar, length, state)
    for p in ph:
        s, n = p["bar"], p["bars"]
        cuts = [s, s + n] if n <= 4 else [s, s + n // 2, s + n]
        for x, y in zip(cuts[:-1], cuts[1:]):
            st_ = _half_state(be[x:min(y, nb)], bb[x:min(y, nb)])
            sbb = a.get("sb_bass")
            if st_ == "F" and sbb and len(sbb) >= y and sum(sbb[x:y]) / max(1, y - x) < 0.35:
                st_ = "M"  # loud, but the bass part is not playing: kick-only groove, not a full section
            halves.append([x, y - x, st_])
    st = [h[2] for h in halves]
    # smoothing: a lone half between two halves of one state takes their state, unless it is a real dip
    for i in range(1, len(st) - 1):
        if st[i - 1] == st[i + 1] != st[i]:
            depth = min(be[halves[i][0]:halves[i][0] + halves[i][1]] or [0])
            if not (st[i] == "Q" and depth < -8.0):
                st[i] = st[i - 1]
    full = [i for i, s in enumerate(st) if s == "F"]
    lab = ["body"] * len(st)
    if full:
        first, last = full[0], full[-1]
        for i in range(len(st)):
            if i < first:
                lab[i] = "intro"
            elif i > last:
                lab[i] = "outro"
            elif st[i] == "F":
                # a drop: full again after at least 8 bars of real quiet
                q, run, k = 0, 0, i - 1
                while k >= 0 and st[k] != "F":
                    q += halves[k][1] if st[k] == "Q" else 0
                    run += halves[k][1]
                    k -= 1
                # 8+ bars of breakdown, 16+ with the bass held back, or a quiet intro of 4+ before the first full section
                big = q >= 8 or run >= 16 or (q >= 4 and run >= 8) or (k < 0 and q >= 4)
                lab[i] = "drop" if i > 0 and st[i - 1] != "F" and big else "full"
            else:
                lab[i] = "breakdown" if st[i] == "Q" else "body"
        if "drop" not in lab:
            # every dance song has a main drop: in short edits it can follow a 4-bar break
            best, bi = 0.0, None
            for i in range(1, len(st)):
                if st[i] == "F" and st[i - 1] != "F" and lab[i] == "full":
                    k, depth = i - 1, 0.0
                    while k >= 0 and st[k] != "F":
                        s0 = halves[k][0]
                        depth += sum(-min(0.0, x) for x in be[s0:s0 + halves[k][1]])
                        k -= 1
                    if depth > best and k >= 0:
                        best, bi = depth, i
            if bi is not None and best >= 15:
                lab[bi] = "drop"
        # builds: the end of a quiet stretch before a drop, where the energy rises (riser, snare roll)
        for i in range(len(st)):
            if lab[i] != "drop":
                continue
            k = i - 1
            run = []
            while k >= 0 and lab[k] in ("breakdown", "body"):
                run.append(k)
                k -= 1
            if not run:
                continue
            run = run[::-1]
            for h in run[-2:]:  # the last 8 bars before the drop at most
                s0 = halves[h][0]
                seg = be[s0:s0 + halves[h][1]]
                base = be[max(halves[run[0]][0], s0 - 16):s0]  # the 16 bars before it, inside the quiet stretch
                med = lambda x: sorted(x)[len(x) // 2]  # noqa: E731
                if seg and ((base and med(seg) - med(base) >= 1.5) or seg[-1] - seg[0] >= 2.5):
                    lab[h] = "build"
    # mixes at full level from end to end: the first / last 16 bars are the DJ intro / outro (stem maps decide)
    so, vo = a.get("sb_other"), a.get("vocals")
    def thin(i):  # noqa: E306
        s, n = halves[i][0], halves[i][1]
        if so:
            return sum(so[s:s + n]) / max(1, n) < 0.35 and (not vo or sum(vo[s:s + n]) / max(1, n) < 0.2)
        return False  # without stem maps there is no telling a DJ intro from the song proper
    i = 0
    while i < len(lab) and lab[i] in ("full", "drop") and halves[i][0] < 16 and thin(i):
        lab[i] = "intro"
        i += 1
    i = len(lab) - 1
    while i >= 0 and lab[i] in ("full", "drop") and nb - halves[i][0] <= 16 and thin(i):
        lab[i] = "outro"
        i -= 1
    # back to 8-bar phrases: when the halves differ the second wins (where the music is going)
    hi = 0
    for p in ph:
        mine = []
        while hi < len(halves) and halves[hi][0] < p["bar"] + p["bars"]:
            mine.append(lab[hi])
            hi += 1
        p.pop("drop_at", None)
        if not mine:
            continue
        if mine[0] == "drop":
            p["label"] = "drop"
        elif mine[-1] == "drop":  # the drop lands half a phrase early: this phrase builds into it
            p["label"] = "build"
            p["drop_at"] = p["bar"] + p["bars"] // 2
        else:
            p["label"] = mine[-1]
    # exact drop bars: move each to where the bass jumps back (biggest rise into full level within 6 bars)
    bb = a.get("bar_bass") or []
    def exact(k0: int) -> int:  # noqa: E306
        best, best_k = 0.0, k0
        for k in range(max(1, k0 - 6), min(nb, k0 + 7)):
            if bb[k] >= -3.0 and be[k] >= -3.0:
                rise = bb[k] - min(bb[max(0, k - 2):k])
                if rise > best + 0.5:
                    best, best_k = rise, k
        return best_k if best >= 6.0 else k0
    for i, p in enumerate(ph):
        k0 = p.get("drop_at", p["bar"]) if (p["label"] == "drop" or p.get("drop_at") is not None) else None
        if k0 is None:
            continue
        k = exact(k0)
        if k == k0:
            continue
        p.pop("drop_at", None)
        q = next((x for x in ph if x["bar"] <= k < x["bar"] + x["bars"]), None)
        if q is None:
            continue
        if q is not p:  # the drop is in another phrase: this one is the build (or already full)
            p["label"] = "build" if k > p["bar"] else "full"
        if k == q["bar"]:
            q["label"] = "drop"
            q.pop("drop_at", None)
        else:
            q["label"] = "build"
            q["drop_at"] = k
    return _after_labels(a)


def _after_labels(a: dict) -> dict:
    """What depends on the section labels: drop times, intro length, where the outro starts."""
    ph, nb = a["phrases"], a["bars"]
    bl = 240.0 / a["bpm"]
    a["drops"] = [round(a["downbeat"] + p.get("drop_at", p["bar"]) * bl, 3) for p in ph
                  if p["label"] == "drop" or p.get("drop_at") is not None]
    intro = 0
    for p in ph:
        if p["bar"] < a.get("mix_in_bar", 0):
            continue
        if p["label"] != "intro":
            break
        intro += p["bars"]
    a["intro_bars"] = intro
    outro_bar = next((p["bar"] for p in ph if p["label"] == "outro"), None)
    end = a.get("audible_end_bar", nb)
    a["outro_bar"] = outro_bar if outro_bar is not None else max(a.get("mix_in_bar", 0) + 8, end - 16)
    a["outro_bars"] = max(0, end - a["outro_bar"])
    return a


# ---------------------------------------------------------------- one set of sections, from the song map
# The map knows where sections start; kick, bass, melody / voice and loudness name them. Corrections win.
FIX_TO_LABEL = {"intro": "intro", "groove": "body", "body": "body", "verse": "body", "build": "build", "drop": "drop",
                "full": "full", "chorus": "full", "breakdown": "breakdown", "bridge": "breakdown", "break": "breakdown",
                "outro": "outro"}
SHOW_LABEL = {"body": "groove"}  # how the planner's words read in the song map view


LONG_INTRO = 48  # an "intro" this long (bars) already holds part of the song


def _end_long_intro(secs: list[dict]) -> None:
    """secs: the sections before the first full one. A long run of intro ends where the music gets going: melody,
    voice or a kick with bass from bar 16 on, any section without a beat from bar 32 on."""
    run = next((i for i, sc in enumerate(secs) if sc["label"] != "intro"), len(secs))
    if sum(sc["bars"] for sc in secs[:run]) < LONG_INTRO:
        return
    going = False
    for sc in secs[:run]:
        music = sc["mel"] >= 0.5 or (sc["kick"] >= 0.5 and sc["bass"] >= 0.5)
        going = going or (sc["bar"] >= 16 and sc["en"] >= -7 and music) or (sc["bar"] >= 32 and sc["st"] == "Q")
        if going:
            sc["label"] = "breakdown" if sc["st"] == "Q" else "body"


def map_sections(a: dict, m: dict, fixes: list | None = None) -> dict:
    """Name the map's sections and put them on the 8-bar phrase grid.
    fixes: the listener's corrections, [{"map": "map"|"old", "bar": ..., "label": ...}]."""
    secs = m.get("sections") or []
    nb, d0 = a["bars"], a["downbeat"]
    bl = 240.0 / a["bpm"]
    if not secs or not a.get("phrases"):
        return a
    out = []
    for i, sc in enumerate(secs):
        b0 = min(nb, max(0, int(round((sc["t"] - d0) / bl))))
        b1 = nb if i + 1 >= len(secs) else min(nb, max(0, int(round((secs[i + 1]["t"] - d0) / bl))))
        if b1 > b0:
            out.append({"bar": b0, "bars": b1 - b0, "mbar": sc.get("bar"), "mlabel": sc.get("label"),
                        "conf": sc.get("conf", 1.0)})
    if not out:
        return a
    if out[0]["bar"] > 0:  # bars before the map's first section belong to it
        out[0]["bars"] += out[0]["bar"]
        out[0]["bar"] = 0
    be = a.get("bar_energy") or []
    ko, mbas, mo, mv, va = (a.get(k) for k in ("mb_kon", "mb_bass", "mb_other", "mb_vocals", "mb_vabs"))
    sbd, sbb, so, vo = (a.get(k) for k in ("sb_drums", "sb_bass", "sb_other", "vocals"))

    def frac(f, x, y):
        n = max(1, y - x)
        return sum(1 for k in range(x, y) if f(k)) / n

    def kick(k):
        if ko and k < len(ko):
            return ko[k] >= 0.5
        return bool(sbd and k < len(sbd) and sbd[k] >= 0.5)

    def bass(k):
        if mbas and k < len(mbas):
            return mbas[k] >= -10
        if sbb and k < len(sbb):
            return sbb[k] >= 0.5
        return False

    def mel(k):
        if mo and k < len(mo):
            return mo[k] >= -6 or bool(mv and va and k < len(mv) and mv[k] >= -9 and va[k] >= -42)
        return bool((so and k < len(so) and so[k] >= 0.75) or (vo and k < len(vo) and vo[k] >= 0.3))

    for sc in out:
        x, y = sc["bar"], sc["bar"] + sc["bars"]
        sc["kick"], sc["bass"], sc["mel"] = frac(kick, x, y), frac(bass, x, y), frac(mel, x, y)
        sc["en"] = sum(be[x:y]) / max(1, len(be[x:y])) if be else 0.0
        if sc["kick"] < 0.5:
            sc["st"] = "Q"  # no kick: a breakdown (or an intro / outro)
        elif (sc["bass"] >= 0.5 or sc["en"] >= -1.5) and (sc["mel"] >= 0.3 or (not mo and not so and sc["en"] >= -3)):
            # kick, bass and melody or voice: full (loudness counts too: a synth bass can land in "other")
            sc["st"] = "F"
        else:
            sc["st"] = "G"  # a groove: drums (and maybe bass), little melody
    # after the first full part, kick and melody within 3.5 dB of it is full too, bass or not
    f0 = next((i for i, sc in enumerate(out) if sc["st"] == "F"), None)
    if f0 is not None:
        for sc in out[f0 + 1:]:
            if sc["st"] == "G" and sc["mel"] >= 0.3 and sc["en"] >= -3.5:
                sc["st"] = "F"
    full = [i for i, sc in enumerate(out) if sc["st"] == "F"]
    first, last = (full[0], full[-1]) if full else (len(out), -1)
    seen_groove = False
    for i, sc in enumerate(out):
        if i < first:
            sc["label"] = "breakdown" if sc["st"] == "Q" and seen_groove else "intro"
            seen_groove = seen_groove or (sc["st"] == "G" and sc["bars"] >= 8)
        elif i > last:
            sc["label"] = "outro"
        elif sc["st"] == "F":
            # a drop: full after a real breakdown (8+ bars without the kick), or where the map heard one
            k, quiet = i - 1, 0
            while k >= 0 and out[k]["st"] != "F":
                quiet += out[k]["bars"] if out[k]["st"] == "Q" else 0
                k -= 1
            sc["label"] = "drop" if quiet >= 8 or (sc["mlabel"] == "drop" and quiet >= 4) else "full"
        else:
            sc["label"] = "breakdown" if sc["st"] == "Q" else "body"
    _end_long_intro(out[:first])
    # builds: the map's build, or the last bars (8 at most) without the kick right before a drop
    for i, sc in enumerate(out):
        if sc["label"] != "drop" or i == 0:
            continue
        pv = out[i - 1]
        if pv["label"] in ("breakdown", "body", "intro") and (pv["mlabel"] == "build" or (pv["st"] == "Q" and pv["bars"] <= 8)):
            pv["label"] = "build"
    # the listener's corrections
    fx = {(f.get("map"), f.get("bar")): f.get("label") for f in (fixes or [])}
    for sc in out:
        lab = fx.get(("map", sc["mbar"]))
        if lab:
            sc["label"] = FIX_TO_LABEL.get(lab, sc["label"])
            sc["fixed"] = True
    # each phrase takes the section covering most of it; a drop starting inside makes it a build with the drop bar
    for p in a["phrases"]:
        p.pop("drop_at", None)
        x, y = p["bar"], p["bar"] + p["bars"]
        cover = sorted(((min(y, sc["bar"] + sc["bars"]) - max(x, sc["bar"]), sc) for sc in out
                        if sc["bar"] < y and sc["bar"] + sc["bars"] > x), key=lambda c: -c[0])
        if not cover:
            continue
        drop_in = next((sc for _, sc in cover if sc["label"] == "drop" and x <= sc["bar"] < y), None)
        if drop_in is not None and drop_in["bar"] > x:
            p["label"], p["drop_at"] = "build", drop_in["bar"]
        elif drop_in is not None:
            p["label"] = "drop"
        else:
            lab = cover[0][1]["label"]
            p["label"] = "full" if lab == "drop" else lab  # the rest of a drop section is the song at full
    fo = {(f.get("map"), f.get("bar")): f.get("label") for f in (fixes or []) if f.get("map") == "old"}
    for p in a["phrases"]:  # corrections made on the old row, by phrase
        lab = fo.get(("old", p["bar"]))
        if lab:
            p["label"] = FIX_TO_LABEL.get(lab, p["label"])
            p.pop("drop_at", None)
    a["sections"] = [{"bar": sc["bar"], "bars": sc["bars"], "label": sc["label"], "mbar": sc["mbar"],
                      "conf": sc["conf"], "fixed": sc.get("fixed", False)} for sc in out]
    a["label_src"] = "map"
    return _after_labels(a)
