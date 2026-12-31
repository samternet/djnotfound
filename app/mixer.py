"""N-deck mixer: decodes with ffmpeg (+ Rubber Band), applies volume, 3-band EQ and HP/LP automation (piecewise
linear) and sums to stereo. Times are output seconds from the start of the set."""
from __future__ import annotations

import logging
import math
import os
import subprocess
import threading
import time
from collections import deque
from dataclasses import dataclass, field

import numpy as np
from scipy import signal

log = logging.getLogger("dj.mixer")

SR = 44100
CH = 2
BLOCK = 2048  # automation/EQ update granularity (~46 ms)

_rubberband = None


def has_rubberband() -> bool:
    global _rubberband
    if _rubberband is None:
        try:
            out = subprocess.run(["ffmpeg", "-hide_banner", "-filters"], capture_output=True, text=True, timeout=20).stdout
            _rubberband = " rubberband " in out
        except Exception:
            _rubberband = False
        if not _rubberband:
            log.warning("ffmpeg has no rubberband filter: using atempo (lower quality time-stretch)")
    return _rubberband


# ---------------------------------------------------------------- automation

class Curve:
    """Piecewise-linear automation: list of (t, value), held flat outside."""

    def __init__(self, default: float):
        self.default = default
        self.pts: list[tuple[float, float]] = []

    def add(self, t: float, v: float):
        self.pts.append((t, v))
        self.pts.sort(key=lambda p: p[0])

    def ramp(self, t0: float, t1: float, v0: float, v1: float):
        self.add(t0, v0)
        self.add(max(t1, t0 + 1e-3), v1)

    def at(self, t: float) -> float:
        if not self.pts:
            return self.default
        if t <= self.pts[0][0]:
            return self.pts[0][1]
        if t >= self.pts[-1][0]:
            return self.pts[-1][1]
        ts = [p[0] for p in self.pts]
        i = int(np.searchsorted(ts, t, side="right"))
        (t0, v0), (t1, v1) = self.pts[i - 1], self.pts[i]
        return v0 + (v1 - v0) * (t - t0) / (t1 - t0)

    def sample(self, times: np.ndarray) -> np.ndarray:
        if not self.pts:
            return np.full(times.shape, self.default, dtype=np.float32)
        ts = np.array([p[0] for p in self.pts])
        vs = np.array([p[1] for p in self.pts])
        return np.interp(times, ts, vs).astype(np.float32)


# ---------------------------------------------------------------- filters

def _shelf(kind: str, fc: float, db: float, q: float = 0.707):
    A = 10 ** (db / 40)
    w0 = 2 * math.pi * fc / SR
    cw, sw = math.cos(w0), math.sin(w0)
    alpha = sw / (2 * q)
    sa = 2 * math.sqrt(A) * alpha
    if kind == "low":
        b = [A * ((A + 1) - (A - 1) * cw + sa), 2 * A * ((A - 1) - (A + 1) * cw), A * ((A + 1) - (A - 1) * cw - sa)]
        a = [(A + 1) + (A - 1) * cw + sa, -2 * ((A - 1) + (A + 1) * cw), (A + 1) + (A - 1) * cw - sa]
    else:
        b = [A * ((A + 1) + (A - 1) * cw + sa), -2 * A * ((A - 1) + (A + 1) * cw), A * ((A + 1) + (A - 1) * cw - sa)]
        a = [(A + 1) - (A - 1) * cw + sa, 2 * ((A - 1) - (A + 1) * cw), (A + 1) - (A - 1) * cw - sa]
    return np.array([b[0] / a[0], b[1] / a[0], b[2] / a[0], 1.0, a[1] / a[0], a[2] / a[0]])


def _peak(fc: float, db: float, q: float = 0.6):
    A = 10 ** (db / 40)
    w0 = 2 * math.pi * fc / SR
    alpha = math.sin(w0) / (2 * q)
    cw = math.cos(w0)
    b = [1 + alpha * A, -2 * cw, 1 - alpha * A]
    a = [1 + alpha / A, -2 * cw, 1 - alpha / A]
    return np.array([b[0] / a[0], b[1] / a[0], b[2] / a[0], 1.0, a[1] / a[0], a[2] / a[0]])


def _pass(kind: str, fc: float, q: float = 0.707):
    w0 = 2 * math.pi * min(fc, SR * 0.45) / SR
    alpha = math.sin(w0) / (2 * q)
    cw = math.cos(w0)
    if kind == "hp":
        b = [(1 + cw) / 2, -(1 + cw), (1 + cw) / 2]
    else:
        b = [(1 - cw) / 2, 1 - cw, (1 - cw) / 2]
    a = [1 + alpha, -2 * cw, 1 - alpha]
    return np.array([b[0] / a[0], b[1] / a[0], b[2] / a[0], 1.0, a[1] / a[0], a[2] / a[0]])


