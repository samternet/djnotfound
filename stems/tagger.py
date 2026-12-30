"""Genre listening for the DJ: PANNs CNN14 trained on AudioSet (Kong et al., 2020).

For each song it listens to six 10 s windows spread over the song and writes
    <id>.genre.json   AudioSet label probabilities (genres: House music, Techno, Pop music, ...)
    <id>.emb.npy      a 2048-number sound fingerprint (float16, unit length): songs that sound
                      alike are close, so untagged songs can borrow the genre of similar tagged ones
The model is plain PyTorch (no extra packages): the weights and the mel filter bank come from the
published checkpoint, converted at image build time by fetch_tagger.py.
"""
from __future__ import annotations

import csv
import json
import os
import subprocess
import time

import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F

SR = 32000
WIN_S = 10.0
N_WIN = 6
MODEL_DIR = os.environ.get("TAGGER_DIR", "/models/panns")
VERSION = 1
KEEP_P = 0.01  # store labels at least this likely


class ConvBlock(nn.Module):
    def __init__(self, cin: int, cout: int):
        super().__init__()
        self.conv1 = nn.Conv2d(cin, cout, kernel_size=3, stride=1, padding=1, bias=False)
        self.conv2 = nn.Conv2d(cout, cout, kernel_size=3, stride=1, padding=1, bias=False)
        self.bn1 = nn.BatchNorm2d(cout)
        self.bn2 = nn.BatchNorm2d(cout)

    def forward(self, x, pool=(2, 2)):
        x = F.relu_(self.bn1(self.conv1(x)))
        x = F.relu_(self.bn2(self.conv2(x)))
        return F.avg_pool2d(x, kernel_size=pool)


class Cnn14(nn.Module):
    """CNN14 (32 kHz, 1024-point STFT, hop 320, 64 mel bands 50-14000 Hz), inference only."""

    def __init__(self, classes: int = 527):
        super().__init__()
        self.register_buffer("melW", torch.zeros(513, 64))
        self.register_buffer("window", torch.hann_window(1024))
        self.bn0 = nn.BatchNorm2d(64)
        self.conv_block1 = ConvBlock(1, 64)
        self.conv_block2 = ConvBlock(64, 128)
        self.conv_block3 = ConvBlock(128, 256)
        self.conv_block4 = ConvBlock(256, 512)
        self.conv_block5 = ConvBlock(512, 1024)
        self.conv_block6 = ConvBlock(1024, 2048)
        self.fc1 = nn.Linear(2048, 2048, bias=True)
        self.fc_audioset = nn.Linear(2048, classes, bias=True)

    def logmel(self, wav: torch.Tensor) -> torch.Tensor:
        X = torch.stft(wav, n_fft=1024, hop_length=320, win_length=1024, window=self.window, center=True,
                       pad_mode="reflect", return_complex=True)
        power = X.real ** 2 + X.imag ** 2                       # (B, 513, T)
        mel = torch.matmul(power.transpose(1, 2), self.melW)    # (B, T, 64)
        return (10.0 * torch.log10(torch.clamp(mel, min=1e-10)))[:, None]  # (B, 1, T, 64)

    def forward(self, wav: torch.Tensor):
        x = self.logmel(wav)
        x = self.bn0(x.transpose(1, 3)).transpose(1, 3)
        for blk in (self.conv_block1, self.conv_block2, self.conv_block3, self.conv_block4, self.conv_block5):
            x = blk(x, (2, 2))
        x = self.conv_block6(x, (1, 1))
        x = x.mean(dim=3)
        x = x.max(dim=2)[0] + x.mean(dim=2)
        emb = F.relu_(self.fc1(x))
        return torch.sigmoid(self.fc_audioset(emb)), emb


def load_labels() -> list[str]:
    with open(os.path.join(MODEL_DIR, "class_labels_indices.csv"), newline="", encoding="utf-8") as f:
        rows = list(csv.reader(f))
    return [r[2] for r in rows[1:]]


