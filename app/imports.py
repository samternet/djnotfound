"""YouTube imports: paste a link, the song is downloaded, analysed, split into stems, queued, played, then deleted.
A playlist link becomes up to 20 songs; they are "parked" and only the next AHEAD of them are fetched.

Everything of an import sits in IMPORTS_DIR (audio/ and work/), never in the music folder, the stems folder or the
tracks table. The only list is the imports table; its ids start at ID0 and are never reused.
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import parse_qs, urlsplit

import numpy as np

from . import config
from . import genres as G
from . import prefs

log = logging.getLogger("dj.imports")

ID0 = 1_000_000_000
KEEP_S = 12 * 3600        # unplayed songs, counted from when the stream stopped, and failed ones
STEMS_WAIT_S = 300        # after this long without stems the song joins the queue without them
OFF_DECK_S = 20           # used and off the decks this long: delete
MAX_WAITING = 20
AHEAD = 3                 # songs of a playlist that are ready or being prepared
AHEAD_RANDOM = 4          # the same for a Random playlist: the DJ picks the closest tempo among them
MAX_PARKED = 100
AUDIO, WORK = os.path.join(config.IMPORTS_DIR, "audio"), os.path.join(config.IMPORTS_DIR, "work")
EXTS = ("opus", "m4a", "ogg", "mp3", "webm")
ACTIVE = ("waiting", "downloading", "analysing", "splitting")
COLS = ("id", "video_id", "title", "artist", "duration", "path", "mtime", "family", "state", "percent", "error",
        "created_at", "state_at", "ready_at", "playlist", "pl_title", "skipped", "shuffle")

SCHEMA = """
CREATE TABLE IF NOT EXISTS imports (
  id INTEGER PRIMARY KEY AUTOINCREMENT, video_id TEXT NOT NULL, title TEXT, artist TEXT, duration REAL,
  path TEXT, mtime REAL, family TEXT, state TEXT NOT NULL, percent INTEGER, error TEXT,
  created_at REAL, state_at REAL, ready_at REAL
);
"""
HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be"}
VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
LIST_ID = re.compile(r"[A-Za-z0-9_-]{10,80}")


def is_import(tid) -> bool:
    return isinstance(tid, int) and tid >= ID0


def _split(link: str):
    """A YouTube link's parts, or None."""
    link = (link or "").strip()
    try:
        u = urlsplit(link if "://" in link else "https://" + link)
        host = (u.hostname or "").lower()
    except ValueError:
        return None
    if u.scheme not in ("http", "https") or host not in HOSTS:
        return None
    return u, host


def list_id(link: str) -> str | None:
    """The playlist of a YouTube link, or None. YouTube's endless mixes (RD...) don't count, its own charts do."""
    s = _split(link)
    v = (parse_qs(s[0].query).get("list") or [""])[0] if s else ""
    return v if LIST_ID.fullmatch(v) and (not v.startswith("RD") or v.startswith("RDCLAK")) else None


def video_id(link: str) -> str | None:
    """The video of a YouTube link, or None."""
    s = _split(link)
    if s is None:
        return None
    u, host = s
    parts = [p for p in u.path.split("/") if p]
    if host == "youtu.be":
        v = parts[0] if parts else ""
    elif parts[:1] == ["watch"]:
        v = (parse_qs(u.query).get("v") or [""])[0]
    elif len(parts) >= 2 and parts[0] in ("shorts", "live", "embed"):
        v = parts[1]
    else:
        v = ""
    return v if VIDEO_ID.fullmatch(v) else None


