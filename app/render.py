"""Render one transition to an MP3 exactly as the live DJ would, without touching the live set.
python -m app.render "Song A" "Song B" [--type eq_blend] [--length long] [--seed 1]   (id or words of title / artist)
Runs in the DJ's container."""
from __future__ import annotations

import argparse
import logging
import os
import random
import re
import subprocess
import sys
import time

import numpy as np

from . import config
from . import planner as P
from .library import Library
from .mixer import SR, Mixer

log = logging.getLogger("dj.render")


def find(cands: list[dict], q: str) -> dict:
    if q.isdigit():
        for t in cands:
            if t["id"] == int(q):
                return t
        raise SystemExit(f"no analysed song with id {q}")
    words = [w for w in re.split(r"\W+", q.lower()) if w]
    best, best_sc = None, 0.0
    for t in cands:
        title = (t.get("title") or "").lower()
        hay = f"{title} {(t.get('artist') or '').lower()}"
        hit = sum(1 for w in words if w in hay)
        if not hit:
            continue
        sc = hit / len(words) + (0.5 if title.startswith(q.lower()) else 0.0) - 0.001 * len(title)
        if sc > best_sc:
            best, best_sc = t, sc
    if best is None:
        raise SystemExit(f"no song matches '{q}'")
    return best


def render(A_track: dict, B_track: dict, kind: str | None, length: str, mode: str, before: float, after: float,
           out: str, seed: int | None = None) -> dict:
    if seed is not None:
        random.seed(seed)
    A = P.first_play(A_track, 0.0)
    Bp, info = P.plan_transition(A, B_track, 0.0, force_type=kind, length=length, mode=mode, last_types=[])
    if kind and info.get("type") != kind:
        print(f"note: {kind} does not fit this pair here; the planner chose {info.get('type')}", file=sys.stderr)
    t0 = max(0.0, info["t_start"] - before)
    t1 = info["t_end"] + after
    m = Mixer()
    m.add(A)
    m.add(Bp)
    for x in Bp.extras:
        m.add(x)
    for x in A.extras:
        m.add(x)
    m.pos = int(t0 * SR)
    blocks = []
    while m.t < t1:
        blocks.append(m.render())
    m.reset()
    pcm = (np.clip(np.concatenate(blocks), -1, 1) * 32767).astype("<i2").tobytes()
    os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "s16le", "-ar", str(SR), "-ac", "2", "-i", "-",
                    "-c:a", "libmp3lame", "-b:a", "256k", out], input=pcm, check=True)
    a, b = A_track["a"], B_track["a"]
    eb = round((Bp.segments[0].src_start - b["downbeat"]) / P.bar_len(b))
    return {"type": info.get("type"), "desc": info.get("desc"), "a_bar": info.get("a_bar"),
            "a_label": P._label(a, info.get("a_bar") or 0), "b_bar": eb, "b_label": P._label(b, eb),
            "mix_starts_at_s": round(info["t_start"] - t0, 1), "secs": round(info["t_end"] - info["t_start"], 1),
            "kick_fix_ms": info.get("kick_off_ms"), "kick_left_ms": info.get("kick_left_ms"),
            "bpm": (a.get("bpm"), b.get("bpm")), "keys": (a.get("key"), b.get("key")), "out": out}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("a", help="song A: id, or words from its title / artist")
    ap.add_argument("b", help="song B: id, or words from its title / artist")
    ap.add_argument("--type", help="force a move type (eq_blend, echo_out, drum_swap ...)")
    ap.add_argument("--length", default="long", choices=list(P.LENGTHS))
    ap.add_argument("--mode", default="flow", choices=["flow", "warmup", "peak", "cooldown"])
    ap.add_argument("--before", type=float, default=15.0, help="seconds of A before the mix")
    ap.add_argument("--after", type=float, default=15.0, help="seconds of B after the mix")
    ap.add_argument("--seed", type=int, help="fix the planner's random choices (same mix every time)")
    ap.add_argument("--out", help="MP3 path (default /tmp/renders/<A> into <B>.mp3)")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    lib = Library()
    lib._first_song_list()  # the saved song list (seconds), not a rebuild from every song map
    cands = lib.candidates()
    A, B = find(cands, args.a), find(cands, args.b)
    name = re.sub(r"[^\w\- ]+", "", f"{A.get('title')} into {B.get('title')}")[:90].strip()
    folder = "/out" if os.path.isdir("/out") else "/tmp/renders"
    out = args.out or os.path.join(folder, f"{time.strftime('%H%M%S')} {name}.mp3")
    r = render(A, B, args.type, args.length, args.mode, args.before, args.after, out, args.seed)
    print(f"A: {A.get('title')} - {A.get('artist')} (id {A['id']})")
    print(f"B: {B.get('title')} - {B.get('artist')} (id {B['id']})")
    for k, v in r.items():
        print(f"{k}: {v}")


if __name__ == "__main__":
    main()
