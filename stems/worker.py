"""dj-stems: the DJ's GPU worker.
1. Listens to every song once (PANNs CNN14, AudioSet) for its genre scores and a sound fingerprint
   (tagger.py), so the DJ can sort untagged songs into genres. Songs without a known genre first.
2. Splits songs into drums, bass, other (synths, keys, pads) and vocals (Demucs htdemucs) and writes
   a loudness map of each, so the DJ can mix part by part: never two vocals or two clashing melodies
   at once, drums-only bridges, built intros. Only the genres in STEMS_GENRES (DJ genre families).

Reads the DJ's track list from its SQLite database (read only), processes the songs whose genre
tag matches STEMS_GENRES, and writes per song into STEMS_DIR:
    <id>.drums.opus, <id>.bass.opus, <id>.vocals.opus   the separated parts
    <id>.other.opus    everything else (original minus the three, so the four add up to the original)
    <id>.json          loudness of each part and of the full mix every HOP seconds
    <id>.map.json      the song map (songmap.py): Beat This! beats and bars, per-beat features of the mix
                       and of every part (kick/snare/hats/cymbals via LarsNet), sections with labels and
                       confidence, exact drops, risers, loops, vocal phrases/hooks/chops
Version 1 (vocals + inst only) songs keep working in the DJ until they are re-separated.
Plus _status.json for the DJ's page. The GPU may be shared with other apps: before
each song it waits until enough VRAM is free, and backs off on out-of-memory.
"""
from __future__ import annotations

import json
import logging
import os
import signal
import sqlite3
import subprocess
import sys
import time
import traceback

import numpy as np
import torch

import songmap
import tagger as tagger_mod
import weights

logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s stems: %(message)s")
log = logging.getLogger("stems")


def _file_log(folder: str):
    """The worker's log also goes to <stems folder>/_worker.log (2 x 2 MB), readable without Docker."""
    from logging.handlers import RotatingFileHandler
    try:
        h = RotatingFileHandler(os.path.join(folder, "_worker.log"), maxBytes=2_000_000, backupCount=1,
                                encoding="utf-8")
        h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        logging.getLogger().addHandler(h)
    except OSError:
        pass

DATA_DIR = os.environ.get("DATA_DIR", "/data")
DB_PATH = os.path.join(DATA_DIR, "dj.db")
STEMS_DIR = os.environ.get("STEMS_DIR", os.path.join(DATA_DIR, "stems"))
GENRES = [g.strip().lower() for g in os.environ.get("STEMS_GENRES", "house").split(",") if g.strip()]
DEVICE = os.environ.get("STEMS_DEVICE", "auto")          # auto | cuda | cpu
MIN_FREE_GB = float(os.environ.get("STEMS_MIN_FREE_GB", "3.0"))
# 2.1: pause GPU work while someone listens to the DJ (it touches this file every few seconds)
LISTENING_FILE = os.path.join(DATA_DIR, "listening")
PAUSE_WHILE_LISTENING = os.environ.get("STEMS_PAUSE_WHILE_LISTENING", "1").lower() not in ("0", "false", "no")
# YouTube imports (app/imports.py): their files live in a folder of their own and they go before everything else,
# one song at a time, also while someone listens (the pause above is for the library's songs)
IMPORTS_WORK = os.path.join(os.environ.get("IMPORTS_DIR", "/imports"), "work")
IMPORTS_WHILE_LISTENING = os.environ.get("STEMS_IMPORTS_WHILE_LISTENING", "1") == "1"
MODEL_NAME = os.environ.get("STEMS_MODEL", "htdemucs")
STEMS = ("drums", "bass", "other", "vocals")
BITRATES = {"drums": "160k", "bass": "96k", "other": "160k", "vocals": "160k"}  # ~ the old two-file size
SR = 44100
HOP = 0.1          # activity map resolution (s)
VERSION = 2
DANCE_FAMILIES = {"house", "techno", "trance", "garage", "disco", "edm", "hard", "dnb", "bass", "afro"}


STATUS_EXTRA: dict = {}
DRUMS_OK = False  # LarsNet loaded: maps made with the frequency split get redone


def status(**kw):
    kw.update(STATUS_EXTRA)
    kw["updated"] = time.time()
    tmp = os.path.join(STEMS_DIR, "_status.json.tmp")
    with open(tmp, "w") as f:
        json.dump(kw, f)
    os.replace(tmp, os.path.join(STEMS_DIR, "_status.json"))


