"""Levels of 24 frequency bands of the mix, for the equaliser on the guests' page. Levels only, never sound."""
import numpy as np

SR = 44100
FPS = 20                 # levels per second
BANDS = 24
WIN = 4096               # 93 ms: enough to tell the bass bands apart
HOP = SR // FPS
KEEP = 32 * FPS          # the mix is rendered up to 14 s before it is heard
CHARS = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz-_"  # one per level, 0..63
FLOOR_DB, RANGE_DB, TILT_DB = -47.0, 38.0, 3.0  # music falls by about 3 dB per octave: lift the treble by as much

_edges = np.geomspace(40, 14000, BANDS + 1)
_bins = np.fft.rfftfreq(WIN, 1 / SR)
_window = np.hanning(WIN).astype(np.float32)
_lo = np.searchsorted(_bins, _edges[:-1])
_hi = np.maximum(np.searchsorted(_bins, _edges[1:]), _lo + 1)
_lift = TILT_DB * np.log2(np.sqrt(_edges[:-1] * _edges[1:]) / 1000) - 20 * np.log10(_window.sum() / 2)


class Bands:
    """Fed by the mix thread, read by any other: every entry is written whole, so no lock is needed."""

    def __init__(self):
        self._buf = np.zeros(WIN // 2, np.float32)  # half a window of silence: level k is centred on k / FPS
        self._k = 0
        self._ring: list[tuple[int, str] | None] = [None] * KEEP

    def add(self, block: np.ndarray):
        """The next piece of the mix, (samples, 2)."""
        self._buf = np.concatenate((self._buf, block.mean(axis=1, dtype=np.float32)))
        at = 0
        while at + WIN <= len(self._buf):
            p = np.abs(np.fft.rfft(self._buf[at:at + WIN] * _window)) ** 2
            s = np.concatenate(([0.0], np.cumsum(p)))
            db = 10 * np.log10(s[_hi] - s[_lo] + 1e-12) + _lift
            v = np.clip((db - FLOOR_DB) / RANGE_DB, 0, 1) * 63
            self._ring[self._k % KEEP] = (self._k, "".join(CHARS[int(x)] for x in np.nan_to_num(v)))
            self._k += 1
            at += HOP
        self._buf = self._buf[at:]

    def view(self, t: float, s: float) -> dict | None:
        """The levels from mix time t on, for s seconds or as far as they are known."""
        first = k = max(0, int(t * FPS))
        out = []
        while len(out) < s * FPS and (e := self._ring[k % KEEP]) and e[0] == k:
            out.append(e[1])
            k += 1
        return {"now": round(t, 3), "at": first / FPS, "fps": FPS, "v": "".join(out)} if out else None