EQ_LOW_HZ, EQ_MID_HZ, EQ_HIGH_HZ = 180.0, 1000.0, 3500.0


class DeckDSP:
    """Low shelf, mid peak, high shelf, high-pass, low-pass; state carried across blocks."""

    def __init__(self):
        self.zi = np.zeros((5, 2, CH))

    def process(self, x: np.ndarray, low_db, mid_db, high_db, hp_hz, lp_hz) -> np.ndarray:
        bypass = abs(low_db) < 0.05 and abs(mid_db) < 0.05 and abs(high_db) < 0.05 and hp_hz <= 21 and lp_hz >= 19900
        if bypass and not self.zi.any():
            return x
        sos = np.stack([
            _shelf("low", EQ_LOW_HZ, low_db),
            _peak(EQ_MID_HZ, mid_db),
            _shelf("high", EQ_HIGH_HZ, high_db),
            _pass("hp", max(hp_hz, 10.0)),
            _pass("lp", min(lp_hz, 20000.0)),
        ])
        y, self.zi = signal.sosfilt(sos, x, axis=0, zi=self.zi)
        if bypass and np.abs(self.zi).max() < 1e-7:
            self.zi[:] = 0
        return y.astype(np.float32)


class Echo:
    """Feedback delay with a low-passed feedback path. Returns only the repeats, so it never makes the dry louder."""

    def __init__(self, delay_s: float, fb: float):
        self.d = max(BLOCK, int(round(delay_s * SR)))
        self.fb = fb
        self.hist = np.zeros((self.d, CH), np.float32)
        b, a = signal.butter(1, 6000, fs=SR)
        self.b, self.a = b, a
        self.zi = np.zeros((1, CH))
        self.ret_zi = np.zeros((1, 2, CH))  # return high-pass (low-cut echo) state
        self.level = 0.0

    def process(self, x: np.ndarray, ret_hp: float = 10.0) -> np.ndarray:
        n = len(x)
        delayed = self.hist[:n]
        damped, self.zi = signal.lfilter(self.b, self.a, delayed, axis=0, zi=self.zi)
        self.hist = np.concatenate([self.hist[n:], (x + self.fb * damped).astype(np.float32)])
        self.level = float(np.abs(self.hist).max())
        wet = damped.astype(np.float32)
        if ret_hp > 12.0 or self.ret_zi.any():
            wet, self.ret_zi = signal.sosfilt(_pass("hp", max(ret_hp, 10.0))[None, :], wet, axis=0, zi=self.ret_zi)
        return wet.astype(np.float32)


class Reverb:
    """Small 4-line feedback delay network: a diffuse wash for echo tails (no rhythm, no pitch focus)."""
    LENGTHS = (2357, 2843, 3271, 3803)  # samples, all >= BLOCK (block-wise processing)

    def __init__(self, rt60: float = 1.5, hp_hz: float = 400.0):
        self.hist = [np.zeros(L, np.float32) for L in self.LENGTHS]
        self.g = np.array([10 ** (-3 * L / SR / max(rt60, 0.2)) for L in self.LENGTHS])
        self.H = 0.5 * np.array([[1, 1, 1, 1], [1, -1, 1, -1], [1, 1, -1, -1], [1, -1, -1, 1]], np.float64)
        b, a = signal.butter(1, 5000, fs=SR)
        self.b, self.a = b, a
        self.zi = [np.zeros(1) for _ in self.LENGTHS]
        self.hp = _pass("hp", hp_hz)[None, :]
        self.hp_zi = np.zeros((1, 2, CH))
        self.level = 0.0

    def process(self, x: np.ndarray) -> np.ndarray:
        n = len(x)
        if n > min(self.LENGTHS):
            h = n // 2
            return np.concatenate([self.process(x[:h]), self.process(x[h:])])
        mono = x.mean(axis=1).astype(np.float64) * 0.5
        outs = np.stack([h[:n] for h in self.hist]).astype(np.float64)
        mixed = self.H @ outs
        for i, L in enumerate(self.LENGTHS):
            d, self.zi[i] = signal.lfilter(self.b, self.a, mixed[i], zi=self.zi[i])
            self.hist[i] = np.concatenate([self.hist[i][n:], (mono + self.g[i] * d).astype(np.float32)])
        y = np.stack([outs[0] + outs[2], outs[1] + outs[3]], axis=1)
        y, self.hp_zi = signal.sosfilt(self.hp, y, axis=0, zi=self.hp_zi)
        self.level = float(max(np.abs(h).max() for h in self.hist))
        return y.astype(np.float32)


# ---------------------------------------------------------------- decoding

