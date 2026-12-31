"""Checks what the party tells the TVs for the jokes: names, the setting and the awards. Made-up guests only.
Run it where the DJ's packages are, for example:  python -m tests.jokes_test"""
import contextlib
import os
import sqlite3
import sys
import threading
import time
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app import party as P, prefs  # noqa: E402

ANN, BOB, CAT, DAN, TV, TV2 = (c * 22 for c in "abcdfg")
SONG = {"id": 1, "title": "One", "artist": "A", "at": 0.0}


class Lib:
    def __init__(self):
        self.lock, self.ready, self.kept = threading.RLock(), False, {}
        self.db = sqlite3.connect(":memory:", check_same_thread=False)
        self.imports = types.SimpleNamespace(rows={}, coming=lambda: [], on=False)

    def get_setting(self, k):
        return self.kept.get(k)

    def set_setting(self, k, v):
        self.kept[k] = v


class DJ:
    def __init__(self):
        self.lib, self.lock = Lib(), threading.RLock()
        self.queue, self.cur, self.nxt, self.mode, self.running, self.closing = [], None, None, "", True, False
        self.now = SONG

    def now_playing(self, off=0.0):
        return self.now

    def __getattr__(self, name):  # the rest of the DJ has nothing to say here
        if name.startswith("__"):
            raise AttributeError(name)
        return {"coming": lambda: [], "_ahead_view": lambda: [], "can_skip": lambda now: False}.get(name, lambda *a: None)


def party():
    p = P.Party(DJ())
    p.host("start")
    for g, name in ((ANN, "Ann"), (BOB, "Bob"), (CAT, "Cat"), (DAN, "Dan")):
        p._let_in(g)
        assert p._set_name(g, name)["ok"]
    p.info["since"] = {}  # they have been here for a while
    p.info["tvs"] = {TV: {"id": 1, "n": 11}}
    return p


def song(p, rid, guest, fires=(), off=0, tid=None):
    r = {**dict.fromkeys(P.COLS), "id": rid, "pos": rid, "guest": guest, "name": p.info["names"][guest], "tid": tid or 100 + rid, "title": f"Song {rid}",
         "made": 1, "state": "played", "at": time.time(), "played_at": time.time(), "pub": 1, "fires": " ".join(fires), "off": off}
    p.rows[rid] = r


def tv(p, who=TV):
    return p.guest("tv", {"guest": who, "addr": ""})[1]


def awards(p):
    return {a["title"]: a["name"] for a in tv(p).get("awards", [])}


def test_names():
    p = party()
    assert sorted(tv(p)["names"]) == ["Ann", "Bob", "Cat", "Dan"] and tv(p)["jokes"] is True
    assert tv(p)["names"] == tv(p)["names"], "every TV gets the same order"
    p.info["blocked"].append(BOB)
    p.info["unnamed"] = [CAT]
    p._seen[DAN] = time.time() - P.HERE_S - 1
    assert tv(p)["names"] == ["Ann"], "blocked, hidden and gone guests stay out"
    for i in range(30):
        g = f"{i:022d}"
        p._let_in(g)
        p._set_name(g, f"Guest {i}")
    assert len(tv(p)["names"]) == P.TV_NAMES


def test_setting():
    p = party()
    song(p, 1, ANN, (BOB, CAT))
    assert not prefs.save(p.lib, {"tv_jokes": 1})
    assert prefs.save(p.lib, {"tv_jokes": False})
    assert tv(p)["jokes"] is False and tv(p)["names"] == []
    p.host("end")
    assert "awards" not in tv(p) and tv(p)["closed"]
    assert prefs.save(p.lib, {"tv_jokes": True}) and awards(p)


def test_awards():
    p = party()
    song(p, 1, ANN, (BOB, CAT, DAN))
    song(p, 2, BOB, (DAN,), off=1)
    song(p, 3, CAT)
    p._seen[CAT] = time.time() - P.AWAY_S - 1
    p.host("end")
    assert awards(p) == {"Carried the dancefloor": "Ann", "Most suspicious music taste": "Bob", "Requested and ran away": "Cat",
                         "Professional hype person": "Dan"}, awards(p)
    assert "awards" not in tv(p, TV2), "only for a TV that was allowed"
    card = p.guest("state", {"guest": ANN})[1]["recap"]
    assert card["award"] == "Carried the dancefloor" and card["songs"] == 1
    assert ANN not in repr(p.lib.kept["recap"]) and TV not in repr(p.lib.kept["recap"]), "no ids are kept"
    p.host("start")
    p.host("end")
    assert not awards(p), "a new party forgets them"


def test_awards_need_a_reason():
    p = party()
    p.host("end")
    assert awards(p) == {}, "nothing was played"
    p = party()
    song(p, 1, ANN, (CAT, DAN))
    song(p, 2, BOB, (CAT, DAN))
    p.host("end")
    assert awards(p) == {}, "a tie has no winner"
    p = party()
    song(p, 1, ANN, (BOB,))
    p._seen[ANN] = time.time() - P.HERE_S - 60
    p.host("end")
    assert awards(p) == {}, "one fire, and a phone that was put away"
    p = party()
    song(p, 1, ANN)
    for g in list(p._seen):
        p._seen[g] = time.time() - P.AWAY_S - 1
    p.host("end")
    assert awards(p) == {}, "nobody was left to run away from"


def test_awards_one_each_and_hidden():
    p = party()
    song(p, 1, ANN, (BOB, CAT), off=1)
    song(p, 2, BOB, (ANN,))
    song(p, 3, CAT, (ANN,))
    p.info["unnamed"] = [ANN]
    p.host("end")
    assert awards(p) == {"Carried the dancefloor": ""}, awards(p)
    p = party()
    song(p, 1, ANN, (BOB, CAT))
    p.info["blocked"].append(ANN)
    p.host("end")
    assert awards(p) == {}


if __name__ == "__main__":
    P.threading = types.SimpleNamespace(**{**vars(threading), "Thread": lambda **k: types.SimpleNamespace(start=lambda: None)})
    for name, f in list(globals().items()):
        if name.startswith("test_"):
            with contextlib.redirect_stderr(sys.stdout):
                f()
            print("ok:", name[5:].replace("_", " "))
