"""Checks the fun on the guests' page: jobs, roasts, hype, throws, the mystery song and shaking. Made-up guests only.
Run it where the DJ's packages are, for example:  python -m tests.fun_test"""
import contextlib
import sys
import threading
import time
import types

from tests.jokes_test import ANN, BOB, CAT, DAN, DJ, TV, party, song, tv
from app import fun, party as P, prefs

LIB = [{"id": i, "title": f"Track {i}", "artist": f"Artist {i}", "family": "house", "a": {"duration": 200}} for i in range(1, 60)]

PARTY = []


class Stage(DJ):
    """A DJ with a library, a plan and a clock that the test moves."""

    def __init__(self):
        super().__init__()
        self.lib.ready, self.lib.candidates = True, lambda: LIB
        self.plan, self.t, self.next_mix, self.parts, self.mixes = [], 100.0, None, [], None

    def _by_id(self):
        return {t["id"]: t for t in LIB}

    def _ahead_view(self):
        return [t for t in LIB if t["id"] in self.plan]

    def mix(self):
        return self.next_mix

    def queue_op(self, op, tid=None):
        if op == "add":
            self.queue.append(tid)
        if op == "sort":
            PARTY[0].sort(self.queue)

    def on_deck(self, tid):
        return False

    def _heard_t(self):
        return self.t

    def desk(self, off=0.0):
        return {"at": self.t, "mix": self.mixes, "a": {"s": [[round(self.t * 100), 1200, *[100] * 7]], "bar": 2.0, "parts": self.parts}}


def stage():
    p = party()
    d = Stage()
    d.lib.kept = p.lib.kept
    d.lib.db = p.lib.db
    d.lib.db.execute("CREATE TABLE plays (track_id INTEGER, played_at REAL)")
    p.dj, p.lib, PARTY[:] = d, d.lib, [p]
    return p, d


def ask(p, op, who=ANN, **kw):
    return p.guest(op, {"guest": who, "addr": "1", **kw})[1]


def fresh(p):
    p._line = (0.0, [])


def test_jobs():
    p = party()
    jobs = [ask(p, "state", g)["job"] for g in (ANN, BOB, CAT, DAN)]
    assert len(set(jobs)) == 4 and all(j in fun.JOBS for j in jobs) and ask(p, "state")["job"] == jobs[0]
    p.info["unnamed"] = [ANN]
    song(p, 1, ANN, tid=1)
    assert ask(p, "state", BOB)["now"]["job"] == "" == ask(p, "state", BOB)["now"]["by"], "a hidden name has no job either"
    del p.info["jobs"], p.info["right"]
    assert ask(p, "state", BOB)["ok"] and tv(p)["ok"], "a party from before this version goes on"
    longest = max(map(len, fun.JOBS))
    assert longest <= 28 and len(set(fun.JOBS)) == len(fun.JOBS)


def test_request_and_hype():
    p, d = stage()
    r = ask(p, "request", id=5)
    assert r["ok"] and r["roast"] and r["title"] == "Track 5" and r["n"] == 1, r
    ask(p, "request", BOB, id=6)
    fresh(p)
    line = ask(p, "state", BOB)["line"]
    rid = line[0]["rid"]
    assert not ask(p, "hype", ANN, id=rid)["ok"], "not for your own"
    for g in (BOB, BOB):
        assert ask(p, "hype", g, id=rid) == {"ok": True, "up": False, "more": None}, "nothing to pass"
    two = line[1]["rid"]
    assert ask(p, "hype", CAT, id=two) == {"ok": True, "up": False, "more": 1}
    after = ask(p, "state", BOB)["line"]
    assert [x["title"] for x in after] == ["Track 5", "Track 6"] and [x["hypes"] for x in after] == [1, 1], "one each, and one is not enough"
    assert after[1]["more"] == 1 and after[0]["more"] is None and not after[1]["up"]
    assert after[0]["hyped"] and not ask(p, "hype", CAT, id=999)["ok"] and not ask(p, "hype", CAT, id="x")["ok"]
    assert ANN not in repr(after) and BOB not in repr(after), "no ids of guests"


