"""Party requests from end to end: the real DJ and request page as two processes, a fake YouTube downloader.
Run: python tests/party_test.py    Needs ffmpeg, httpx, segno."""
import json
import os
import re
import subprocess
import sys
import threading
import time
from http.server import ThreadingHTTPServer

import httpx

import imports_test as T  # its folders, songs and fake downloader

HERE = os.path.dirname(os.path.abspath(__file__))
TOP = os.path.dirname(HERE)
P0 = 11000 + os.getpid() % 2000
DJ, GP, WEB = P0, P0 + 2000, P0 + 4000
HOST, PUB, INNER = f"http://127.0.0.1:{DJ}", f"http://127.0.0.1:{WEB}", "127.0.0.2"
env = {**os.environ, "PORT": str(DJ), "PARTY_HOST": INNER, "PARTY_PORT": str(GP), "PARTY_URL": PUB, "DJ_PASSWORD": "just for this test"}
STEMS_WAIT = "import app.imports as I; import app.party as P; P.NEW_S=0; I.STEMS_WAIT_S=4; I.OFF_DECK_S=2; import app.server as s; s.main()"
n_ok = 0
DJPAGE = httpx.Client()  # signed in to the DJ page (start_dj)


def ok(c, what):
    global n_ok
    if not c:
        raise SystemExit(f"FAIL {what}")
    n_ok += 1
    print("ok  ", what)


def start_dj():
    p = subprocess.Popen([sys.executable, "-c", STEMS_WAIT], cwd=TOP, env=env, stdout=log, stderr=log)
    T.wait(lambda: up(HOST + "/api/health"), "DJ up", 30)
    assert DJPAGE.post(HOST + "/login", data={"password": "just for this test"}).status_code == 303
    return p


def up(u):
    try:
        return DJPAGE.get(u).status_code == 200
    except httpx.HTTPError:
        return False


def scan(**headers):
    """What a phone reads from the QR code on the DJ page."""
    import cv2
    import numpy as np
    svg = DJPAGE.get(HOST + view()["qr"], headers=headers).text
    n = int(re.search(r'width="(\d+)"', svg).group(1)) // 8
    img, x, y = np.full((n, n), 255, np.uint8), 0, 0.0
    for op, a, b in re.findall(r"([Mmh])(-?[\d.]+)(?: (-?[\d.]+))?", re.search(r'class="qrline"[^>]* d="([^"]+)"', svg).group(1)):
        if op == "h":  # a run of black squares
            img[int(y), x:x + int(a)] = 0
        x = int(a) if op == "M" else x + int(a)
        y = float(b) if op == "M" else y + float(b or 0)
    return cv2.QRCodeDetector().detectAndDecode(cv2.resize(img, None, fx=8, fy=8, interpolation=cv2.INTER_NEAREST))[0]


seen = 0


def guest(addr=None, code=True, name=None):
    """A new phone: its own cookie and, unless given, its own address. It gives the party's code, if there is a party, and a name."""
    global seen
    seen += 1
    c = httpx.Client(base_url=PUB, headers={"cf-connecting-ip": addr or f"10.0.{seen // 250}.{seen % 250 + 1}"})
    assert c.get("/").status_code == 200 and c.cookies.get("guest")
    if code and (right := view().get("code")):
        assert call(c, "enter", code=right)["ok"]
        assert call(c, "name", name=name or f"G{seen}")["ok"]
    return c


def call(c, op, **b):
    for _ in range(30):
        r = c.post("/api/" + op, json=b)
        if r.status_code != 429:
            return {k: v for k, v in r.json().items() if k != "hue"}  # the host's colour comes with every state
        time.sleep(1)
    raise SystemExit("still limited")


def host(op, id=0):
    return DJPAGE.post(HOST + "/api/party", json={"op": op, "id": id}).json()


def view():
    return DJPAGE.get(HOST + "/api/party").json()


def queue():
    return [q["id"] for q in DJPAGE.get(HOST + "/api/queue").json()["queue"]]


def order():
    return [r["title"] for r in view()["requests"]]


