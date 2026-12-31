"""YouTube imports without YouTube: a fake downloader and splitter drive every step. Needs ffmpeg.
Run: python tests/imports_test.py songs, and the same with lists (both can run at once)"""
import json
import os
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = tempfile.mkdtemp()
PORT = 20000 + os.getpid() % 20000
for k in ("music", "stems", "imports/audio", "imports/work", "data"):
    os.makedirs(os.path.join(ROOT, k))
os.environ.update(MUSIC_DIR=ROOT + "/music", STEMS_DIR=ROOT + "/stems", DATA_DIR=ROOT + "/data",
                  IMPORTS_DIR=ROOT + "/imports", IMPORTS_ENABLED="1", IMPORTER_URL=f"http://127.0.0.1:{PORT}",
                  ANALYSIS_WORKERS="2")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from app import imports as I  # noqa: E402
from app.dj import DJ  # noqa: E402
from app.library import Library  # noqa: E402

SR = 44100
BAD, SLOW = "BAD_VIDEO_1", "SLOW_VIDEO1"
PL, PRIV = "PL" + "x" * 32, "PL" + "p" * 32
jobs = {}


def song(path: str, bpm: float, secs: float = 100.0, codec=("-c:a", "libopus", "-b:a", "96k")):
    import subprocess
    import numpy as np
    n = int(SR * secs)
    x = np.zeros(n, np.float32)
    step = int(SR * 60 / bpm)
    k = np.arange(6000)
    kick = (np.sin(2 * np.pi * 55 * k / SR) * np.exp(-k / 1200)).astype(np.float32)
    for s in range(0, n - 6000, step):
        x[s:s + 6000] += 0.8 * kick
        x[s + step // 2:s + step // 2 + 800] += 0.1 * np.random.randn(len(x[s + step // 2:s + step // 2 + 800])).astype(np.float32)
    x += 0.1 * np.sin(2 * np.pi * 220 * np.arange(n) / SR).astype(np.float32)
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "f32le", "-ar", str(SR), "-ac", "1", "-i", "-", *codec, path],
                   input=x.tobytes(), check=True)


class Fake(BaseHTTPRequestHandler):
    def _s(self, c, b):
        self.send_response(c); self.end_headers(); self.wfile.write(json.dumps(b).encode())

    def do_POST(self):
        b = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        jobs[b["id"]] = {**b, "state": "downloading", "percent": 40, "error": None, "title": "T" + b["video_id"][-1:],
                         "artist": "A", "duration": 100, "ext": None}
        self._s(200, jobs[b["id"]])

    def do_GET(self):
        j = jobs.get(int(self.path.split("/")[-1]))
        if j is None:
            return self._s(404, {})
        if j.get("playlist") == PRIV:
            j.update(state="failed", error="This playlist is private")
        elif j.get("playlist"):
            j.update(state="done", title="Party", skipped=2, entries=[
                {"video_id": f"playlist_{i:02d}", "title": f"P{i}", "artist": "A", "duration": 100} for i in (range(7) if not j["shuffle"] else (5, 2, 6))])
        elif j["video_id"] == BAD:
            j.update(state="failed", error="This video is private")
        elif j["video_id"] != SLOW:
            import shutil
            shutil.copy(ROOT + "/src.opus", f"{I.AUDIO}/{j['id']}.opus")
            j.update(state="done", ext="opus", percent=100)
        self._s(200, j)

    def do_DELETE(self):
        jobs.pop(int(self.path.split("/")[-1]), None)
        self._s(200, {})

    def log_message(self, *a):
        pass


def wait(cond, what, secs=60):
    t0 = time.time()
    while time.time() - t0 < secs:
        if cond():
            print(f"ok   {what} ({time.time() - t0:.1f} s)")
            return
        time.sleep(0.2)
    raise SystemExit(f"FAIL {what}")


def files():
    return sorted(os.listdir(I.AUDIO) + os.listdir(I.WORK))


def tree(d):
    return sorted((os.path.relpath(os.path.join(p, f), d), os.path.getsize(os.path.join(p, f)))
                  for p, _, fs in os.walk(d) for f in fs)


