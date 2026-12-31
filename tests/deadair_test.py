"""Checks that a missing or damaged song file, or a listener who arrives as the last one leaves, never means silence.
Real files and the real mixer, made-up songs. Needs ffmpeg; takes about a minute:  python -m tests.deadair_test"""
import asyncio
import os
import random
import subprocess
import sys
import tempfile
import time

D = tempfile.mkdtemp()
os.environ.update(DATA_DIR=D + "/data", MUSIC_DIR=D + "/music", STEMS_DIR=D + "/st", EXTRAS="", IDLE_STOP_S="1")
for d in ("/data", "/music", "/st"):
    os.makedirs(D + d)
subprocess.run([sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "songs.py"), D + "/music"], check=True)
import numpy as np  # noqa: E402
from app import dj as J, library, mixer as X  # noqa: E402


def wait(cond, what, s=150):
    t0 = time.time()
    while not cond():
        assert time.time() - t0 < s, what
        time.sleep(.1)


def damaged(path):
    """A song full of faults: ffmpeg writes far more complaints than a pipe holds."""
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "anoisesrc=d=60:a=0.3:r=44100", "-b:a", "256k", path], check=True)
    b = bytearray(open(path, "rb").read())
    random.seed(1)
    for i in range(20000, len(b) - 60000, 600):
        b[i] = random.randrange(256)
    open(path, "wb").write(b)


def test_damaged():
    damaged(p := D + "/bad.m4a")
    m, worst = X.Mixer(), 0.0
    m.add(X.Play({"id": 1}, p, 1.0, 0.0, [X.Segment(0, 60)]))
    while m.t < 55:
        t = time.time()
        m.render()
        worst = max(worst, time.time() - t)
    m.reset()
    assert worst < 1.0, f"one piece took {worst:.1f} s"


def test_early_close():
    t0 = time.time()
    ds = [X.Decoder(D + "/bad.m4a", 0, 60, [(-1e9, 1.0)]) for _ in range(6)]
    for d in ds:
        d.close()
    for d in ds:
        d.thread.join(4)
        assert not d.thread.is_alive() and (d.proc is None or d.proc.poll() is not None)
    assert time.time() - t0 < 4


def gaps(dj, s, hurt=None):
    """Mixes s seconds without waiting for the clock; the longest silence after the first song came in, in seconds."""
    dj.lock.acquire()
    run = worst = 0
    try:
        end, began = dj.mixer.t + s, False
        while dj.mixer.t < end:
            dj._housekeeping()
            x = dj.mixer.render()
            quiet = float(np.abs(x).max()) < 1e-4
            began = began or not quiet
            run = run + 1 if quiet and began else 0
            worst = max(worst, run)
            if hurt and hurt(dj):
                hurt = None
            if dj.nxt is None:  # the plan thread needs a moment
                dj.lock.release()
                time.sleep(.01)
                dj.lock.acquire()
    finally:
        dj.lock.release()
    assert hurt is None, "the fault never happened"
    return worst * X.BLOCK / X.SR


def idle(dj):
    """On the desk without a listener's thread."""
    dj.mixer.reset()
    dj.cur = dj.nxt = dj._plan_job = dj._heard = None
    dj.queue, dj.broken, dj._misses, dj._next_try = [], {}, 0, 0.0


def test_missing(dj, songs):
    idle(dj)
    dj.queue = [songs[0]["id"], songs[1]["id"], songs[2]["id"]]
    away = songs[1]["path"]
    os.rename(away, away + ".away")
    try:
        assert gaps(dj, 90) < 1.0
        assert songs[1]["id"] in dj.broken and songs[1]["id"] not in dj.queue
    finally:
        os.rename(away + ".away", away)


def test_missing_late(dj, songs):
    """The file goes away after the mix into it was planned."""
    idle(dj)
    dj.queue, gone = [songs[0]["id"], songs[1]["id"]], []

    def hurt(d):
        if d.nxt is not None:
            gone.append(d.nxt.track["path"])
            os.rename(gone[0], gone[0] + ".away")
            return True
    J.PRELISTEN, was = False, J.PRELISTEN
    try:
        assert (g := gaps(dj, 200, hurt)) < 1.5, g
        assert songs[1]["id"] in dj.broken
    finally:
        J.PRELISTEN = was
        os.rename(gone[0] + ".away", gone[0])


def test_breaks_off(dj, songs):
    """The song on air ends long before it should."""
    idle(dj)
    first = []

    def hurt(d):
        if d.mixer.t > 5 and d.cur:
            dec = d.cur.segments[0].decoder
            first.append(d.cur.track["id"])
            dec.close()
            dec.thread.join(5)
            dec.buf.clear()
            dec.buffered = 0
            return True
    assert (g := gaps(dj, 40, hurt)) < 1.5, g
    assert first[0] in dj.broken


def test_all_gone(dj, songs):
    """The whole folder is away, then it comes back."""
    idle(dj)
    os.rename(D + "/music", D + "/away")
    t0 = time.time()
    with dj.lock:
        for _ in range(40):
            dj._housekeeping()
            dj.mixer.render()
    os.rename(D + "/away", D + "/music")
    assert dj.cur is None and "folder" in dj.message and time.time() - t0 < 3
    dj._next_try = 0.0
    dj.broken.clear()
    dj.queue = [songs[0]["id"]]
    assert gaps(dj, 10) < 1.0 and dj.cur


def test_last_one_leaves(dj):
    idle(dj)

    async def main():
        loop, real, hit = asyncio.get_running_loop(), J._listening, []

        def late(on):  # somebody arrives in the middle of the stop
            real(on)
            if not on and not hit:
                hit.append(loop.run_in_executor(None, dj.subscribe, loop, "new"))
                time.sleep(.3)
        lid, _, _ = dj.subscribe(loop, "old")
        await asyncio.sleep(1.5)
        J._listening = late
        dj.unsubscribe(lid)
        for _ in range(80):
            await asyncio.sleep(.1)
            if hit:
                break
        lid, q, _ = await hit[0]
        await asyncio.sleep(4)
        J._listening = real
        got = [q.get_nowait() for _ in range(q.qsize())]
        assert None not in got and sum(map(len, got)) > 100_000 and dj.running, (len(got), dj.running)
        dj.unsubscribe(lid)
        for _ in range(60):
            await asyncio.sleep(.1)
            if not dj.running:
                return
        raise AssertionError("the set goes on without listeners")
    asyncio.run(main())


if __name__ == "__main__":
    test_damaged()
    print("ok  damaged file")
    test_early_close()
    print("ok  a decoder closed at once")
    lib = library.Library()
    dj_ = J.DJ(lib)
    lib.start()
    wait(lambda: lib._cands is not None and len(lib.candidates()) >= 6, "songs analysed")
    all_ = sorted(lib.candidates(), key=lambda t: t["id"])
    for f in (test_missing, test_missing_late, test_breaks_off, test_all_gone):
        f(dj_, all_)
        print("ok ", f.__name__[5:].replace("_", " "))
    test_last_one_leaves(dj_)
    print("ok  the last one leaves as another arrives")
    dj_.mixer.reset()
    print("ALL OK")
    os._exit(0)
