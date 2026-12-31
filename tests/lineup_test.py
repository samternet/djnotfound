"""The line guests see (Party.lineup) with a fake DJ: order, names, places beyond the first 10. Run: python tests/lineup_test.py"""
import os
import re
import sqlite3
import sys
import threading
import time
from types import SimpleNamespace as N

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app.imports import ID0  # noqa: E402
from app.party import COLS, SCHEMA, Party  # noqa: E402

song = lambda i, **k: {"id": i, "title": f"T{i}", "artist": "A", **k}
ME, OTHER = "m" * 22, "o" * 22


def make(fixed=(), queue=(), late=(), ahead=(), reqs=(), now=None, unnamed=()):
    p = Party.__new__(Party)
    lock = threading.RLock()
    imports = N(coming=lambda: list(late), rows={})
    p.lib = N(ready=True, imports=imports, candidates=lambda: [], get_setting=lambda k: None)
    p.dj = N(lock=lock, queue=list(queue), nxt=N(track=fixed[-1]) if fixed else None, coming=lambda: list(fixed),
             _by_id=lambda: {i: song(i) for i in range(100)}, _ahead_view=lambda: list(ahead), desk=lambda *off: None, equaliser=lambda *off: None, mix=lambda: None, now_playing=lambda *off: dict(now) if now else None, running=True, closing=False, anchor=lambda sid: (12.5, 1, "x", 0))
    p._recap, p.kept = None, {}
    p._guess, p._shake, p._told, p._tv_seen, p._tv_live, p._shook, p._drop_at = None, None, set(), {}, {}, 0.0, (0.0, None)
    p.lib.set_setting = p.kept.__setitem__
    p._seen, p._vote, p._born = {}, None, 0.0
    p.dj.cur, p.dj.mode = None, "flow"
    p.dj.can_skip = lambda now: p.dj.free
    p.dj.skip = lambda: p.dj.skips.append(1) or {"ok": True}
    p.dj.free, p.dj.skips = True, []
    p.info, p._line, p._drops = {"paused": False, "blocked": [], "unnamed": list(unnamed), "in": [], "names": {ME: "Me", OTHER: "Zed"}, "asks": {}}, (0.0, []), set()
    p.rows = {n: {**dict.fromkeys(COLS), "id": n, "pos": n, "title": f"T{r['tid']}", "artist": "A", "state": "waiting", "guest": OTHER, **r}
              for n, r in enumerate(reqs, 1)}
    return p


tids = lambda p: [x["tid"] for x in p.lineup()]
# the DJ's own next song comes first, then requests by place (one still loading), the host's songs, a playlist, the DJ's plan
p = make([song(50)], [1, 2, 7], [song(ID0 + 5)], [song(60), song(61)], [{"tid": 1}, {"tid": ID0 + 1, "video_id": "x"}, {"tid": 2}])
assert tids(p) == [50, 1, ID0 + 1, 2, 7, ID0 + 5, 60, 61], tids(p)
assert [x["step"] for x in p.lineup()][:4] == ["next", "ready", "getting", "ready"]
# the next song is locked: it stays first when an earlier request gets ready
assert tids(make([song(2)], [1, 2], reqs=[{"tid": 1}, {"tid": 2}])) == [2, 1]
# a guest whose song is number 14 still sees it, with its number
p = make([], range(1, 21), reqs=[{"tid": 14, "guest": ME, "name": "Me", "pub": 1}])
v = p._guest_view(ME)
assert [x["n"] for x in v["line"]] == [*range(1, 11), 14] and v["more"] == 9 and v["line"][-1]["mine"] and v["left"] == 1
assert [x["n"] for x in p._guest_view(OTHER)["line"]] == [*range(1, 11)]
# names: playing now, hidden by the host, given before guests were told
on = {"tid": 9, "state": "played", "played_at": time.time(), "name": "Zed", "pub": 1}
now = {"id": 9, "title": "T9", "artist": "A", "at": 1.5}
assert {**make(now=now, reqs=[on])._guest_view(ME)["now"], "job": 0} == {"title": "T9", "artist": "A", "by": "Zed", "job": 0, "mine": False, "fires": 0, "fired": False}
assert make(now=now, reqs=[on], unnamed=[OTHER])._guest_view(ME)["now"]["by"] == ""
assert make(now=now, reqs=[{**on, "pub": None}])._guest_view(ME)["now"]["by"] == ""
assert "by" not in make(now=now)._guest_view(ME)["now"]
# the vote to skip: guests g0..g4 are here
def party(n):
    p = make(now=now)
    p.info["in"] = [f"{i}" * 22 for i in range(n)]
    p.info["names"] = {g: g[0] for g in p.info["in"]}
    for g in p.info["in"]:
        p._seen[g] = time.time()
    return p, p.info["in"], lambda g: p._guest_view(g)["vote"]


