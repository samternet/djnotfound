"""Checks Start DJ (a warm-up that picks up the pace) and Stop DJ (the last song ends properly, then the party too).
Real files and the real mixer, made-up songs. Needs ffmpeg; takes under a minute:  python -m tests.set_test"""
import asyncio
import bisect
import os
import random
import subprocess
import sys
import tempfile
import time

D = tempfile.mkdtemp()
os.environ.update(DATA_DIR=D + "/data", MUSIC_DIR=D + "/music", STEMS_DIR=D + "/st", EXTRAS="", IDLE_STOP_S="60")
for d in ("/data", "/music", "/st"):
    os.makedirs(D + d)
subprocess.run([sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "songs.py"), D + "/music"], check=True)
from app import dj as J, library, planner as P  # noqa: E402


def wait(cond, what, s=60):
    t0 = time.time()
    while not cond():
        assert time.time() - t0 < s, what
        time.sleep(.05)


def ahead(dj, s):
    """The clock jumps: the mixer catches up at once, and listeners are s seconds further."""
    with dj.lock:
        dj.t0 -= s
    wait(lambda: not dj.running or dj.mixer.t > time.monotonic() - dj.t0 + J.LEAD_S - 1, "the mixer catches up")


def test_pace():
    random.seed(4)
    pool = []
    for i in range(700):
        bpm, e = random.gauss(126, 14), min(1, max(0, random.gauss(.6, .08)))
        pool.append({"id": i, "title": f"T{i}", "artist_key": f"a{i % 150}", "family": "house", "style": "house", "a":
                     {"bpm": bpm, "energy": e, "bpm_conf": .9, "key": f"{1 + i % 12}A"}})
    es, mid = sorted(t["a"]["energy"] for t in pool), sorted(t["a"]["bpm"] for t in pool)[350]
    for mode in ("flow", "peak"):
        for _ in range(3):
            cur, hist, row = P.pick_next(pool, None, 1.0, mode, [], 0, False, opening=True), [], []
            for n in range(1, 9):
                row.append((cur["a"]["bpm"], bisect.bisect_left(es, cur["a"]["energy"]) / 700))
                hist.append({"id": cur["id"], "artist_key": cur["artist_key"]})
                cur = P.plan_ahead(pool, cur, 1.0, mode, hist, n, False, opening=True, depth=1)[0][1][0]
            assert row[0][1] < .25 and row[0][0] < mid and row[1][1] < .45, (mode, row)
            assert min(e for _, e in row[6:]) > .5 and row[7][0] > mid * .96 and row[7][0] > row[0][0], (mode, row)


async def listen(dj, sid, begin=None, key=False):
    return dj.subscribe(asyncio.get_running_loop(), sid, None, key, begin)


async def test_stop(dj):
    assert not dj.finish()["ok"]
    lid, q, _ = await listen(dj, "one", dj.set_id)
    got = []

    async def play():
        while not got or got[-1] is not None:
            got.append(await q.get())
    player = asyncio.create_task(play())
    assert dj.opening
    dj.party.host("start")
    await asyncio.to_thread(wait, lambda: dj.nxt is not None, "the next mix")
    first, planned, queue = dj.cur, dj.nxt.track["id"], dj.queue
    assert dj.finish()["ok"] and dj.nxt is None and dj.running and not dj.skip()["ok"] and not dj.reshuffle()["ok"]
    s = dj.state()
    assert s["closing"]["title"] == first.track["title"] and s["closing"]["in"] > 60 and dj.party.info, s["closing"]
    # taken back: the DJ plans on
    assert dj.keep_playing()["ok"] and dj.state()["closing"] is None
    await asyncio.to_thread(wait, lambda: dj.nxt is not None, "a new plan")
    # stopped in the middle of a mix: the song coming in is the last one, and plays to its end
    start, coming = dj.nxt_info["t_start"], dj.nxt
    await asyncio.to_thread(ahead, dj, start + 1 - dj._heard_t() - J.DELAY_S)
    assert dj.finish()["ok"] and dj.nxt is coming
    dj.queue_op("add", planned)
    end = coming.out_end
    await asyncio.to_thread(ahead, dj, end - 3 - dj._heard_t())
    assert dj.running and dj.party.info and dj.cur is None and dj.set_tracks == 2, "not over for listeners yet"
    await asyncio.sleep(1)
    assert dj.running
    await asyncio.to_thread(wait, lambda: not dj.running, "the set ends", 12)
    assert dj.party.info is None and not dj.closing and dj.ended_at > 0
    await asyncio.wait_for(player, 3)
    dj.unsubscribe(lid)


async def test_who_starts(dj):
    """Only Start DJ and a speaker with the key start a set; nothing that reconnects by itself does."""
    old = dj.set_id
    assert await listen(dj, "one") is None and await listen(dj, None) is None and await listen(dj, "one", "1") is None
    assert await listen(dj, None, key=True) is None  # a speaker that reconnects right after Stop DJ
    dj.ended_at -= J.QUIET_S + 1
    lid, _, _ = await listen(dj, None, key=True)  # one switched on later
    assert dj.running and not dj.opening
    dj.unsubscribe(lid)
    dj._stop()
    assert await listen(dj, "one") is None and await listen(dj, "one", old) is None  # the address of an earlier press
    lid, _, _ = await listen(dj, "two", dj.set_id)
    assert dj.opening and not dj.closing
    dj.unsubscribe(lid)
    dj._stop()


if __name__ == "__main__":
    test_pace()
    print("ok  the pace of a warm-up")
    lib = library.Library()
    dj_ = J.DJ(lib)
    lib.start()
    wait(lambda: lib._cands is not None and len(lib.candidates()) >= 6, "songs analysed", 150)
    asyncio.run(test_stop(dj_))
    print("ok  the last song, then the end")
    asyncio.run(test_who_starts(dj_))
    print("ok  who can start a set")
    print("ALL OK")
    os._exit(0)