def _rows(sql: str) -> list[dict]:
    if not os.path.exists(DB_PATH):
        return []
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute(sql).fetchall()]
    finally:
        con.close()


def wanted() -> list[dict]:
    """Songs to separate: the DJ's genre family is in STEMS_GENRES (read from its database)."""
    try:
        rows = _rows("SELECT id, path, mtime, genre, family FROM tracks WHERE analysis IS NOT NULL ORDER BY id")
    except sqlite3.OperationalError:  # the DJ has not added genre families yet: by tag
        rows = [dict(r, family=None) for r in _rows("SELECT id, path, mtime, genre FROM tracks ORDER BY id")]
    if "all" in GENRES:
        return rows
    return [r for r in rows if (r["family"] or "") in GENRES or
            (r["family"] is None and any(x in (r["genre"] or "").lower() for x in GENRES))]


def to_listen() -> list[dict]:
    """Songs the genre model has not heard yet: unsorted and dance songs first."""
    try:
        rows = _rows("SELECT id, path, mtime, family FROM tracks WHERE error IS NULL OR error = '' ORDER BY id")
    except sqlite3.OperationalError:
        rows = [dict(r, family=None) for r in _rows("SELECT id, path, mtime FROM tracks ORDER BY id")]
    todo = [r for r in rows if not tagger_mod.done(STEMS_DIR, r) and not failed_recently(r, "genre")]
    first = ("unknown", None, "house", "techno", "trance", "edm", "electronic", "dance_pop")
    todo.sort(key=lambda r: (0 if r["family"] in first else 1, r["id"]))
    return todo


_HEAD_CACHE: dict[str, tuple[float, dict]] = {}


def _json_head(path: str, nbytes: int = 0) -> dict | None:
    """A song's JSON file (only its header fields when nbytes), cached until the file changes."""
    try:
        mt = os.stat(path).st_mtime
    except OSError:
        return None
    c = _HEAD_CACHE.get(path)
    if c and c[0] == mt:
        return c[1]
    try:
        with open(path) as f:
            if nbytes:
                txt = f.read(nbytes)
                cut = txt.find(',"beats"')
                d = json.loads(txt[:cut] + "}") if cut > 0 else json.loads(txt + f.read())
            else:
                full = json.load(f)
                d = {k: full.get(k) for k in ("version", "mtime", "map_version")}
    except (OSError, ValueError):
        return None
    _HEAD_CACHE[path] = (mt, d)
    return d


def done(t: dict) -> bool:
    j = os.path.join(STEMS_DIR, f"{t['id']}.json")
    try:
        d = _json_head(j)
        if d is None:
            return False
        return d.get("version") == VERSION and abs(d.get("mtime", 0) - (t["mtime"] or 0)) < 1 and \
            all(os.path.exists(os.path.join(STEMS_DIR, f"{t['id']}.{k}.opus")) for k in STEMS)
    except Exception:  # noqa: BLE001
        return False


def listening() -> bool:
    try:
        return PAUSE_WHILE_LISTENING and time.time() - os.path.getmtime(LISTENING_FILE) < 30
    except OSError:
        return False


def out_dir(t: dict) -> str:
    return t.get("dir") or STEMS_DIR


MODELS: tuple | None = None  # (Separator, Tagger, Analyzer), once loaded


def do_imports():
    """Split the YouTube imports that are waiting for it."""
    if MODELS is None or not os.path.isdir(IMPORTS_WORK):
        return
    sep, tg, an = MODELS
    while IMPORTS_WHILE_LISTENING or not listening():
        try:
            todo = _rows("SELECT id, path, mtime FROM imports WHERE state='splitting' ORDER BY id")
        except sqlite3.OperationalError:  # the DJ has no imports
            return
        base = ""
        for t in todo:
            base = os.path.join(IMPORTS_WORK, str(t["id"]))
            if not any(os.path.exists(base + e) for e in (".done", ".error")):
                break
        else:
            return
        if sep.free_gb() < MIN_FREE_GB:
            return
        t.update(dir=IMPORTS_WORK, family=None)
        ok = False
        try:
            if os.path.exists(base + ".try"):  # it stopped the worker last time
                raise RuntimeError("the worker stopped on this song")
            open(base + ".try", "w").close()
            status(state="splitting a YouTube song", device=sep.device)
            tagger_mod.process(tg, IMPORTS_WORK, t)
            process(sep, t, an)
            ok = True
        except torch.cuda.OutOfMemoryError:
            torch.cuda.empty_cache()
            log.warning("import %d: out of GPU memory", t["id"])
        except Exception as e:  # noqa: BLE001
            log.warning("import %d failed: %s", t["id"], e)
        try:
            open(base + (".done" if ok else ".error"), "w").close()
            if os.path.exists(base + ".try"):
                os.remove(base + ".try")
        except OSError as e:
            log.warning("import %d: %s", t["id"], e)
            return


