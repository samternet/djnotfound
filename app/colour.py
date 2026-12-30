"""The app's one colour. The pages are written in orange; whoever serves them swaps every colour in PAGES for one that fits the host's pick."""
from __future__ import annotations

import json
import math
import re
from functools import lru_cache

ORANGE = "#ff7a4d"
INK, CARD = "#fff0ea", "#3a1219"
# these keep their lightness and take the pick's hue: grounds, lines, words
PLAIN = ("#22090d", CARD, "#46171f", "#4d1d25", "#5a1f29", "#6b2f36", "#2e0e14", "#8a4a4c", "#9c5a5f", "#a08580", "#a24a31", "#c29a96", "#d3aba6",
         "#dcbcb2", "#e6c5bc", "#b98a80", "#d9aa9d", INK, "#150709", "#17060a", "#0c0204", "#c43a14", "#b3300c")
# these get lighter or darker with it too: buttons, highlights, and the light around the 3D sphere (orb.js)
BRIGHT = ("#ff9a77", "#ffc2ab", "#ff6b40", "#ffe0cc", "#ff6133", "#ff9e66", "#ffcca8", "#ff9e73", "#ffede0")
_HEX = re.compile(r"#[0-9a-f]{6}")


def _rgb(h: str) -> list[float]:
    return [int(h[i:i + 2], 16) / 255 for i in (1, 3, 5)]


def _linear(h: str) -> list[float]:
    return [v / 12.92 if v <= .04045 else ((v + .055) / 1.055) ** 2.4 for v in _rgb(h)]


def _look(h: str) -> tuple[float, float, float]:
    """Lightness, strength and hue as the eye sees them (OKLCH)."""
    r, g, b = _linear(h)
    x, y, z = (math.cbrt(v) for v in (.4122214708 * r + .5363325363 * g + .0514459929 * b, .2119034982 * r + .6806995451 * g + .1073969566 * b,
                                      .0883024619 * r + .2817188376 * g + .6299787005 * b))
    a, b = 1.9779984951 * x - 2.428592205 * y + .4505937099 * z, .0259040371 * x + .7827717662 * y - .808675766 * z
    return .2104542553 * x + .793617785 * y - .0040720468 * z, math.hypot(a, b), math.atan2(b, a)


def _hex(light: float, strong: float, hue: float) -> str:
    """The nearest colour a screen can show: weaker where it can't be that strong."""
    for _ in range(80):
        a, b = strong * math.cos(hue), strong * math.sin(hue)
        x, y, z = ((light + p * a + q * b) ** 3 for p, q in ((.3963377774, .2158037573), (-.1055613458, -.0638541728), (-.0894841775, -1.291485548)))
        rgb = (4.0767416621 * x - 3.3077115913 * y + .2309699292 * z, -1.2684380046 * x + 2.6097574011 * y - .3413193965 * z,
               -.0041960863 * x - .7034186147 * y + 1.707614701 * z)
        if all(-.001 <= v <= 1.001 for v in rgb):
            break
        strong *= .95
    rgb = (min(max(v, 0), 1) for v in rgb)
    return "#" + "".join(f"{round(255 * (v * 12.92 if v <= .0031308 else 1.055 * v ** (1 / 2.4) - .055)):02x}" for v in rgb)


def contrast(a: str, b: str) -> float:
    x, y = sorted((sum(k * v for k, v in zip((.2126, .7152, .0722), _linear(h))) for h in (a, b)), reverse=True)
    return (x + .05) / (y + .05)


def _apart(a: str, b: str) -> float:
    (l1, c1, h1), (l2, c2, h2) = _look(a), _look(b)
    return math.dist((l1, c1 * math.cos(h1), c1 * math.sin(h1)), (l2, c2 * math.cos(h2), c2 * math.sin(h2)))


@lru_cache(maxsize=32)
def shades(pick: str) -> dict:
    """What each colour of the pages becomes. The pick itself moves only as far as needed to be read, and to be told from the light words."""
    if pick == ORANGE:
        return {}
    (l0, c0, _), (light, strong, hue) = _look(ORANGE), _look(pick)
    k = min(1, strong / c0)
    out = {}
    for h in PLAIN:
        l1, c1, _ = _look(h)
        out[h] = _hex(l1, c1 * k, hue)
    hot = pick
    while contrast(hot, out[CARD]) < 4.6 and light < 1:
        light += .01
        hot = _hex(light, strong, hue)
    while _apart(hot, out[INK]) < .17 and light > .7:
        light -= .01
        hot = _hex(light, strong, hue)
    out[ORANGE] = hot
    for h in BRIGHT:
        l1, c1, _ = _look(h)
        out[h] = _hex(min(.97, l1 + light - l0), c1 * k, hue)
    return out


def paint(text: str, new: dict) -> str:
    return _HEX.sub(lambda m: new.get(m[0], m[0]), text)


# hue() is for what a script draws. repaint() changes an open page; the sound and everything else on it carry on
SCRIPT = """(function (w, d) {
  var map = %s, busy = 0;
  w.hues = "%s";
  w.hue = function (h) { return map[h] || h; };
  w.tone = function (h) { h = w.hue(h); return [1, 3, 5].map(function (i) { return parseInt(h.substr(i, 2), 16) / 255; }); };
  w.repaint = function (pick) {
    if (!pick || pick === w.hues || Date.now() - busy < 8000) return;
    var s = d.createElement("script"), me = d.querySelector("script[src*='colours.js']");
    busy = Date.now();
    s.src = me.src.split("?")[0] + "?c=" + pick.slice(1);
    s.onload = function () {
      var old = d.querySelector("link[rel=stylesheet]"), css = old.cloneNode(), bar = d.querySelector("meta[name=theme-color]");
      css.href = old.href.split("?")[0] + "?c=" + w.hues.slice(1);
      css.onload = css.onerror = function () { busy = 0; if (old.parentNode) old.parentNode.removeChild(old); };
      old.parentNode.insertBefore(css, old.nextSibling);
      if (bar) bar.content = w.hue("#22090d");
      me.parentNode.removeChild(me);
    };
    d.body.appendChild(s);
  };
})(window, document);
"""


def script(pick: str) -> str:
    return SCRIPT % (json.dumps(shades(pick)), pick)