p, g, v = party(1)
assert v(g[0])["can"] and p._skip(g[0], "9@1.5")["ok"] and p.dj.skips == [1] and v(g[0])["result"] == "skipped"  # 1 of 1
p, g, v = party(2)
p._skip(g[0], "9@1.5"), p._skip(g[0], "9@1.5")  # twice by the same guest is one vote
assert not p.dj.skips and v(g[1])["yes"] == 1 and v(g[0])["mine"] and not v(g[1])["mine"] and v(g[1])["left"] == 40
assert p._skip(g[1], "9@1.5")["ok"] and p.dj.skips == [1]
p, g, v = party(5)
p._skip(g[0], "9@1.5"), p._skip(g[1], "9@1.5")
assert (v(g[4])["yes"], v(g[4])["joined"], v(g[4])["need"]) == (2, 5, 3) and not p.dj.skips
p._vote["until"] = time.time() - 1  # 40 seconds later
assert v(g[4])["result"] == "kept" and not p._skip(g[2], "9@1.5")["ok"] and not p._skip(g[3], "9@1.5")["ok"] and not p.dj.skips
p.dj.now_playing = lambda: {**now, "id": 10}  # the next song can be voted on, a late press for the old one does nothing
assert not p._skip(g[2], "9@1.5")["ok"] and v(g[2])["can"] and p._skip(g[2], "10@1.5")["ok"] and v(g[2])["yes"] == 1
p._skip(g[3], "10@1.5"), p._skip(g[4], "10@1.5")
assert p.dj.skips == [1] and v(g[0])["result"] == "skipped"
p, g, v = party(5)  # guests who left don't count, blocked ones neither
p._seen[g[4]] = p._seen[g[3]] = time.time() - 200
p.info["blocked"] = [g[2]]
assert v(g[0])["joined"] == 2 and not p._skip(g[2], "9@1.5")["ok"] and v(g[2])["joined"] == 2
p, g, v = party(1)
p.dj.free = False  # the next mix has begun
assert not p._skip(g[0], "9@1.5")["ok"] and not v(g[0])["can"] and not p.dj.skips
p.dj.free, p._born = True, time.time()  # right after a restart, before the other pages have asked again
assert not p._skip(g[0], "9@1.5")["ok"] and not p.dj.skips
for bad in (None, 5, "x", "9", "9@1.50"):
    assert not p._skip(g[0], bad)["ok"]

# fires and the DJ of the night
A, B, C, D = ("a" * 22, "b" * 22, "c" * 22, "d" * 22)
req = lambda tid, g, **k: {"tid": tid, "guest": g, "state": "played", "played_at": time.time(), "name": g[0], "pub": 1, **k}
def night(*reqs, **k):
    p = make(now=now, reqs=reqs, **k)
    p.info.update({"in": [A, B, C, D], "names": {g: g[0].upper() for g in (A, B, C, D)}})
    p._set = lambda r, **kw: r.update(kw)
    return p


top = lambda p, g=D: [(x["n"], x["name"], x["points"]) for x in p._guest_view(g)["top"]]
p = night(req(9, A), req(8, B, fires=f"{C} {D}"), req(7, C))
assert top(p) == [(1, "B", 2)] and p._guest_view(A)["me"] is None and p._guest_view(B)["me"]["mine"]
assert not p._fire(A, "9@1.5")["ok"] and p._guest_view(A)["now"]["mine"]  # not for your own song
assert p._fire(B, "9@1.5")["ok"] and p._fire(B, "9@1.5")["ok"] and p._guest_view(B)["now"]["fired"]  # twice is one
assert {**p._guest_view(C)["now"], "job": 0} == {"title": "T9", "artist": "A", "by": "a", "job": 0, "mine": False, "fires": 1, "fired": False}
assert p._fire(C, "9@1.5")["ok"] and top(p) == [(1, "A", 2), (1, "B", 2)] and p._fire(D, "9@1.5")["ok"] and top(p) == [(1, "A", 3), (2, "B", 2)]
for bad in (None, 5, "x", "8@1.5", "9@2.5"):
    assert not p._fire(D, bad)["ok"]
assert not any(g in str(p._guest_view(D)) for g in (A, B, C, D))  # no guest's id leaks: it is their cookie
p.info["unnamed"] = [A]
assert top(p) == [(1, "", 3), (2, "B", 2)]
p.info["blocked"] = [A]
assert top(p) == [(1, "B", 2)] and not p._fire(A, "9@1.5")["ok"]
p = night(req(9, A, fires=" ".join((B, C, D, ME))), req(8, B, fires=C))  # voted off costs 3, on its next song too
for g in (A, B, C, D):
    p._seen[g] = time.time()
