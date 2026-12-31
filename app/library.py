"""Music library: scans the music folder, reads tags with ffprobe, analyses tracks in worker processes (SQLite)."""
from __future__ import annotations

import hashlib
import json
import logging
import multiprocessing
import os
import pickle
import re
import shutil
import sqlite3
import subprocess
import threading
import time
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor, as_completed

import numpy as np

from . import config
from . import genres as G
from .analysis import ANALYSIS_VERSION, SHOW_LABEL, analyze, map_sections, regrid, relabel
from .imports import ID0 as IMPORT_ID
from .imports import WORK, Imports, is_import

log = logging.getLogger("dj.library")

AUDIO_EXT = {".mp3", ".m4a", ".flac", ".opus", ".ogg", ".oga", ".wav", ".aac", ".aiff", ".aif", ".wma", ".alac",
             ".webm", ".weba", ".mka", ".m4b", ".mp4", ".wv", ".ape", ".dsf"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS tracks (
  id INTEGER PRIMARY KEY,
  path TEXT UNIQUE NOT NULL,
  rel TEXT NOT NULL,
  folder TEXT,
  mtime REAL, size INTEGER,
  title TEXT, artist TEXT, album TEXT, genre TEXT, duration REAL,
  analysis TEXT, version INTEGER, error TEXT, analyzed_at REAL
);
CREATE INDEX IF NOT EXISTS tracks_pending ON tracks(version);
CREATE TABLE IF NOT EXISTS plays (
  id INTEGER PRIMARY KEY, track_id INTEGER, played_at REAL, transition TEXT
);
CREATE TABLE IF NOT EXISTS settings (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS mixes (
  id TEXT PRIMARY KEY, played_at REAL, a_id INTEGER, b_id INTEGER, a_title TEXT, b_title TEXT, type TEXT,
  rec TEXT, note TEXT, rating INTEGER, note_at REAL
);
CREATE TABLE IF NOT EXISTS label_fix (
  tid INTEGER, bar INTEGER, map TEXT, label TEXT, at REAL, PRIMARY KEY (tid, bar, map)
);
CREATE TABLE IF NOT EXISTS genre_fix (
  tid INTEGER PRIMARY KEY, value TEXT, at REAL
);
"""
MAP_LABELS = ("intro", "groove", "build", "drop", "breakdown", "outro", "verse", "chorus", "bridge", "break", "full")
DJ_LABELS = ("intro", "groove", "build", "drop", "full", "breakdown", "outro")  # what a section can be corrected to


def _song_no(name: str) -> int | None:
    """The song's number in a file name such as 123.map.json."""
    n = name.split(".", 1)[0]
    return int(n) if n.isdecimal() and n.isascii() and int(n) < IMPORT_ID else None


def _connect() -> sqlite3.Connection:
    os.makedirs(config.DATA_DIR, exist_ok=True)
    c = sqlite3.connect(os.path.join(config.DATA_DIR, "dj.db"), timeout=30, check_same_thread=False)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA synchronous=NORMAL")
    return c


def _probe(path: str) -> dict:
    try:
        p = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries",
                            "format=duration:format_tags:stream_tags", "-of", "json", path],
                           capture_output=True, text=True, timeout=30)
        j = json.loads(p.stdout or "{}")
    except Exception:  # noqa: BLE001
        j = {}
    fmt = j.get("format", {})
    # Ogg (Opus/Vorbis) and some FLACs keep tags on the audio stream, not the container
    tags = {}
    for st in j.get("streams", []) or []:
        tags.update({k.lower(): v for k, v in (st.get("tags") or {}).items()})
    tags.update({k.lower(): v for k, v in (fmt.get("tags") or {}).items()})
    return {
        "title": tags.get("title"),
        "artist": tags.get("artist") or tags.get("album_artist") or tags.get("albumartist"),
        "album": tags.get("album"),
        "genre": tags.get("genre"),
        "duration": float(fmt["duration"]) if fmt.get("duration") else None,
    }


_TRACKNO = re.compile(r"^\d{1,2}(?:\s*[.\-_]\s*|\s+)")


def _fallback_names(rel: str) -> tuple[str, str | None, str | None]:
    """Names for untagged files: 'Artist/Album/01. Title.ext', or loose 'Title - Artist(s).ext'."""
    parts = rel.replace("\\", "/").split("/")
    name = os.path.splitext(parts[-1])[0]
    title = _TRACKNO.sub("", name, count=1).strip() or name
    if len(parts) == 1:
        if " - " in title:  # yt-dlp style downloads: "Title - Artist, Artist"
            t, ar = title.split(" - ", 1)
            return t.strip(), ar.strip(), None
        return title, None, None
    artist = parts[0]
    album = parts[-2] if len(parts) >= 3 else None
    return title, artist, album


def _analyze_job(path: str):
    try:
        return analyze(path), None
    except Exception as e:  # noqa: BLE001
        return None, str(e)[:300]


# ---------------------------------------------------------------- vocal maps (from dj-stems)

VOCAL_REL_DB = -14.0   # vocal stem within 14 dB of the full mix = someone is singing
VOCAL_ABS_DB = -48.0


STEM_REL_DB = {"vocal": -14.0, "drums": -16.0, "bass": -16.0, "other": -14.0}  # "this part is playing"


def vocal_bars(stem_meta: dict, a: dict, per_bar: int = 1, part: str = "vocal") -> list[float]:
    """Share of each bar (per_bar=4: each beat) in which the part is audible, 0..1."""
    hop = stem_meta["hop"]
    v = np.asarray(stem_meta[f"{part}_db"], dtype=float)
    m = np.asarray(stem_meta["mix_db"], dtype=float)
    n = min(len(v), len(m))
    active = ((v[:n] - m[:n]) >= STEM_REL_DB.get(part, VOCAL_REL_DB)) & (v[:n] >= VOCAL_ABS_DB)
    cs = np.concatenate([[0], np.cumsum(active)])
    bl = 4 * 60.0 / a["bpm"] / per_bar
    s = a["downbeat"] + np.arange(a["bars"] * per_bar) * bl
    i0 = np.trunc(s / hop).astype(int)
    i1 = np.trunc((s + bl) / hop).astype(int)
    lo = np.clip(np.maximum(0, i0), 0, n)
    hi = np.clip(np.maximum(i0 + 1, np.minimum(n, i1)), 0, n)
    ln = np.maximum(hi - lo, 0)
    frac = np.where(ln > 0, (cs[hi] - cs[np.minimum(lo, hi)]) / np.maximum(ln, 1), 0.0)
    return [round(float(x), 2) for x in frac]