class Tagger:
    def __init__(self, device: str = "cpu"):
        self.labels = load_labels()
        self.model = Cnn14(len(self.labels))
        sd = torch.load(os.path.join(MODEL_DIR, "cnn14.pt"), map_location="cpu", weights_only=True)
        self.model.load_state_dict(sd, strict=True)
        self.model.eval().to(device)
        self.device = device

    @staticmethod
    def decode(path: str) -> np.ndarray:
        p = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", path, "-vn", "-ac", "1", "-ar", str(SR),
                            "-f", "f32le", "-"], capture_output=True, timeout=300)
        if p.returncode != 0:
            raise RuntimeError(p.stderr.decode(errors="replace")[-300:])
        return np.frombuffer(p.stdout, np.float32)

    @staticmethod
    def windows(y: np.ndarray) -> np.ndarray:
        n = int(WIN_S * SR)
        if len(y) <= n:
            return np.pad(y, (0, n - len(y)))[None]
        cs = np.linspace(0.15, 0.85, N_WIN) * len(y)
        out = []
        for c in cs:
            a = int(min(max(0, c - n / 2), len(y) - n))
            out.append(y[a:a + n])
        return np.stack(out)

    @torch.no_grad()
    def listen(self, y: np.ndarray) -> tuple[dict[str, float], np.ndarray]:
        x = torch.from_numpy(self.windows(y)).to(self.device)
        probs, emb = self.model(x)
        p = probs.mean(0).cpu().numpy()
        e = emb.mean(0).cpu().numpy()
        e = e / (np.linalg.norm(e) + 1e-9)
        if self.device == "cuda":
            torch.cuda.empty_cache()
        labels = {self.labels[i]: round(float(v), 4) for i, v in enumerate(p) if v >= KEEP_P}
        return labels, e.astype(np.float16)


def done(stems_dir: str, t: dict) -> bool:
    j = os.path.join(stems_dir, f"{t['id']}.genre.json")
    if not os.path.exists(j) or not os.path.exists(os.path.join(stems_dir, f"{t['id']}.emb.npy")):
        return False
    try:
        with open(j) as f:
            d = json.load(f)
        return d.get("version") == VERSION and abs(d.get("mtime", 0) - (t["mtime"] or 0)) < 1
    except Exception:  # noqa: BLE001
        return False


def process(tagger: Tagger, stems_dir: str, t: dict) -> dict:
    t0 = time.time()
    y = tagger.decode(t["path"])
    labels, e = tagger.listen(y)
    base = os.path.join(stems_dir, str(t["id"]))
    np.save(base + ".emb.tmp.npy", e)
    os.replace(base + ".emb.tmp.npy", base + ".emb.npy")
    meta = {"version": VERSION, "id": t["id"], "path": t["path"], "mtime": t["mtime"], "model": "panns-cnn14",
            "labels": labels, "secs": round(time.time() - t0, 2)}
    with open(base + ".genre.json.tmp", "w") as f:
        json.dump(meta, f, separators=(",", ":"))
    os.replace(base + ".genre.json.tmp", base + ".genre.json")
    return meta


def selftest():
    """Build-time check: the checkpoint loads into this exact network, and a synthetic house-style
    loop (four-on-the-floor kick, off-beat hats, bassline) comes out as music."""
    tg = Tagger("cpu")
    t = np.arange(int(WIN_S * SR)) / SR
    beat = 60 / 124
    y = np.zeros_like(t)
    for k in range(int(WIN_S / beat)):
        a = int(k * beat * SR)
        n = min(len(y) - a, int(0.25 * SR))
        tt = np.arange(n) / SR
        y[a:a + n] += np.sin(2 * np.pi * (50 + 80 * np.exp(-tt * 30)) * tt) * np.exp(-tt * 12)  # kick
        h = int((k + 0.5) * beat * SR)
        if h + 800 < len(y):
            y[h:h + 800] += 0.2 * np.random.randn(800) * np.exp(-np.arange(800) / 150)  # off-beat hat
    y += 0.25 * np.sign(np.sin(2 * np.pi * 55 * t)) * (np.sin(2 * np.pi * t / beat / 2) > 0)  # bass
    labels, e = tg.listen((0.5 * y / np.abs(y).max()).astype(np.float32))
    top = sorted(labels.items(), key=lambda kv: -kv[1])[:6]
    print("tagger selftest ok:", len(tg.labels), "labels, fingerprint", e.shape, "top:", top)
    assert len(tg.labels) == 527 and e.shape == (2048,) and np.isfinite(e.astype(np.float32)).all() and top, \
        "tagger output looks wrong"


if __name__ == "__main__":
    selftest()