_SEEK_ADJ: dict[str, float | None] = {}
class Spin:
    """A record spun back ("back") or stopped by hand ("brake") over dur seconds from t0, then silence."""

    KEEP_S = 4.0  # audio kept from before t0: what a spinback runs back over

    def __init__(self, t0: float, dur: float, kind: str):
        self.t0, self.dur = t0, dur
        self.buf: np.ndarray | None = None
        self.b0 = 0.0  # set time of buf[0]
        x = np.linspace(0, 1, 512)
        # platter speed: a brake slows to a stop; a spinback is thrown backwards, then runs out
        self.v = 1 - x if kind == "brake" else np.interp(x, [0, 0.08, 0.2, 0.5, 1], [1, -6.0, -7.0, -2.5, 0])
        self.x = x
        self.moved = np.concatenate([[0], np.cumsum((self.v[1:] + self.v[:-1]) / 2)]) / 511 * dur

    def process(self, x: np.ndarray, t: float) -> np.ndarray:
        if self.buf is None:
            self.b0 = t
            self.buf = x.copy()
        elif t < self.t0 + self.dur:
            self.buf = np.concatenate([self.buf, x])
        times = t + np.arange(len(x)) / SR
        on = times >= self.t0
        if not on.any():
            return x
        out = x.copy()
        q = (times[on] - self.t0) / self.dur
        at = (self.t0 - self.b0 + np.interp(q, self.x, self.moved)) * SR
        k = np.arange(len(self.buf))
        lvl = np.interp(q, [0, 0.85, 1], [1, 1, 0])
        step = np.gradient(at) if len(at) > 1 else np.ones(1)
        wide = np.maximum(np.abs(step), 1.0) / 2  # fast: average what passes under the needle (no aliasing)
        for c in range(CH):
            area = np.concatenate([[0], np.cumsum(self.buf[:, c], dtype=np.float64)])
            edge = np.arange(len(area)) - 0.5
            fast = (np.interp(at + wide, edge, area) - np.interp(at - wide, edge, area)) / (2 * wide)
            out[on, c] = np.where(wide > 0.5, fast, np.interp(at, k, self.buf[:, c])) * lvl
        return out


_SEEK_LOCK = threading.Lock()
_OGG_LIKE = (".opus", ".ogg", ".oga", ".webm", ".weba", ".mka")


def seek_adjust(path: str) -> float | None:
    """Seconds to add to ffmpeg's -ss so it lands as in a full decode (Ogg-family files can be ~8 ms off), measured
    once per file by cross-correlation. None: seeking is inconsistent, decode from the start instead."""
    if not path.lower().endswith(_OGG_LIKE):
        return 0.0
    with _SEEK_LOCK:
        if path in _SEEK_ADJ:
            return _SEEK_ADJ[path]
    adj: float | None = 0.0
    try:
        def dec(extra):
            p = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", *extra, "-vn", "-ac", "1", "-ar", str(SR),
                                "-f", "f32le", "-"], capture_output=True, timeout=60)
            return np.frombuffer(p.stdout, np.float32)
        ref = dec(["-t", "50", "-i", path])
        ks = []
        for ss in (20.0, 37.5):
            seg = dec(["-ss", f"{ss}", "-t", "3", "-i", path])
            if len(ref) < int((ss + 4) * SR) or len(seg) < SR:
                return 0.0
            w = 3000
            r = ref[int(ss * SR) - w:int(ss * SR) + len(seg) + w]
            nfft = 1 << int(np.ceil(np.log2(len(r) + len(seg))))
            c = np.fft.irfft(np.fft.rfft(r, nfft) * np.conj(np.fft.rfft(seg, nfft)), nfft)[:2 * w + 1]
            ks.append(int(np.argmax(c)) - w)
        adj = -ks[0] / SR if abs(ks[0] - ks[1]) <= 3 else None
        if adj:
            log.info("seek correction %.1f ms for %s", adj * 1000, os.path.basename(path))
        elif adj is None:
            log.info("inaccurate seeking in %s: decoding from the start", os.path.basename(path))
    except Exception as e:  # noqa: BLE001
        log.debug("seek_adjust %s: %s", path, e)
        adj = 0.0
    with _SEEK_LOCK:
        _SEEK_ADJ[path] = adj
    return adj


# Tempo changes up to this size (1% = 17 cents) are resampled like a turntable: no artefacts, and stems still
# sum to the song. Bigger ones use Rubber Band: laminar phase and joint channels (else smear and wobble on
# headphones), transients kept only on real hits.
VINYL_MAX = float(os.environ.get("TEMPO_VINYL_MAX", "0.01"))
RB_OPTS = os.environ.get("RUBBERBAND_OPTS",
                         "transients=mixed:detector=compound:phase=laminar:window=standard:channels=together")
RAMP_S = 0.2  # each tempo step of a glide is spread over this much source time (no audible pitch step)


_TAPS = 16        # windowed-sinc interpolation: flat to 19 kHz, images down by about 80 dB
_PHASES = 1024