def rest(seconds: float):
    """Sleep, but look for an import every 5 s."""
    end = time.time() + seconds
    while time.time() < end:
        do_imports()
        time.sleep(5)


def wait_listeners(**st):
    """2.1: hold off while the DJ has listeners, so the live mix gets the CPU (the cause of "mix is behind")."""
    do_imports()
    if not listening():
        return
    log.info("someone is listening to the DJ: pausing until the set stops")
    while listening():
        status(state="paused while the DJ plays", **st)
        rest(15)
    log.info("DJ idle again: resuming")


WORKING_FILE = os.path.join(STEMS_DIR, "_working.json")


def working(t: dict | None, kind: str = ""):
    """2.2: note the song being worked on. If the container is killed mid-song (out of memory), the next start
    finds this note: the song gets one more try, and is skipped for a week if it kills the worker again."""
    try:
        if t is None:
            if os.path.exists(WORKING_FILE):
                os.remove(WORKING_FILE)
            return
        with open(WORKING_FILE, "w") as f:
            json.dump({"id": t["id"], "path": t["path"], "kind": kind}, f)
    except OSError:
        pass


def recover_crash():
    try:
        with open(WORKING_FILE) as f:
            w = json.load(f)
    except (OSError, ValueError):
        return
    working(None)
    kind = w.get("kind") or ""
    suffix = "." + kind if kind else ""
    crash = os.path.join(STEMS_DIR, f"{w['id']}{suffix}.crash")
    try:
        n = int(open(crash).read() or 0) + 1
    except (OSError, ValueError):
        n = 1
    if n >= 2:
        log.warning("the worker stopped twice on %s (%s, likely out of memory): skipped for a week",
                    w.get("path"), kind or "separation")
        with open(os.path.join(STEMS_DIR, f"{w['id']}{suffix}.error"), "w") as f:
            f.write("worker stopped twice on this song (likely out of memory)")
        try:
            os.remove(crash)
        except OSError:
            pass
    else:
        log.warning("the worker stopped on %s (%s, likely out of memory): trying it once more",
                    w.get("path"), kind or "separation")
        with open(crash, "w") as f:
            f.write(str(n))


def failed_recently(t: dict, kind: str = "") -> bool:
    e = os.path.join(STEMS_DIR, f"{t['id']}{'.' + kind if kind else ''}.error")
    return os.path.exists(e) and time.time() - os.path.getmtime(e) < 7 * 86400


def decode(path: str) -> np.ndarray:
    p = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", path, "-vn", "-ac", "2", "-ar", str(SR),
                        "-f", "f32le", "-"], capture_output=True, timeout=300)
    if p.returncode != 0:
        raise RuntimeError(p.stderr.decode(errors="replace")[-300:])
    return np.frombuffer(p.stdout, np.float32).reshape(-1, 2).T.copy()  # (2, n)


def playing_family() -> str | None:
    """The genre family the DJ is playing now (its 'Play from' setting): its songs get their parts first."""
    try:
        r = _rows("SELECT v FROM settings WHERE k='pool'")
        spec = json.loads(r[0]["v"]) if r else {}
    except (sqlite3.OperationalError, ValueError, IndexError, KeyError):
        return None
    if spec.get("type") == "family":
        return (spec.get("value") or "").split("/")[0] or None
    return None


def has_v1(t: dict) -> bool:
    return os.path.exists(os.path.join(STEMS_DIR, f"{t['id']}.inst.opus"))