def test_hype_moves():
    p, d = stage()
    p._let_in(E := "e" * 22)
    p.info["since"] = {}
    p._set_name(E, "Eve")
    for g, i in ((ANN, 1), (BOB, 2), (CAT, 3), (DAN, 4)):
        assert ask(p, "request", g, id=i)["ok"]
    order = lambda: [r["tid"] for r in p.waiting()]
    rid = {r["tid"]: r["id"] for r in p.waiting()}
    d.on_deck = lambda tid: tid == 1  # the next song is fixed
    ask(p, "hype", ANN, id=rid[4])
    assert ask(p, "hype", BOB, id=rid[4])["more"] == 1 and order() == [1, 2, 3, 4], "4 others are here: it takes 3"
    assert ask(p, "hype", CAT, id=rid[4])["up"] and order() == d.queue == [1, 4, 2, 3], (order(), d.queue)
    for g in (ANN, BOB, DAN):
        r = ask(p, "hype", g, id=rid[3])
    assert r == {"ok": True, "up": True, "more": None} and order() == d.queue == [1, 4, 3, 2], "behind the one hyped earlier"
    ask(p, "request", E, id=5)
    fresh(p)
    line = ask(p, "state", E)["line"]
    assert order()[-1] == 5 and [x["up"] for x in line] == [False, True, True, False, False], line
    for g in (BOB, CAT, DAN):
        p._seen[g] = time.time() - P.HERE_S - 1
    p.info["blocked"].append(ANN)
    assert p._hypes_left(p.of(5)) == 2, "never fewer than two"
    assert sorted(r["pos"] for r in p.waiting()) == [r["pos"] for r in p.waiting()] and len({r["pos"] for r in p.waiting()}) == 5


def test_throws():
    p = party()
    assert not ask(p, "throw", what="pizza")["ok"], "no TV"
    tv(p)
    lite = lambda since=None: p.guest("tv", {"guest": TV, "addr": "", "lite": 1, **({} if since is None else {"since": since})})[1]
    assert ask(p, "state")["tv"] and lite(0)["throws"] == []
    assert not ask(p, "throw", what="<b>")["ok"] and not ask(p, "throw", what=3)["ok"] and not ask(p, "throw")["ok"]
    got = [ask(p, "throw", what="pizza")["ok"] for _ in range(8)]
    assert got == [True] * 5 + [False] * 3, "five in ten seconds"
    out = lite(0)
    assert len(out["throws"]) == 5 and out["throws"][0] == {"what": "pizza", "name": "Ann"} and lite(out["n"])["throws"] == []
    assert lite()["throws"] == [] and lite(10**9)["throws"] == [], "a new TV skips the old ones"
    p.info["unnamed"] = [BOB]
    ask(p, "throw", BOB, what="shoe")
    assert lite(5)["throws"] == [{"what": "shoe", "name": ""}]
    p.info["blocked"].append(CAT)
    assert not ask(p, "throw", CAT, what="shoe")["ok"]
    for i in range(80):
        g = f"{i:022d}"
        p._let_in(g)
        p._set_name(g, f"G{i}")
        ask(p, "throw", g, what="party")
    assert len(p._throws) == P.THROW_ALL[0], "a limit for everybody together"
    assert len(lite(0)["throws"]) == 20
    prefs.save(p.lib, {"tv_jokes": False})
    assert not ask(p, "state")["tv"] and not ask(p, "throw", DAN, what="shoe")["ok"] and lite(0)["throws"] == [], "the switch for jokes"