def _sinc_table() -> np.ndarray:
    """Filter taps for every fractional position (rows): a Kaiser-windowed sinc, cut at 0.92 x Nyquist."""
    half = _TAPS // 2
    fr = np.arange(_PHASES + 1)[:, None] / _PHASES               # fractional position 0..1
    k = np.arange(-half + 1, half + 1)[None, :] - fr              # each tap's distance from the position
    beta, cut = 8.0, 0.92
    win = np.i0(beta * np.sqrt(np.clip(1 - (k / half) ** 2, 0, 1))) / np.i0(beta)
    h = cut * np.sinc(cut * k) * win
    return (h / h.sum(axis=1, keepdims=True)).astype(np.float32)


_SINC = None


class VarSpeed:
    """Streaming variable-rate resampler (16-tap windowed sinc) following a tempo map (`ratio` source seconds per
    output second). Steps are ramped over RAMP_S, centred on the knot, which keeps the planned timing."""

    def __init__(self, tempo: list[tuple[float, float]], src0: float):
        kt = np.array([t for t, _ in tempo], np.float64)
        kr = np.array([r for _, r in tempo], np.float64)
        gaps = np.diff(kt[kt > -1e8]) if np.sum(kt > -1e8) > 1 else np.array([1.0])
        self.w = max(1e-3, min(RAMP_S, 0.5 * float(gaps.min()) if len(gaps) else RAMP_S))
        self.kt, self.kr, self.src0 = kt, kr, src0
        global _SINC
        if _SINC is None:
            _SINC = _sinc_table()
        H = _TAPS // 2
        self.x = np.zeros((H, CH), np.float32)    # input, with H frames of (silent) history
        self.base = -float(H)                     # input frame index of self.x[0]
        self.pos = 0.0                            # next output's position, input frames from src0

    def rate(self, s: np.ndarray) -> np.ndarray:
        kt, kr, w = self.kt, self.kr, self.w
        i = np.searchsorted(kt, s + w / 2, side="right") - 1
        i = np.clip(i, 0, len(kt) - 1)
        prev = kr[np.maximum(i - 1, 0)]
        f = np.where(i >= 1, np.clip((s - kt[i] + w / 2) / w, 0.0, 1.0), 1.0)
        return prev + (kr[i] - prev) * f

    def process(self, x: np.ndarray | None) -> np.ndarray:
        """Feed input frames (None = end of input); returns the output frames now available."""
        final = x is None
        if not final:
            self.x = np.concatenate([self.x, x.astype(np.float32, copy=False)])
        else:
            self.x = np.concatenate([self.x, np.zeros((_TAPS, CH), np.float32)])
        H = _TAPS // 2
        avail = self.base + len(self.x) - 1 - H  # the last position that has its H frames ahead
        if avail <= self.pos:
            return np.zeros((0, CH), np.float32)
        r0 = float(self.rate(np.array([self.src0 + self.pos / SR]))[0])
        n = int((avail - self.pos) / max(r0, 1e-3)) + 2
        k = np.arange(n, dtype=np.float64)
        p = self.pos + k * r0
        for _ in range(2):  # positions follow the rate at each position
            r = self.rate(self.src0 + p / SR)
            p = self.pos + np.concatenate([[0.0], np.cumsum(r[:-1])])
        r = self.rate(self.src0 + p / SR)
        keep = p <= avail
        p, r = p[keep], r[keep]
        if not len(p):
            return np.zeros((0, CH), np.float32)
        rel = p - self.base
        i = np.floor(rel).astype(np.int64)
        ph = np.round((rel - i) * _PHASES).astype(np.int64)
        idx = i[:, None] + np.arange(-H + 1, H + 1)[None, :]       # (n, taps)
        h = _SINC[ph]                                               # (n, taps)
        y = np.einsum("nt,ntc->nc", h, self.x[idx])
        self.pos = float(p[-1] + r[-1])
        drop = int(np.floor(self.pos - self.base)) - H  # keep the frames the next position looks back at
        if drop > 0:
            self.x = self.x[drop:]
            self.base += drop
        return y.astype(np.float32)