def encode(x: np.ndarray, out: str, bitrate: str = "160k"):
    tmp = out + ".tmp.opus"
    p = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "f32le", "-ar", str(SR), "-ac", "2",
                        "-i", "-", "-c:a", "libopus", "-b:a", bitrate, tmp],
                       input=np.ascontiguousarray(x.T, dtype=np.float32).tobytes(), capture_output=True, timeout=300)
    if p.returncode != 0:
        raise RuntimeError(p.stderr.decode(errors="replace")[-300:])
    os.replace(tmp, out)


def rms_db(x: np.ndarray, hop: int) -> list[int]:
    m = x.mean(axis=0)
    n = len(m) // hop
    r = np.sqrt((m[: n * hop].reshape(n, hop) ** 2).mean(axis=1) + 1e-12)
    return [int(round(v)) for v in np.maximum(-99, 20 * np.log10(r))]


class Separator:
    def __init__(self):
        from demucs.pretrained import get_model
        self.model = get_model(MODEL_NAME)
        self.model.eval()
        self.sources = list(self.model.sources)
        want = DEVICE
        if want == "auto":
            want = "cuda" if torch.cuda.is_available() else "cpu"
        if want == "cuda" and not torch.cuda.is_available():
            log.error("STEMS_DEVICE=cuda but no GPU is visible in the container: using the CPU (slow)")
            want = "cpu"
        self.device = want
        if self.device == "cuda":
            log.info("GPU: %s, %.1f GB", torch.cuda.get_device_name(0),
                     torch.cuda.get_device_properties(0).total_memory / 2**30)
        else:
            log.info("separating on the CPU (%d threads)", torch.get_num_threads())

    def free_gb(self) -> float:
        if self.device != "cuda":
            return 99.0
        free, _ = torch.cuda.mem_get_info()
        return free / 2**30

    @torch.no_grad()
    def separate(self, mix: np.ndarray) -> dict[str, np.ndarray]:
        from demucs.apply import apply_model
        wav = torch.from_numpy(mix)
        ref = wav.mean(0)
        mean, std = ref.mean(), ref.std() + 1e-8
        x = ((wav - mean) / std)[None]
        out = apply_model(self.model, x, device=self.device, shifts=1, split=True, overlap=0.25, progress=False)
        res = {k: (out[0, self.sources.index(k)] * std + mean / len(self.sources)).cpu().numpy()
               for k in ("drums", "bass", "vocals")}
        if self.device == "cuda":
            torch.cuda.empty_cache()
        return res


def map_done(t: dict) -> bool:
    j = os.path.join(STEMS_DIR, f"{t['id']}.map.json")
    try:
        d = _json_head(j, 4000)  # the header fields come first: no need to parse the whole map
        if d is None:
            return False
        if DRUMS_OK and d.get("drum_model") == "bands":
            return False
        return d.get("map_version") == songmap.MAP_VERSION and abs(d.get("mtime", 0) - (t["mtime"] or 0)) < 1
    except Exception:  # noqa: BLE001
        return False


class Analyzer:
    """The song-map models: beat tracker (required) and drum splitter (optional)."""

    def __init__(self, device: str):
        import models
        self.beats = models.BeatTracker(device)
        self.drums = None
        self.drum_state = ""
        try:
            weights.fetch_drums()
            self.drums = models.DrumSplitter(device)
        except Exception as e:  # noqa: BLE001
            self.drum_state = f"no LarsNet: {e}"[:300]
        if self.drums is not None:
            self.drum_state = "larsnet"
            log.info("drum splitter ready (LarsNet: kick, snare, toms, hi-hat, cymbals)")
        else:
            log.warning("%s: the song maps split drums by frequency", self.drum_state)