def beat_db(stem_meta: dict, a: dict) -> list[int]:
    """Loudness of the full mix on each beat of the grid (dB): finds stops and silent beats in a song."""
    hop = stem_meta["hop"]
    m = np.asarray(stem_meta["mix_db"], dtype=float)
    n = len(m)
    cs = np.concatenate([[0.0], np.cumsum(m)])
    bl = 60.0 / a["bpm"]
    s = a["downbeat"] + np.arange(a["bars"] * 4) * bl
    lo = np.clip(np.trunc(s / hop).astype(int), 0, n)
    hi = np.clip(np.trunc((s + bl) / hop).astype(int), 0, n)
    hi = np.maximum(hi, np.minimum(lo + 1, n))
    ln = np.maximum(hi - lo, 1)
    return [int(round(x)) for x in np.where(hi > lo, (cs[hi] - cs[lo]) / ln, -99.0)]


def _low_priority():
    """Background work (analysis, genre sorting) yields the CPU to the live mix."""
    try:
        os.nice(15)
    except OSError:
        pass


def _classify_job(tracks, sound, emb, overrides):
    return G.classify(tracks, sound, emb, overrides=overrides)


class Library:
    def __init__(self):
        self.db = _connect()
        self.db.executescript(SCHEMA)
        cols = {r["name"] for r in self.db.execute("PRAGMA table_info(tracks)")}
        for col, typ in (("family", "TEXT"), ("style", "TEXT"), ("genre_src", "TEXT"), ("genre_conf", "REAL"),
                         ("genre_why", "TEXT")):
            if col not in cols:  # genre families (added later): an old database gets the columns
                self.db.execute(f"ALTER TABLE tracks ADD COLUMN {col} {typ}")
        self.db.commit()
        self.lock = threading.RLock()
        self.scanning = False
        self.scan_progress = {"seen": 0, "probed": 0}
        self.last_scan = 0.0
        self._cands: list[dict] | None = None
        self._cands_at = 0.0
        self._cands_stale = False
        self._cand_rows: dict[int, tuple[tuple, dict]] = {}  # id -> (what it was built from, entry)
        self._cands_busy = threading.Lock()
        self._mt_cache: dict[str, float] = {}  # stems-folder file -> modified time (see _refresh_cands)
        self.cands_progress: dict | None = None  # while the song list is (re)built: {"done", "total"}
        self._cache_saved_at = 0.0
        self._stats_cache: tuple[float, dict] | None = None
        self._mixable: tuple = (None, 0)  # (table state, beat-mixable songs)
        self._mt_full_at = 0.0
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._scan_asked = False
        self._sound_cache: dict[int, tuple[float, dict, np.ndarray]] = {}
        self._genre_sig = None
        self.genre_summary: dict = {}
        # songs deleted from the page go to MUSIC_DIR/.dj-trash once off the decks; hidden from planner and scans
        self.trash_pending: set[int] = set(self.get_setting("trash_pending", []) or [])
        self.trashed: set[str] = set()  # paths of songs deleted since the last scan began
        self.trash_failed: dict[int, str] = {}  # songs that could not be deleted -> why
        self._left: tuple = (0.0, None)  # leftovers(), and when it was worked out
        self.analysis_wake = threading.Event()
        self.imports = Imports(self)  # YouTube songs: never in the tracks table

    def _new_ids(self, n: int) -> list[int]:
        """Numbers for n new songs. Never one that another song had: corrections, covers and stems are kept by number."""
        last = self.get_setting("last_id")
        if last is None:  # the first time: the highest number that anything was kept under
            last = 0
            for t, c in (("tracks", "id"), ("plays", "track_id"), ("mixes", "a_id"), ("mixes", "b_id"), ("label_fix", "tid"), ("genre_fix", "tid"), ("skips", "track_id")):
                try:
                    last = max(last, self.db.execute(f"SELECT MAX({c}) FROM {t} WHERE {c} < ?", (IMPORT_ID,)).fetchone()[0] or 0)
                except sqlite3.OperationalError:  # that table comes later
                    pass
            for d in (config.STEMS_DIR, os.path.join(config.DATA_DIR, "art")):
                try:
                    last = max([last, *(i for n in os.listdir(d) if (i := _song_no(n)) is not None)])
                except OSError:
                    pass
        last = max(last, self.db.execute("SELECT MAX(id) FROM tracks").fetchone()[0] or 0)
        self.set_setting("last_id", last + n)
        return list(range(last + 1, last + n + 1))

    # ------------------------------------------------------------ settings
    def get_setting(self, k: str, default=None):
        with self.lock:
            r = self.db.execute("SELECT v FROM settings WHERE k=?", (k,)).fetchone()
        return json.loads(r["v"]) if r else default

    def set_setting(self, k: str, v):
        with self.lock:
            self.db.execute("INSERT INTO settings(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, json.dumps(v)))
            self.db.commit()

    # ------------------------------------------------------------ scanning
    def start(self):
        threading.Thread(target=self._scan_loop, daemon=True, name="scan").start()
        threading.Thread(target=self._analysis_loop, daemon=True, name="analysis").start()
        threading.Thread(target=self._genre_loop, daemon=True, name="genres").start()
        threading.Thread(target=self._first_song_list, daemon=True, name="songlist").start()  # ready before anyone plays
        self.imports.start()

    # ------------------------------------------------------------ song list kept on disk
    # Building it from scratch takes 2+ minutes, so it is saved and a restart only rebuilds songs that changed.
    @property
    def ready(self) -> bool:
        return self._cands is not None

    def _cache_path(self) -> str:
        return os.path.join(config.DATA_DIR, "songlist.pkl")

    @staticmethod
    def _code_sig() -> str:
        h = hashlib.sha1(str(ANALYSIS_VERSION).encode())
        here = os.path.dirname(os.path.abspath(__file__))
        for name in ("analysis.py", "library.py", "genres.py"):
            try:
                with open(os.path.join(here, name), "rb") as f:
                    h.update(f.read())
            except OSError:
                pass
        return h.hexdigest()

    def _first_song_list(self):
        t0 = time.time()
        try:
            with open(self._cache_path(), "rb") as f:
                saved = pickle.load(f)
            rows = saved["rows"]
            for _key, d in rows.values():  # values the planner caches on a song are worked out again
                for k in [k for k in d["a"] if k.startswith("_")]:
                    del d["a"][k]
            if saved.get("sig") == self._code_sig():
                self._cand_rows = rows
                log.info("song list: %d songs read from disk (%.1f s)", len(rows), time.time() - t0)
            else:
                # from older code: play from it now and rebuild every song in the background
                self._cand_rows = {tid: (None, d) for tid, (_key, d) in rows.items()}
                self._cands, self._cands_at, self._cands_stale = [d for _k, d in rows.values()], 0.0, True
                log.info("song list on disk is from older code: playing from it (%d songs) and rebuilding it in "
                         "the background (%.1f s)", len(rows), time.time() - t0)
        except FileNotFoundError:
            pass
        except Exception:  # noqa: BLE001
            log.exception("could not read the saved song list (building it again)")
        self.candidates()

    def _save_song_list(self):
        tmp = self._cache_path() + ".tmp"
        try:
            rows = dict(self._cand_rows)
            with open(tmp, "wb") as f:
                pickle.dump({"sig": self._code_sig(), "rows": rows}, f, protocol=pickle.HIGHEST_PROTOCOL)
            os.replace(tmp, self._cache_path())
            self._cache_saved_at = time.time()
        except Exception:  # noqa: BLE001  (a song changing while it is saved: try again next time)
            log.debug("song list not saved", exc_info=True)
            try:
                os.remove(tmp)
            except OSError:
                pass

    def request_scan(self):
        self._scan_asked = True  # also during a scan: the next one follows it
        self._wake.set()

    def _scan_loop(self):
        while not self._stop.is_set():
            if self._scan_asked or time.time() - self.last_scan > config.RESCAN_HOURS * 3600:
                self._scan_asked = False
                try:
                    self.scan()
                except Exception:  # noqa: BLE001
                    log.exception("scan failed")
                finally:
                    self.scanning = False
                self.last_scan = time.time()
            if not self._scan_asked:
                self._wake.wait(60)
            self._wake.clear()

    def scan(self):
        root = config.MUSIC_DIR
        self.trashed.clear()  # a file that is there again was put back
        if not os.path.isdir(root):
            log.error("music folder %s not found (check the volume in docker-compose.yml)", root)
            return
        self.scanning = True
        self.scan_progress = {"seen": 0, "probed": 0}
        t0 = time.time()
        with self.lock:
            known = {r["path"]: (r["mtime"], r["size"]) for r in self.db.execute("SELECT path, mtime, size FROM tracks")}
        found: dict[str, tuple[float, int, str]] = {}
        for dirpath, dirs, files in os.walk(root):
            dirs[:] = [d for d in dirs if not d.startswith(".")]
            for f in files:
                if f.startswith(".") or os.path.splitext(f)[1].lower() not in AUDIO_EXT:
                    continue
                full = os.path.join(dirpath, f)
                try:
                    st = os.stat(full)
                except OSError:
                    continue
                found[full] = (st.st_mtime, st.st_size, os.path.relpath(full, root))
                self.scan_progress["seen"] += 1
        gone = [p for p in known if p not in found]
        gone = self._moved(gone, known, found) if gone and found else gone
        changed = [p for p, (m, s, _) in found.items() if known.get(p) != (m, s)]
        log.info("scan: %d files, %d new/changed, %d gone", len(found), len(changed), len(gone))

        def probe(p):
            return p, _probe(p)

        with ThreadPoolExecutor(max_workers=6) as ex:
            batch = []
            lost = self._names_of(gone) if any(p not in known for p in changed) else {}
            for fut in as_completed([ex.submit(probe, p) for p in changed]):
                p, tags = fut.result()
                m, s, rel = found[p]
                t_fb, a_fb, al_fb = _fallback_names(rel)
                folder = rel.replace("\\", "/").split("/")[0] if "/" in rel.replace("\\", "/") else ""
                batch.append((p, rel, folder, m, s, tags["title"] or t_fb, tags["artist"] or a_fb, tags["album"] or al_fb,
                              tags["genre"], tags["duration"]))
                if lost and p not in known and (old := self._same_song(lost, batch[-1])):
                    self._rename(old, p, rel, folder)  # moved and changed: it keeps its number and is analysed again
                    gone.remove(old)
                self.scan_progress["probed"] += 1
                if len(batch) >= 200:
                    self._upsert(batch)
                    batch = []
            self._upsert(batch)
        if gone and (not found or len(gone) > max(50, 0.3 * len(known))):
            # most of the library vanished at once: the drive is not mounted. Keep the songs until it is back.
            log.warning("scan: %d of %d songs missing - is the music drive mounted? Not removing them", len(gone), len(known))
            gone = []
        with self.lock:
            for p in gone:
                r = self.db.execute("SELECT id FROM tracks WHERE path=?", (p,)).fetchone()
                self.db.execute("DELETE FROM tracks WHERE path=?", (p,))
                if r:
                    self._forget(r["id"])
            self.db.commit()
        self._cands_stale = True
        self._left = (0.0, None)
        self.scanning = False
        log.info("scan done in %.0f s", time.time() - t0)

    # ---- files that moved: the same song under another path keeps its number, and with it everything known about it
    def _moved(self, gone: list[str], known: dict, found: dict) -> list[str]:
        """Follows renamed files, which keep their size and time. Changes known; returns the paths that are still gone."""
        def by(paths, of):
            out: dict[tuple, list[str]] = {}
            for p in paths:
                out.setdefault(tuple(of[p][:2]), []).append(p)
            return out
        old, new, n = by(gone, known), by([p for p in found if p not in known], found), 0
        for key, ps in old.items():
            qs = new.get(key, [])
            if len(ps) > 1 or len(qs) > 1:  # several alike: only by their file names
                names = [os.path.basename(p) for p in ps]
                qs = [q for q in qs if names.count(os.path.basename(q)) == 1]
                pairs = [(p, q) for p in ps for q in qs if os.path.basename(p) == os.path.basename(q)]
                pairs = [(p, q) for p, q in pairs if sum(x[0] == p for x in pairs) == 1]
            else:
                pairs = list(zip(ps, qs))
            for p, q in pairs:
                rel = found[q][2]
                self._rename(p, q, rel, rel.replace("\\", "/").split("/")[0] if "/" in rel.replace("\\", "/") else "")
                known[q] = known.pop(p)
                n += 1
        if n:
            log.info("scan: %d songs moved", n)
        return [p for p in gone if p in known]

    def _rename(self, old: str, new: str, rel: str, folder: str):
        with self.lock:
            was = self.db.execute("SELECT rel FROM tracks WHERE path=?", (old,)).fetchone()
            self.db.execute("UPDATE tracks SET path=?, rel=?, folder=? WHERE path=?", (new, rel, folder, old))
            self.db.commit()
        if was and self.get_setting("jingle") == was["rel"]:  # the start-up music goes by its place in the folder
            self.set_setting("jingle", rel)

    def _names_of(self, paths: list[str]) -> dict[tuple, list]:
        """(title, artist) -> [(path, duration)] of songs whose files are gone."""
        out: dict[tuple, list] = {}
        gone = set(paths)
        with self.lock:
            for r in self.db.execute("SELECT path, title, artist, duration FROM tracks"):
                if r["path"] in gone and r["title"] and r["artist"] and r["duration"]:
                    out.setdefault((r["title"], r["artist"]), []).append((r["path"], r["duration"]))
        return out

    @staticmethod
    def _same_song(lost: dict, row: tuple) -> str | None:
        """The gone song that this new file is, by its names and length. Only when there is no doubt."""
        same = [x for x in lost.get((row[5], row[6]), []) if row[9] and abs(x[1] - row[9]) < 0.5]
        if len(same) != 1:
            return None
        lost[(row[5], row[6])].remove(same[0])
        return same[0][0]

    def _forget(self, tid: int):
        """Everything kept for a song that is gone, except its stems (see leftovers) and the history. The caller commits."""
        for t, c in (("label_fix", "tid"), ("genre_fix", "tid"), ("skips", "track_id")):
            try:
                self.db.execute(f"DELETE FROM {t} WHERE {c}=?", (tid,))
            except sqlite3.OperationalError:
                pass
        for ext in ("jpg", "none"):
            try:
                os.remove(os.path.join(config.DATA_DIR, "art", f"{tid}.{ext}"))
            except OSError:
                pass

    # ---- stems of songs that are no longer in the library: they take up a lot of room
    def _leftover_files(self) -> dict[int, list[tuple[str, int]]]:
        with self.lock:
            have = {r[0] for r in self.db.execute("SELECT id FROM tracks")}
        out: dict[int, list] = {}
        if not have:  # an empty library: more likely a fault than the truth
            return out
        with os.scandir(config.STEMS_DIR) as it:
            for e in it:
                i = _song_no(e.name)
                if i is not None and i not in have and not is_import(i) and e.is_file(follow_symlinks=False):
                    out.setdefault(i, []).append((e.path, e.stat(follow_symlinks=False).st_size))
        return out

    def leftovers(self) -> dict:
        if self._left[1] is None or time.time() - self._left[0] > 600:
            try:
                fs = self._leftover_files()
            except OSError:
                fs = {}
            self._left = (time.time(), {"songs": len(fs), "bytes": sum(s for f in fs.values() for _, s in f)})
        return self._left[1]

    def clear_leftovers(self) -> dict:
        """Deletes them for good."""
        n = freed = failed = 0
        for files in self._leftover_files().values():
            for p, size in files:
                try:
                    os.remove(p)
                    freed += size
                    n += 1
                except OSError as e:
                    failed += 1
                    if failed == 1:
                        log.warning("old stems: could not delete %s: %s", p, e)
        log.info("old stems: %d files deleted (%.1f GB), %d failed", n, freed / 1e9, failed)
        self._left = (0.0, None)
        return {"files": n, "bytes": freed, "failed": failed}

    def _upsert(self, rows):
        rows = [r for r in rows if r[0] not in self.trashed]  # deleted while the scan was on
        if not rows:
            return
        with self.lock:
            have = {r[0] for r in self.db.execute("SELECT path FROM tracks")}
            ids = iter(self._new_ids(sum(r[0] not in have for r in rows)))
            rows = [(None if r[0] in have else next(ids), *r) for r in rows]
            self.db.executemany("""
              INSERT INTO tracks(id, path, rel, folder, mtime, size, title, artist, album, genre, duration)
              VALUES (?,?,?,?,?,?,?,?,?,?,?)
              ON CONFLICT(path) DO UPDATE SET rel=excluded.rel, folder=excluded.folder, mtime=excluded.mtime,
                size=excluded.size, title=excluded.title, artist=excluded.artist, album=excluded.album,
                genre=excluded.genre, duration=excluded.duration, analysis=NULL, version=NULL, error=NULL
            """, rows)
            self.db.commit()

    # ------------------------------------------------------------ analysis
    def _pending(self, limit: int) -> list[tuple[int, str]]:
        with self.lock:
            rows = self.db.execute(
                "SELECT id, path FROM tracks WHERE (version IS NULL OR version < ?) AND (error IS NULL OR analyzed_at < ?) "
                "ORDER BY id LIMIT ?", (ANALYSIS_VERSION, time.time() - 7 * 86400, limit)).fetchall()
        return [(r["id"], r["path"]) for r in rows]

    def _analysis_loop(self):
        workers = max(1, config.ANALYSIS_WORKERS)
        # "spawn", not fork: a forked worker inherits open ffmpeg pipes, and whoever waits on them hangs
        with ProcessPoolExecutor(max_workers=workers, mp_context=multiprocessing.get_context("spawn"),
                                 initializer=_low_priority) as ex:
            while not self._stop.is_set():
                self.analysis_wake.clear()
                if self.imports.analyse(lambda p: ex.submit(_analyze_job, p).result()):
                    continue
                todo = self._pending(workers * 4)
                if not todo:
                    self.analysis_wake.wait(20)
                    continue
                futs = {ex.submit(_analyze_job, p): (i, p) for i, p in todo}
                for fut in as_completed(futs):
                    tid, path = futs[fut]
                    try:
                        res, err = fut.result()
                    except Exception as e:  # noqa: BLE001  (worker crashed)
                        res, err = None, f"worker: {e}"[:300]
                    with self.lock:
                        if res is not None:
                            self.db.execute("UPDATE tracks SET analysis=?, version=?, error=NULL, analyzed_at=? WHERE id=?",
                                            (json.dumps(res, separators=(",", ":")), res["version"], time.time(), tid))
                        else:
                            log.info("analysis failed %s: %s", path, err)
                            self.db.execute("UPDATE tracks SET error=?, version=NULL, analyzed_at=? WHERE id=?",
                                            (err, time.time(), tid))
                        self.db.commit()
                self._cands_stale = True

    # ------------------------------------------------------------ genres
    def _genre_loop(self):
        # Sorting runs in its own low-priority process so it can't stall the mix; during a scan it waits for a
        # quiet minute, or at most 10 minutes.
        ex = ProcessPoolExecutor(max_workers=1, mp_context=multiprocessing.get_context("spawn"),
                                 initializer=_low_priority)
        last_sort, seen, seen_at = 0.0, None, 0.0
        while not self._stop.is_set():
            try:
                sig = self._genre_signature()
                now = time.monotonic()
                if sig != seen:
                    seen, seen_at = sig, now
                if sig != self._genre_sig and (now - seen_at >= 60 or now - last_sort >= 600 or not last_sort):
                    self.classify(ex)
                    self._genre_sig, last_sort = sig, time.monotonic()
            except Exception:  # noqa: BLE001
                log.exception("genre sorting failed")
                ex.shutdown(wait=False, cancel_futures=True)
                ex = ProcessPoolExecutor(max_workers=1, mp_context=multiprocessing.get_context("spawn"),
                                         initializer=_low_priority)
            self._stop.wait(30)
        ex.shutdown(wait=False, cancel_futures=True)

    def _genre_signature(self):
        with self.lock:
            r = self.db.execute("SELECT COUNT(*), MAX(id), SUM(version >= ?), MAX(analyzed_at), SUM(family IS NULL) "
                                "FROM tracks", (ANALYSIS_VERSION,)).fetchone()
        n, newest = 0, 0.0
        try:
            with os.scandir(config.STEMS_DIR) as it:
                for e in it:
                    if e.name.endswith(".genre.json"):
                        n += 1
                        newest = max(newest, e.stat().st_mtime)
        except OSError:
            pass
        return tuple(r) + (n, newest) + self._override_mtimes()

    def _sound(self, tid: int) -> tuple[dict, np.ndarray] | None:
        j = os.path.join(config.STEMS_DIR, f"{tid}.genre.json")
        try:
            mt = os.path.getmtime(j)
        except OSError:
            return None
        c = self._sound_cache.get(tid)
        if c and c[0] == mt:
            return c[1], c[2]
        try:
            with open(j) as f:
                labels = json.load(f).get("labels") or {}
            e = np.load(os.path.join(config.STEMS_DIR, f"{tid}.emb.npy")).astype(np.float32)
            e /= np.linalg.norm(e) + 1e-9
        except Exception:  # noqa: BLE001
            return None
        self._sound_cache[tid] = (mt, labels, e)
        return labels, e

    OVERRIDE_FILES = (  # (file in app/, source, why): later files win
        ("genre_lookups.json", "web", "Beatport / Discogs: {label}"),  # looked up online for songs the model got wrong
        ("genre_overrides.json", "you", "your correction"),            # your own corrections always win
    )

    def _overrides(self, tracks: list[dict]) -> dict[int, tuple]:
        """Genre corrections, {"<path in the music folder>": "<genre>"}: online look-ups, then yours."""
        by_rel = {(t["rel"] or "").replace("\\", "/").lower(): t["id"] for t in tracks}
        out: dict[int, tuple] = {}
        for name, src, why in self.OVERRIDE_FILES:
            p = os.path.join(os.path.dirname(__file__), name)
            try:
                with open(p, encoding="utf-8") as f:
                    raw = json.load(f)
            except FileNotFoundError:
                continue
            except Exception:  # noqa: BLE001
                log.exception("could not read %s", p)
                continue
            n = 0
            for rel, label in raw.items():
                tid = by_rel.get(rel.replace("\\", "/").lower())
                fs = G.family_from_label(label) if label else None
                if tid is not None and fs:
                    out[tid] = (fs[0], fs[1], src, why.format(label=label))
                    n += 1
            if raw:
                log.info("genres: %d corrections from %s applied (%d not matched)", n, name, len(raw) - n)
        with self.lock:  # corrections made on the page ("fix genre" on a deck) win over everything
            rows = self.db.execute("SELECT tid, value FROM genre_fix").fetchall()
        for r in rows:
            fs = G.family_from_label(r["value"])
            if fs:
                out[r["tid"]] = (fs[0], fs[1], "you", "your correction")
        return out

    def _override_mtimes(self) -> tuple:
        out = []
        for name, _, _ in self.OVERRIDE_FILES:
            try:
                out.append(os.path.getmtime(os.path.join(os.path.dirname(__file__), name)))
            except OSError:
                out.append(0.0)
        return tuple(out)

    def classify(self, ex=None):
        """Sort every song into a genre family (tags, album/artist votes, the GPU worker's listening)."""
        t0 = time.time()
        with self.lock:
            rows = self.db.execute("SELECT id, rel, artist, title, genre, duration, json_extract(analysis, '$.bpm') bpm "
                                   "FROM tracks").fetchall()
        tracks = [dict(r) for r in rows]
        sound, emb = {}, {}
        for t in tracks:
            s = self._sound(t["id"])
            if s:
                sound[t["id"]], emb[t["id"]] = s
        ov = self._overrides(tracks)
        res = ex.submit(_classify_job, tracks, sound, emb, ov).result(timeout=900) if ex else \
            G.classify(tracks, sound, emb, overrides=ov)
        with self.lock:
            self.db.executemany("UPDATE tracks SET family=?, style=?, genre_src=?, genre_conf=?, genre_why=? WHERE id=?",
                                [(r["family"], r["style"], r["src"], r["conf"], (r["why"] or "")[:200], tid)
                                 for tid, r in res.items()])
            self.db.commit()
        fams = {}
        srcs = {}
        for r in res.values():
            fams[r["family"]] = fams.get(r["family"], 0) + 1
            srcs[r["src"]] = srcs.get(r["src"], 0) + 1
        self.genre_summary = {"sorted": len(res) - fams.get(G.UNKNOWN, 0), "unsorted": fams.get(G.UNKNOWN, 0),
                              "by_sound": srcs.get("sound", 0), "listened": len(sound), "house": fams.get("house", 0)}
        self._cands_stale = True
        log.info("genres: %d songs sorted (%d by sound, %d listened), %d unsorted, house %d (%.1f s)",
                 self.genre_summary["sorted"], self.genre_summary["by_sound"], len(sound),
                 self.genre_summary["unsorted"], self.genre_summary["house"], time.time() - t0)

    # ------------------------------------------------------------ queries
    def loading(self) -> dict:
        """Start-up progress for the page: ready, or how far the song list is."""
        p = self.cands_progress
        return {"ready": self.ready, "done": p["done"] if p else 0, "total": p["total"] if p else 0,
                "scanning": self.scanning}

    def stats(self) -> dict:
        c = self._stats_cache  # the counts read every song's analysis: at most every 10 s
        if c and time.time() - c[0] < 10:
            return {**c[1], "scanning": self.scanning, "scan": self.scan_progress}
        out = self._stats()
        self._stats_cache = (time.time(), out)
        return out

    def _stats(self) -> dict:
        with self.lock:
            r = self.db.execute("""SELECT COUNT(*) n, SUM(version >= ?) done, SUM(error IS NOT NULL) failed,
                MAX(analyzed_at) last FROM tracks""", (ANALYSIS_VERSION,)).fetchone()
            key = tuple(r)
            if self._mixable[0] != key:  # reads every song's analysis: only after one changed
                self._mixable = (key, self.db.execute("""SELECT SUM(version >= ? AND
                    json_extract(analysis,'$.bpm_conf') >= 0.55) FROM tracks""", (ANALYSIS_VERSION,)).fetchone()[0] or 0)
        n, done, failed = r["n"] or 0, r["done"] or 0, r["failed"] or 0
        return {"total": n, "analyzed": done, "failed": failed, "pending": max(0, n - done - failed),
                "beat_mixable": self._mixable[1], "scanning": self.scanning, "scan": self.scan_progress,
                "stems": self.stems_status(), "genres": self.genre_summary}

    # ------------------------------------------------------------ stems
    @staticmethod
    def _stems_dir(tid: int) -> str:
        return WORK if is_import(tid) else config.STEMS_DIR

    def stem_meta(self, tid: int) -> dict | None:
        p = os.path.join(self._stems_dir(tid), f"{tid}.json")
        # not cached: ~0.5 MB per song, and only the song list build reads it (once per song)
        try:
            with open(p) as f:
                return json.load(f)
        except Exception:  # noqa: BLE001
            return None

    def stem_files(self, tid: int) -> dict | None:
        """The song's separated parts: drums/bass/other/vocals (4 stems), or vocals/inst (version 1)."""
        base = os.path.join(self._stems_dir(tid), str(tid))
        four = {k: f"{base}.{k}.opus" for k in ("drums", "bass", "other", "vocals")}
        if all(os.path.exists(p) for p in four.values()):
            return four
        two = {"vocals": f"{base}.vocals.opus", "inst": f"{base}.inst.opus"}
        return two if all(os.path.exists(p) for p in two.values()) else None

    def stems_status(self) -> dict:
        st = {}
        try:
            with open(os.path.join(config.STEMS_DIR, "_status.json")) as f:
                st = json.load(f)
            if time.time() - st.get("updated", 0) > 600:
                st["state"] = "not running"
        except Exception:  # noqa: BLE001
            st = {"state": "not running"}
        return st

    def candidates(self) -> list[dict]:
        """Every analysed song. Never blocks the mixer: an existing list is returned at once, refreshed in the background."""
        if self._cands is None:
            with self._cands_busy:
                if self._cands is None:
                    self._refresh_cands()
            return self._no_trash(self._cands)
        if self._cands_stale or time.time() - self._cands_at > 30:
            if self._cands_busy.acquire(blocking=False):
                def run():
                    try:
                        self._refresh_cands()
                    except Exception:  # noqa: BLE001
                        log.exception("song list refresh failed")
                    finally:
                        self._cands_busy.release()
                threading.Thread(target=run, daemon=True, name="cands").start()
        return self._no_trash(self._cands)

    def _no_trash(self, c: list[dict]) -> list[dict]:
        if not self.trash_pending or c is None:
            return c
        return [t for t in c if t["id"] not in self.trash_pending]

    # ------------------------------------------------------------ deleting songs from the page
    def delete_song(self, tid: int, playing: bool) -> str | None:
        """Move a song to the trash now, or once it is off the decks. Returns "now", "later", "failed" (trash_failed says
        why) or None (unknown song)."""
        with self.lock:
            r = self.db.execute("SELECT path FROM tracks WHERE id=?", (tid,)).fetchone()
        if r is None:
            return None
        if playing:
            self.trash_pending.add(tid)
            self.set_setting("trash_pending", sorted(self.trash_pending))
            log.info("trash: song %d is playing, deleting it when it finishes", tid)
            return "later"
        return "now" if self.trash_now(tid) else "failed"

    def trash_now(self, tid: int) -> bool:
        self.trash_failed.pop(tid, None)
        with self.lock:
            r = self.db.execute("SELECT path, rel FROM tracks WHERE id=?", (tid,)).fetchone()
        if r is not None:
            dest = os.path.join(config.MUSIC_DIR, ".dj-trash", r["rel"])
            try:
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                if os.path.exists(dest):
                    base, ext = os.path.splitext(dest)
                    dest = f"{base}.{int(time.time())}{ext}"
                shutil.move(r["path"], dest)
                log.info("trash: moved %s to %s (empty .dj-trash when sure)", r["rel"], dest)
            except FileNotFoundError:
                log.warning("trash: %s was already gone", r["path"])
            except OSError as e:
                log.error("trash: could not move %s: %s", r["path"], e)
                self.trash_failed[tid] = e.strerror or str(e)
                self._unpend(tid)  # it stays in the library
                return False
            self.trashed.add(r["path"])
            with self.lock:
                self.db.execute("DELETE FROM tracks WHERE id=?", (tid,))
                self._forget(tid)
                self.db.commit()
            self._left = (0.0, None)
            self._cand_rows.pop(tid, None)
            if self._cands is not None:
                self._cands = [t for t in self._cands if t["id"] != tid]
            self._cands_stale = True
        self._unpend(tid)
        return True

    def _unpend(self, tid: int):
        self.trash_pending.discard(tid)
        self.set_setting("trash_pending", sorted(self.trash_pending))

    def build_song(self, d: dict, a: dict, fixes: list | None) -> dict:
        """Make a song playable: d (names, genre) gets its analysis a, corrected by its song map and stems."""
        d["a"] = a
        smap = None
        try:  # the song map's beat grid (on the kicks) replaces the old one, before anything uses it
            if os.path.exists(self.map_path(d["id"])):
                with open(self.map_path(d["id"])) as f:
                    smap = json.load(f)
                if not regrid(d["a"], smap):
                    smap = None
        except Exception:  # noqa: BLE001
            smap = None
            log.exception("regrid failed for %s", d["id"])
        meta = self.stem_meta(d["id"])
        if meta and abs(meta.get("duration", 0) - d["a"]["duration"]) < 2.0:
            d["a"]["vocals"] = vocal_bars(meta, d["a"])
            d["a"]["vocal_beats"] = vocal_bars(meta, d["a"], 4)
            d["a"]["beat_db"] = beat_db(meta, d["a"])
            for part in ("drums", "bass", "other"):  # per-bar maps of the other parts (4-stem songs)
                if f"{part}_db" in meta:
                    d["a"][f"sb_{part}"] = vocal_bars(meta, d["a"], 1, part)
            d["stems"] = self.stem_files(d["id"])
        try:  # section labels (drop, build, breakdown...): the song map's sections, named from what
            # plays in them, else the old 8-bar labels from loudness
            if smap is not None and smap.get("sections"):
                map_sections(d["a"], smap, fixes)
            else:
                relabel(d["a"], d.get("family"))
        except Exception:  # noqa: BLE001
            log.exception("section labels failed for %s", d["id"])
            try:
                relabel(d["a"], d.get("family"))
            except Exception:  # noqa: BLE001
                pass
        d["artist_key"] = (d.get("artist") or "").split(",")[0].split("&")[0].strip().lower()
        return d

    def _refresh_cands(self):
        """Rebuild only the songs that changed (new analysis, genre, or stems) since the last time."""
        self._cands_stale = False
        t0 = time.time()
        cols = "id, path, rel, folder, title, artist, album, genre, family, style, genre_src, genre_conf, analyzed_at"
        with self.lock:
            rows = [dict(r) for r in self.db.execute(f"SELECT {cols} FROM tracks WHERE version >= ?",
                                                     (ANALYSIS_VERSION,)).fetchall()]
        out, todo = [], []
        allfix: dict = {}
        for f in self.label_fixes():  # the listener's section corrections (a change rebuilds that song)
            allfix.setdefault(f["tid"], []).append(f)
        # Stems and maps: one folder listing, file times read only for new names (thousands of checks through
        # Docker's folder sharing took 3-20 s). A full check every 15 minutes catches rewritten files.
        full = time.time() - self._mt_full_at > 900
        try:
            names = set(os.listdir(config.STEMS_DIR))
        except OSError:
            names = set()
        if full:
            self._mt_full_at = time.time()

        def mtime(name: str, path: str) -> float:
            if name not in names:
                self._mt_cache.pop(name, None)
                return 0.0
            if not full and name in self._mt_cache:
                return self._mt_cache[name]
            try:
                m = os.path.getmtime(path)
            except OSError:
                m = 0.0
            self._mt_cache[name] = m
            return m
        for d in rows:
            smt = mtime(f"{d['id']}.json", os.path.join(config.STEMS_DIR, f"{d['id']}.json"))
            mmt = mtime(f"{d['id']}.map.json", self.map_path(d["id"]))
            key = tuple(d.values()) + (smt, mmt, tuple((f["map"], f["bar"], f["label"]) for f in allfix.get(d["id"], [])))
            c = self._cand_rows.get(d["id"])
            if c and c[0] == key:
                out.append(c[1])
            else:
                todo.append((d, key))
                out.append(None)
        if todo:
            ids = [d["id"] for d, _ in todo]
            an = {}
            with self.lock:
                for k in range(0, len(ids), 500):
                    part = ids[k:k + 500]
                    for r in self.db.execute(f"SELECT id, analysis FROM tracks WHERE id IN ({','.join('?' * len(part))})",
                                             part):
                        an[r["id"]] = r["analysis"]
            built = {}
            first = self._cands is None
            if first or len(todo) > 50:
                self.cands_progress = {"done": 0, "total": len(todo)}
            for i, (d, key) in enumerate(todo):
                if self.cands_progress is not None and i % 10 == 0:
                    self.cands_progress = {"done": i, "total": len(todo)}
                d = dict(d)
                d.pop("analyzed_at", None)
                try:
                    a = json.loads(an[d["id"]])
                except Exception:  # noqa: BLE001
                    continue
                self.build_song(d, a, allfix.get(d["id"]))
                self._cand_rows[d["id"]] = (key, d)
                built[d["id"]] = d
            out = [o if o is not None else built.get(d["id"]) for o, d in zip(out, rows)]
            out = [o for o in out if o is not None]
            live = {d["id"] for d in rows}
            for tid in [t for t in self._cand_rows if t not in live]:
                del self._cand_rows[tid]
        self._cands, self._cands_at = out, time.time()
        self.cands_progress = None
        if todo:
            log.info("song list: %d songs, %d rebuilt (%.1f s)", len(out), len(todo), time.time() - t0)
            if len(todo) > 50 or time.time() - self._cache_saved_at > 600:
                self._save_song_list()

    def pool(self, spec: dict | None) -> list[dict]:
        c = self.candidates()
        if not spec or spec.get("type") in (None, "all"):
            return c
        v = str(spec.get("value") or "")
        if spec["type"] in ("family", "genre"):  # "genre" = old saved setting (a raw tag): mapped to its family
            fs = G.family_from_label(v)
            if not fs:
                return []
            fam, style = fs
            out = [t for t in c if t.get("family") == fam and (not style or t.get("style") == style)]
            if G.FAMILIES.get(fam, {}).get("dance"):  # interludes and snippets are not DJ material
                out = [t for t in out if t["a"]["duration"] >= 100]
            return out
        if spec["type"] == "folder":
            v = v.lower()
            if not v:  # loose files directly in the music folder
                return [t for t in c if "/" not in t["rel"].replace("\\", "/")]
            return [t for t in c if t["rel"].replace("\\", "/").lower().startswith(v.rstrip("/") + "/")]
        return c

    def facets(self) -> dict:
        fams: dict[str, dict] = {}
        folders: dict[str, int] = {}
        for t in self.candidates():
            f = t.get("family") or G.UNKNOWN
            d = fams.setdefault(f, {"key": f, "label": G.label(f), "count": 0, "styles": {}})
            d["count"] += 1
            if t.get("style"):
                d["styles"][t["style"]] = d["styles"].get(t["style"], 0) + 1
            folders[t.get("folder") or ""] = folders.get(t.get("folder") or "", 0) + 1
        order = list(G.FAMILIES) + [G.UNKNOWN]
        out = []
        for f in sorted(fams, key=lambda x: order.index(x) if x in order else 99):
            d = fams[f]
            d["styles"] = [{"key": f"{f}/{s}", "label": G.label(f, s), "count": n}
                           for s, n in sorted(d["styles"].items(), key=lambda kv: -kv[1]) if n >= 3]
            d["dance"] = G.FAMILIES.get(f, {}).get("dance", False)
            out.append(d)
        # a folder needs 10+ songs to be worth a set; smaller ones stay playable through their genre
        return {"families": out,
                "folders": sorted(([f, n] for f, n in folders.items() if n >= 10), key=lambda x: x[0].lower())}

    def track(self, tid: int) -> dict | None:
        with self.lock:
            r = self.db.execute("SELECT id, path, rel, title, artist, album, genre FROM tracks WHERE id=?", (tid,)).fetchone()
        return dict(r) if r else None

    def title_of(self, rel: str) -> str:
        """What to call a file of the music folder on the page."""
        with self.lock:
            r = self.db.execute("SELECT title, artist FROM tracks WHERE rel=?", (rel,)).fetchone()
        return " - ".join(x for x in (r["title"], r["artist"]) if x) if r else os.path.splitext(os.path.basename(rel))[0]

    # ---- song maps (dj-stems writes <id>.map.json) and the listener's label corrections

    def _song(self, tid: int) -> dict | None:
        return self.imports.songs.get(tid) if is_import(tid) else next((c for c in self.candidates() if c["id"] == tid), None)

    def forget(self, tid: int):
        """An import was deleted: drop what the page had cached of it."""
        getattr(self, "_waves", {}).pop(tid, None)

    def map_path(self, tid: int) -> str:
        return os.path.join(self._stems_dir(tid), f"{tid}.map.json")

    def has_map(self, tid: int) -> bool:
        return os.path.exists(self.map_path(tid))

    def song_map(self, tid: int) -> dict | None:
        """The song map, with the current analysis' sections (for comparison) and the corrections."""
        try:
            with open(self.map_path(tid)) as f:
                m = json.load(f)
        except (OSError, ValueError):
            m = None
        cand = self._song(tid)
        old = None
        if cand:
            a = cand["a"]
            bl = 4 * 60.0 / a["bpm"]
            old = {"bpm": a["bpm"], "downbeat": a["downbeat"], "bars": a["bars"], "bar_s": bl,
                   "phrases": [{"bar": p["bar"], "t": round(a["downbeat"] + p["bar"] * bl, 3),
                                "label": p.get("label")} for p in a.get("phrases", [])],
                   "drops": a.get("drops"), "key": a.get("key"), "label_src": a.get("label_src", "old"),
                   # the sections the DJ uses (from the song map, named from what plays in them)
                   "sections": [{"bar": sc["bar"], "mbar": sc["mbar"], "t": round(a["downbeat"] + sc["bar"] * bl, 3),
                                 "bars": sc["bars"], "label": SHOW_LABEL.get(sc["label"], sc["label"]),
                                 "conf": sc.get("conf", 1.0), "fixed": sc.get("fixed", False)}
                                for sc in a.get("sections", [])] if a.get("label_src") == "map" else None}
        if m is None and old is None:
            return None
        t = self.track(tid) or {}
        return {"id": tid, "title": t.get("title"), "artist": t.get("artist"), "map": m, "old": old,
                "fixes": self.label_fixes(tid), "labels": DJ_LABELS}

    def wave(self, tid: int) -> dict | None:
        """Loudness beat by beat (0-100) for the decks' waveform, from the song map; else bar by bar."""
        c = getattr(self, "_waves", None)
        if c is None:
            c = self._waves = {}
        try:
            mt = os.path.getmtime(self.map_path(tid))
        except OSError:
            mt = 0.0
        hit = c.get(tid)
        if hit and hit[0] == mt:
            return hit[1]
        out = None
        try:
            if mt:
                with open(self.map_path(tid)) as f:
                    m = json.load(f)
                mix, bts = m["feat"]["mix"], m["beats"]
                if mix and len(mix) == len(bts):
                    top = sorted(mix)[int(len(mix) * 0.98)]
                    out = {"t": [round(b, 3) for b in bts], "v": [max(0, min(100, round((x - top + 22) / 22 * 100))) for x in mix]}
        except Exception:  # noqa: BLE001
            out = None
        if out is None:
            cand = self._song(tid)
            if cand and cand["a"].get("bar_energy"):
                a = cand["a"]
                bl = 240.0 / a["bpm"]
                out = {"t": [round(a["downbeat"] + k * bl, 3) for k in range(len(a["bar_energy"]))],
                       "v": [max(0, min(100, round((x + 22) / 22 * 100))) for x in a["bar_energy"]]}
        if len(c) > 64:
            c.clear()
        c[tid] = (mt, out)
        return out

    def label_fixes(self, tid: int | None = None) -> list[dict]:
        with self.lock:
            if tid is None:
                rows = self.db.execute("SELECT * FROM label_fix ORDER BY tid, map, bar").fetchall()
            else:
                rows = self.db.execute("SELECT * FROM label_fix WHERE tid=? ORDER BY map, bar", (tid,)).fetchall()
        return [dict(r) for r in rows]

    def set_genre_fix(self, tid: int, value: str) -> str | None:
        """The listener's genre for a song ("house/deep"...; "" removes it): applied at once, kept for later sorts.
        Returns the new label, or None for an unknown genre."""
        fs = G.family_from_label(value) if value else None
        if value and (not fs or fs[1] and fs not in G.STYLES):
            return None
        with self.lock:
            if fs:
                self.db.execute("INSERT OR REPLACE INTO genre_fix(tid, value, at) VALUES(?,?,?)", (tid, value, time.time()))
                self.db.execute("UPDATE tracks SET family=?, style=?, genre_src='you', genre_conf=1.0, "
                                "genre_why='your correction' WHERE id=?", (fs[0], fs[1], tid))
            else:
                self.db.execute("DELETE FROM genre_fix WHERE tid=?", (tid,))
            self.db.commit()
        self._cands_stale = True
        log.info("genre fix: song %d -> %s", tid, value or "(removed, back to automatic at the next sort)")
        return G.label(fs[0], fs[1]) if fs else ""

    def set_label_fix(self, tid: int, bar: int, label: str, which: str = "map"):
        with self.lock:
            if label:
                self.db.execute("INSERT OR REPLACE INTO label_fix(tid, bar, map, label, at) VALUES(?,?,?,?,?)",
                                (tid, bar, which, label, time.time()))
            else:
                self.db.execute("DELETE FROM label_fix WHERE tid=? AND bar=? AND map=?", (tid, bar, which))
            self.db.commit()
        self._cands_stale = True  # the DJ picks the corrected sections up on its next look at the library

    def log_play(self, tid: int, transition: str):
        with self.lock:
            self.db.execute("INSERT INTO plays(track_id, played_at, transition) VALUES(?,?,?)", (tid, time.time(), transition))
            self.db.commit()

    # ---- the listener's notes on each played mix (plus the mix's full plan, to work from later)
    def log_mix(self, rec: dict):
        import json
        with self.lock:
            self.db.execute("INSERT OR IGNORE INTO mixes(id, played_at, a_id, b_id, a_title, b_title, type, rec) "
                            "VALUES(?,?,?,?,?,?,?,?)", (rec["mix_id"], time.time(), rec.get("a_id"), rec.get("b_id"),
                                                       rec.get("a"), rec.get("b"), rec.get("type"),
                                                       json.dumps(rec, ensure_ascii=False)))
            self.db.commit()

    def mix_notes(self, ids: list[str]) -> dict:
        if not ids:
            return {}
        with self.lock:
            rows = self.db.execute(f"SELECT id, note, rating FROM mixes WHERE id IN ({','.join('?' * len(ids))})",
                                   ids).fetchall()
        return {r["id"]: {"note": r["note"] or "", "rating": r["rating"] or 0} for r in rows}

    def set_mix_note(self, mix_id: str, note: str, rating: int) -> bool:
        with self.lock:
            cur = self.db.execute("UPDATE mixes SET note=?, rating=?, note_at=? WHERE id=?",
                                  (note, rating, time.time(), mix_id))
            self.db.commit()
            return cur.rowcount > 0

    def noted_mixes(self, limit: int = 300) -> list[dict]:
        with self.lock:
            rows = self.db.execute("SELECT id, played_at, a_title, b_title, type, note, rating, note_at FROM mixes "
                                   "WHERE (note IS NOT NULL AND note != '') OR rating != 0 "
                                   "ORDER BY played_at DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

    def recent_plays(self, n: int = 80) -> list[dict]:
        with self.lock:
            rows = self.db.execute("SELECT p.track_id id, t.artist FROM plays p LEFT JOIN tracks t ON t.id=p.track_id "
                                   "ORDER BY p.id DESC LIMIT ?", (n,)).fetchall()
        out = [{"id": r["id"], "artist_key": (r["artist"] or "").split(",")[0].split("&")[0].strip().lower()} for r in rows]
        return out[::-1]