class Decoder:
    """One ffmpeg process for one source segment, filling a buffer from a thread. tempo: [(src_t, ratio), ...]."""

    _underrun_logged = 0.0  # warn at most every 10 s

    AHEAD_S = 40.0
    STUCK_S = 5.0  # no sound at all for this long while it is needed: the file is damaged

    def __init__(self, path: str, src_start: float, src_end: float, tempo: list[tuple[float, float]], pitch: int = 0):
        self.path, self.src_start, self.src_end = path, src_start, src_end
        self.pitch = pitch  # semitones
        self.tempo = tempo
        self.ratio = ratio_at(tempo, max(0.0, src_start))
        # the largest tempo change in this segment: small ones are resampled, big ones stretched
        s0 = max(0.0, src_start)
        rs = [self.ratio] + [r for t, r in tempo if s0 < t < src_end]
        self.stretch = bool(pitch) or any(abs(r - 1.0) > 1e-4 for r in rs) or len(set(rs)) > 1
        self.vinyl = self.stretch and not pitch and max(abs(r - 1.0) for r in rs) <= VINYL_MAX
        self.vs = VarSpeed(tempo, s0) if self.vinyl else None
        self.buf: deque[np.ndarray] = deque()
        self.buffered = 0
        self.done = False
        self.failed = False
        self.lock = threading.Condition()
        self.proc: subprocess.Popen | None = None
        self.closed = False
        self.dry = 0.0  # since when a reader gets nothing
        self.err = b""  # the end of what ffmpeg complained about
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _filters(self) -> str:
        f = []
        if self.stretch and not self.vinyl:
            s0 = max(0.0, self.src_start)
            changes = [(t - s0, r) for t, r in self.tempo if s0 < t < self.src_end]
            if has_rubberband():
                if changes:
                    cmds = ";".join(f"{t:.4f} rubberband tempo {r:.6f}" for t, r in changes)
                    f.append(f"asendcmd=c='{cmds}'")
                shift = f"pitch={2 ** (self.pitch / 12):.6f}:" if self.pitch else ""
                f.append(f"rubberband=tempo={self.ratio:.6f}:{shift}{RB_OPTS}")
            else:
                if changes:
                    cmds = ";".join(f"{t:.4f} atempo tempo {r:.6f}" for t, r in changes)
                    f.append(f"asendcmd=c='{cmds}'")
                f.append(f"atempo={self.ratio:.6f}")
        f.append(f"aresample={SR}")
        return ",".join(f)

    def _run(self):
        lead_pad = 0
        if self.src_start < 0:  # segment starts before the file: pad silence
            lead_pad = int(round(-self.src_start / self.ratio * SR))
        dur = max(0.05, self.src_end - max(0.0, self.src_start))
        start = max(0.0, self.src_start)
        adj = seek_adjust(self.path)
        if adj is None:  # seeking is unreliable in this file: decode from the start and trim exactly
            af = (f"aresample={SR},asetpts=N/SR/TB,atrim=start_sample={int(round(start * SR))},"
                  f"asetpts=PTS-STARTPTS,{self._filters()}")
            cmd = ["ffmpeg", "-nostdin", "-v", "error", "-i", self.path, "-vn", "-ar", str(SR), "-af", af,
                   "-t", f"{(dur if self.vinyl else dur / self.ratio) + 1:.4f}", "-ac", str(CH), "-f", "f32le", "-"]
        else:
            cmd = ["ffmpeg", "-nostdin", "-v", "error", "-ss", f"{max(0.0, start + adj):.4f}", "-t", f"{dur:.4f}",
                   "-i", self.path, "-vn", "-af", self._filters(), "-ac", str(CH), "-f", "f32le", "-"]
        try:
            self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            threading.Thread(target=self._complaints, args=(self.proc,), daemon=True).start()
            if self.closed:  # close() came before there was a process to end
                self.proc.kill()
            if lead_pad:
                self._push(np.zeros((lead_pad, CH), np.float32))
            while not self.closed:
                with self.lock:
                    while self.buffered > self.AHEAD_S * SR and not self.closed:
                        self.lock.wait(0.5)
                data = self.proc.stdout.read(16384 * CH * 4)
                if not data:
                    break
                n = len(data) // (CH * 4)
                x = np.frombuffer(data[: n * CH * 4], np.float32).reshape(n, CH)
                if self.vs is not None:
                    x = self.vs.process(x)
                if len(x):
                    self._push(x)
            if self.vs is not None and not self.closed:
                tail = self.vs.process(None)
                if len(tail):
                    self._push(tail)
            if self.proc.wait(timeout=5) != 0 and not self.closed:
                log.warning("decoder failed %s: %s", self.path, self.err.decode(errors="replace"))
                self.failed = True
        except Exception as e:  # noqa: BLE001
            log.warning("decoder error %s: %s", self.path, e)
            self.failed = True
        finally:
            with self.lock:
                self.done = True
                self.lock.notify_all()

    def _complaints(self, proc: subprocess.Popen):
        """Reads them as they come: with a damaged file they fill the pipe, and ffmpeg would wait for ever."""
        with proc.stderr:
            while data := proc.stderr.read(4096):
                self.err = (self.err + data)[-300:]

    def _push(self, a: np.ndarray):
        with self.lock:
            self.buf.append(a)
            self.buffered += len(a)
            self.lock.notify_all()

    def read(self, n: int, wait_s: float = 0.0) -> np.ndarray:
        """Up to n frames; pads with zeros on underrun (and logs it)."""
        out = np.zeros((n, CH), np.float32)
        got = 0
        with self.lock:
            if wait_s and self.buffered < n and not self.done:
                self.lock.wait_for(lambda: self.buffered >= n or self.done, timeout=wait_s)
            while got < n and self.buf:
                a = self.buf[0]
                k = min(n - got, len(a))
                out[got:got + k] = a[:k]
                got += k
                if k == len(a):
                    self.buf.popleft()
                else:
                    self.buf[0] = a[k:]
                self.buffered -= k
            self.lock.notify_all()
        if got or self.done:
            self.dry = 0.0
        elif not self.dry:
            self.dry = time.monotonic() - wait_s
        elif wait_s and time.monotonic() - self.dry > self.STUCK_S:
            log.warning("decoder gave up, no sound from %s", self.path)
            self.failed = self.done = True
            self.close()
        if got < n and not self.done:
            now = time.monotonic()
            if now - Decoder._underrun_logged > 10:
                Decoder._underrun_logged = now
                log.warning("decoder fell behind (%d of %d frames): %s", got, n, os.path.basename(self.path))
        return out

    def close(self):
        self.closed = True
        with self.lock:
            self.lock.notify_all()
        if self.proc and self.proc.poll() is None:
            try:
                self.proc.kill()
            except Exception:  # noqa: BLE001
                pass