for g in (B, C, D):
    p._skip(g, "9@1.5")
assert p.dj.skips == [1] and p.rows[1]["off"] and top(p) == [(1, "A", 1), (1, "B", 1)]
p = night(req(9, A, off=1, fires=B), req(8, A, fires=B))
assert top(p) == [] and p._guest_view(A)["me"] is None
p = night({**req(9, A), "state": "waiting"})  # the DJ plays the song by itself while it also waits as a request
assert not p._fire(B, "9@1.5")["ok"] and "fires" not in p._guest_view(B)["now"]
assert not night()._fire(B, "9@1.5")["ok"] and night()._guest_view(B)["top"] == []  # the DJ's own pick
p = night(*(req(9 - i, g, fires=" ".join("z" * 22 for _ in range(9 - i))) for i, g in enumerate((A, B, C, D))))
assert len(top(p)) == 3 and p._guest_view(D)["me"]["n"] == 4

# the recap: every guest's own numbers outlive the party, nothing else does
p = night(req(9, A, fires=f"{B} {C}"), req(8, A, fires=B, off=1), req(7, B), {**req(6, C), "state": "waiting"}, req(5, D, fires=" ".join((A, B, C))), unnamed=[D])
p._forget, p._remove = p.rows.clear, lambda r: None
p.info["blocked"] = [C]
p.end()
card = lambda g: p.guest("state", {"guest": g})[1].get("recap")
assert p.info is None and {"name": "A", "songs": 2, "fires": 3, "given": 1, "n": None, "best": "T9", "at": p._recap["at"]}.items() <= card(A).items()
assert (card(B)["songs"], card(B)["given"], card(B)["best"]) == (1, 3, None) and (card(D)["n"], card(D)["name"]) == (1, "")
assert card(C) is None and card(ME) is None and card(5) is None and "recap" not in p.guest("search", {"guest": A})[1]
assert not any(g in str(p.kept) for g in (A, B, C, D))  # the kept data opens nobody's page

# a party that was on before an update: every older form of its saved data gets a fresh code, and its requests stay
for old in ({}, {"code": "Ab3dE-xyz"}, {"code": "123456", "in": [ME]}, {"code": "Ab3dE-xyz", "unnamed": [OTHER]}):
    kept = {"party": {"salt": "s", "started": time.time(), "paused": False, "blocked": [], **old}}
    db = sqlite3.connect(":memory:", check_same_thread=False)
    db.row_factory = sqlite3.Row
    db.executescript(SCHEMA)
    db.executescript("ALTER TABLE requests ADD COLUMN addr TEXT; ALTER TABLE requests ADD COLUMN pub INTEGER")
    db.executemany("INSERT INTO requests(pos,guest,tid,title,made,state,at,name,pub) VALUES(?,?,5,'T5',1,'waiting',1,?,?)",
                   [(1, OTHER, "Zed", 1), (2, "q" * 22, "Private", None)])
    lib = N(lock=threading.RLock(), db=db, ready=False, imports=N(coming=list, rows={}), get_setting=kept.get, set_setting=kept.__setitem__)
    p = Party(N(lib=lib, lock=threading.RLock(), queue=[], closing=False, nxt=None, cur=None, mode="flow", fit_scores=lambda: (None, {}), coming=list, _ahead_view=list, desk=lambda *off: None, equaliser=lambda *off: None, mix=lambda: None, now_playing=lambda *off: None, on_deck=lambda t: False))
    code = p.view()["code"]
    assert len(p.info["key"]) == 16 and kept["party"]["key"] == p.info["key"]
    assert re.fullmatch("[0-9]{6}", code) and kept["party"]["code"] == code, old
    assert bool(p.guest("state", {"guest": ME})[1].get("locked")) == ("in" not in old) and p.guest("enter", {"guest": ME, "code": code})[1]["ok"]
    assert p.guest("request", {"guest": ME, "id": 5})[1].get("noname") and p.guest("name", {"guest": ME, "name": "Mo"})[1]["ok"]
    assert "Private" not in str(p.guest("state", {"guest": ME})) and p.guest("state", {"guest": ME})[1]["line"][0]["title"] == "T5"
    p.guest("enter", {"guest": OTHER, "code": code})
    assert p.guest("state", {"guest": OTHER})[1]["name"] == "Zed"  # who gave a public name before keeps it
