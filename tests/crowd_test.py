"""Checks the limits of the party page: joining, codes, votes of new guests, a new code, and TVs that ask. Made-up guests only.
Run it where the DJ's packages are, for example:  python -m tests.crowd_test"""
import contextlib
import secrets
import types

from tests.jokes_test import ANN, BOB, CAT, DAN, party, song
from app import party as P


def new():
    return secrets.token_urlsafe(16)


def ask(p, op, who, addr="home", **kw):
    return p.guest(op, {"guest": who, "addr": addr, **kw})[1]


@contextlib.contextmanager
def later(s):
    """The party's clock, s seconds ahead."""
    real = P.time
    P.time = types.SimpleNamespace(time=lambda: real.time() + s, localtime=real.localtime, mktime=real.mktime)
    try:
        yield
    finally:
        P.time = real


def join(p, n, addr, **kw):
    """n new guests with a name; those who got in."""
    got = [g for g in (new() for _ in range(n)) if ask(p, "enter", g, addr, **(kw or {"code": p.info["code"]}))["ok"]]
    for g in got:
        assert ask(p, "name", g, addr, name="N" + g[:9])["ok"]
    return got


def test_new_guests_votes():
    p = party()
    p._born = 0
    p.dj.can_skip, p.dj.skip = lambda now: True, lambda: {"ok": True}
    for g in (ANN, BOB, CAT, DAN):
        ask(p, "state", g)
    crowd = join(p, 6, "phone")
    v = ask(p, "state", crowd[0])["vote"]
    assert v["joined"] == 4 and v["new"] and not v["can"], v
    now = v["song"]
    assert all(not ask(p, "vote", g, song=now)["ok"] for g in crowd), "new guests can't vote yet"
    assert "new" not in ask(p, "state", ANN)["vote"] and ask(p, "vote", ANN, song=now)["ok"]
    v = ask(p, "state", BOB)["vote"]
    assert v["yes"] == 1 and v["need"] == 3 and v["result"] is None
    song(p, 7, ANN, tid=7)
    p.rows[7]["state"] = "waiting"
    assert "just joined" in ask(p, "hype", crowd[0], id=7)["reason"]
    with later(P.NEW_S + 1):
        for g in crowd:
            assert ask(p, "state", g)["vote"].get("new") is None
        assert ask(p, "state", BOB)["vote"]["joined"] == 7, "the 6 new ones and Bob"
    del p.info["since"]
    assert ask(p, "state", crowd[0])["ok"], "a party from before this version goes on"


def test_join_limits():
    p = party()
    assert len(join(p, 30, "phone")) == 20 and len(join(p, 20, "wifi")) == 20, "20 a minute from one address, others still get in"
    assert ask(p, "enter", ANN, "phone", code="1")["ok"], "who is in stays in"
    with later(61):
        assert len(join(p, 5, "phone", key=p.info["key"])) == 5
    p.info["in"] = [ANN, "idle", *(new() for _ in range(P.IN_MAX - 2))]
    p.info["names"] = dict.fromkeys((g for g in p.info["in"] if g != "idle"), "x")
    with later(700):
        assert ask(p, "enter", g := new(), code=p.info["code"])["ok"] and "idle" not in p.info["in"], "who never gave a name makes room"
        p.info["names"][g] = "x"
        assert "full" in ask(p, "enter", new(), code=p.info["code"])["reason"] and p.info["in"][0] == ANN, "nobody else is thrown out"


def test_wrong_codes():
    p = party()
    code = p.info["code"]
    wrong = f"{(int(code) + 7) % 10**6:06d}"
    join(p, 1, "wifi")

    def guess(addr, n):
        return sum("not the code" in ask(p, "enter", new(), addr, code=wrong)["reason"] for _ in range(n))
    assert guess("bad", 45) == 40 and "Too many" in ask(p, "enter", new(), "bad", code=code)["reason"]
    assert ask(p, "enter", new(), "bad", key=p.info["key"])["ok"], "the QR code still works there"
    assert sum(guess(f"bad{i}", 40) for i in range(30)) == 1000 - 40, "1,000 in all"
    assert "Too many" in ask(p, "enter", new(), "far", code=code)["reason"]
    assert ask(p, "enter", new(), "wifi", code=code)["ok"], "not where guests already came in"


def test_new_code():
    p = party()
    old = p.info["code"], p.info["key"]
    song(p, 1, BOB)
    p.host("block", 1)
    assert p.host("new_code")["ok"] and old[1] != p.info["key"]
    assert ask(p, "state", ANN)["ok"] and ask(p, "state", BOB).get("locked")
    assert not ask(p, "enter", new(), key=old[1])["ok"]
    assert ask(p, "enter", BOB, key=p.info["key"])["ok"] and ask(p, "state", BOB)["blocked"], "blocked for the whole party"


def test_tv_numbers():
    p = party()
    tvs = [ask(p, "tv", new(), f"bad{i // 10}", fresh=1) for i in range(60)]
    assert all("n" in t for t in tvs) and "full" in ask(p, "tv", new(), "bad0", fresh=1)
    mine = ask(p, "tv", tv := new(), "home", fresh=1)
    v = p._tvs()
    assert len(v["ask"]) == 5 and v["more"] and mine["n"] > 999 and mine["n"] not in [a["n"] for a in v["ask"]], v
    assert not p.host("tv_n", 5)["ok"] and p.host("tv_n", mine["n"])["ok"] and ask(p, "tv", tv, lite=1)["ok"]
    p = party()
    for _ in range(3):
        ask(p, "tv", new(), "home", fresh=1)
        p.host("tv_no", p._tvs()["ask"][0]["id"])
    mine = ask(p, "tv", new(), "home", fresh=1)
    v = p._tvs()
    assert not v["ask"] and v["more"] and p.host("tv_n", mine["n"])["ok"], "after 3 declined ones the number still works"


if __name__ == "__main__":
    for name, f in list(globals().items()):
        if name.startswith("test_"):
            f()
            print("ok ", name)
    print("ALL OK")
