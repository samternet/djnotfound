"""Checks what the library does with songs that move, go, or come back, and with stems nobody needs any more.
Made-up files, no sound is analysed. Needs ffmpeg:  python -m tests.library_test"""
import os
import subprocess
import sys
import tempfile
import time

D = tempfile.mkdtemp()
M, S = D + "/music", D + "/st"
os.environ.update(DATA_DIR=D + "/data", MUSIC_DIR=M, STEMS_DIR=S, EXTRAS="")
for d in (D + "/data/art", M, S):
    os.makedirs(d)
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app import library  # noqa: E402


def make(rel, title, s=3, artist="Someone"):
    p = os.path.join(M, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", f"sine=d={s}", "-metadata", f"title={title}", "-metadata", f"artist={artist}", p], check=True)
    return p


def ids(lib):
    return {r["title"]: r["id"] for r in lib.db.execute("SELECT id, title FROM tracks")}


def analysed(lib):
    lib.db.execute("UPDATE tracks SET analysis='{}', version=99")
    lib.db.commit()


def open_():
    lib = library.Library()
    lib.db.execute("CREATE TABLE IF NOT EXISTS skips (track_id INTEGER, kind TEXT, w REAL, at REAL)")
    return lib


def main():
    for i in range(1, 7):
        make(f"A/{i}.mp3", f"T{i}", 2 + i / 2)
    lib = open_()
    lib.db.execute("INSERT INTO plays(track_id, played_at) VALUES(40, 1), (?, 1)", (library.IMPORT_ID + 5,))
    open(S + "/57.json", "w").write("x" * 1000)
    lib.scan()
    was = ids(lib)
    assert len(was) == 6 and min(was.values()) == 58, was
    print("ok  new songs never get a number that anything was kept under")

    analysed(lib)
    lib.set_genre_fix(was["T1"], "house/deep")
    lib.set_setting("jingle", "A/1.mp3")
    os.rename(M + "/A", M + "/B")
    lib.scan()
    assert ids(lib) == was and lib.track(was["T1"])["path"] == M + "/B/1.mp3" and lib.get_setting("jingle") == "B/1.mp3"
    assert lib.db.execute("SELECT COUNT(*) FROM tracks WHERE version=99").fetchone()[0] == 6
    print("ok  a renamed folder: same numbers, nothing to analyse again")

    os.remove(M + "/B/2.mp3")
    make("C/other name.mp3", "T2", 3)
    os.utime(M + "/C/other name.mp3", (1, 1))
    make("C/3 live.mp3", "T3", 9)
    lib.scan()
    now = ids(lib)
    assert now["T2"] == was["T2"] and lib.track(was["T2"])["rel"] == "C/other name.mp3"
    assert lib.db.execute("SELECT COUNT(*) FROM tracks WHERE title='T3'").fetchone()[0] == 2, "a longer version is another song"
    print("ok  moved with new tags: same number; another version: a song of its own")

    tid = was["T1"]
    open(f"{D}/data/art/{tid}.jpg", "w").close()
    lib.set_label_fix(tid, 1, "drop")
    assert lib.delete_song(tid, False) == "now"
    assert not os.path.exists(f"{D}/data/art/{tid}.jpg") and not lib.label_fixes(tid)
    assert not lib.db.execute("SELECT 1 FROM genre_fix WHERE tid=?", (tid,)).fetchone()
    lib.scan()
    assert "T1" not in ids(lib)
    os.makedirs(M + "/B", exist_ok=True)
    os.rename(M + "/.dj-trash/B/1.mp3", M + "/B/1.mp3")
    lib.scan()
    assert ids(lib)["T1"] > max(was.values()) + 1
    lib = open_()
    lib.scan()
    assert "T1" in ids(lib)
    print("ok  a deleted song leaves nothing behind, and is found again when it is put back")

    real, tid = library.shutil.move, was["T4"]
    library.shutil.move = lambda *a: (_ for _ in ()).throw(OSError(30, "Read-only file system"))
    assert lib.delete_song(tid, False) == "failed" and lib.trash_failed[tid] == "Read-only file system" and "T4" in ids(lib)
    assert lib.delete_song(tid, True) == "later" and tid in lib.trash_pending
    assert not lib.trash_now(tid) and tid not in lib.trash_pending, "it is back in the library"
    library.shutil.move = real
    print("ok  a delete that fails says so")

    n = len(ids(lib))
    os.rename(M, D + "/away")
    lib.scan()
    os.makedirs(M)
    lib.scan()
    assert len(ids(lib)) == n, "an empty folder is a drive that isn't there"
    os.rmdir(M)
    os.rename(D + "/away", M)
    os.remove(M + "/B/6.mp3")
    lib.scan()
    assert len(ids(lib)) == n - 1 and "T6" not in ids(lib)
    print("ok  an empty music folder doesn't empty the library, one missing song goes")

    n = []

    def scan():  # asked again in the middle of a scan, then a scan that fails
        n.append(1)
        lib.scanning = True
        if len(n) == 1:
            lib.request_scan()
        else:
            lib._stop.set()
            raise RuntimeError("made up")
    real, lib.scan = lib.scan, scan
    lib._scan_loop()
    lib.scan = real
    assert len(n) == 2 and not lib.scanning
    print("ok  a rescan asked for during a scan follows it, and a failed one ends")

    from app import server
    real, out = subprocess.run, f"{D}/data/art/9.jpg"

    def slow(cmd, **kw):  # ffmpeg is stopped halfway through the picture
        open(cmd[-1], "w").write("half")
        raise subprocess.TimeoutExpired(cmd, 20)
    subprocess.run = slow
    assert not server._cover_for(M + "/C/3 live.mp3", out) and not os.listdir(f"{D}/data/art")
    subprocess.run = real
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "color=red:s=600x600", "-frames:v", "1", M + "/C/cover.jpg"], check=True)
    assert server._cover_for(M + "/C/3 live.mp3", out) and os.listdir(f"{D}/data/art") == ["9.jpg"]
    assert lib.set_genre_fix(was["T5"], "house/rubbish") is None and lib.set_genre_fix(was["T5"], "house/deep") == "Deep House"
    print("ok  covers are whole or not there; odd genres are refused")

    keep = was["T5"]
    for f in (f"{keep}.json", f"{was['T6']}.vocals.opus", f"{was['T6']}.json", "_status.json", "notes.txt"):
        open(f"{S}/{f}", "w").write("x" * 1000)
    lib._left = (0.0, None)
    assert lib.leftovers() == {"songs": 2, "bytes": 3000}, lib.leftovers()
    assert lib.clear_leftovers() == {"files": 3, "bytes": 3000, "failed": 0} and lib.leftovers()["songs"] == 0
    assert sorted(os.listdir(S)) == sorted([f"{keep}.json", "_status.json", "notes.txt"])
    lib.db.execute("DELETE FROM tracks")
    assert not lib._leftover_files(), "with an empty library nothing is called a leftover"
    print("ok  old stems: only those of songs that left")
    print("ALL OK")


if __name__ == "__main__":
    t0 = time.time()
    main()
    os._exit(0)