def map_song(an: Analyzer, t: dict, mix: np.ndarray, parts: dict[str, np.ndarray]):
    t0 = time.time()
    beats, downs, prob, act = an.beats(mix, SR)
    dparts = None
    if an.drums is not None:
        try:
            dparts = an.drums(parts["drums"])
        except torch.cuda.OutOfMemoryError:
            torch.cuda.empty_cache()
            log.warning("drum split out of GPU memory on %s: frequency split instead", t["path"])
    fam = t.get("family")
    dance = True if fam in DANCE_FAMILIES else None
    m = songmap.build_map(mix, parts, beats, downs, prob, dparts, family=fam, dance=dance, sr=SR, act=act)
    head = {"map_version": songmap.MAP_VERSION, "id": t["id"], "path": t["path"], "mtime": t["mtime"],
            "beat_model": an.beats.name, "drum_model": an.drums.name if dparts else "bands",
            "secs": round(time.time() - t0, 1)}
    head.update(m)
    base = os.path.join(out_dir(t), str(t["id"]))
    tmp = base + ".map.json.tmp"
    with open(tmp, "w") as f:
        json.dump(head, f, separators=(",", ":"))
    os.replace(tmp, base + ".map.json")
    if os.path.exists(base + ".map.error"):
        os.remove(base + ".map.error")
    log.info("%s: song map in %.1f s (%d bars, %d sections, %s drums)", os.path.basename(t["path"]),
             head["secs"], len(m["bars"]), len(m["sections"]), head["drum_model"])


def map_from_disk(an: Analyzer, t: dict):
    """A song separated before song maps existed: its parts are read back from the Opus files."""
    mix = decode(t["path"])
    base = os.path.join(STEMS_DIR, str(t["id"]))
    parts = {k: decode(f"{base}.{k}.opus") for k in STEMS}
    n = min([mix.shape[1]] + [p.shape[1] for p in parts.values()])
    map_song(an, t, mix[:, :n], {k: v[:, :n] for k, v in parts.items()})


def map_failed(t: dict, kind: str = "map"):
    with open(os.path.join(out_dir(t), f"{t['id']}.{kind}.error"), "w") as f:
        f.write(traceback.format_exc()[-2000:])


def process(sep: Separator, t: dict, an: Analyzer | None = None):
    t0 = time.time()
    mix = decode(t["path"])
    secs = mix.shape[1] / SR
    parts = sep.separate(mix)
    n = min([mix.shape[1]] + [p.shape[1] for p in parts.values()])
    mix = mix[:, :n]
    parts = {k: v[:, :n] for k, v in parts.items()}
    # "other" is the exact rest, so the four parts played together are the original
    parts["other"] = mix - parts["drums"] - parts["bass"] - parts["vocals"]
    base = os.path.join(out_dir(t), str(t["id"]))
    for k in STEMS:
        encode(parts[k], f"{base}.{k}.opus", BITRATES[k])
    hop = int(HOP * SR)
    meta = {"version": VERSION, "id": t["id"], "path": t["path"], "mtime": t["mtime"], "model": MODEL_NAME,
            "device": sep.device, "duration": round(secs, 3), "hop": HOP, "stems": list(STEMS),
            "vocal_db": rms_db(parts["vocals"], hop), "drums_db": rms_db(parts["drums"], hop),
            "bass_db": rms_db(parts["bass"], hop), "other_db": rms_db(parts["other"], hop),
            "mix_db": rms_db(mix, hop), "secs": round(time.time() - t0, 1)}
    tmp = base + ".json.tmp"
    with open(tmp, "w") as f:
        json.dump(meta, f, separators=(",", ":"))
    os.replace(tmp, base + ".json")
    if os.path.exists(base + ".error"):
        os.remove(base + ".error")
    log.info("%s: %.0f s of audio in %.1f s on %s", os.path.basename(t["path"]), secs, meta["secs"], sep.device)
    if an is not None:
        try:
            map_song(an, t, mix, parts)
        except torch.cuda.OutOfMemoryError:
            torch.cuda.empty_cache()
            log.warning("song map out of GPU memory on %s: retried later", t["path"])
        except Exception as e:  # noqa: BLE001
            log.warning("song map failed %s: %s", t["path"], e)
            map_failed(t)


def cleanup_v1():
    """Version 1's instrumental files, once the song has its four parts: removed 15 minutes later, so a
    song the DJ is playing right now with the old files is never cut short."""
    try:
        with os.scandir(STEMS_DIR) as it:
            for e in it:
                if not e.name.endswith(".inst.opus"):
                    continue
                j = os.path.join(STEMS_DIR, e.name[: -len(".inst.opus")] + ".json")
                try:
                    with open(j) as f:
                        v2 = json.load(f).get("version") == VERSION
                    if v2 and time.time() - os.path.getmtime(j) > 900:
                        os.remove(e.path)
                except (OSError, ValueError):
                    pass
    except OSError:
        pass