class Imports:
    def __init__(self, lib):
        self.lib = lib
        self.dj = None  # set by the DJ
        self.on = False
        self.rows: dict[int, dict] = {}
        self.songs: dict[int, dict] = {}   # playable imports, built like library songs
        self.rev = 0                       # changes with songs
        self.lock = threading.RLock()      # never held while calling the DJ
        self._wake = threading.Event()
        self._free_since: dict[int, float] = {}
        self._cancelled: set[int] = set()  # to delete once off the decks
        self._swept = 0.0
        self._set_on = False
        if not config.IMPORTS_ENABLED:
            return
        try:
            for d in (AUDIO, WORK):
                os.makedirs(d, exist_ok=True)
        except OSError as e:
            log.warning("YouTube imports are off: %s", e)
            return
        with lib.lock:
            lib.db.executescript(SCHEMA)
            have = {r[1] for r in lib.db.execute("PRAGMA table_info(imports)")}
            for c, t in (("playlist", "TEXT"), ("pl_title", "TEXT"), ("skipped", "INTEGER"), ("shuffle", "INTEGER")):
                if c not in have:
                    lib.db.execute(f"ALTER TABLE imports ADD COLUMN {c} {t}")
            if lib.db.execute("SELECT 1 FROM sqlite_sequence WHERE name='imports'").fetchone() is None:
                lib.db.execute("INSERT INTO sqlite_sequence(name, seq) VALUES('imports', ?)", (ID0 - 1,))
            lib.db.commit()
            self.rows = {r["id"]: dict(r) for r in lib.db.execute(f"SELECT {','.join(COLS)} FROM imports ORDER BY id")}
        self.on = True

    def start(self):
        if self.on:
            threading.Thread(target=self._loop, daemon=True, name="imports").start()

    def random_list(self, tid: int) -> str | None:
        """The playlist of a song that was added with Random, else None."""
        r = self.rows.get(tid)
        return r["playlist"] if r and r["shuffle"] else None

    # ------------------------------------------------------------ the list
    def _set(self, r: dict, **kw):
        if "state" in kw:
            kw["state_at"] = time.time()
        r.update(kw)
        with self.lib.lock:
            self.lib.db.execute(f"UPDATE imports SET {','.join(k + '=?' for k in kw)} WHERE id=?", (*kw.values(), r["id"]))
            self.lib.db.commit()

    def _list(self, *states) -> list[dict]:
        with self.lock:
            return [r for r in self.rows.values() if r["state"] in states]

    def view(self) -> list[dict]:
        """The imports that are not in the queue yet, for the page."""
        out = [{k: r.get(k) for k in ("id", "title", "artist", "state", "percent", "error", "no_vpn")}
               for r in self._list("listing", *ACTIVE, "failed")]
        lists: dict[str, dict] = {}  # the parked songs of a playlist are one line
        for r in self._list("parked"):
            p = lists.setdefault(r["playlist"], {"id": r["id"], "title": r["pl_title"], "state": "parked", "count": 0,
                                                 "skipped": r["skipped"], "stuck": self._stuck(r["playlist"])})
            p["count"] += 1
        return out + list(lists.values())

    def coming(self) -> list[dict]:
        """The songs that join the queue later, in order. A Random playlist's order isn't known, so it is left out."""
        return [r for r in self._list(*ACTIVE) + self._list("parked") if not r["shuffle"]]

    def add(self, link: str, order: str = "") -> dict:
        """order, for a playlist link: "" from the start or the linked video, "random", or "one" for just the video."""
        if not self.on:
            return {"ok": False, "reason": "YouTube imports are off"}
        v, pl = video_id(link), list_id(link)
        if order == "one" and v:
            pl = None
        if v is None and pl is None:
            return {"ok": False, "reason": "Paste the link of a YouTube video or playlist"}
        with self.lock:
            for r in self.rows.values():
                if pl and r["playlist"] == pl and r["state"] in ("listing", "parked"):
                    return {"ok": True, "id": r["id"], "note": "That playlist is already on its way"}
                if not pl and r["video_id"] == v and r["state"] in (*ACTIVE, "parked", "queued"):
                    return {"ok": True, "id": r["id"], "note": "That song is already on its way"}
            if len(self._list("parked")) + 20 * len(self._list("listing")) >= MAX_PARKED and pl:
                return {"ok": False, "reason": "Enough playlist songs are waiting already"}
            if len(self._list(*ACTIVE)) >= MAX_WAITING:
                return {"ok": False, "reason": f"{MAX_WAITING} songs are already waiting"}
            tid = self._insert(video_id=v or "", state="listing" if pl else "waiting", playlist=pl,
                               shuffle=int(order == "random"))
        self._wake.set()
        return {"ok": True, "id": tid,
                **({"note": "Playlist added. Its songs join your queue a few at a time."} if pl else {})}

    def unpark(self, tid: int):
        """Fetch a playlist's waiting song now, on its own (a guest asked for it)."""
        with self.lock:
            r = self.rows.get(tid)
            if r and r["state"] == "parked":
                self._set(r, state="waiting", playlist=None, shuffle=0)
        self._wake.set()

    def _insert(self, **kw) -> int:
        now = time.time()
        r = {**dict.fromkeys(COLS), "percent": 0, "created_at": now, "state_at": now, "ready_at": now, **kw}
        with self.lib.lock:
            r["id"] = self.lib.db.execute(f"INSERT INTO imports({','.join(COLS)}) VALUES({','.join('?' * len(COLS))})",
                                          tuple(r[c] for c in COLS)).lastrowid
            self.lib.db.commit()
        self.rows[r["id"]] = r
        return r["id"]

    def retry(self, tid: int) -> bool:
        with self.lock:
            r = self.rows.get(tid)
            if r is None or r["state"] != "failed":
                return False
            self._set(r, state="listing" if r["playlist"] and not r["pl_title"] else "waiting", percent=0, error=None)
        self._wake.set()
        return True

    def cancel(self, tid: int) -> str | None:
        """Delete an import now, or once it is off the decks. Returns "now", "later" or None (unknown)."""
        r = self.rows.get(tid)
        if r is None or r["state"] == "deleting":
            return None
        if r["state"] == "parked":  # the page shows a playlist's waiting songs as one line
            for x in self._list("parked"):
                if x["playlist"] == r["playlist"]:
                    self._drop(x)
            return "now"
        self.dj.queue_op("remove", tid)
        if self.dj.on_deck(tid):
            self._cancelled.add(tid)
            return "later"  # the loop deletes it once it is off the decks
        self._drop(r)
        self._wake.set()
        return "now"

    def clear(self):
        """The queue was cleared: the rest of a playlist goes too."""
        for r in self._list("listing", "parked", *ACTIVE):
            if r["playlist"]:
                self._drop(r)

    # ------------------------------------------------------------ the steps
    def _loop(self):
        if self._list("playing"):  # a set was on: the 12 hours start now
            for r in self._list("queued", "parked", "playing"):
                self._set(r, ready_at=time.time())
        for r in self._list("playing") + self._list("queued"):  # "playing": the restart cut it off
            self._queue(r, r["ready_at"])
        while True:
            try:
                self._tick()
            except Exception:  # noqa: BLE001
                log.exception("imports loop")
                time.sleep(5)
            busy = self._list("listing", "parked", *ACTIVE, "queued", "playing", "deleting")
            self._wake.wait(1.0 if busy else 60.0)
            self._wake.clear()

    def _tick(self):
        now = time.time()
        on, was = self.dj.running, self._set_on
        self._set_on = on
        if was and not on:  # the stream stopped: the 12 hours start now
            for r in self._list("queued", "parked"):
                self._set(r, ready_at=now)
        for r in self._list("listing")[:1]:
            self._read_list(r, now)
        for r in self._list("parked"):
            if not on and now - r["ready_at"] > KEEP_S:
                self._drop(r)
        self._top_up()
        down = self._list("downloading") or self._list("waiting")
        if down:
            self._download(down[0], now)
        if self._list("analysing"):
            self.lib.analysis_wake.set()
        for r in self._list("splitting"):
            base = os.path.join(WORK, str(r["id"]))
            if os.path.exists(base + ".done"):
                self._queue(r)
            elif os.path.exists(base + ".error") or now - r["state_at"] > STEMS_WAIT_S:
                log.warning("import %d: no stems, queued without them", r["id"])
                self._queue(r)
        for tid in reversed(self.dj.take_cut()):
            self._requeue(tid)
        for r in self._list("queued", "playing"):
            self._used(r, now)
        for r in self._list("failed"):
            if now - r["state_at"] > KEEP_S:
                self._drop(r)
        for r in self._list("deleting"):
            self._delete(r, now)
        if now - self._swept > KEEP_S:
            self._swept = now
            self._sweep()

    def _way(self) -> dict:
        """What the Settings page says about the VPN."""
        p = prefs.load(self.lib)
        return {"vpn": p["vpn"], "strict": p["vpn_strict"]}

    def vpn(self, test: bool = False) -> dict:
        """Which VPN the downloader has ({"kind": "", "own" or "built-in"}), or a try of it. {} = the downloader doesn't answer."""
        try:
            return self._call("GET", "/vpn/test" if test else "/vpn", timeout=70 if test else 3) or {}
        except (OSError, ValueError) as e:
            log.warning("downloader not reachable: %s", e)
            return {}

    def _call(self, method: str, path: str, body: dict | None = None, timeout: float = 5) -> dict | None:
        req = urllib.request.Request(config.IMPORTER_URL + path, method=method,
                                     data=json.dumps(body).encode() if body else None)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as f:
                return json.load(f)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            raise

    def _stuck(self, pl: str) -> bool:
        """The last 3 songs of the playlist all failed: YouTube is refusing, so don't run through the rest."""
        with self.lock:
            last = [r["state"] for r in self.rows.values() if r["playlist"] == pl and r["state"] not in ("parked", "deleting")]
        return last[-3:] == ["failed"] * 3

    def _top_up(self):
        """Fetch the next songs of a playlist while fewer than AHEAD (Random: AHEAD_RANDOM) are ready or on their way."""
        n = sum(1 for r in self._list(*ACTIVE, "queued") if r["playlist"])
        for r in self._list("parked"):
            if n >= (AHEAD_RANDOM if r["shuffle"] else AHEAD):
                break
            if not self._stuck(r["playlist"]):
                with self.lock:
                    if r["state"] == "parked":
                        self._set(r, state="waiting")
                        n += 1

    def _read_list(self, r: dict, now: float):
        """Turn a playlist link into parked songs."""
        try:
            j = self._call("GET", f"/jobs/{r['id']}") \
                or self._call("POST", "/jobs", {"id": r["id"], "video_id": r["video_id"], "playlist": r["playlist"],
                                             "shuffle": bool(r["shuffle"]), **self._way()})
            if j["state"] not in ("failed", "done"):
                return
            self._call("DELETE", f"/jobs/{r['id']}")
        except (OSError, ValueError) as e:
            if now - r["state_at"] > 120:
                log.warning("downloader not reachable: %s", e)
                self._fail(r, "The downloader isn't running")
            return
        if j["state"] == "failed" and not r["video_id"]:
            return self._fail(r, j.get("error") or "This playlist couldn't be read")
        with self.lock:
            if r["state"] != "listing":  # cancelled meanwhile
                return
            if j["state"] == "failed":  # the link names a video too: take that one
                return self._set(r, state="waiting", playlist=None)
            known = {x["video_id"] for x in self._list("parked", *ACTIVE, "queued")}
            for e in j["entries"]:
                if VIDEO_ID.fullmatch(e["video_id"]) and e["video_id"] not in known:
                    self._insert(**{k: e[k] for k in ("video_id", "title", "artist", "duration")}, state="parked",
                                 shuffle=r["shuffle"], playlist=r["playlist"], pl_title=j["title"] or "YouTube playlist", skipped=j["skipped"])
        log.info("playlist %s: %d songs, %d too long", r["playlist"], len(j["entries"]), j["skipped"])
        self._drop(r)

    def _download(self, r: dict, now: float):
        try:
            j = self._call("GET", f"/jobs/{r['id']}") if r["state"] == "downloading" else None
            if j is None:  # new, or the downloader restarted
                j = self._call("POST", "/jobs", {"id": r["id"], "video_id": r["video_id"], **self._way()})
                with self.lock:
                    if r["state"] == "waiting":
                        self._set(r, state="downloading")
        except (OSError, ValueError) as e:
            if now - r["state_at"] > 120:
                log.warning("downloader not reachable: %s", e)
                self._fail(r, "The downloader isn't running")
            return
        new = {k: j[k] for k in ("title", "artist", "duration", "percent") if j.get(k) is not None and j[k] != r[k]}
        with self.lock:
            if r["state"] != "downloading":  # cancelled meanwhile
                return
            r["no_vpn"] = j.get("via") == "home"  # shown on the page, not stored
            if new:
                self._set(r, **new)
        if j["state"] == "failed":
            self._fail(r, j.get("error") or "YouTube download failed")
        elif j["state"] == "done":
            path = os.path.join(AUDIO, f"{r['id']}.{j['ext']}")
            if j["ext"] not in EXTS or not os.path.isfile(path):
                return self._fail(r, "YouTube download failed")
            with self.lock:
                self._set(r, state="analysing", path=path, mtime=os.path.getmtime(path))
        if j["state"] in ("failed", "done"):
            try:
                self._call("DELETE", f"/jobs/{r['id']}")
            except OSError:
                pass

    def analyse(self, submit) -> bool:
        """Called by the library's analysis loop: analyse the oldest import. False = nothing to do."""
        todo = self._list("analysing")
        if not todo:
            return False
        r = todo[0]
        try:
            res, err = submit(r["path"])
        except Exception as e:  # noqa: BLE001  (the analysis process died)
            res, err = None, str(e)[:300]
        with self.lock:
            if r["state"] != "analysing":  # cancelled meanwhile
                return True
            if res is None:
                log.info("import %d: analysis failed: %s", r["id"], err)
            else:
                tmp = os.path.join(WORK, f"{r['id']}.analysis.tmp")
                with open(tmp, "w") as f:
                    json.dump(res, f, separators=(",", ":"))
                os.replace(tmp, os.path.join(WORK, f"{r['id']}.analysis.json"))
                self._set(r, state="splitting")
        if res is None:
            self._fail(r, "This song couldn't be analysed")
        self._wake.set()
        return True

    def _family(self, r: dict, bpm: float) -> str:
        """Genre by sound: the vote of the 15 library songs that sound most like it."""
        base = os.path.join(WORK, str(r["id"]))
        try:
            e = np.load(base + ".emb.npy").astype(np.float32)
            fam = {t["id"]: t.get("family") for t in self.lib.candidates()}
            known = [(k, v[2]) for k, v in list(self.lib._sound_cache.items()) if fam.get(k) not in (None, G.UNKNOWN)]
            m = np.stack([x for _, x in known])
            mean = m.mean(axis=0)
            m = m - mean
            m /= np.linalg.norm(m, axis=1, keepdims=True) + 1e-9
            e = e / (np.linalg.norm(e) + 1e-9) - mean
            sims = m @ (e / (np.linalg.norm(e) + 1e-9))
        except (OSError, ValueError):
            return G.UNKNOWN
        votes: dict[str, float] = {}
        for i in np.argsort(-sims)[:15]:
            f = fam[known[i][0]]
            if G.tempo_ok(f, bpm):
                votes[f] = votes.get(f, 0.0) + max(0.0, float(sims[i]))
        return max(votes, key=votes.get) if votes else G.UNKNOWN

    def _queue(self, r: dict, ready_at: float | None = None):
        """Build the song like a library song and put it last in the queue."""
        tid = r["id"]
        try:
            with open(os.path.join(WORK, f"{tid}.analysis.json")) as f:
                a = json.load(f)
            fam = r["family"] or self._family(r, a["bpm"])
            d = self.lib.build_song({
                "id": tid, "path": r["path"], "rel": f"YouTube/{r['artist']} - {r['title']}", "folder": "YouTube",
                "title": r["title"], "artist": r["artist"], "album": None, "genre": None, "family": fam, "style": None,
                "genre_src": "sound", "genre_conf": 0.5, "youtube": True}, a, [])
            if not os.path.isfile(r["path"]):
                raise FileNotFoundError(r["path"])
        except Exception:  # noqa: BLE001
            log.exception("import %d could not be prepared", tid)
            return self._fail(r, "This song couldn't be prepared")
        with self.lock:
            if r["state"] not in ("splitting", "queued", "playing"):  # cancelled meanwhile
                return
            self.songs = {**self.songs, tid: d}
            self.rev += 1
            self._set(r, state="queued", family=fam, ready_at=ready_at or time.time())
        self.dj.queue_op("add", tid)
        log.info("import %d queued: %s - %s (%s, %s, %.0f s after the paste)", tid, r["artist"], r["title"], fam,
                 "stems" if d.get("stems") else "no stems", time.time() - r["created_at"])

    def _requeue(self, tid: int):
        """The set stopped while this song was on: put it first in the queue again."""
        with self.lock:
            r = self.rows.get(tid)
            if r is None or r["state"] not in ("queued", "playing") or tid in self._cancelled:
                return
            self._set(r, state="queued")
        self._free_since.pop(tid, None)
        self.dj.queue_op("add", tid, 0)
        log.info("import %d back in the queue: the set stopped while it was on", tid)

    # ------------------------------------------------------------ deleting
    def _used(self, r: dict, now: float):
        tid = r["id"]
        use = self.dj.import_use(tid)  # "deck", "queue" or None
        if r["state"] == "queued" and self.dj.has_played(tid):
            self._set(r, state="playing")
        if use != "deck" and not self.dj.running and r["state"] == "queued" and now - r["ready_at"] > KEEP_S:
            log.info("import %d: not played within 12 h", tid)
            self.cancel(tid)
        elif use is not None:
            self._free_since.pop(tid, None)
        elif now - self._free_since.setdefault(tid, now) > OFF_DECK_S:
            self._drop(r)

    def _fail(self, r: dict, why: str):
        with self.lock:
            if r["state"] == "deleting":
                return
            self._set(r, state="failed", error=why)
        self._remove_files(r["id"])

    def _drop(self, r: dict):
        """Forget an import. Its files go now, and once more later in case the splitter was still writing."""
        tid = r["id"]
        was = r["state"]
        with self.lock:
            self._set(r, state="deleting")
            if tid in self.songs:
                self.songs = {k: v for k, v in self.songs.items() if k != tid}
                self.rev += 1
        self._free_since.pop(tid, None)
        self._cancelled.discard(tid)
        self.lib.forget(tid)
        n = self._remove_files(tid)
        log.info("import %d deleted (was %s, %d files)", tid, was, n)
        if was in ("listing", "waiting", "downloading"):
            try:
                self._call("DELETE", f"/jobs/{tid}")
            except (OSError, ValueError):
                pass

    def _delete(self, r: dict, now: float):
        if now - r["state_at"] < 180:
            return
        self._remove_files(r["id"])
        if self._files(r["id"]):  # still open somewhere: try again
            return
        with self.lock:
            self.rows.pop(r["id"], None)
            with self.lib.lock:
                self.lib.db.execute("DELETE FROM imports WHERE id=?", (r["id"],))
                for t, c in (("label_fix", "tid"), ("genre_fix", "tid"), ("skips", "track_id")):
                    self.lib.db.execute(f"DELETE FROM {t} WHERE {c}=?", (r["id"],))
                self.lib.db.commit()

    @staticmethod
    def _files(tid: int) -> list[str]:
        """The files of one import: only names starting with its id, only in audio/ and work/."""
        if not is_import(tid):
            return []
        out = []
        for d in (AUDIO, WORK):
            try:
                out += [os.path.join(d, n) for n in os.listdir(d) if n.split(".", 1)[0] == str(tid)]
            except OSError:
                pass
        return [p for p in out if os.path.isfile(p)]

    def _remove_files(self, tid: int) -> int:
        n = 0
        for p in self._files(tid):
            try:
                os.remove(p)
                n += 1
            except OSError as e:
                log.warning("import %d: could not delete %s yet: %s", tid, os.path.basename(p), e)
        return n

    def _sweep(self):
        """Once a day: files whose import is no longer listed."""
        ids = set()
        for d in (AUDIO, WORK):
            try:
                ids |= {int(h) for h in (n.split(".", 1)[0] for n in os.listdir(d)) if h.isdigit()}
            except OSError:
                pass
        for tid in ids - set(self.rows):
            if self._remove_files(tid):
                log.info("import %d: leftover files deleted", tid)

    def cover(self, tid: int) -> str | None:
        p = os.path.join(WORK, f"{int(tid)}.cover.jpg")
        return p if os.path.isfile(p) else None