# ---------------------------------------------------------------- tempo maps

def ratio_at(tempo: list[tuple[float, float]], src_t: float) -> float:
    r = tempo[0][1]
    for t, v in tempo:
        if t <= src_t:
            r = v
        else:
            break
    return r


def out_dur(tempo: list[tuple[float, float]], s_a: float, s_b: float) -> float:
    """Output seconds that the source interval [s_a, s_b] takes under the tempo map."""
    if s_b <= s_a:
        return 0.0
    total, cur, r = 0.0, s_a, ratio_at(tempo, s_a)
    for t, v in tempo:
        if t <= cur:
            continue
        if t >= s_b:
            break
        total += (t - cur) / r
        cur, r = t, v
    return total + (s_b - cur) / r


def src_after(tempo: list[tuple[float, float]], s_a: float, out_s: float) -> float:
    """Source time reached after playing out_s output seconds from s_a."""
    cur, r, left = s_a, ratio_at(tempo, s_a), out_s
    for t, v in tempo:
        if t <= cur:
            continue
        span = (t - cur) / r
        if span >= left:
            break
        left -= span
        cur, r = t, v
    return cur + left * r


# ---------------------------------------------------------------- plays

@dataclass
class Segment:
    src_start: float
    src_end: float
    out_start: float = 0.0  # filled by Play
    decoder: Decoder | None = None
    pos: int = 0  # frames consumed