OLD_STEMS_DIR = os.path.join(DATA_DIR, "stems")
CLEANUP_EVERY_S = 24 * 3600


def migrate_old_dir():
    """Stems used to live inside the DJ's Docker volume: move them to STEMS_DIR (the folder on disk),
    before any separation, so nothing is separated twice."""
    old = OLD_STEMS_DIR
    if os.path.realpath(old) == os.path.realpath(STEMS_DIR) or not os.path.isdir(old):
        return
    names = [n for n in os.listdir(old) if not n.endswith(".tmp") and ".tmp." not in n]
    if not names:
        return
    import shutil
    log.info("moving %d stem files from %s to %s", len(names), old, STEMS_DIR)
    t0, moved = time.time(), 0
    # the vocal/part maps (.json) last: a song only counts as done once its audio files are all there
    names.sort(key=lambda n: (n.endswith(".json"), n))
    for i, n in enumerate(names):
        src, dst = os.path.join(old, n), os.path.join(STEMS_DIR, n)
        try:
            if os.path.exists(dst):
                os.remove(src)
            else:
                shutil.move(src, dst)
                moved += 1
        except OSError as e:
            log.warning("could not move %s: %s", n, e)
        if i % 200 == 0:
            status(state="moving stems", done=i, total=len(names))
    log.info("moved %d files in %.0f s", moved, time.time() - t0)
    try:
        os.rmdir(old)
    except OSError:
        pass


def cleanup_orphans():
    """Once a day: delete the stems and genre files of songs that are no longer in the library (deleted
    in another app or by hand; the DJ notices on its folder rescan). Never more than a fifth at once: a
    missing music drive must not wipe the stems."""
    try:
        rows = _rows("SELECT id, path FROM tracks")
    except sqlite3.Error as e:
        log.warning("cleanup skipped: %s", e)
        return
    if len(rows) < 10:
        return
    lib = {r["id"]: r["path"] for r in rows}
    files: dict[int, list[str]] = {}
    with os.scandir(STEMS_DIR) as it:
        for e in it:
            head = e.name.split(".", 1)[0]
            if head.isdigit() and not e.name.endswith(".tmp"):
                files.setdefault(int(head), []).append(e.name)
    orphans = []
    for tid, names in files.items():
        if tid not in lib:
            orphans.append(tid)
            continue
        for meta in (f"{tid}.json", f"{tid}.genre.json"):  # the same id, now another song: also stale
            if meta in names:
                try:
                    with open(os.path.join(STEMS_DIR, meta)) as f:
                        path = json.load(f).get("path")
                    if path and path != lib[tid]:
                        orphans.append(tid)
                        break
                except (OSError, ValueError):
                    pass
    if not orphans:
        log.info("cleanup: no stems of deleted songs")
        return
    if len(orphans) > max(20, 0.2 * len(files)):
        log.warning("cleanup skipped: %d of %d songs' stems look orphaned (is the music drive missing?)",
                    len(orphans), len(files))
        return
    n = 0
    for tid in orphans:
        for name in files[tid]:
            try:
                os.remove(os.path.join(STEMS_DIR, name))
                n += 1
            except OSError:
                pass
    log.info("cleanup: removed %d files of %d deleted songs", n, len(orphans))


def listen_some(sep: "Separator", tg: "tagger_mod.Tagger", todo: list[dict], total: int, budget_s: float = 120.0) -> int:
    """Genre-listen songs for up to budget_s seconds, then let separation have a turn."""
    t_end = time.time() + budget_s
    n = 0
    for t in todo:
        if time.time() > t_end:
            break
        wait_listeners(device=sep.device, to_listen=len(todo) - n)
        while sep.free_gb() < MIN_FREE_GB:
            status(state="waiting for GPU", device=sep.device, listened=total - len(todo) + n, to_listen=len(todo) - n,
                   free_gb=round(sep.free_gb(), 2), genres=GENRES)
            time.sleep(15)
        try:
            working(t, "genre")
            tagger_mod.process(tg, STEMS_DIR, t)
            working(None)
            n += 1
        except torch.cuda.OutOfMemoryError:
            log.warning("out of GPU memory while listening: backing off 2 min")
            torch.cuda.empty_cache()
            time.sleep(120)
            break
        except Exception as e:  # noqa: BLE001
            log.warning("genre listening failed %s: %s", t["path"], e)
            with open(os.path.join(STEMS_DIR, f"{t['id']}.genre.error"), "w") as f:
                f.write(traceback.format_exc()[-2000:])
    return n