def attack(g):
    """Everything a stranger could try, from the page and from inside its container."""
    danger = ["/api/skip", "/api/reshuffle", "/api/settings", "/api/rescan", "/api/queue", "/api/imports", "/api/party",
              "/api/track/1/delete", "/api/track/1/genre", "/api/state", "/api/tracks", "/stream.mp3", "/api/party/qr.svg", "/guest/state", "/guest/enter"]
    for d in danger:
        for m in ("GET", "POST"):
            r = g.request(m, d, json={"op": "clear"} if m == "POST" else None)
            assert (r.status_code == 405 and m == "GET" and d.count("/") == 2) or r.status_code == 404 \
                or (d == "/api/state" and m == "POST"), (m, d, r.status_code)
            for port in (DJ, GP):  # the DJ's address on the shared network, both ports
                if not d.startswith("/guest"):
                    assert httpx.request(m, f"http://{INNER}:{port}{d}", json={} if m == "POST" else None).status_code == 404, (d, port)
    ok(True, "the page and its network reach no DJ control")
    for path in ("/api/../../api/skip", "/api/%2e%2e%2fskip", "/api/hello", "/..%2fserver.py", "/server.py", "/static/app.js"):
        assert g.post(path, json={}).status_code in (404, 405), path
        assert g.get(path).status_code in (404, 405), path
    ok(True, "path tricks")
    for bad in ({"id": -1}, {"id": 2**70}, {"id": True}, {"id": "1"}, {"id": None}, {"id": [1]}, {"id": 1_000_000_000}, {},
                {"url": "https://evil.com/watch?v=dQw4w9WgXcQ"}, {"url": "file:///etc/passwd"}, {"url": 5},
                {"url": "https://www.youtube.com/playlist?list=PL" + "x" * 32}, {"url": "\ud800"}, {"id": 10**400}):
        fresh = guest()
        r = fresh.post("/api/request", content=json.dumps(bad), headers={"content-type": "application/json"})
        assert r.status_code in (200, 400, 429) and not r.json()["ok"], (bad, r.status_code, r.text)
    ok(True, "bad songs and links are refused")
    J = {"content-type": "application/json"}
    assert g.post("/api/state", content="[" * 2000, headers=J).status_code == 400
    assert g.post("/api/state", content="x" * 5000, headers=J).status_code == 413
    assert g.post("/api/state", content="{}", headers={"content-type": "text/plain"}).status_code == 415
    assert httpx.post(PUB + "/api/state", json={}).status_code == 403
    assert httpx.post(PUB + "/api/state", json={}, cookies={"guest": "<script>"}).status_code == 403
    ok(True, "bad bodies, no cookie, bad cookie")
    h = g.get("/").headers
    ok("default-src 'none'" in h["content-security-policy"] and h["x-frame-options"] == "DENY" and "server" not in h, "security headers")
    f = guest()
    rs = [f.post("/api/state", json={}).status_code for _ in range(110)]
    ok(rs[0] == 200 and rs[-1] == 429, "flooding is stopped")
    ok(g.post("/api/state", json={}).status_code == 200, "other guests are not affected by it")