def songs(lib, dj, im, keep, listener):
    a = im.add("https://youtu.be/aaaaaaaaaa1")["id"]
    assert a >= I.ID0
    assert im.add("https://youtu.be/aaaaaaaaaa1")["id"] == a
    wait(lambda: im.rows[a]["state"] == "splitting", "download and analysis")
    open(f"{I.WORK}/{a}.done", "w").close()
    wait(lambda: a in dj.queue, "joins the queue after the splitter")
    assert a in dj._by_id() and all(t["id"] != a for t in lib.candidates()) and all(t["id"] != a for t in dj._pool())
    assert dj._queue_view()[0]["youtube"]
    b = im.add("https://youtu.be/bbbbbbbbbb2")["id"]
    wait(lambda: b in dj.queue, "joins without stems after the time limit", 40)

    bad = im.add(f"https://youtu.be/{BAD}")["id"]
    wait(lambda: im.rows[bad]["state"] == "failed", "failure is shown")
    assert im.view()[0]["error"] == "This video is private"
    assert im.retry(bad)
    wait(lambda: im.rows[bad]["state"] == "failed", "retry fails again")
    assert im.cancel(bad) == "now"
    slow = im.add(f"https://youtu.be/{SLOW}")["id"]
    wait(lambda: im.rows[slow]["state"] == "downloading", "slow download starts")
    open(f"{I.AUDIO}/{slow}.opus", "w").close()
    assert im.cancel(slow) == "now" and im.rows[slow]["state"] == "deleting"
    assert not any(str(x) in f for f in files() for x in (slow, bad))
    print("ok   cancel deletes at once")

    c = im.add("https://youtu.be/cccccccccc3")["id"]
    wait(lambda: c in dj.queue, "third song queued", 40)
    dj.queue_op("remove", c)
    wait(lambda: not any(str(c) in f for f in files()), "removed from the queue: deleted")

    # restart: the queue is empty, the two waiting songs come back in order
    im2 = I.Imports(lib)
    dj.queue.clear()
    im2.dj = dj
    for r in im2._list("queued"):
        im2._queue(r, r["ready_at"])
    assert dj.queue == [a, b], dj.queue
    print("ok   back in the queue after a restart")

    # play it: the set starts with the queue; an import on a deck is never deleted
    dj.set_test = True
    with dj.lock:
        dj._start()
    threading.Thread(target=listener, daemon=True).start()
    wait(lambda: dj.cur is not None and dj.cur.track["id"] == a, "import starts playing")
    wait(lambda: im.rows[a]["state"] == "playing", "marked as playing")
    assert im.cancel(a) == "later"
    time.sleep(4)
    assert os.path.isfile(f"{I.AUDIO}/{a}.opus")
    print("ok   not deleted while on a deck")
    wait(lambda: dj.nxt is not None and dj.nxt.track["id"] == b, "second import planned next", 40)
    dj.skip()
    wait(lambda: dj.cur is not None and dj.cur.track["id"] == b, "skipped into the second import", 90)
    wait(lambda: not any(str(a) in f for f in files()), "first import deleted after use", 60)
    assert any(str(b) in f for f in files())
    keep.set()
    dj._stop()
    wait(lambda: dj.queue[:1] == [b] and im.rows[b]["state"] == "queued", "cut off by the end of the set: first in the queue again")
    time.sleep(4)
    assert any(str(b) in f for f in files()) and dj.queue == [b]
    im.rows[b]["state"] = "playing"  # as if the DJ restarted in the middle of it
    dj.queue.clear()
    im._queue(im.rows[b], im.rows[b]["ready_at"])
    assert dj.queue == [b] and im.rows[b]["state"] == "queued"
    print("ok   cut off by a restart: back in the queue")
    keep.clear()
    threading.Thread(target=listener, daemon=True).start()
    with dj.lock:
        dj._start()
    wait(lambda: im.rows[b]["state"] == "playing", "plays again in the next set")
    wait(lambda: dj.nxt is not None, "next song planned", 40)
    dj.skip()
    wait(lambda: not any(str(b) in f for f in files()), "deleted after it was used", 120)
    keep.set()
    dj._stop()
    assert b not in dj.queue

    d = im.add("https://youtu.be/dddddddddd4")["id"]
    assert d > c
    wait(lambda: d in dj.queue, "fourth song queued", 40)
    im.rows[d]["ready_at"] -= I.KEEP_S - 60
    time.sleep(3)
    assert d in dj.queue
    im.rows[d]["ready_at"] -= 61
    wait(lambda: d not in dj.queue and not any(str(d) in f for f in files()), "never played: deleted after 12 h")