def main():
    os.makedirs(STEMS_DIR, exist_ok=True)
    _file_log(STEMS_DIR)
    try:  # Jellyfin and other players skip a folder holding a file named .ignore: the separated parts never show up as music
        open(os.path.join(STEMS_DIR, ".ignore"), "a").close()
    except OSError:
        pass
    migrate_old_dir()
    recover_crash()
    # a normal stop (rebuild, restart) is not a crash: clear the note on the way out
    signal.signal(signal.SIGTERM, lambda *_: (working(None), sys.exit(0)))
    last_cleanup = 0.0
    log.info("dj-stems starting: genres=%s model=%s device=%s min free VRAM=%.1f GB", GENRES, MODEL_NAME, DEVICE,
             MIN_FREE_GB)
    while True:
        status(state="downloading models")
        try:
            weights.fetch()
            break
        except Exception as e:  # noqa: BLE001
            log.warning("model download failed, trying again in 5 minutes: %s", e)
            status(state="model download failed, trying again soon")
            time.sleep(300)
    status(state="loading model")
    sep = Separator()
    tg = tagger_mod.Tagger(sep.device)
    log.info("genre model ready (%d AudioSet labels)", len(tg.labels))
    an = None
    try:
        an = Analyzer(sep.device)
        log.info("beat tracker ready (%s)", an.beats.name)
        global DRUMS_OK
        DRUMS_OK = an.drums is not None
        STATUS_EXTRA.update(beats=an.beats.name, drums=an.drum_state, map_version=songmap.MAP_VERSION)
    except Exception:  # noqa: BLE001
        log.exception("no beat tracker: song maps are off")
    global MODELS
    MODELS = (sep, tg, an)
    listened_log = time.time()
    while True:
        try:
            do_imports()
            # 1. genre listening comes first (fast, and it decides which songs get stems)
            listen = to_listen()
            if listen:
                n_all = len(listen)
                status(state="listening for genres", device=sep.device, to_listen=n_all,
                       current=os.path.basename(listen[0]["path"]), genres=GENRES)
                n = listen_some(sep, tg, listen, n_all)
                if time.time() - listened_log > 300:
                    log.info("genre listening: %d songs to go", n_all - n)
                    listened_log = time.time()
                if n_all - n > 0:
                    continue
            # 2. song maps for songs already separated (the analysis the DJ is built on): before new separations
            todo_all = wanted()
            fam = playing_family()
            if an is not None:
                maps = [t for t in todo_all if done(t) and not map_done(t) and not failed_recently(t, "map")]
                if maps:
                    maps.sort(key=lambda t: (0 if fam and t.get("family") == fam else 1, t["id"]))
                    total_sep = sum(1 for t in todo_all if done(t))
                    for t in maps[:10]:
                        wait_listeners(device=sep.device, to_map=len(maps))
                        while sep.free_gb() < MIN_FREE_GB:
                            status(state="waiting for GPU", device=sep.device, free_gb=round(sep.free_gb(), 2))
                            time.sleep(15)
                        status(state="mapping", current=os.path.basename(t["path"]), device=sep.device,
                               to_map=len(maps), mapped=total_sep - len(maps), separated=total_sep,
                               total=len(todo_all), genres=GENRES)
                        try:
                            working(t, "map")
                            map_from_disk(an, t)
                            working(None)
                        except torch.cuda.OutOfMemoryError:
                            torch.cuda.empty_cache()
                            log.warning("out of GPU memory mapping %s: backing off 2 min", t["path"])
                            time.sleep(120)
                            break
                        except Exception as e:  # noqa: BLE001
                            log.warning("song map failed %s: %s", t["path"], e)
                            map_failed(t)
                    continue
            # 3. separation
            cleanup_v1()
            if time.time() - last_cleanup > CLEANUP_EVERY_S:
                last_cleanup = time.time()
                cleanup_orphans()
            failed = [t for t in todo_all if not done(t) and failed_recently(t)]
            todo = [t for t in todo_all if not done(t) and not failed_recently(t)]
            # the genre being played first, then songs with no parts at all, then the version-1 upgrades
            todo.sort(key=lambda t: (0 if fam and t.get("family") == fam else 1, has_v1(t)))
            finished = len(todo_all) - len(todo) - len(failed)
            if not todo:
                working(None)
                status(state="idle", device=sep.device, total=len(todo_all), done=finished, failed=len(failed),
                       genres=GENRES)
                rest(60)
                continue
            for t in todo[:5]:  # a few songs, then check for new songs to listen to
                waited = 0
                wait_listeners(device=sep.device, total=len(todo_all), done=finished)
                while sep.free_gb() < MIN_FREE_GB:  # someone else is using the GPU: wait our turn
                    status(state="waiting for GPU", device=sep.device, total=len(todo_all), done=finished,
                           free_gb=round(sep.free_gb(), 2), genres=GENRES)
                    if waited % 300 == 0:
                        log.info("waiting: %.1f GB VRAM free, need %.1f", sep.free_gb(), MIN_FREE_GB)
                    time.sleep(15)
                    waited += 15
                status(state="separating", current=os.path.basename(t["path"]), device=sep.device,
                       total=len(todo_all), done=finished, free_gb=round(sep.free_gb(), 2), genres=GENRES)
                try:
                    working(t)
                    process(sep, t, an)
                    working(None)
                    finished += 1
                except torch.cuda.OutOfMemoryError:
                    log.warning("out of GPU memory on %s: backing off 2 min", t["path"])
                    torch.cuda.empty_cache()
                    time.sleep(120)
                except Exception as e:  # noqa: BLE001
                    log.warning("failed %s: %s", t["path"], e)
                    with open(os.path.join(STEMS_DIR, f"{t['id']}.error"), "w") as f:
                        f.write(traceback.format_exc()[-2000:])
        except Exception:  # noqa: BLE001
            log.exception("loop error")
            time.sleep(30)