def main():
    global log
    log = open(T.ROOT + "/dj.log", "w+")
    T.song(T.ROOT + "/src.opus", 126)
    bpm = dict(zip("Alpha Bravo Charlie Delta Echo Foxtrot Golf Hotel India Juliet".split(), range(120, 130)))
    ts = [threading.Thread(target=T.song, args=(f"{T.ROOT}/music/{k} - Artist {k}.opus", b)) for k, b in bpm.items()]
    [t.start() for t in ts]
    [t.join() for t in ts]
    threading.Thread(target=ThreadingHTTPServer(("127.0.0.1", T.PORT), T.Fake).serve_forever, daemon=True).start()
    procs = [start_dj()]
    web = subprocess.Popen([sys.executable, "requests/server.py"], cwd=TOP, stdout=log, stderr=log,
                           env={**os.environ, "PORT": str(WEB), "DJ_URL": f"http://{INNER}:{GP}"})
    try:
        T.wait(lambda: up(PUB + "/healthz"), "request page up", 20)
        tr = lambda: DJPAGE.get(HOST + "/api/tracks?limit=60")
        T.wait(lambda: tr().status_code == 200 and len(tr().json()) == 10, "library analysed", 150)
        ids = {}
        for t in tr().json():
            ids[next(k for k in bpm if k in f"{t['title']} {t['artist']}")] = t["id"]

        ok(not view()["on"], "no party at first")
        g0 = guest()
        ok(call(g0, "state").get("closed") and call(g0, "request", id=ids["Alpha"]).get("closed") and call(g0, "search", q="alpha").get("closed"), "closed without a party")
        host("start")
        code = view()["code"]
        for op, b in (("state", {}), ("search", {"q": "alpha"}), ("request", {"id": ids["Alpha"]}), ("cancel", {"id": 1})):
            r = call(g0, op, **b)
            assert r.get("locked") and set(r) == {"ok", "locked", "reason"}, (op, r)
        ok(view()["requests"] == [] and code not in str(r), "without the code: no queue, no search, no requests")
        for bad in ("", "12345", "1234567", "abcdef", "\u0661" * 6, code + "x", [code], None, True):
            assert not call(g0, "enter", code=bad)["ok"], bad
        assert not call(g0, "enter", code=f"{(int(code) + 1) % 10**6:06d}")["ok"]
        ok(call(g0, "state").get("locked"), "wrong codes don't open it")
        ok(call(g0, "enter", code=f" {code[:3]} {code[3:]}")["ok"] and all(set(x) == {"ok", "noname", "reason"} for x in (call(g0, "state"), call(g0, "search", q="alpha"), call(g0, "vote", song="1"), call(g0, "fire", song="1"), call(g0, "cancel", id=1))), "the code asks for a name before it shows anything")
        r = call(g0, "request", id=ids["Alpha"], name="Forged", pub=1)
        ok(r.get("noname") and not view()["requests"] and not call(g0, "rename", name="x")["ok"], "no song without a name")
        for bad in ("", "   ", "\n\t", "\u200b\u202e", None, [1]):
            assert not call(g0, "name", name=bad)["ok"], bad
        ok(call(g0, "request", id=ids["Alpha"]).get("noname"), "blanks are no name")
        ok(call(g0, "name", name="Gia")["ok"] and call(g0, "state")["name"] == "Gia" and not call(g0, "name", name="Other")["ok"]
           and call(g0, "state")["name"] == "Gia", "a name is fixed once set")
        # the QR code opens the page without the 6 digits
        link, src = scan(), view()["qr"]
        key = link.partition("/#k=")[2]
        ok(view()["url"] == PUB and link.startswith(PUB + "/#k=") and len(key) == 16 and key not in DJPAGE.get(HOST + "/api/state").text, "QR code")
        tail = "/#k=" + key
        ok(scan(host="192.168.1.5:9150") == "http://192.168.1.5:9160" + tail, "opened at home, the QR code opens the home address")
        for h in ("localhost:9150", "evil.com", "8.8.8.8:9150", "192.168.1.5.evil.com", "192.168.1.5@evil.com", "192.168.1.999", "127.0.0.1", "172.32.0.1", "169.254.1.1"):
            assert scan(host=h) == PUB + tail, h
        ok(scan(**{"host": "192.168.1.5:9150", "cf-ray": "x"}) == PUB + tail, "any other address, or through Cloudflare: the public one")
        s1 = guest(code=False)
        ok(call(s1, "state").get("locked") and key not in s1.get("/").text + str(call(s1, "state")), "the plain address asks for the code")
        for bad in ("", "x" * 16, key[:-1], key + "x", key.swapcase(), "\u00e9", 5):
            assert not call(s1, "enter", key=bad)["ok"], bad
        ok(call(s1, "state").get("locked") and call(s1, "enter", key=key) == {"ok": True} and call(s1, "state").get("noname") and call(s1, "name", name="Sia")["ok"] and call(s1, "state")["ok"], "the QR code's link opens it, after a name")
        a, b, c = guest(name=" Ann\n<b> "), guest(name="Bob"), guest(name="Cy")
        ok(call(a, "state")["left"] == 2, "a guest can add 2")
        hit = call(a, "search", q="art bra")["tracks"]
        ok([t["id"] for t in hit] == [ids["Bravo"]] and set(hit[0]) == {"id", "title", "artist", "duration"}, "search")
        r = call(a, "search")
        ok(r["total"] == 10 and [t["id"] for t in r["tracks"]] == [t["id"] for t in DJPAGE.get(HOST + "/api/tracks?limit=60").json()]
           and sum(g["count"] for g in r["genres"]) == 10 and "/" not in json.dumps(r), "the whole library in the DJ page's order, no file names")
        g = r["genres"][0]
        ok(call(a, "search", genre=g["key"])["total"] == g["count"] and call(a, "search", genre="nope")["total"] == 0, "by genre")
        ok(len(call(a, "search", start=8)["tracks"]) == 2 and not call(a, "search", start=2**70)["tracks"]
           and len(call(a, "search", start=-5)["tracks"]) == 10 and call(a, "search", start="x")["ok"], "in pages")
        attack(guest())
        ok(view()["requests"] == [], "nothing got in")

        # first come, first served; the host's own songs wait
        DJPAGE.post(HOST + "/api/queue", json={"op": "add", "id": ids["Juliet"]})
        assert call(a, "request", id=ids["Alpha"], name="Forged", pub=1)["n"] == 1
        assert call(b, "request", url="https://youtu.be/bbbbbbbbbb2?list=PL" + "x" * 32)["n"] == 2
        assert call(c, "request", url=f"https://youtu.be/{T.SLOW}")["n"] == 3
        assert call(a, "request", id=ids["Charlie"])["n"] == 4
        ok(queue() == [ids["Alpha"], ids["Charlie"], ids["Juliet"]], "requests before the host's queue, late song not waited for")
        T.wait(lambda: len(queue()) == 4, "YouTube song ready", 60)
        q = queue()
        ok(q[0] == ids["Alpha"] and q[1] >= 10**9 and q[2:] == [ids["Charlie"], ids["Juliet"]], "it takes its earlier place")
        v = view()["requests"]
        ok([r["name"] for r in v] == ["Ann <b>", "Bob", "Cy", "Ann <b>"] and v[2]["step"] == "getting", "names and steps for the host")
        s = call(b, "state")
        ok([x.get("mine", False) for x in s["line"]] == [False, True, False, False, False] and "Juliet" in str(s["line"][4])
           and "by" not in s["line"][4] and [x["n"] for x in s["line"]] == [1, 2, 3, 4, 5], "the whole line, the host's song too")
        ok([x.get("by") for x in s["line"]] == ["Ann <b>", "Bob", "Cy", "Ann <b>", None], "names are shown")
        ok(not {"guest", "addr", "tid", "req"} & {k for x in s["line"] for k in x} and [("id" in x) for x in s["line"]] == [False, True, False, False, False],
           "nothing else about other guests")
        host("unname", view()["requests"][0]["id"])
        ok("Ann" not in json.dumps(call(b, "state")) and view()["requests"][0]["name"] == "Ann <b>", "the host hides a name")
        # a name change goes through the host
        assert call(a, "rename", name="Anna")["ok"] and call(a, "state")["asked"] == "Anna" and call(a, "state")["name"] == "Ann <b>"
        q = view()["asks"]
        ok(len(q) == 1 and (q[0]["old"], q[0]["new"]) == ("Ann <b>", "Anna") and "Anna" not in json.dumps(call(b, "state")), "the host is asked, others see nothing")
        assert host("name_no", q[0]["id"])["ok"] and not host("name_ok", q[0]["id"])["ok"]
        ok(call(a, "state")["name"] == "Ann <b>" and call(a, "state")["asked"] is None and not view()["asks"], "declined: the name stays")
        assert call(a, "rename", name="Annie")["ok"] and host("name_ok", view()["asks"][0]["id"])["ok"]
        ok([x.get("by") for x in call(b, "state")["line"]] == ["Annie", "Bob", "Cy", "Annie", None] and call(a, "state")["name"] == "Annie",
           "approved: also on the songs in line")
        for _ in range(3):
            assert call(a, "rename", name="Again")["ok"]
        ok(not call(a, "rename", name="Again")["ok"] and len(view()["asks"]) == 1, "5 tries at most")
        host("name_no", view()["asks"][0]["id"])
        r = call(b, "request", id=ids["Alpha"])
        ok(r["ok"] and r["n"] == 1 and len(view()["requests"]) == 4 and call(b, "state")["left"] == 1, "same song joins the first request")

        # limits
        r = call(a, "request", id=ids["Golf"])
        ok(not r["ok"] and "2 songs" in r["reason"] and call(a, "state")["left"] == 0, "third song refused")
        e, f = guest(), guest()
        for g, k in ((e, "Delta"), (e, "Echo"), (f, "Foxtrot")):
            assert call(g, "request", id=ids[k])["ok"]
        mine = [x for x in call(f, "state")["line"] if x.get("mine")]
        ok(not call(b, "cancel", id=mine[-1]["id"])["ok"], "nobody can remove another guest's song")
        ok(call(f, "cancel", id=mine[-1]["id"])["ok"] and call(f, "state")["left"] == 2 and ids["Foxtrot"] not in queue(), "a guest removes their own")
        slow = next(x for x in call(c, "state")["line"] if x.get("mine"))
        assert call(c, "cancel", id=slow["id"])["ok"]
        T.wait(lambda: not any(i["title"] == "T1" for i in DJPAGE.get(HOST + "/api/imports").json()["imports"]), "removing a song stops its download", 10)
        bad = call(c, "request", url=f"https://youtu.be/{T.BAD}")
        assert bad["ok"]
        T.wait(lambda: any(x["state"] == "failed" for x in call(c, "state")["done"]), "a failed video is shown", 20)
        d = call(c, "state")
        ok(d["left"] == 2 and d["done"][0]["error"] == "This video is private", "it doesn't count")

        for i in (ids["Juliet"], *(ids[k] for k in ("Golf", "Hotel", "India", "Bravo"))):
            DJPAGE.post(HOST + "/api/queue", json={"op": "add", "id": i})
        far = guest(name="Zed")
        r = call(far, "request", id=ids["Foxtrot"])
        s, z = call(b, "state"), call(far, "state")
        ok(len(s["line"]) == 10 and s["more"] == len(queue()) - 10 and r["n"] == 6 and z["line"][5]["by"] == "Zed", "next 10 songs, and how many more")
        for i in (ids["Golf"], ids["Hotel"], ids["India"], ids["Bravo"]):
            DJPAGE.post(HOST + "/api/queue", json={"op": "remove", "id": i})
        assert call(far, "cancel", id=z["line"][5]["id"])["ok"]

        # the host
        assert call(c, "request", url="https://youtu.be/cccccccccc3")["ok"]
        T.wait(lambda: queue()[-2] >= 10**9 and queue()[-1] == ids["Juliet"], "another YouTube song ready", 30)
        order0 = [r["tid"] for r in view()["requests"]]
        rid = {r["tid"]: r["id"] for r in view()["requests"]}
        host("up", rid[ids["Echo"]])
        ok(queue().index(ids["Echo"]) < queue().index(ids["Delta"]), "host moves a request")
        host("down", rid[ids["Echo"]])
        ok([r["tid"] for r in view()["requests"]] == order0, "and back")
        DJPAGE.post(HOST + "/api/queue", json={"op": "move", "id": ids["Charlie"], "index": 0})
        ok(view()["requests"][0]["tid"] == ids["Charlie"], "moving it in the queue counts too")
        DJPAGE.post(HOST + "/api/queue", json={"op": "move", "id": ids["Alpha"], "index": 0})
        DJPAGE.post(HOST + "/api/queue", json={"op": "clear"})
        ok(ids["Juliet"] not in queue() and ids["Alpha"] in queue(), "Clear keeps the requests")
        DJPAGE.post(HOST + "/api/queue", json={"op": "add", "id": ids["Juliet"]})
        host("pause")
        ok(not call(b, "request", id=ids["Golf"])["ok"] and call(b, "state")["paused"], "paused")
        host("resume")
        host("block", next(r["id"] for r in view()["requests"] if r["name"] == "Bob"))
        ok(not call(b, "request", id=ids["Golf"])["ok"] and "Bob" not in [r["name"] for r in view()["requests"]], "blocked guest")

        x = next(r for r in view()["requests"] if r["youtube"])
        while view()["requests"][1]["id"] != x["id"]:
            host("up", x["id"])

        # the intro music: only on a TV that the host allowed, while nothing plays
        tv = httpx.Client(base_url=PUB, headers={"cf-connecting-ip": "10.9.9.8"})
        tv.get("/tv")
        assert DJPAGE.post(HOST + "/api/prefs", json={"jingle": ids["Golf"]}).json()["jingle"]
        ok("intro" not in call(tv, "tv", fresh=1) and tv.get("/tv/sound?intro=1").status_code == 403, "no intro music before Allow")
        host("tv_ok", view()["tvs"]["ask"][0]["id"])
        r = call(tv, "tv")
        song = tv.get("/tv/sound?intro=" + r["intro"])
        part = tv.get("/tv/sound?intro=1", headers={"range": "bytes=100-299"})
        ok(not r["set"] and song.headers["content-type"] == "audio/mpeg" and len(song.content) > 10_000 and "private" in song.headers["cache-control"]
           and part.status_code == 206 and part.content == song.content[100:300], "allowed, and nothing plays: it gets the intro music, in pieces too")
        ok(tv.get("/tv/sound?sid=abc0").status_code == 403 and not DJPAGE.get(HOST + "/api/health").json()["running"] and not view()["tvs"]["on"][0]["plays"], "a TV can't start a set")
        ok(guest().get("/tv/sound?intro=1").status_code == 403 and tv.post("/guest/intro", json={}).status_code in (404, 405), "guests don't")
        assert DJPAGE.post(HOST + "/api/prefs", json={"jingle": 0}).json()["jingle"] is None
        ok(call(tv, "tv")["intro"] == "" and tv.get("/tv/sound?intro=1").status_code == 403, "none picked: none plays")
        host("tv_off", view()["tvs"]["on"][0]["id"])
        ok(tv.get("/tv/sound?intro=1").status_code == 403, "removed: no more of it")

        # restart in the middle
        want = [r["tid"] for r in view()["requests"]]
        procs[0].kill()
        procs[0].wait()
        ok(a.post("/api/state", json={}).status_code == 503, "the page says when the DJ is down")
        procs[0] = start_dj()
        born = time.time()
        T.wait(lambda: queue() == want, "same requests in the same order after a restart", 60)

        # play
        def listen():
            with DJPAGE.stream("GET", f"{HOST}/stream.mp3?start={DJPAGE.get(HOST + '/api/state').json()['set_id']}", timeout=None) as r:
                for _ in r.iter_raw():
                    if stop.is_set():
                        return
        stop = threading.Event()
        threading.Thread(target=listen, daemon=True).start()
        st = lambda: DJPAGE.get(HOST + "/api/state").json()
        T.wait(lambda: (st()["deck_a"] or {}).get("id") == ids["Alpha"], "the first request opens the set", 40)
        T.wait(lambda: "Alpha" in json.dumps(call(b, "state")["now"]), "guests see what is playing", 30)
        ok(not call(b, "request", id=ids["Golf"])["ok"], "still blocked after the restart")
        s, mine = call(c, "state"), call(a, "state")  # Alpha is a's song
        song = s["vote"]["song"]
        ok(mine["now"]["mine"] and not s["now"]["mine"] and s["now"]["fires"] == 0 and s["top"] == [], "the guest's own song is on")
        assert not call(a, "fire", song=song)["ok"] and not call(b, "fire", song=song)["ok"] and not call(c, "fire", song="1@1")["ok"]
        assert call(guest(code=False), "fire", song=song).get("locked")
        assert call(c, "fire", song=song)["ok"] and call(c, "fire", song=song)["ok"] and call(e, "fire", song=song)["ok"]
        s = call(c, "state")
        ok(s["now"]["fires"] == 2 and s["now"]["fired"] and [(x["n"], x["name"], x["points"]) for x in s["top"]] == [(1, "Annie", 2)]
           and call(a, "state")["me"]["points"] == 2, "one fire per guest, and points for whose song it is")
        r = call(c, "request", id=ids["Alpha"])
        ok(not r["ok"] and "short while ago" in r["reason"], "played in the last hour: refused")
        T.wait(lambda: (st()["deck_b"] or {}).get("id") == want[1], "the second request is next", 60)
        ok(view()["requests"][0]["step"] == "next", "shown as next")
        r = DJPAGE.post(HOST + "/api/reshuffle", json={}).json()
        ok(not r["ok"] and "request" in r["reason"], "Different next song keeps a request")
        time.sleep(1)  # the line is kept for a second
        own = [x for x in call(c, "state")["line"] if x.get("mine")]
        ok(own and own[0]["step"] == "next" and not call(c, "cancel", id=own[0]["id"])["ok"], "too late to remove the next song")
        DJPAGE.post(HOST + "/api/skip", json={})
        seen = []
        def mixed():
            s, d = call(c, "state"), st()
            if s["mix"] and d["transition"]:
                seen.append((s["mix"]["in"] - d["transition"]["starts_in"], s["mix"]["end"] - d["transition"]["ends_in"], s["mix"], d["deck_b"]["title"]))
            return view()["requests"][0]["tid"] == want[2]
        T.wait(mixed, "skip goes to the next request, in order", 90)
        ok(seen and all(abs(x) < .6 and abs(y) < .6 and m["to"] == t for x, y, m, t in seen), f"guests get the DJ's real mix: {seen[-1][2] if seen else None}")

        # guests vote to skip; the restart above left the party on
        t0 = time.time()
        while not call(c, "state")["vote"]["can"] and time.time() - t0 < 90:
            time.sleep(1)
        # best next song first, as on the DJ page
        L = call(c, "search")
        dj_page = DJPAGE.get(HOST + "/api/tracks?limit=60&v=2").json()
        ok([t["id"] for t in L["tracks"]] == [t["id"] for t in dj_page["tracks"]] and L["after"] == dj_page["after"]["title"], f"best match first, after {L['after']}")
        ok([t["id"] for t in call(c, "search", start=3, list=L["list"])["tracks"]] == [t["id"] for t in L["tracks"][3:]], "the next page keeps the order")
        time.sleep(max(0, born + 21 - time.time()))  # no votes in the first 20 s after a restart
        crew = [guest() for _ in range(5)]
        for g in crew:
            call(g, "state")
        s = call(crew[0], "state")
        song, need, title = s["vote"]["song"], s["vote"]["need"], s["now"]["title"]
        ok(set(s["now"]) <= {"title", "artist", "by", "job", "mine", "fires", "fired"} and s["vote"]["joined"] >= 5, f"{s['vote']['joined']} guests are here, {need} needed")
        assert not call(b, "vote", song=song)["ok"] and call(guest(code=False), "vote", song=song).get("locked")
        nameless = guest(code=False)
        assert call(nameless, "enter", code=view()["code"])["ok"] and call(nameless, "state").get("noname") and call(nameless, "name", name="Neo")["ok"]
        need = call(nameless, "state")["vote"]["need"]
        voters = [nameless, *crew, a, c, e, f]
        # songs here are short: if the next one is already coming, vote on that one
        for _ in range(4):
            got = [call(g, "vote", song=song) for g in voters[:need - 1]]
            if all(x["ok"] for x in got):
                break
            assert all(x["ok"] or "already coming" in x["reason"] or "just changed" in x["reason"] for x in got), got
            t0 = time.time()
            while time.time() - t0 < 90 and not ((v := call(c, "state"))["vote"]["can"] and v["vote"]["song"] != song):
                time.sleep(1)
            song, need, title = v["vote"]["song"], v["vote"]["need"], v["now"]["title"]
        call(voters[0], "vote", song=song)
        v = call(c, "state")["vote"]
        ok(v["yes"] == need - 1 and v["result"] is None and v["left"] <= 40, "one vote short: the song plays on")
        t0 = time.time()
        assert call(voters[need - 1], "vote", song=song)["ok"]
        ok(call(c, "state")["vote"]["result"] == "skipped", "the last vote skips")
        # a skip waits for a phrase where the next song can mix in; the page says how long
        eta = None
        while time.time() - t0 < (eta or 20) + 30 and (s := call(c, "state"))["now"]["title"] == title:
            eta = eta or (s["vote"] or {}).get("eta")
            time.sleep(1)
        ok(call(c, "state")["now"]["title"] != title, f"the song changes, after {time.time() - t0:.0f} s ({eta} s announced)")
        v = call(c, "state")["vote"]
        ok(v["song"] != song and "yes" not in v and not call(a, "vote", song=song)["ok"], "a new song, a new vote")

        host("end")
        r = call(a, "state")["recap"]
        ok(r["name"] == "Annie" and r["songs"] >= 1 and r["fires"] == 2 and "recap" not in call(guest(), "state"), f"the recap card {r}")
        ok(not view()["on"] and "code" not in view() and call(a, "state").get("closed") and call(guest(), "enter", code=code).get("closed"),
           "ended: requests are closed, the code too")
        T.wait(lambda: not [q for q in queue() if q != ids["Juliet"]], "waiting requests are gone, the host's queue stays", 20)
        import sqlite3
        db = next(os.path.join(T.ROOT, "data", f) for f in os.listdir(T.ROOT + "/data") if f.endswith(".db"))
        ok(scan() == PUB and view()["qr"] != src, "no party: the QR code is the plain address")
        ok(key not in str(sqlite3.connect(db).execute("SELECT * FROM settings").fetchall()), "the QR code's key is deleted")
        ok(code not in str(sqlite3.connect(db).execute("SELECT * FROM settings").fetchall()), "the code is deleted")
        ok(sqlite3.connect(db).execute("SELECT count(*) FROM requests").fetchone()[0] == 0, "guest names and ids deleted")
        host("start")
        ok(sqlite3.connect(db).execute("SELECT v FROM settings WHERE k='recap'").fetchone()[0] == "null", "a new party deletes the old cards")
        ok(view()["code"] != code and call(a, "state").get("locked") and not call(a, "enter", code=code)["ok"], "a new party has a new code, old guests need it")
        new = scan().partition("/#k=")[2]
        for i in range(45):  # many phones on one address with last time's QR code
            assert "old one" in httpx.post(PUB + "/api/enter", json={"key": key}, cookies={"guest": f"old-{i}".ljust(22, "x")}, headers={"cf-connecting-ip": "10.9.9.9"}).json()["reason"]
        ok(new != key and view()["qr"] not in (src, "/api/party/qr.svg?v=0") and call(guest(addr="10.9.9.9", code=False), "enter", key=new)["ok"], "a new QR code, old ones open nothing and lock nobody out")
        code = view()["code"]
        wrong = f"{(int(code) + 7) % 10**6:06d}"
        g = guest(code=False)
        for _ in range(8):
            assert "not the code" in call(g, "enter", code=wrong)["reason"]
        ok("Too many" in call(g, "enter", code=code)["reason"], "8 wrong codes: that guest waits")
        def guess(addr, n):  # a new cookie each time
            return sum("not the code" in httpx.post(PUB + "/api/enter", json={"code": wrong}, cookies={"guest": f"{addr}-{i}".ljust(22, "x").replace(".", "_")},
                                                    headers={"cf-connecting-ip": addr}).json()["reason"] for i in range(n))
        ok(guess("9.9.9.9", 45) == 40 and call(guest(), "state")["ok"], "40 from one address, others still get in")
        ok(sum(guess(f"9.9.8.{i}", 41) for i in range(25)) == 1000 - 40 - 8 - 1, "1,000 in all")
        ok("Too many" in call(guest(code=False), "enter", code=code)["reason"] and call(g0, "state").get("locked"), "then nobody new gets in for a while")
        host("end")
        host("start")
        # a TV: its own page and cookie, nothing before the host allows it, gone after the party
        tv = httpx.Client(base_url=PUB, headers={"cf-connecting-ip": "10.9.9.9"})
        assert tv.get("/tv").status_code == 200 and tv.cookies.get("tv") and not tv.cookies.get("guest")
        assert all(tv.get(x).status_code == 200 for x in ("/tv.js", "/tv.css", "/orb.js"))
        r = call(tv, "tv", fresh=1)
        t = view()["tvs"]["ask"]
        ok(set(r) == {"ok", "n"} and len(t) == 1 and t[0]["n"] == r["n"], "a TV asks with a number")
        ok(tv.post("/api/state", json={}).status_code == 403, "a TV can't use the guests' functions")
        ok(tv.get("/tv/sound").status_code == 403 and guest().get("/tv/sound").status_code == 403, "no sound for guests or before Allow")
        ok(tv.get("/tv/sound?intro=1").status_code == 403 and guest().get("/tv/sound?intro=1").status_code == 403 and "intro" not in r, "no intro music either")
        host("tv_ok", t[0]["id"])
        r = call(tv, "tv")
        ok(r["ok"] and r["qr"]["d"] and view()["code"] not in json.dumps(r) and view()["tvs"]["on"][0]["here"], "allowed: the TV shows the party")
        at = [tv.post("/api/tv", json={"host": "10.0.0.9"}, headers=h).json()["qr"] for h in ({"host": "192.168.1.5:9160"}, {"host": "192.168.1.5:9160", "cf-ray": "x"}, {})]
        ok([q["home"] for q in at] == [True, False, False] and at[0]["d"] != at[1]["d"] == at[2]["d"], "the TV's QR code follows its address too")
        with tv.stream("GET", "/tv/sound?sid=abc1&lead=0.5", timeout=60) as s:
            got, cut = 0, None
            for piece in s.iter_raw():
                got += len(piece)
                if cut is None and got > 200_000:
                    x = call(tv, "tv", sid="abc1", off=-300)
                    ok(s.headers["content-type"] == "audio/mpeg" and x["set"] and x["anchor"] is not None and view()["tvs"]["on"][0]["plays"], "allowed: it plays the stream")
                    d = x["desk"]
                    ok(d and x["now"] and x["now"]["title"] in [d[k]["title"] for k in "ab" if d[k]] and len(d["a"]["s"]) == 61 and d["a"]["parts"] and "desk" not in call(guest(), "state"), "it gets the decks, guests don't")
                    host("tv_off", t[0]["id"])
                    cut = time.time()
            ok(cut and time.time() - cut < 3 and tv.get("/tv/sound").status_code == 403, "removed: the sound is cut")
        ok(call(tv, "tv").get("off"), "removed: it shows nothing")
        host("tv_ok", view()["tvs"]["ask"][0]["id"]) if call(tv, "tv", fresh=1)["n"] else None
        assert call(tv, "tv")["ok"]
        host("end")
        ok(call(tv, "tv").get("closed"), "the party's end disconnects it")
        host("start")
        ok(call(tv, "tv")["n"] > 9, "at the next party it asks again")
        # one phone that keeps clearing its cookies: the address limit holds
        got, late = 0, guest("2001:db8:1:2::ff")
        for n in range(19):  # 20 new guests a minute from one address
            v6 = f"2001:db8:1:2::{n + 1:x}"  # and changes its own IPv6 address
            got += call(guest(v6), "request", url=f"https://youtu.be/zzzzzzzzz{n:02d}" if n < 12 else None,
                        id=None if n < 12 else list(ids.values())[n - 12])["ok"]
        far = guest()
        r = call(late, "request", id=ids["Juliet"])
        ok(got == 10 and not r["ok"] and "network" in r["reason"], f"clearing cookies: {got} songs a minute per network")
        ok(call(far, "state")["left"] == 2, "guests elsewhere are not affected")
        host("end")
        stop.set()
        log.seek(0)
        errs = [x for x in log.read().splitlines() if "Traceback" in x or "Error" in x]
        ok(not errs, f"no errors in the logs {errs[:3]}")
        print(f"ALL OK ({n_ok} checks)")
    except BaseException:
        log.flush()
        print(open(T.ROOT + "/dj.log").read()[-3000:])
        raise
    finally:
        procs[0].kill()
        web.kill()


if __name__ == "__main__":
    main()