def lists(lib, dj, im, keep, listener):
    # playlists: 3 at a time, the rest parked
    p = im.add(f"https://www.youtube.com/playlist?list={PRIV}")["id"]
    wait(lambda: im.rows[p]["state"] == "failed", "private playlist is refused")
    assert im.cancel(p) == "now"
    v = im.add(f"https://www.youtube.com/watch?v=eeeeeeeeee5&list={PRIV}")["id"]
    wait(lambda: im.rows[v]["state"] != "listing", "private playlist, link with a video: the video is taken")
    assert im.rows[v]["playlist"] is None
    im.cancel(v)
    o = im.add(f"https://youtu.be/ffffffffff6?list={PL}", "one")["id"]
    assert im.rows[o]["state"] == "waiting" and not im.rows[o]["playlist"]
    im.cancel(o)
    im.add(f"https://www.youtube.com/playlist?list={PL}x", "random")
    wait(lambda: any(r["pl_title"] for r in im.rows.values()), "random order is passed on")
    s = [r for r in im.rows.values() if r["playlist"] == PL + "x" and r["pl_title"]]
    assert [r["video_id"][-1] for r in s] == ["5", "2", "6"], s
    assert all(im.random_list(r["id"]) == PL + "x" for r in s)
    im.clear()
    wait(lambda: not im._list("parked", *I.ACTIVE), "cleared")
    assert im.add(f"https://www.youtube.com/playlist?list={PL}")["ok"]
    wait(lambda: len(im._list("parked")) == 4 and len(im._list(*I.ACTIVE)) == 3, "playlist: 3 of 7 fetched, 4 parked")
    line = im.view()[-1]
    assert (line["state"], line["title"], line["count"], line["skipped"]) == ("parked", "Party", 4, 2), line
    wait(lambda: len(dj.queue) == 3, "the 3 songs are queued", 60)
    time.sleep(3)
    assert len(im._list("parked")) == 4 and len(files()) < 30
    dj.queue.insert(0, 1)  # a library song in front
    with dj.lock:
        dj._start()
        assert dj.queue[3] == 1 and all(map(I.is_import, dj.queue[:3]))
    print("ok   YouTube songs go first when a set starts")
    keep.clear()
    threading.Thread(target=listener, daemon=True).start()
    wait(lambda: len(im._list("playing")) == 1 and len(im._list("parked")) == 3, "one plays, the next one is fetched")
    keep.set()
    dj._stop()
    wait(lambda: not im._list("playing"), "set stopped: the song goes back")
    assert len(im._list("parked")) == 3
    assert all(time.time() - r["ready_at"] < 10 for r in im._list("queued", "parked"))
    q = [r for r in im.rows.values() if r["playlist"] == PL and r["state"] != "deleting" and r["state"] != "parked"]
    for r in q[-3:]:
        r["state"], old = "failed", r["state"]
        r["_old"] = old
    assert im._stuck(PL) and im.view()[-1]["stuck"]
    im._top_up()
    assert len(im._list("parked")) == 3
    for r in q[-3:]:
        r["state"] = r.pop("_old")
    print("ok   paused after 3 failures in a row")
    im.clear()
    dj.queue_op("clear")
    wait(lambda: not im._list("parked", "queued", *I.ACTIVE) and not files(), "clear the queue: all of it goes", 40)


def main():
    L = {"https://www.youtube.com/watch?v=dQw4w9WgXcQ&list=PL1&t=3": "dQw4w9WgXcQ", "youtu.be/dQw4w9WgXcQ?si=x": "dQw4w9WgXcQ",
         "https://music.youtube.com/watch?v=dQw4w9WgXcQ": "dQw4w9WgXcQ", "https://youtube.com/shorts/dQw4w9WgXcQ": "dQw4w9WgXcQ",
         "https://www.youtube.com/playlist?list=PL123": None, "https://evil.com/watch?v=dQw4w9WgXcQ": None, "hello": None, "": None,
         "https://youtube.com.evil.com/watch?v=dQw4w9WgXcQ": None, "file:///etc/passwd": None,
         "https://www.youtube.com/watch?v=--exec=rm%20x": None, "http://[bad": None, "https://youtu.be/../../etc": None}
    for k, v in L.items():
        assert I.video_id(k) == v, k
    for k, v in {f"https://www.youtube.com/playlist?list={PL}": PL, f"https://youtu.be/dQw4w9WgXcQ?list={PL}&index=2": PL,
                 "https://www.youtube.com/watch?v=dQw4w9WgXcQ&list=RDdQw4w9WgXcQ": None, f"https://evil.com/playlist?list={PL}": None,
                 "https://www.youtube.com/playlist?list=WL": None, "https://youtu.be/dQw4w9WgXcQ": None}.items():
        assert I.list_id(k) == v, k
    print("ok   links")

    song(ROOT + "/src.opus", 126)
    for i, b in enumerate((124, 125, 126, 127, 128, 129)):
        song(f"{ROOT}/music/Song {i} - Artist {i}.opus", b)
    before = tree(ROOT + "/music"), tree(ROOT + "/stems")
    threading.Thread(target=ThreadingHTTPServer(("127.0.0.1", PORT), Fake).serve_forever, daemon=True).start()
    I.STEMS_WAIT_S, I.OFF_DECK_S = 6, 2
    lib = Library()
    dj = DJ(lib)
    lib.start()
    im = lib.imports
    wait(lambda: lib._cands is not None and len(lib.candidates()) == 6, "library analysed", 120)

    keep = threading.Event()

    def listener():
        while not keep.is_set():
            dj.last_listener_at = time.monotonic()
            time.sleep(1)

    (lists if "lists" in sys.argv else songs)(lib, dj, im, keep, listener)
    open(f"{I.WORK}/{I.ID0 + 500}.json", "w").close()
    im._sweep()
    for r in im.rows.values():
        r["state_at"] -= 200
    im._wake.set()
    wait(lambda: not im.rows and not files(), "nothing left behind")
    assert I.Imports._files(3) == []
    assert (tree(ROOT + "/music"), tree(ROOT + "/stems")) == before, "music or stems folder changed"
    assert len(lib.candidates()) == 6
    print("ok   music and stems folders unchanged, library still 6 songs\nALL OK")
    os._exit(0)


if __name__ == "__main__":
    main()