def songmap_selftest():
    """The song map on a synthetic 4/4 track: kick + bass from bar 8 (a "drop"), hats throughout."""
    sr, bpm = SR, 125.0
    bl = 60 / bpm
    n = int(sr * bl * 4 * 24)
    t = np.arange(n) / sr
    drums = np.zeros(n, np.float32)
    bass = np.zeros(n, np.float32)
    for i in range(int(n / sr / bl)):
        s0 = int(i * bl * sr)
        k = np.arange(min(3000, n - s0))
        if i >= 32:
            drums[s0:s0 + len(k)] += (np.sin(2 * np.pi * 55 * k / sr) * np.exp(-k / 900)).astype(np.float32)
            bass[s0:s0 + int(bl * sr / 2)] += 0.3 * np.sin(2 * np.pi * 41.2 * np.arange(min(int(bl * sr / 2), n - s0))
                                                         / sr).astype(np.float32)
        h0 = s0 + int(bl * sr / 2)
        drums[h0:h0 + 400] += (0.2 * np.random.randn(len(drums[h0:h0 + 400]))).astype(np.float32)
    other = (0.1 * np.sin(2 * np.pi * 220 * t)).astype(np.float32)
    vocals = np.zeros(n, np.float32)
    st = lambda x: np.stack([x, x])  # noqa: E731
    parts = {"drums": st(drums), "bass": st(bass), "other": st(other), "vocals": st(vocals)}
    mix = parts["drums"] + parts["bass"] + parts["other"]
    beats = np.arange(0, n / sr, bl)
    m = songmap.build_map(mix, parts, beats, beats[::4], None, None, family="house", dance=True)
    labs = [(s["bar"], s["label"]) for s in m["sections"]]
    print("song map selftest:", labs, "drops", [d["bar"] for d in m["drops"]])
    assert any(d["bar"] == 8 for d in m["drops"]), "song map missed the synthetic drop"


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "selftest":
        # the models download, load and give sensible answers, on the CPU
        weights.fetch()
        weights.fetch_drums()
        from demucs.pretrained import get_model
        from demucs.apply import apply_model
        m = get_model(MODEL_NAME)
        y = apply_model(m, torch.randn(1, 2, SR), device="cpu", shifts=0, split=True, progress=False)
        print("selftest ok:", list(m.sources), tuple(y.shape))
        tagger_mod.selftest()
        import models
        models.selftest()
        songmap_selftest()
    else:
        main()
