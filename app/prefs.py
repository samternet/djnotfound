"""The Settings page: what can change while the DJ runs. Whatever starts a container or holds a key is in .env instead."""
from __future__ import annotations

import re

# name: (value until it is changed, allowed values; a tuple is from, to; a pattern is for text)
KNOWN = {
    "vpn": (True, {True, False}),                # YouTube downloads go through the VPN, if there is one
    "vpn_strict": (True, {True, False}),         # no download when the VPN doesn't work, instead of the normal connection
    "per_guest": (2, (1, 20)),                   # songs one guest can have waiting
    "youtube": (15, (0, 40)),                    # requests waiting from YouTube (0 = guests can't ask for any)
    "again_min": (60, (0, 1440)),                # the same song can be asked for again after this many minutes
    "tv_jokes": (True, {True, False}),           # the TV screen jokes before a drop, and shows awards after the party
    "colour": ("#ff7a4d", re.compile("#[0-9a-f]{6}")),  # the colour of every page (colour.py)
}


def load(lib) -> dict:
    if getattr(lib, "prefs", None) is None:
        lib.prefs = {**{k: v for k, (v, _) in KNOWN.items()}, **(lib.get_setting("prefs") or {})}
    return lib.prefs


def _fits(k: str, v) -> bool:
    ok = KNOWN.get(k, (0, ()))[1]
    if isinstance(ok, re.Pattern):
        return isinstance(v, str) and bool(ok.fullmatch(v))
    if isinstance(ok, set):
        return isinstance(v, bool)
    return len(ok) == 2 and type(v) is int and ok[0] <= v <= ok[1]


def save(lib, new: dict) -> bool:
    if not all(_fits(k, v) for k, v in new.items()):
        return False
    lib.set_setting("prefs", {**(lib.get_setting("prefs") or {}), **new})
    lib.prefs = None
    return True
