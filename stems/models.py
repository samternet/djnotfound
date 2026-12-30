"""The analysis models of dj-stems besides Demucs:

BeatTracker   Beat This! (CPJKU, ISMIR 2024): beats and downbeats from the full mix, with the model's
              own confidence per beat. Weights baked into the image (TORCH_HOME).
DrumSplitter  LarsNet (polimi-ispl): the drums part split into kick, snare, toms, hi-hat and cymbals.
              Optional: if its weights are not in the image the song map splits the drums by frequency.
"""
from __future__ import annotations

import glob
import logging
import os
import sys

import numpy as np
import torch

log = logging.getLogger("dj-stems")
LARSNET_DIR = os.environ.get("LARSNET_DIR", "/models/larsnet")
BEAT_MODEL = os.environ.get("BEAT_MODEL", "final0")
DRUM_STEMS = ("kick", "snare", "toms", "hihat", "cymbals")


class BeatTracker:
    def __init__(self, device: str):
        from beat_this.inference import Audio2Frames
        from beat_this.model.postprocessor import Postprocessor
        self.device = device
        self.frames = Audio2Frames(checkpoint_path=BEAT_MODEL, device=device, float16=False)
        self.post = Postprocessor(type="minimal")
        self.name = f"beat_this:{BEAT_MODEL}"

    @torch.no_grad()
    def __call__(self, mix: np.ndarray, sr: int):
        """mix: (2, n) or (n,). Returns beats (s), downbeats (s), the probability at each beat, and the
        frame activations (fps, beat probability, downbeat probability) for the song map's own grid."""
        mono = mix.mean(axis=0) if mix.ndim == 2 else mix
        beat_logits, down_logits = self.frames(np.ascontiguousarray(mono, dtype=np.float64), sr)
        beats, downs = self.post(beat_logits, down_logits)
        prob = torch.sigmoid(beat_logits).float().cpu().numpy()
        dprob = torch.sigmoid(down_logits).float().cpu().numpy()
        fps = self.post.fps
        bi = np.clip(np.round(np.asarray(beats) * fps).astype(int), 0, len(prob) - 1)
        if self.device == "cuda":
            torch.cuda.empty_cache()
        return (np.asarray(beats, dtype=np.float64), np.asarray(downs, dtype=np.float64), prob[bi],
                (float(fps), prob, dprob))


class DrumSplitter:
    """LarsNet's five U-Nets on the drums part. Runs in the STFT domain in small batches so a whole song
    fits in a 6 GB card, then returns each drum as a mono signal."""

    def __init__(self, device: str):
        weights = {}
        for p in glob.glob(os.path.join(LARSNET_DIR, "weights", "**", "*.pth"), recursive=True):
            name = os.path.basename(p).lower()
            for k in DRUM_STEMS:
                if k in name and k not in weights:
                    weights[k] = p
        if len(weights) < len(DRUM_STEMS) or not os.path.exists(os.path.join(LARSNET_DIR, "unet.py")):
            raise FileNotFoundError(f"LarsNet weights/code not found ({sorted(weights)})")
        if LARSNET_DIR not in sys.path:
            sys.path.insert(0, LARSNET_DIR)
        from unet import UNet, UNetUtils  # noqa: E402  (LarsNet's own code)
        self.device = device
        self.utils = UNetUtils(device=device)  # n_fft 4096, hop 1024
        self.models = {}
        for k in DRUM_STEMS:
            m = UNet(input_size=(2, 2048, 512), device=device)
            ck = torch.load(weights[k], map_location=device, weights_only=False)
            m.load_state_dict(ck["model_state_dict"] if "model_state_dict" in ck else ck)
            m.eval()
            self.models[k] = m
        self.sr = 44100
        self.name = "larsnet"

    @torch.no_grad()
    def __call__(self, drums: np.ndarray, batch: int = 4) -> dict[str, np.ndarray]:
        x = torch.from_numpy(np.ascontiguousarray(drums, dtype=np.float32)).to(self.device)
        if x.dim() == 1:
            x = x.repeat(2, 1)
        x = x.unsqueeze(0)  # (1, 2, n)
        n = x.size(-1)
        mag, phase = self.utils.batch_stft(x)  # (1, 2, 2049, T)
        out = {}
        for k, m in self.models.items():
            folded = m.utils.fold_unet_inputs(mag)  # (k, 2, 2049, 512)
            masks = []
            for i in range(0, folded.size(0), batch):
                part = m.produce_mask(m.utils.trim_freq_dim(folded[i:i + batch]))
                masks.append(m.utils.pad_freq_dim(part))
            mask = m.utils.unfold_unet_outputs(torch.cat(masks, dim=0), mag.size())
            y = self.utils.batch_istft(mag * mask, phase, trim_length=n)  # (1, 2, n)
            out[k] = y[0].mean(dim=0).float().cpu().numpy()
            del folded, masks, mask, y
        del x, mag, phase
        if self.device == "cuda":
            torch.cuda.empty_cache()
        return out


def selftest():
    """Build-time check on the CPU: a 120 BPM click track must come back at ~120 BPM."""
    sr = 44100
    t = np.arange(int(sr * 20)) / sr
    x = np.zeros_like(t)
    for i, bt in enumerate(np.arange(0.5, 19.5, 0.5)):
        n0 = int(bt * sr)
        env = np.exp(-np.arange(2000) / 300.0)
        f = 60.0 if i % 4 == 0 else 1000.0
        seg = np.sin(2 * np.pi * f * np.arange(2000) / sr) * env * (1.0 if i % 4 == 0 else 0.6)
        x[n0:n0 + 2000] += seg[: len(x[n0:n0 + 2000])]
    bt = BeatTracker("cpu")
    beats, downs, prob, act = bt(np.stack([x, x]).astype(np.float32), sr)
    bpm = 60.0 / float(np.median(np.diff(beats))) if len(beats) > 4 else 0
    print(f"beat tracker selftest: {len(beats)} beats, {len(downs)} downbeats, {bpm:.1f} BPM")
    assert 110 < bpm < 130, "beat tracker gave the wrong tempo on a click track"
    import songmap
    g, real, _, bars, meter = songmap.track_grid(beats, act[1], act[2], act[0], 20.0)
    print(f"song-map grid selftest: {len(g)} beats, {len(bars)} bars, {meter}/4")
    assert 30 <= len(g) <= 42, "song-map grid is off on a click track"
    try:
        ds = DrumSplitter("cpu")
        y = ds(np.stack([x[: sr * 3], x[: sr * 3]]).astype(np.float32))
        print("drum splitter selftest:", {k: v.shape for k, v in y.items()})
    except FileNotFoundError as e:
        print("drum splitter not installed, the song map splits drums by frequency:", e)