@dataclass
class Play:
    """A track on a deck: source segments (loops repeat one) under one tempo map [(src_t, ratio), ...], ratio > 1
    faster, constant from each knot."""

    track: dict
    path: str
    ratio: float  # starting ratio (kept for convenience)
    out_start: float
    segments: list[Segment]
    trim_db: float = 0.0
    tempo: list = field(default_factory=list)
    gain: Curve = field(default_factory=lambda: Curve(1.0))
    low: Curve = field(default_factory=lambda: Curve(0.0))
    mid: Curve = field(default_factory=lambda: Curve(0.0))
    high: Curve = field(default_factory=lambda: Curve(0.0))
    hp: Curve = field(default_factory=lambda: Curve(10.0))
    lp: Curve = field(default_factory=lambda: Curve(20000.0))
    echo: Curve = field(default_factory=lambda: Curve(0.0))  # echo send (post-fader: tails ring on after the fade)
    echo_delay: float = 0.0   # seconds (one beat, half beat...)
    echo_fb: float = 0.5
    echo_ret: Curve = field(default_factory=lambda: Curve(1.0))   # echo return level (ducks the tail under B)
    echo_hp: Curve = field(default_factory=lambda: Curve(10.0))   # high-pass on the return: no bass in the repeats
    echo_src: str = "mix"     # "mix", or "vox": only the vocal stem feeds the echo (needs stem_win)
    wash: Curve = field(default_factory=lambda: Curve(0.0))  # echo repeats -> reverb (turns the tail into a wash)
    wash_rt: float = 1.5
    wash_hp: float = 400.0
    wash_lvl: float = 0.7
    verb: "Reverb | None" = None
    tail_s: float = 0.0       # keep the deck alive this long after its audio ends (echo tails)
    main_from: float = 0.0    # source time from which this song is the main one (for excerpt lengths)
    # during stem_win (source seconds, segment 0) the song plays from its parts (version-1 songs: inst + vocals).
    # stem_w crossfades original -> parts, inaudibly; each part has its own fader (vox = vocals)
    stem_paths: dict | None = None
    stem_win: tuple | None = None
    stem_w: Curve = field(default_factory=lambda: Curve(0.0))
    vox: Curve = field(default_factory=lambda: Curve(1.0))
    drums_g: Curve = field(default_factory=lambda: Curve(1.0))
    bass_g: Curve = field(default_factory=lambda: Curve(1.0))
    other_g: Curve = field(default_factory=lambda: Curve(1.0))
    stem_dec: dict | None = None
    stem_dec_win: tuple | None = None
    dsp: DeckDSP = field(default_factory=DeckDSP)
    fx: "Echo | None" = None
    view: tuple = (None,)     # (analysis, sections, vocal spans) as the page shows them
    pitch: int = 0            # semitones this song is shifted by, for its whole play (its track carries the new key)
    spin: tuple | None = None  # (start, seconds, "back" | "brake"): the record is spun back or stopped by hand
    spin_fx: "Spin | None" = None
    extras: list = field(default_factory=list)  # helper decks that belong to this play's mix (a looped stem tease)

    def __post_init__(self):
        if not self.tempo:
            self.tempo = [(-1e9, self.ratio)]
        self.layout()

    def set_tempo(self, knots: list[tuple[float, float]]):
        self.tempo = sorted(knots)
        self.layout()

    def ratio_at(self, src_t: float) -> float:
        return ratio_at(self.tempo, src_t)

    @property
    def steady_from(self) -> float:
        """Source time after which the tempo no longer changes."""
        return self.tempo[-1][0]

    def seg_len(self, s: Segment) -> float:
        return out_dur(self.tempo, s.src_start, s.src_end)

    def layout(self):
        t = self.out_start
        for s in self.segments:
            s.out_start = t
            t += self.seg_len(s)

    @property
    def out_end(self) -> float:
        s = self.segments[-1]
        return s.out_start + self.seg_len(s)

    def out_time(self, src_t: float, seg_index: int = 0) -> float:
        s = self.segments[seg_index]
        if src_t >= s.src_start:
            return s.out_start + out_dur(self.tempo, s.src_start, src_t)
        return s.out_start - out_dur(self.tempo, src_t, s.src_start)

    def seg_at(self, out_t: float) -> int:
        for i, s in enumerate(self.segments):
            if out_t < s.out_start + self.seg_len(s):
                return i
        return len(self.segments) - 1

    def src_time(self, out_t: float) -> float:
        s = self.segments[self.seg_at(out_t)]
        return src_after(self.tempo, s.src_start, out_t - s.out_start)

    def truncate(self, out_t: float):
        """End the play at output time out_t (drops later segments)."""
        keep = []
        for s in self.segments:
            if s.out_start >= out_t:
                if s.decoder:
                    s.decoder.close()
                continue
            if s.out_start + self.seg_len(s) > out_t:
                s.src_end = src_after(self.tempo, s.src_start, out_t - s.out_start)
            keep.append(s)
        self.segments = keep or self.segments[:1]

    def stem_out_range(self) -> tuple[float, float] | None:
        if not self.stem_win or not self.stem_paths:
            return None
        s0 = self.segments[0]
        a = max(self.stem_win[0], s0.src_start)
        b = min(self.stem_win[1], s0.src_end)
        if b <= a:
            return None
        return self.out_time(a, 0), self.out_time(b, 0)

    def close(self):
        for s in self.segments:
            if s.decoder:
                s.decoder.close()
        if self.stem_dec:
            for d in self.stem_dec.values():
                d.close()

    @property
    def four_stems(self) -> bool:
        return bool(self.stem_paths) and "drums" in self.stem_paths

    def part_gain(self, part: str) -> "Curve":
        return {"vocals": self.vox, "drums": self.drums_g, "bass": self.bass_g, "other": self.other_g}.get(part)