def test_mystery():
    p, d = stage()
    d.plan = [10, 11, 12]
    s = ask(p, "state")
    g = p._guess
    name = next(t["title"] for t in LIB if t["id"] == g["tid"])
    assert g["tid"] == 10 and s["line"][0]["secret"] and s["line"][0]["title"] == "Mystery song"
    assert name not in repr(s["line"]) and "answer" not in s["guess"] and "tid" not in repr(s["guess"])
    assert len({x["title"] for x in s["guess"]["picks"]}) == 3 and name in {x["title"] for x in s["guess"]["picks"]}
    assert name not in repr(tv(p)["line"])
    d.next_mix = {"from": "One", "to": name, "in": 14.0, "end": 30.0}
    fresh(p)
    assert ask(p, "state")["mix"]["to"] == "Mystery song"
    wrong = (g["answer"] + 1) % 3
    assert ask(p, "guess", ANN, id=g["id"], pick=g["answer"])["ok"] and ask(p, "guess", BOB, id=g["id"], pick=wrong)["ok"]
    assert not ask(p, "guess", ANN, id=g["id"], pick=wrong)["ok"], "one guess each"
    assert not ask(p, "guess", CAT, id=g["id"], pick=7)["ok"] and not ask(p, "guess", CAT, id=1, pick=0)["ok"]
    assert ask(p, "state", BOB)["guess"]["guessed"] == 2
    d.next_mix["in"] = 9.0
    fresh(p)
    s = ask(p, "state")
    assert s["guess"]["end"] == "out" and s["guess"]["answer"] == s["guess"]["mine"] and s["line"][0]["title"] == name
    assert not ask(p, "guess", CAT, id=g["id"], pick=0)["ok"] and ask(p, "state", CAT)["guess"] is None
    assert s["me"] == {"n": 1, "name": "Ann", "points": 1, "mine": True} and ask(p, "state", BOB)["me"] is None
    g["at"] -= P.GUESS_SHOW + 1
    fresh(p)
    assert ask(p, "state")["guess"] is None, "songs that were in the line can't be secret"
    d.plan = [11, 12, 20]
    fresh(p)
    ask(p, "state")
    assert p._guess["tid"] == 20 and not p._guess["end"]
    ask(p, "guess", ANN, id=p._guess["id"], pick=0)
    assert ask(p, "request", BOB, id=20)["ok"]
    assert ask(p, "state")["guess"]["end"] == "void" and p.info["right"] == {ANN: 1}, "someone asked for it: nobody gets a point"
    p.host("end")
    assert ask(p, "state")["recap"]["right"] == 1


def test_shake():
    p, d = stage()
    d.parts = [[0, 60, "intro"], [60, 130, "build"], [130, 190, "drop"]]
    p._next_shake()
    assert p._shake is None, "no TV"
    tv(p)
    s = ask(p, "state")["shake"]
    assert abs(s["in"] - 30) < .1, s
    assert not ask(p, "shake", id=s["id"])["ok"], "too early"
    d.t = 124.0
    for g in (ANN, ANN, BOB):
        assert ask(p, "shake", g, id=s["id"])["ok"]
    out = p.guest("tv", {"guest": TV, "addr": "", "lite": 1})[1]["shake"]
    assert out["n"] == 2 and out["here"] == 4 and abs(out["at"] - 130) < .1 and not ask(p, "shake", id=5)["ok"]
    p._drop_at, d.t = (0.0, None), 141.0
    ask(p, "state")
    assert p._shake is None and p._shook, "over"
    p._drop_at, d.t = (0.0, None), 100.0
    ask(p, "state")
    assert p._shake is None, "not so soon again"
    p._shook, p._drop_at = 0.0, (0.0, None)
    assert ask(p, "state")["shake"]
    p._drop_at, d.mixes = (0.0, None), {"start": 125.0, "from": 125.0, "end": 140.0}
    assert ask(p, "state")["shake"] is None and p._shook == 0.0, "the host skipped: called off"


if __name__ == "__main__":
    P.threading = types.SimpleNamespace(**{**vars(threading), "Thread": lambda **k: types.SimpleNamespace(start=lambda: None)})
    for name, f in list(globals().items()):
        if name.startswith("test_"):
            with contextlib.redirect_stderr(sys.stdout):
                f()
            print("ok:", name[5:].replace("_", " "))
