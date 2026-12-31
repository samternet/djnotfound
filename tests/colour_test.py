"""Checks that every colour a host can pick stays readable, and that no page uses a colour that wouldn't change with it.
Run it where the DJ's packages are, for example:  python -m tests.colour_test"""
import glob
import os
import random
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from app import colour as C, prefs  # noqa: E402

READ = (("#fff0ea", "#6b2f36"), ("#d3aba6", "#3a1219"), ("#c29a96", "#2e0e14"), ("#ff9a77", "#3a1219"), ("#ffc2ab", "#3a1219"), (C.ORANGE, "#3a1219"),
        ("#22090d", C.ORANGE), ("#22090d", "#fff0ea"), ("#b3300c", "#fff0ea"))
random.seed(1)
for pick in ["#000000", "#ffffff", "#0000ff", "#00ff00", "#ffff00", "#ff0000"] + [f"#{random.randrange(1 << 24):06x}" for _ in range(1500)]:
    new = C.shades(pick)
    for word, ground in READ:
        assert C.contrast(new[word], new[ground]) >= 4.5, (pick, word, ground)
assert C.shades(C.ORANGE) == {}
print("ok: every pick can be read")

known = {*C.PLAIN, *C.BRIGHT, C.ORANGE, "#ffd166"}  # the last one is confetti
for f in [f for f in glob.glob(f"{ROOT}/requests/web/*.*") if not f.endswith(".png")] + [f"{ROOT}/web/style.css", f"{ROOT}/web/index.html", f"{ROOT}/app/login.py"]:
    with open(f, encoding="utf-8") as x:
        assert not (odd := set(re.findall(r"#[0-9a-f]{6}", x.read())) - known), (f, odd)
print("ok: every colour follows the pick")

assert prefs._fits("colour", "#12ab3f") and not any(prefs._fits("colour", v) for v in ("#12AB3F", "red", "#12ab3f\n", "#12ab3f;}", 5, True, None))
print("ok: only a colour is saved")