class Mixer:
    PREFETCH_S = 25.0

    def __init__(self):
        self.plays: list[Play] = []
        self.pos = 0  # frames rendered
        self.lock = threading.RLock()

    @property
    def t(self) -> float:
        return self.pos / SR

    def add(self, p: Play) -> Play:
        with self.lock:
            self.plays.append(p)
        return p

    def silent(self, p: Play) -> bool:
        """The song's file has no more sound to give, but the mix still counts on more than a moment of it."""
        for s in p.segments:
            d = s.decoder
            if d is not None and d.done and not d.buffered and s.out_start + p.seg_len(s) - max(self.t, s.out_start) > 1.5:
                return True
        return False

    def remove(self, p: Play):
        with self.lock:
            if p in self.plays:
                self.plays.remove(p)
            p.close()

    def _ensure_decoders(self, t: float):
        for p in self.plays:
            for s in p.segments:
                if s.decoder is None and s.out_start - t < self.PREFETCH_S and s.out_start + p.seg_len(s) > t:
                    late = max(0.0, t - s.out_start)  # joining mid-segment (start-up, skip): seek there
                    src0 = src_after(p.tempo, s.src_start, late) if late > 0 else s.src_start
                    s.decoder = Decoder(p.path, src0, s.src_end, p.tempo, p.pitch)
                    s.pos = int(round(late * SR))
            rng = p.stem_out_range()
            if p.stem_dec is not None and p.stem_dec_win != p.stem_win:  # a new stem window (second use)
                for d in p.stem_dec.values():
                    d.close()
                p.stem_dec = None
            if rng and p.stem_dec is None and rng[0] - t < self.PREFETCH_S and rng[1] > t:
                late = max(0.0, t - rng[0])
                a = max(p.stem_win[0], p.segments[0].src_start)
                b = min(p.stem_win[1], p.segments[0].src_end)
                src0 = src_after(p.tempo, a, late) if late > 0 else a
                p.stem_dec = {k: Decoder(path, src0, b, p.tempo, p.pitch) for k, path in p.stem_paths.items()}
                p.stem_dec_win = p.stem_win

    def render(self, n: int = BLOCK) -> np.ndarray:
        with self.lock:
            t0 = self.pos / SR
            self._ensure_decoders(t0)
            out = np.zeros((n, CH), np.float32)
            times = t0 + np.arange(n) / SR
            tmid = t0 + n / 2 / SR
            for p in list(self.plays):
                if p.out_end + p.tail_s <= t0:
                    p.close()
                    self.plays.remove(p)
                    continue
                if p.out_start >= t0 + n / SR:
                    continue
                buf = np.zeros((n, CH), np.float32)
                vsend = None
                for s in p.segments:
                    s_end = s.out_start + p.seg_len(s)
                    if s_end <= t0 or s.out_start >= t0 + n / SR or s.decoder is None:
                        continue
                    a = max(0, int(round((s.out_start - t0) * SR)))
                    b = min(n, int(round((s_end - t0) * SR)))
                    if b <= a:
                        continue
                    start_pos = s.pos
                    chunk = s.decoder.read(b - a, wait_s=2.0)
                    s.pos += b - a
                    total = int(round(p.seg_len(s) * SR))
                    f = min(220, len(chunk))
                    if start_pos == 0:  # segment start (track start or loop point): 5 ms fade in
                        chunk[:f] *= np.linspace(0, 1, f, dtype=np.float32)[:, None]
                    if s.pos >= total - 1 and s is not p.segments[-1]:  # loop point: 5 ms fade out
                        chunk[-f:] *= np.linspace(1, 0, f, dtype=np.float32)[:, None]
                    buf[a:b] += chunk
                rng = p.stem_out_range()
                if rng and p.stem_dec is not None and rng[0] < t0 + n / SR and rng[1] > t0:
                    a = max(0, int(round((rng[0] - t0) * SR)))
                    b = min(n, int(round((rng[1] - t0) * SR)))
                    if b > a:
                        parts = np.zeros((b - a, CH), np.float32)
                        voc = None
                        for k, d in p.stem_dec.items():
                            x = d.read(b - a, wait_s=2.0)
                            g = p.part_gain(k)
                            gx = x if g is None else x * g.sample(times[a:b])[:, None]
                            parts += gx
                            if k == "vocals":
                                voc = gx
                        w = p.stem_w.sample(times[a:b])[:, None]
                        buf[a:b] = buf[a:b] * (1 - w) + w * parts
                        if p.echo_src == "vox" and voc is not None:
                            vsend = np.zeros((n, CH), np.float32)
                            vsend[a:b] = w * voc
                if p.spin and t0 + n / SR > p.spin[0] - Spin.KEEP_S:
                    if p.spin_fx is None:
                        p.spin_fx = Spin(*p.spin)
                    buf = p.spin_fx.process(buf, t0)
                y = p.dsp.process(buf, p.low.at(tmid), p.mid.at(tmid), p.high.at(tmid), p.hp.at(tmid), p.lp.at(tmid))
                g = p.gain.sample(times) * (10 ** (p.trim_db / 20))
                dry = y * g[:, None]
                out += dry
                if p.echo_delay > 0 and p.echo.pts:
                    send = p.echo.sample(times)
                    if send.max() > 1e-4 or (p.fx is not None and p.fx.level > 1e-4):
                        if p.fx is None:
                            p.fx = Echo(p.echo_delay, p.echo_fb)
                        src = dry if p.echo_src != "vox" else (vsend * g[:, None] if vsend is not None else dry * 0)
                        wet = p.fx.process(src * send[:, None], p.echo_hp.at(tmid))
                        out += wet * p.echo_ret.sample(times)[:, None]
                        if p.wash.pts:
                            ws = p.wash.sample(times)
                            if ws.max() > 1e-4 or p.verb is not None:
                                if p.verb is None:
                                    p.verb = Reverb(p.wash_rt, p.wash_hp)
                                out += p.verb.process(wet * ws[:, None]) * p.wash_lvl
                    elif p.verb is not None and p.verb.level > 1e-5:  # the wash rings on after the echo died
                        out += p.verb.process(np.zeros((n, CH), np.float32)) * p.wash_lvl
            self.pos += n
        # master: soft knee above 0.9
        a = np.abs(out)
        over = a > 0.9
        if over.any():
            out[over] = np.sign(out[over]) * (0.9 + 0.1 * np.tanh((a[over] - 0.9) / 0.1))
        return out

    def reset(self):
        with self.lock:
            for p in self.plays:
                p.close()
            self.plays.clear()
            self.pos = 0