# TV screens: nothing before the host allows them, by number; they only look
T1, T2, T3, T4 = ("1" * 22, "2" * 22, "3" * 22, "4" * 22)
def screens(**k):
    p = night(req(9, A, fires=f"{B} {C}"), {"tid": 8, "guest": B, "name": "b", "pub": 1}, **k)
    p.info.update(salt="s", key="K" * 16, code="123456")
    p._screens, p._tv_seen, p._tv_off, p._tv_qr = {}, {}, {}, {}
    p._tv_live = {}
    return p


tv = lambda p, t, addr="1.1.1.1", **b: p.guest("tv", {"guest": t, "addr": addr, **b})[1]
p = screens()
r = tv(p, T1, fresh=1)
assert set(r) == {"ok", "n"} and not r["ok"] and 10 <= r["n"] <= 99 and tv(p, T1)["n"] == r["n"]
other = tv(p, T2)["n"]
assert other != r["n"] and tv(p, T3)["n"] and len(p._tvs()["ask"]) == 2 and p._tvs()["more"]  # two from one address show
assert tv(p, T4, "2.2.2.2")["n"]
ask = {x["n"]: x["id"] for x in p._tvs()["ask"]}
assert len(ask) == 3 and p.host("tv_ok", ask[r["n"]])["ok"] and not p.host("tv_ok", ask[r["n"]])["ok"] and p.kept["party"]["tvs"][T1]
v = tv(p, T1)
assert v["ok"] and {"title": "T9", "artist": "A", "by": "a", "fires": 2}.items() <= v["now"].items() and v["line"][0] == {"title": "T8", "by": "b"}
assert v["top"] == [{"n": 1, "name": "A", "points": 2}] and v["qr"]["size"] > 20
assert "123456" not in str(v) and "K" * 16 not in str(v) and not any(g in str(v) for g in (A, B, C)) and T1 not in p._seen
for op in ("state", "vote", "fire", "request", "search"):  # an allowed TV is still no guest
    assert p.guest(op, {"guest": T1, "song": "9@1.5"})[1].get("locked"), op
assert p._tvs()["on"] == [{"id": ask[r["n"]], "n": r["n"], "here": True, "plays": False}]
# the stream: only for allowed ones, at most 3 at a time, and it ends when the host removes the TV
assert p.tv_open(T2) is None and p.tv_open(A) is None and p.tv_open(None) is None and p.tv_open([]) is None
ks = [p.tv_open(T1) for _ in range(4)]
assert [p.tv_hears(T1, k) for k in ks] == [False, True, True, True] and not p.tv_hears(T2, ks[1]) and p._tvs()["on"][0]["plays"]
for k in ks[:3]:
    p.tv_close(T1, k)
assert p.tv_hears(T1, ks[3]) and v["anchor"] is None and tv(p, T1, sid="abc1")["anchor"] == 12.5 and tv(p, T1, sid="../x", off="1")["anchor"] is None
assert p.host("tv_no", ask[other])["ok"] and tv(p, T2).get("off") and tv(p, T2, fresh=1)["n"]  # only a reload asks again
assert p.host("tv_off", ask[r["n"]])["ok"] and tv(p, T1).get("off") and not p._tvs()["on"] and not p.tv_hears(T1, ks[3]) and p.tv_open(T1) is None
p = screens()
for i in range(3):
    tv(p, f"{i}" * 22, fresh=1), p.host("tv_no", p._tvs()["ask"][0]["id"])
assert tv(p, T4, fresh=1)["n"] and not p._tvs()["ask"] and p._tvs()["more"]  # declined 3 times: that address no longer shows
assert tv(p, T3, "3.3.3.3", fresh=1)["n"] and len(p._tvs()["ask"]) == 1
p = screens()
assert [bool(tv(p, f"{i:022}", "5.5.5.5").get("n")) for i in range(11)] == [True] * 10 + [False]  # 10 wait from one address
p = screens()
ns = [tv(p, f"{i}" * 22, f"4.4.4.{i}")["n"] for i in range(7)]
assert len(p._tvs()["ask"]) == 5 and p._tvs()["more"] and ns[5] >= 1000 and p.host("tv_n", ns[5])["ok"]  # 5 show; the host types any other's number
for x in p._screens.values():
    x["at"] -= 30  # closed pages make room
assert tv(p, T1)["n"] and len(p._tvs()["ask"]) == 1
p._screens[T1]["since"] -= 1801
assert tv(p, T1).get("off") and not p._tvs()["ask"]
p.info["tvs"] = {f"{i}" * 22: {"id": i, "n": 10 + i} for i in range(5, 10)}
tv(p, T1, fresh=1)
assert not p.host("tv_ok", p._tvs()["ask"][0]["id"])["ok"]  # 5 allowed at most
p.info = None
assert tv(p, T1).get("closed")
print("ALL OK")
