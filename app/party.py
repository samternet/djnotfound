"""Party requests: guests open one fixed address (printed as a QR code) and ask for songs, first come, first served;
a song that enough others hype goes to the front.
The page (requests/) takes requests only while the host has a party on. Each party has a new 6-digit code, shown on the
DJ page; until a guest has typed it, the page gets nothing from here. Then it asks for a name, before it
shows anything of the party.

A request keeps the place it got when it was made ("pos"), also while its YouTube song is still being prepared. The
DJ's queue holds the requests that are ready, in that order, in front of the host's own songs. Everything here runs
under the DJ's lock. When the party ends all guest data is deleted, except each guest's own recap card and the awards:
those stay for RECAP_S, or until the next party starts.
"""
from __future__ import annotations

import hashlib
import hmac
import io
import ipaddress
import logging
import random
import re
import secrets
import threading
import time
from collections import Counter

from . import config, fun, genres as G, prefs
from .imports import ACTIVE, is_import, video_id

log = logging.getLogger("dj.party")

MAX_WAITING = 40           # requests waiting in all. Songs for each guest and the like: app/prefs.py
BURST, BURST_S = 15, 600   # requests one guest can make in this time, cancelled and failed ones too
# How fast one internet address can add songs: a new cookie or a private window doesn't get past this. A whole party
# can share one address (its Wi-Fi), so there is no limit on how many of its songs wait, except MAX_WAITING
ADDR_LIMITS = ((10, 60), (40, 600))
PAGE = 40                  # songs of the library a guest gets at a time
SHOWN = 10                 # songs of the line on the request page
# Wrong codes in 10 minutes from one guest, one internet address (a whole party can share it) and everybody. A guest can
# get a new cookie, so the last two are what stops guessing: at most 1 in 1,000 codes in 10 minutes. The last one leaves
# out addresses that a guest came in from, and the QR code always works
CODE_LIMITS, CODE_S = (8, 40, 1000), 600
JOIN_LIMITS = ((20, 60), (60, 600))  # new guests from one address: a whole party can share it, so this is loose
IN_MAX = 2000              # guests of one party
NEW_S = 180                # a new guest's votes and hypes count after this long, so new cookies in a row win nothing at once
HOME_NETS = [ipaddress.ip_network(n) for n in ("192.168.0.0/16", "10.0.0.0/8", "172.16.0.0/12")]
LOCKED = {"ok": False, "locked": True, "reason": "Reload this page, then enter the party code. Ask the admin for it."}
NAMELESS = {"ok": False, "noname": True, "reason": "Reload this page, then enter your name."}
NEW = "You've just joined. Votes and hypes open after 3 minutes."
CLOSED = {"ok": False, "closed": True, "reason": "Requests are closed right now. They open when the party starts."}
VOTE_S = 40                # guests vote this long on skipping the song
HERE_S = 180               # a guest counts for the vote this long after the page last asked for news
HYPES = 2                  # hypes that take a song to the front, at least; and more than half of the other guests here
VOTED_OFF = 3              # points a guest loses when the others vote their song off; each fire is worth 1
YEAR_FROM, YEAR_TO = 120, 15  # the New Year countdown: seconds the pages know of it before and after midnight
RECAP_S = 24 * 3600       # guests can open their recap card this long after the party
AWAY_S = 1800              # a guest whose page was closed this long at the end had left: a phone that was put away is no proof before
TV_NAMES = 20              # guests' names a TV gets for its jokes
PARTY_MAX_S = 24 * 3600    # a forgotten party ends by itself
# TV screens: a page anyone can open, which shows nothing until the host allows it on the DJ page
TV_WAIT, TV_WAIT_ADDR, TV_MAX = 200, 10, 5  # screens asking at once: in all and from one address; allowed ones
TV_SHOWN, TV_SHOWN_ADDR = 5, 2  # so many of them show on the DJ page, in all and from one address. The host types the number of any other
TV_GONE, TV_ASK_S = 20, 1800  # a screen that stopped asking is forgotten; one that nobody allows gives up
TV_STREAMS = 3  # sound streams of one TV at a time: some browsers open two. A newer one ends the oldest
TV_NO, TV_NO_S = 3, 600       # declined this often in this time, an address's screens no longer show on the DJ page
# Fun on the guests' page. The TV shows the thrown things, so there are limits: for one guest, and for everybody
THROW_LIMITS, THROW_ALL = ((5, 10), (60, 600)), (50, 10)
SHAKE_GAP, SHAKE_FROM, SHAKE_TO = 480, 15, 45  # "shake for the drop": at most this often, and told this long before (s)
GUESS_SHUT, GUESS_SHOW = 10, 40  # the mystery song is out this long before its mix; the answer stays on the page this long
GUEST_ID = re.compile(r"[A-Za-z0-9_-]{22}")
COLS = ("id", "pos", "guest", "name", "tid", "video_id", "title", "artist", "made", "state", "error", "at", "played_at",
        "addr", "pub", "fires", "off", "hypes", "up")
# pub: the guest was told that everyone sees the name; fires: the guests who gave the song one; off: it was voted off; hypes: the guests who hyped it while it waited; up: that took it to the front
SCHEMA = """
CREATE TABLE IF NOT EXISTS requests (
  id INTEGER PRIMARY KEY AUTOINCREMENT, pos REAL, guest TEXT NOT NULL, name TEXT, tid INTEGER NOT NULL, video_id TEXT,
  title TEXT, artist TEXT, made INTEGER, state TEXT NOT NULL, error TEXT, at REAL, played_at REAL
);
"""


def _no(reason: str) -> dict:
    return {"ok": False, "reason": reason}


class Party:
    def __init__(self, dj):
        self.dj, self.lib = dj, dj.lib
        with self.lib.lock:
            self.lib.db.executescript(SCHEMA)
            had = {r[1] for r in self.lib.db.execute("PRAGMA table_info(requests)")}
            for col, kind in (("addr", "TEXT"), ("pub", "INTEGER"), ("fires", "TEXT"), ("off", "INTEGER"), ("hypes", "TEXT"), ("up", "INTEGER")):
                if col not in had:
                    self.lib.db.execute(f"ALTER TABLE requests ADD COLUMN {col} {kind}")
            self.lib.db.commit()
            self.rows = {r["id"]: dict(r) for r in
                         self.lib.db.execute(f"SELECT {','.join(COLS)} FROM requests ORDER BY id")}
        # {"salt", "started", "paused", "code", "key" (in the QR code: opens the page like the code), and guest ids: "in" (gave one of them), "blocked", "unnamed", "tvs": {allowed TV: {"id", "n"}},
        # "names": {guest: name}, "asks": {guest: a name change for the host}} while a party is on, else None
        self.info: dict | None = self.lib.get_setting("party")
        self._recap: dict | None = self.lib.get_setting("recap")  # {"at", "cards": {_key(guest): what its card says}, "awards": [{"title", "name"}], "tvs": [_key(allowed TV)]}
        self._wrong: list[tuple] = []  # wrong codes: (time, guest, address)
        self._joins: list[tuple] = []  # new guests: (time, address)
        self._good: set[str] = set()   # addresses that guests came in from
        self._seen: dict[str, float] = {}  # guest -> when the page last asked
        self._vote: dict | None = None     # {"song", "until", "yes": guest ids, "result"}: one vote for each song
        self._screens: dict[str, dict] = {}  # TVs that ask to be let in: id -> {"id", "n", "addr", "since", "at"}
        self._tv_seen: dict[str, float] = {}  # allowed TV -> when it last asked
        self._tv_off: dict[str, tuple] = {}   # declined or removed TVs: id -> (when, address)
        self._tv_live: dict[str, list] = {}   # TV -> its open sound streams
        self._tv_qr: dict = {}  # by link
        self._throws: list[dict] = []  # what guests threw at the TV: {"n", "what", "name", "guest", "at"}
        self._thrown = 0                  # how many there were in all
        self._guess: dict | None = None  # the mystery song: {"id", "tid", "picks": 3 songs, "by": {guest: pick}, "end": None, "out" or "void", "at"}
        self._told: set[int] = set()     # songs that guests have seen in the line: too late to make a secret of them
        self._shake: dict | None = None  # {"id", "at": the drop's mix time, "ids": guests who shook}
        self._shook = 0.0                 # when the last one was
        self._drop_at: tuple = (0.0, None)  # the next drop's mix time and when it was looked up
        self._bag: list[str] = []        # roasts not used yet
        self._born = time.time()
        if self.info and "in" not in self.info:  # a party from before there were codes
            self.info.update(self._code())
            self._save()
        if self.info and "key" not in self.info:  # ...and before the QR code opened the page
            self.info["key"] = secrets.token_urlsafe(12)
            self._save()
        if self.info and "names" not in self.info:  # ...and before names were fixed
            self.info.update(names={r["guest"]: r["name"] for r in self.rows.values() if r["pub"] and r["name"]}, asks={})
            self._save()
        self._hay: tuple = (None, [], [])  # the library as guests search it
        self._ranks: dict[str, tuple] = {}  # list key -> (the song it follows, song -> fit), the last few
        self._rank_busy = threading.Lock()
        self._line: tuple = (0.0, [])  # the line guests see and when it was made: every phone asks for it
        self._drops: set[int] = set()  # imports to cancel, outside the DJ's lock (it talks to the downloader)
        self._wake = threading.Event()
        threading.Thread(target=self._loop, daemon=True, name="party").start()

    @staticmethod
    def _code() -> dict:
        return {"code": f"{secrets.randbelow(10**6):06d}", "key": secrets.token_urlsafe(12), "in": []}

    # ------------------------------------------------------------ the list
    def _save(self):
        self.lib.set_setting("party", self.info)

    def _set(self, r: dict, **kw):
        r.update(kw)
        self._line = (0.0, [])
        with self.lib.lock:
            self.lib.db.execute(f"UPDATE requests SET {','.join(k + '=?' for k in kw)} WHERE id=?", (*kw.values(), r["id"]))
            self.lib.db.commit()

    def waiting(self) -> list[dict]:
        return sorted((r for r in self.rows.values() if r["state"] == "waiting"), key=lambda r: r["pos"])

    def of(self, tid: int) -> dict | None:
        """The waiting request for a song."""
        return next((r for r in self.rows.values() if r["tid"] == tid and r["state"] == "waiting"), None)

    def _ready(self, r: dict) -> bool:
        return r["tid"] in self.dj.queue

    # ------------------------------------------------------------ called by the DJ
    def slot(self, tid: int) -> int | None:
        """Where a requested song goes in the DJ's queue: behind earlier requests, before the host's songs."""
        me = self.of(tid)
        if me is None:
            return None
        pos = {r["tid"]: r["pos"] for r in self.waiting()}
        i = 0
        for k, q in enumerate(self.dj.queue):
            if pos.get(q, float("inf")) < me["pos"]:
                i = k + 1
        return i

    def moved(self):
        """The host moved songs in the queue: the requests keep that order from now on."""
        rows = [self.of(t) for t in self.dj.queue]
        rows = [r for r in rows if r]
        for r, p in zip(rows, sorted(r["pos"] for r in rows)):
            if r["pos"] != p:
                self._set(r, pos=p)

    def sort(self, queue: list[int]):
        """Put the requests in the queue in their order; the host's songs stay where they are."""
        ids = [r["tid"] for r in self.waiting() if r["tid"] in queue]
        at = [i for i, t in enumerate(queue) if t in ids]
        for i, t in zip(at, ids):
            queue[i] = t

    def on_air(self, tid: int):
        r = self.of(tid)
        if r:
            self._set(r, state="played", played_at=time.time())

    def removed(self, tid: int):
        r = self.of(tid)
        if r:
            self._set(r, state="removed")

    def failed(self, tid: int):
        r = self.of(tid)
        if r:
            self._set(r, state="failed", error="This song's file can't be read")

    def sync(self):
        """Match the requests to the queue: after a restart, a failed download or a deleted song."""
        with self.dj.lock:
            if self.info and time.time() - self.info["started"] > PARTY_MAX_S:
                log.info("party ended by itself")
                self.end()
            if not self.lib.ready:
                return
            songs = None
            for r in self.waiting():
                if r["tid"] in self.dj.queue:
                    continue
                if is_import(r["tid"]):
                    im = self.lib.imports.rows.get(r["tid"])
                    state = im["state"] if im else None
                    if state == "failed":
                        self._set(r, state="failed", error=im["error"] or "This song couldn't be loaded")
                        if r["made"]:
                            self._drop(r["tid"])
                    elif state in (None, "deleting"):
                        self._set(r, state="removed")
                    continue
                songs = songs if songs is not None else self.dj._by_id()
                if r["tid"] in songs:
                    self.dj.queue_op("add", r["tid"])
                else:
                    self._set(r, state="failed", error="This song is no longer in the library")

    def _drop(self, tid: int):
        self._drops.add(tid)
        self._wake.set()

    def _loop(self):
        while True:
            self._wake.wait(2)
            self._wake.clear()
            try:
                for tid in list(self._drops):
                    with self.dj.lock:
                        go = tid in self._drops
                        self._drops.discard(tid)
                    if go:
                        self.lib.imports.cancel(tid)
                self._tally()
                if self._guess and not self._guess["end"]:  # nobody may be asking when the mystery song comes
                    with self.dj.lock:
                        self.lineup()
                if self._recap and time.time() - self._recap["at"] > RECAP_S:
                    self._keep(None)
                if self.info or self.rows:
                    self.sync()
            except Exception:  # noqa: BLE001
                log.exception("party loop")

    # ------------------------------------------------------------ the host (DJ page)
    def host(self, op: str, rid: int = 0) -> dict:
        with self.dj.lock:
            if op == "start":
                if not self.info:
                    self._forget()
                    self._keep(None)
                    self.info = {"salt": secrets.token_urlsafe(9), "started": time.time(), "paused": False, "blocked": [], "names": {}, "asks": {}, "jobs": {}, "right": {}, **self._code()}
                    self._wrong = []
                    self._save()
                    log.info("party started")
                return {"ok": True}
            if not self.info:
                return _no("No party is on")
            if op == "end":
                self.end()
                return {"ok": True}
            if op == "new_code":  # who is in stays in, but for blocked guests: with a new cookie they would need the new code
                gone = set(self.info["blocked"])
                self.info.update({**self._code(), "in": [g for g in self.info["in"] if g not in gone]})
                self._wrong = []
                self._save()
                return {"ok": True}
            if op in ("pause", "resume"):
                self.info["paused"] = op == "pause"
                self._save()
                return {"ok": True}
            if op in ("name_ok", "name_no"):
                gid = next((g for g, a in self.info["asks"].items() if a["id"] == rid and not a["no"]), None)
                if gid is None:
                    return _no("That name change is gone")
                if op == "name_ok":
                    self._name(gid, self.info["asks"][gid]["name"])
                    self.info["unnamed"] = [g for g in self.info.get("unnamed", []) if g != gid]
                self.info["asks"][gid]["no"] = True  # answered; it stays to count this guest's tries
                self._save()
                self._line = (0.0, [])
                return {"ok": True}
            if op in ("tv_ok", "tv_no", "tv_off", "tv_n"):
                return self._tv_host(op, rid)
            r = self.rows.get(rid)
            if r is None:
                return _no("That request is gone")
            if op == "remove":
                self._remove(r)
            elif op == "unname":  # this guest's name is not shown to the others, now and later
                self.info["unnamed"] = [*self.info.get("unnamed", []), r["guest"]]
                self._save()
                self._line = (0.0, [])
            elif op == "block":
                if r["guest"] not in self.info["blocked"]:
                    self.info["blocked"].append(r["guest"])
                    self._save()
                for x in self.waiting():
                    if x["guest"] == r["guest"]:
                        self._remove(x)
            elif op in ("up", "down"):
                w = self.waiting()
                if r in w:
                    i = w.index(r)
                    j = i + (1 if op == "down" else -1)
                    if 0 <= j < len(w):
                        a, b = w[i]["pos"], w[j]["pos"]
                        self._set(w[i], pos=b)
                        self._set(w[j], pos=a)
                        self.dj.queue_op("sort")
            else:
                return _no("unknown op")
            return {"ok": True}

    @staticmethod
    def _key(gid: str) -> str:
        """A guest's id is the key to their page, so only this is kept after the party."""
        return hashlib.sha256(gid.encode()).hexdigest()

    def _keep(self, recap: dict | None):
        self._recap = recap
        self.lib.set_setting("recap", recap)

    def _cards(self) -> dict:
        """The recap card of every guest whose songs played or who gave fires."""
        played = [r for r in self.rows.values() if r["state"] == "played"]
        given = Counter(g for r in played for g in (r["fires"] or "").split())
        n_fires, places, out = lambda r: len((r["fires"] or "").split()), {g: n for n, g, _ in self._places()}, {}
        right = self.info.get("right", {})
        for g in {r["guest"] for r in played} | set(given) | set(right):
            if g in self.info["blocked"]:
                continue
            mine = [r for r in played if r["guest"] == g]
            best = max(mine, key=n_fires, default=None)
            out[self._key(g)] = {"name": "" if self._hidden(g) else self.info["names"].get(g, ""), "songs": len(mine), "fires": sum(map(n_fires, mine)),
                                 "given": given[g], "right": right.get(g, 0), "job": self._job(g), "n": places.get(g), "best": self._names(best)[0] if best and n_fires(best) else None}
        return out

    def _awards(self) -> dict[str, str]:
        """Guest -> award. Each needs one clear winner, and a guest gets one at most."""
        out, now, blocked = {}, time.time(), set(self.info["blocked"])
        played = [r for r in self.rows.values() if r["state"] == "played"]
        songs, earned, off, given = Counter(), Counter(), Counter(), Counter()
        for r in played:
            fires = (r["fires"] or "").split()
            songs[r["guest"]] += 1
            earned[r["guest"]] += len(fires)
            off[r["guest"]] += bool(r["off"])
            given.update(fires)
        gone = Counter()
        if self._here():  # else everybody left, or a forgotten party ended by itself
            gone.update({g: n for g, n in songs.items() if now - self._seen.get(g, self._born) > AWAY_S})
        for title, count, least in (("Carried the dancefloor", earned, 2), ("Most suspicious music taste", off, 1),
                                    ("Requested and ran away", gone, 1), ("Professional hype person", given, 2)):
            best = [(g, n) for g, n in count.most_common() if g not in blocked][:2]
            if best and best[0][1] >= least and (len(best) < 2 or best[1][1] < best[0][1]) and best[0][0] not in out:
                out[best[0][0]] = title
        return out

    def end(self):
        cards, awards = self._cards(), self._awards()
        for g, title in awards.items():
            if self._key(g) in cards:
                cards[self._key(g)]["award"] = title
        self._keep({"at": time.time(), "cards": cards, "awards": [{"title": t, "name": self._shown(g)} for g, t in awards.items()],
                    "tvs": [self._key(t) for t in self.info.get("tvs", {})]})
        for r in self.waiting():
            self._remove(r)
        self.info = None
        self._save()
        self._forget()
        log.info("party over")

    def _forget(self):
        self.rows.clear()
        self._seen.clear()
        self._joins.clear()
        self._good.clear()
        self._screens.clear()
        self._tv_seen.clear()
        self._tv_off.clear()
        self._tv_live.clear()
        self._vote = self._guess = self._shake = None
        self._throws, self._shook = [], 0.0
        self._told.clear()
        self._line = (0.0, [])
        with self.lib.lock:
            self.lib.db.execute("DELETE FROM requests")
            self.lib.db.commit()

    def _remove(self, r: dict):
        """Take a request back. A song the host had already added stays in the queue as the host's."""
        if r["state"] != "waiting":
            return
        self._set(r, state="removed")
        if not r["made"]:
            return
        self.dj.queue_op("remove", r["tid"])
        if is_import(r["tid"]):
            self._drop(r["tid"])

    def _qr_src(self) -> str:
        """Where a page on the home network finds the QR code. It changes with each party, so no page keeps an old one."""
        info = self.info
        return "/api/party/qr.svg?v=" + (hashlib.sha256(info["key"].encode()).hexdigest()[:12] if info else "0")

    @staticmethod
    def home_url(host) -> str | None:
        """The guests' page on the home network, if a page was opened there ("192.168.1.5:9150"). Names, localhost and
        internet addresses give None, so a made-up host can't put a link of its own in the QR code."""
        m = re.fullmatch(r"([0-9.]{7,15})(:[0-9]{1,5})?", host) if isinstance(host, str) else None
        try:
            ip = ipaddress.IPv4Address(m[1]) if m else None
        except ValueError:
            return None
        return f"http://{ip}:{config.HOME_PORT}" if ip and any(ip in n for n in HOME_NETS) else None

    def _link(self, host=None) -> str:
        """What the QR code opens: the home address on a page opened there, else the public one. The key goes after the
        #, which browsers don't send: it stays out of every log on the way."""
        info = self.info
        return (self.home_url(host) or config.PARTY_URL) + (f"/#k={info['key']}" if info else "")

    def qr(self, host=None) -> bytes:
        import segno
        out = io.BytesIO()
        segno.make(self._link(host), error="m", micro=False).save(out, kind="svg", scale=8, border=4, light="#fff", xmldecl=False)
        return out.getvalue()

    def _step(self, r: dict) -> str:
        """What a waiting request is doing: next, ready, or getting (being downloaded or prepared)."""
        if self._ready(r):
            return "next" if self.dj.nxt is not None and self.dj.nxt.track["id"] == r["tid"] else "ready"
        return "getting"

    def _names(self, r: dict) -> tuple[str, str]:
        if r["video_id"]:
            im = self.lib.imports.rows.get(r["tid"])
            if im and im["title"] and im["title"] != r["title"]:
                self._set(r, title=im["title"], artist=im["artist"])
        return r["title"] or "YouTube song", r["artist"] or ""

    @staticmethod
    def _clean(name) -> str:
        return " ".join("".join(c if c.isprintable() else " " for c in str(name or "")[:100]).split())[:24]

    def _name(self, gid: str, name: str):
        """Fix a guest's name, on the songs already in line too."""
        self.info["names"][gid] = name
        self._save()
        for r in self.rows.values():
            if r["guest"] == gid:
                self._set(r, name=name, pub=1)

    def _set_name(self, gid: str, name) -> dict:
        name = self._clean(name)
        with self.dj.lock:
            if not self.info:
                return CLOSED
            if gid in self.info["names"]:
                return _no("Your name can't be changed. You can ask the admin for a change.")
            if not name:
                return _no("Type a name first")
            self._name(gid, name)
            self._seen[gid] = time.time()
            return {"ok": True, "job": self._job(gid)}

    def _ask_name(self, gid: str, name) -> dict:
        """A guest wants another name: the host decides on the DJ page."""
        name = self._clean(name)
        with self.dj.lock:
            if not self.info:
                return CLOSED
            old, had = self.info["names"].get(gid), self.info["asks"].get(gid)
            if gid in self.info["blocked"]:
                return _no("The host has turned off requests from this phone")
            if not old:
                return _no("You have no name yet")
            if not name or name == old:
                return _no("Type the new name")
            if had and had["n"] >= 5:
                return _no("You have asked often enough at this party")
            self.info["asks"][gid] = {"id": secrets.randbelow(2**31), "name": name, "no": False, "n": had["n"] + 1 if had else 1}
            self._save()
            return {"ok": True}

    def _hidden(self, gid: str) -> bool:
        return gid in (*self.info["blocked"], *self.info.get("unnamed", []))

    def _by(self, r: dict) -> str:
        """The name other guests see on a request."""
        return "" if self._hidden(r["guest"]) or not r["pub"] else r["name"] or ""

    def _shown(self, gid: str) -> str:
        """The name of a guest as the others see it, "" when the host hides it."""
        return "" if self._hidden(gid) else self.info["names"].get(gid) or ""

    def _job(self, gid: str) -> str:
        """The made-up title of a guest, given once for the whole party. "" when the host hides the name."""
        if self._hidden(gid) or gid not in self.info["names"]:
            return ""
        jobs = self.info.setdefault("jobs", {})
        if gid not in jobs:
            jobs[gid] = random.choice([j for j in fun.JOBS if j not in jobs.values()] or fun.JOBS)
            self._save()
        return jobs[gid]

    def _tv_names(self) -> list[str]:
        """Guests who are here, for the TV's jokes. The same ones for every TV, others every 10 minutes."""
        turn = int(time.time() // 600)
        names = {g: self._shown(g) for g in self._here()}
        return [names[g] for g in sorted((g for g, n in names.items() if n), key=lambda g: self._key(f"{turn}|{g}"))[:TV_NAMES]]

    def _asked(self) -> dict[int, dict]:
        """Song -> its request, for the songs in line and the one playing."""
        since = time.time() - 1800
        return {r["tid"]: r for r in self.rows.values() if r["state"] == "waiting" or (r["played_at"] or 0) > since}

    def lineup(self) -> list[dict]:
        """Every song known to come, in playing order: guests', the host's, then what the DJ has planned itself."""
        at, line = self._line
        if time.time() - at < 1:
            return line
        fixed, songs, late = self.dj.coming(), self.dj._by_id() if self.lib.ready else {}, \
            [r for r in self.lib.imports.coming() if r["id"] not in self._drops]
        reqs = self.waiting()
        ids, pos = list(self.dj.queue), {r["tid"]: r["pos"] for r in reqs}
        for r in reqs:  # a song still being prepared keeps its place
            if r["tid"] not in ids:
                ids.insert(max((k + 1 for k, t in enumerate(ids) if pos.get(t, float("inf")) < r["pos"]), default=0), r["tid"])
        info = {t["id"]: t for t in (*self.dj._ahead_view(), *late, *fixed)}
        ready, first, asked = set(self.dj.queue), {t["id"] for t in fixed}, self._asked()
        line = []
        if self.dj.closing:  # the last song plays: nothing follows it
            ids, late = [], []
        for tid in dict.fromkeys([*(t["id"] for t in fixed), *ids, *(r["id"] for r in late), *(t["id"] for t in self.dj._ahead_view())]):
            r, t = asked.get(tid), songs.get(tid) or info.get(tid)
            if r:
                title, artist = self._names(r)
            elif t:
                title, artist = t.get("title") or "YouTube song", t.get("artist") or ""
            else:
                continue
            line.append({"tid": tid, "req": r, "title": title, "artist": artist, "step": "next" if tid in first else
                         "getting" if r and tid not in ready else "ready"})
        self._line = (time.time(), line)
        self._riddle(line)
        return line

    def view(self) -> dict:
        """For the DJ page."""
        with self.dj.lock:
            if not self.info:
                return {"on": False, "url": config.PARTY_URL, "qr": self._qr_src()}
            out = []
            for r in self.waiting():
                title, artist = self._names(r)
                out.append({"id": r["id"], "tid": r["tid"], "title": title, "artist": artist, "name": r["name"] or "Guest",
                            "shown": bool(self._by(r)), "youtube": bool(r["video_id"]), "step": self._step(r)})
            now = self.dj.now_playing()
            r = now and self._asked().get(now["id"])
            asks = [{"id": a["id"], "old": self.info["names"].get(g, ""), "new": a["name"]} for g, a in self.info["asks"].items()
                    if not a["no"] and g not in self.info["blocked"]]
            return {"on": True, "asks": asks, "tvs": self._tvs(), "code": self.info["code"], "now": {"id": r["id"], "name": self._by(r)} if r and self._by(r) else None,
                    "paused": self.info["paused"], "url": config.PARTY_URL, "qr": self._qr_src(), "requests": out,
                    "guests": len({r["guest"] for r in self.rows.values()}),
                    "played": sum(r["state"] == "played" for r in self.rows.values())}

    # ------------------------------------------------------------ guests (only through the request page)
    def guest(self, op: str, body: dict) -> tuple[int, dict]:
        """Answers the request page. Everything in body comes from strangers."""
        gid, info, recap = body.get("guest"), self.info, self._recap
        if not info:
            known = recap and isinstance(gid, str) and GUEST_ID.fullmatch(gid)
            if op == "tv" and known and self._key(gid) in recap.get("tvs", ()) and prefs.load(self.lib)["tv_jokes"]:
                return 200, {**CLOSED, "awards": recap.get("awards", [])}
            card = recap["cards"].get(self._key(gid)) if op == "state" and known else None
            return 200, {**CLOSED, "recap": {**card, "at": recap["at"]}} if card else CLOSED
        if not isinstance(gid, str) or not GUEST_ID.fullmatch(gid):
            return 400, _no("bad request")
        # kept only as a hash that nobody can compare with another party's
        addr = hashlib.sha256(f"{info.get('salt')}|{body.get('addr')}".encode("utf-8", "replace")).hexdigest()[:16]
        if op == "tv":
            return 200, self._tv(gid, addr, body)
        if op == "enter":
            return 200, self._enter(gid, addr, str(body.get("code") or ""), body.get("key"))
        if gid not in info["in"]:
            return 200, LOCKED
        if op == "name":
            return 200, self._set_name(gid, body.get("name"))
        if gid not in info["names"]:
            return 200, NAMELESS
        self._seen[gid] = time.time()
        if op == "state":
            out = self._guest_view(gid)
            return 200, {**out, "eq": self.dj.equaliser()} if out["ok"] else out
        if op == "search":
            start = body.get("start")
            return 200, self._search(str(body.get("q") or "")[:80], str(body.get("genre") or "")[:40],
                                     start if isinstance(start, int) else 0, str(body.get("list") or ""))
        if op == "request":
            return 200, self._request(gid, addr, body)
        if op == "rename":
            return 200, self._ask_name(gid, body.get("name"))
        if op == "vote":
            return 200, self._skip(gid, body.get("song"))
        if op == "fire":
            return 200, self._fire(gid, body.get("song"))
        if op == "cancel":
            return 200, self._cancel(gid, body.get("id"))
        if op == "hype":
            return 200, self._hype(gid, body.get("id"))
        if op == "throw":
            return 200, self._throw(gid, body.get("what"))
        if op == "guess":
            return 200, self._pick(gid, body.get("id"), body.get("pick"))
        if op == "shake":
            return 200, self._shakes(gid, body.get("id"))
        return 404, _no("unknown")

    def _enter(self, gid: str, addr: str, code: str, key=None) -> dict:
        code = "".join(code.split())
        with self.dj.lock:
            if not self.info:
                return CLOSED
            if gid in self.info["in"]:
                return {"ok": True}
            if key is not None:  # too long to guess, so wrong ones don't count: an old QR code must not lock out a whole Wi-Fi
                if not isinstance(key, str) or not hmac.compare_digest(key.encode("utf-8", "replace"), self.info["key"].encode()):
                    return _no("This QR code is an old one. Scan the new one, or enter the code.")
                return self._join(gid, addr)
            if not re.fullmatch("[0-9]{6}", code):
                return _no("The code has 6 digits")
            now = time.time()
            self._wrong = [w for w in self._wrong if w[0] > now - CODE_S]
            tries = sum(w[1] == gid for w in self._wrong), sum(w[2] == addr for w in self._wrong), len(self._wrong)
            if any(n >= most for n, most in zip(tries[:2] if addr in self._good else tries, CODE_LIMITS)):  # the right code doesn't help either
                return _no("Too many wrong codes. Scan the QR code, or try again in a few minutes.")
            if not hmac.compare_digest(code, self.info["code"]):
                self._wrong.append((now, gid, addr))
                return _no("That's not the code. Ask the admin for it.")
            return self._join(gid, addr)

    def _join(self, gid: str, addr: str) -> dict:
        now, info = time.time(), self.info
        self._joins = [j for j in self._joins if now - j[0] < JOIN_LIMITS[-1][1]]
        if any(sum(a == addr and now - t < s for t, a in self._joins) >= n for n, s in JOIN_LIMITS):
            return _no("Many guests are joining at once. Try again in a minute.")
        if len(info["in"]) >= IN_MAX:  # room for a new one only if somebody never gave a name
            idle = next((g for g in info["in"] if g not in info["names"]), None)
            if idle is None:
                return _no("The party is full")
            info["in"].remove(idle)
            info.get("since", {}).pop(idle, None)
        self._joins.append((now, addr))
        self._good.add(addr)
        return self._let_in(gid)

    def _let_in(self, gid: str) -> dict:
        self.info["in"] = [*self.info["in"], gid]
        self.info.setdefault("since", {})[gid] = time.time()
        self._save()
        return {"ok": True}

    # ---- TV screens: they look, and can play the stream. The host allows each one, by the number it shows
    def _tv(self, tv: str, addr: str, body: dict) -> dict:
        now = time.time()
        with self.dj.lock:
            if not self.info:
                return CLOSED
            if tv not in self.info.get("tvs", {}):
                return self._tv_ask(tv, addr, bool(body.get("fresh")), now)
            self._tv_seen[tv] = now
            if body.get("lite"):
                return self._tv_lite(body.get("since"))
        off = body.get("off")  # ms this TV's player is off the nominal delay
        return self._tv_view(self.tv_sid(body.get("sid")), min(max(off, -30000), 6000) / 1000 if isinstance(off, int) else 0.0, body.get("host"))

    @staticmethod
    def tv_sid(sid) -> str | None:
        return f"tv-{sid}" if isinstance(sid, str) and re.fullmatch("[a-z0-9]{1,24}", sid) else None

    def tv_in(self, tv) -> bool:
        """Whether the host allowed this TV."""
        info = self.info
        return bool(info) and isinstance(tv, str) and tv in info.get("tvs", {})

    def tv_open(self, tv) -> object | None:
        """A new sound stream for this TV, or None: only allowed ones get sound."""
        with self.dj.lock:
            if not self.tv_in(tv):
                return None
            key, live = object(), self._tv_live.setdefault(tv, [])
            live.append(key)
            del live[:-TV_STREAMS]
            return key

    def tv_hears(self, tv: str, key: object) -> bool:
        """Asked before each piece of sound, so removing the TV or ending the party cuts it."""
        return self.tv_in(tv) and key in self._tv_live.get(tv, ())

    def tv_close(self, tv: str, key: object):
        with self.dj.lock:
            left = [k for k in self._tv_live.pop(tv, []) if k is not key]
            if left:
                self._tv_live[tv] = left

    def _tv_ask(self, tv: str, addr: str, fresh: bool, now: float) -> dict:
        self._tv_off = {k: v for k, v in self._tv_off.items() if now - v[0] < TV_NO_S or k == tv}
        self._screens = {k: s for k, s in self._screens.items() if now - s["at"] < TV_GONE}
        out = {"ok": False, "off": True}
        s = self._screens.get(tv)
        if s is None:
            if tv in self._tv_off and not fresh:  # only a reload asks again
                return out
            if len(self._screens) >= TV_WAIT or sum(x["addr"] == addr for x in self._screens.values()) >= TV_WAIT_ADDR:
                return {"ok": False, "full": True}
            taken = {x["n"] for x in (*self._screens.values(), *self.info.get("tvs", {}).values())}
            n = secrets.choice([i for i in (range(10, 100) if len(self._screens) < TV_SHOWN else range(1000, 10000)) if i not in taken])
            s = self._screens[tv] = {"id": secrets.randbelow(2**40) + 1, "n": n, "addr": addr, "since": now}
        s["at"] = now
        if now - s["since"] > TV_ASK_S:
            del self._screens[tv]
            self._tv_off[tv] = (now, None)
            return out
        return {"ok": False, "n": s["n"]}

    def _tv_host(self, op: str, rid: int) -> dict:
        tvs = self.info.setdefault("tvs", {})
        have = tvs if op == "tv_off" else self._screens
        by = "id"
        if op == "tv_n":  # the host typed the number
            op, by = "tv_ok", "n"
        tv = next((k for k, s in have.items() if s[by] == rid and (by == "id" or time.time() - s["at"] < TV_GONE)), None)
        if tv is None:
            return _no("That screen is gone. Reload the page on it." if by == "id" else "No screen shows that number")
        if op == "tv_ok" and len(tvs) >= TV_MAX:
            return _no(f"{TV_MAX} screens are connected. Remove one first.")
        s = have.pop(tv)
        if op == "tv_ok":
            tvs[tv] = {"id": s["id"], "n": s["n"]}
            self._tv_seen[tv] = time.time()
            self._tv_off.pop(tv, None)
        else:
            self._tv_off[tv] = (time.time(), s.get("addr"))
        self._save()
        return {"ok": True}

    def _tvs(self) -> dict:
        """For the DJ page: the TVs that ask, and the allowed ones ("here": the page is open on it, "plays": with sound)."""
        now, ask, per = time.time(), [], Counter()
        no = Counter(a for t, a in self._tv_off.values() if now - t < TV_NO_S)
        here = [s for s in self._screens.values() if now - s["at"] < TV_GONE]
        for s in here:
            if len(ask) < TV_SHOWN and per[s["addr"]] < TV_SHOWN_ADDR and no[s["addr"]] < TV_NO:
                per[s["addr"]] += 1
                ask.append({"id": s["id"], "n": s["n"]})
        return {"ask": ask, "more": len(here) > len(ask),
                "on": [{**s, "here": now - self._tv_seen.get(k, 0) < TV_GONE, "plays": bool(self._tv_live.get(k))}
                       for k, s in self.info.get("tvs", {}).items()]}

    def _tv_view(self, sid: str | None = None, off: float = 0.0, host=None) -> dict:
        """What an allowed TV shows. No codes in words, and nothing that tells guests apart but their names."""
        playing, a = self.dj.now_playing(off), self.dj.anchor(sid) if sid else None
        desk = self.dj.desk(off)
        self._next_shake()
        with self.dj.lock:
            if not self.info:
                return CLOSED
            now = None
            if playing:
                r, on = self._asked().get(playing["id"]), self._on(playing)
                now = {"title": playing["title"], "artist": playing["artist"], "by": self._by(r) if r else None,
                       "job": self._job(r["guest"]) if r and self._by(r) else "", "fires": len((on["fires"] or "").split()) if on else None}
            line = [{"title": x["title"], "by": self._by(x["req"]) if x["req"] else None, **({"secret": True} if x.get("secret") else {})} for x in self._masked(self.lineup()[:4])]
            top = [{k: x[k] for k in ("n", "name", "points")} for x in self._top("")["top"]]
            jokes = prefs.load(self.lib)["tv_jokes"]
            link = self._link(host)
            if link not in self._tv_qr:
                import segno
                m = [bytes(r) for r in segno.make(link, error="m", micro=False).matrix]
                if len(self._tv_qr) > 7:
                    self._tv_qr = {}
                self._tv_qr[link] = {"home": bool(self.home_url(host)), "size": len(m), "d": "".join(f"M{x} {y}h1v1h-1z" for y, r in enumerate(m) for x, v in enumerate(r) if v)}
            return {"ok": True, "now": now, "line": line, "top": top, "qr": self._tv_qr[link], "eq": self.dj.equaliser(off), "desk": desk, "year": self._year(),
                    "set": bool(self.dj.running), "anchor": a[0] if a else None, "jokes": jokes, "names": self._tv_names() if jokes else [],
                    "shake": self._shake_view(), "busy": jokes and bool(self._here())}

    def _year(self) -> dict | None:
        """The New Year countdown by this PC's clock (TZ). Seconds left, so the phones' own clocks don't matter."""
        now = time.time()
        year = time.localtime(now - YEAR_TO).tm_year + 1
        left = time.mktime((year, 1, 1, 0, 0, 0, 0, 0, -1)) - now
        return {"year": year, "in": round(left, 2)} if left < YEAR_FROM else None

    # ---- fires, and the DJ of the night
    def _on(self, now: dict | None) -> dict | None:
        """The request that listeners hear."""
        r = self._asked().get(now["id"]) if now else None
        return r if r and r["state"] == "played" else None

    def _fire(self, gid: str, song) -> dict:
        """One fire per guest for a song that another guest asked for."""
        with self.dj.lock:
            if not self.info:
                return CLOSED
            if gid in self.info["blocked"]:
                return _no("The host has turned off requests from this phone")
            now = self.dj.now_playing()
            if now is None or song != self._song(now):
                return _no("The song has just changed")
            r = self._on(now)
            if r is None:
                return _no("Only songs that guests asked for get fires")
            if r["guest"] == gid:
                return _no("This one is yours. The others give the fires.")
            fires = (r["fires"] or "").split()
            if gid not in fires:
                self._set(r, fires=" ".join([*fires, gid]))
            return {"ok": True}

    def _places(self) -> list[tuple]:
        """(place, guest, points), best first. Equal points share a place."""
        points = Counter()
        for r in self.rows.values():
            if r["state"] == "played" and r["guest"] not in self.info["blocked"]:
                points[r["guest"]] += len((r["fires"] or "").split()) - (VOTED_OFF if r["off"] else 0)
        for g, n in self.info.get("right", {}).items():
            if g not in self.info["blocked"]:
                points[g] += n
        got = [(g, p) for g, p in points.most_common() if p > 0]
        return [(1 + sum(q > p for _, q in got), g, p) for g, p in got]

    def _top(self, gid: str) -> dict:
        """The first 3, and this guest's own place."""
        out = [{"n": n, "name": "" if self._hidden(g) else self.info["names"].get(g, ""), "points": p, "mine": g == gid}
               for n, g, p in self._places()]
        return {"top": out[:3], "me": next((x for x in out if x["mine"]), None)}

    # ---- the vote to skip the song
    def _here(self) -> set[str]:
        """The guests who gave the code and have the page open, or had it a moment ago."""
        since = time.time() - HERE_S
        return {g for g, t in list(self._seen.items()) if t > since} & set(self.info["in"]) - set(self.info["blocked"])

    def _new(self, gid: str) -> bool:
        return time.time() - self.info.get("since", {}).get(gid, 0) < NEW_S

    def _voters(self) -> set[str]:
        """The guests whose votes and hypes count."""
        return {g for g in self._here() if not self._new(g)}

    @staticmethod
    def _song(now: dict | None) -> str | None:
        return f"{now['id']}@{now['at']}" if now else None

    def _tally(self):
        """Close the vote: more than half of the guests said yes, the time is up, or the song is over."""
        with self.dj.lock:
            v = self._vote
            if not self.info or not v or v["result"]:
                return
            now = self.dj.now_playing()
            if self._song(now) != v["song"]:
                self._vote = None
            elif len(v["yes"] & self._voters()) * 2 > len(self._voters()):
                v["result"] = "skipped" if self.dj.can_skip(now) and self.dj.skip()["ok"] else "late"
                if v["result"] == "skipped" and (r := self._on(now)):
                    self._set(r, off=1)
                log.info("guests voted to skip: %d of %d, %s", len(v["yes"]), len(self._voters()), v["result"])
            elif time.time() > v["until"]:
                v["result"] = "kept"

    def _skip(self, gid: str, song) -> dict:
        with self.dj.lock:
            if not self.info:
                return CLOSED
            if gid in self.info["blocked"]:
                return _no("The host has turned off requests from this phone")
            if self._new(gid):
                return _no(NEW)
            self._tally()
            now, v = self.dj.now_playing(), self._vote
            if now is None or song != self._song(now):
                return _no("The song has just changed")
            if v and v["song"] == song and v["result"]:
                return _no("The vote on this song is over")
            if not v or v["song"] != song:
                if time.time() - self._born < 20:  # after a restart: wait until every open page has asked again
                    return _no("The DJ has just started. Try again in a moment.")
                if not self.dj.can_skip(now):
                    return _no("The next song is already coming")
                v = self._vote = {"song": song, "until": time.time() + VOTE_S, "yes": set(), "result": None}
            v["yes"].add(gid)
            self._tally()
            return {"ok": True}

    def _vote_view(self, gid: str, now: dict | None) -> dict | None:
        self._tally()
        song = self._song(now)
        if song is None:
            return None
        new = self._new(gid)
        n, v = len(self._voters()), self._vote if self._vote and self._vote["song"] == song else None
        out = {"song": song, "joined": n, "need": n // 2 + 1, **({"new": True} if new else {})}
        if v:
            if v["result"] == "skipped" and self.dj.nxt is not None and self.dj.nxt_info:
                out["eta"] = max(0, round(self.dj.nxt_info["t_start"] - self.dj._heard_t()))
            return {**out, "yes": len(v["yes"] & self._voters()), "mine": gid in v["yes"], "result": v["result"],
                    "left": max(0, round(v["until"] - time.time()))}
        return {**out, "can": not new and self.dj.can_skip(now)}

    def _guest_view(self, gid: str) -> dict:
        now = self.dj.now_playing()
        self._next_shake()
        with self.dj.lock:
            if not self.info:
                return CLOSED
            line, mine, playing = [], [], now
            all_ = self._masked(self.lineup())
            for n, x in enumerate(all_, 1):
                r = x["req"]
                own = r is not None and r["guest"] == gid
                if n > SHOWN and not own:
                    continue
                line.append({"n": n, "title": x["title"], "artist": x["artist"], "step": x["step"],
                             **({"by": self._by(r), "job": self._job(r["guest"]) if self._by(r) else "", "rid": r["id"], "hypes": len((r["hypes"] or "").split()),
                                 "hyped": gid in (r["hypes"] or "").split(), "up": bool(r["up"]),
                                 "more": self._hypes_left(r) if r["state"] == "waiting" and self._passes(r) else None} if r else {}), **({"secret": True} if x.get("secret") else {}), **({"mine": True, "id": r["id"]} if own else {})})
            if now:
                now = {"title": now["title"], "artist": now["artist"]}
                if r := self._asked().get(playing["id"]):
                    now.update(by=self._by(r), job=self._job(r["guest"]) if self._by(r) else "")
                if r := self._on(playing):
                    fires = (r["fires"] or "").split()
                    now.update(mine=r["guest"] == gid, fires=len(fires), fired=gid in fires)
            coming = {x["tid"] for x in all_}
            vote = self._vote_view(gid, playing)
            for r in sorted(self.rows.values(), key=lambda r: -r["id"]):
                if r["guest"] == gid and r["state"] in ("played", "failed", "removed") and len(mine) < 10 \
                        and not (r["state"] == "played" and r["tid"] in coming):
                    title, artist = self._names(r)
                    mine.append({"title": title, "artist": artist, "state": r["state"], "error": r["error"]})
            ask = self.info["asks"].get(gid)
            return {"ok": True, "name": self.info["names"].get(gid), "asked": ask["name"] if ask and not ask["no"] else None,
                    "paused": self.info["paused"], "blocked": gid in self.info["blocked"], "now": now, "vote": vote,
                    "list": self._list_key(), "line": line, "more": len(all_) - len(line), "done": mine, "mix": self._masked_mix(), **self._top(gid),
                    "job": self._job(gid), "year": self._year(), "tv": self._tv_on(), "guess": self._guess_view(gid), "shake": self._shake_view(phone=True),
                    "left": max(0, prefs.load(self.lib)["per_guest"] - sum(r["guest"] == gid for r in self.waiting()))}

    def _list_key(self) -> str:
        """Changes when the best next songs do: another song is playing or lined up."""
        d = self.dj
        ids = [p.track["id"] if p else 0 for p in (d.cur, d.nxt)], d.queue, d.mode
        return hashlib.sha256(repr(ids).encode()).hexdigest()[:12]

    def _ranking(self, key: str) -> tuple:
        """(its key, the song it follows, song -> fit): the DJ page's own order, worked out once for all guests and
        never under the DJ's lock. A guest who scrolls on keeps the order the list began with."""
        if key not in self._ranks:
            with self._rank_busy:
                key = self._list_key()
                if key not in self._ranks:
                    self._ranks[key] = self.dj.fit_scores()
                    for old in list(self._ranks)[:-6]:
                        del self._ranks[old]
        return key, *self._ranks[key]

    def _search(self, q: str, genre: str = "", start: int = 0, key: str = "") -> dict:
        """One page of the songs the DJ can play, best next song first; with q the closest matches of the text first."""
        if not self.lib.ready:
            return _no("The DJ is still starting. Try again in a minute.")
        c = self.lib.candidates()
        if self._hay[0] is not c:
            rows = []
            for t in c:
                title, artist = (t.get("title") or "").lower(), (t.get("artist") or "").lower()
                rows.append((not artist, artist, title, t["id"], t.get("family") or G.UNKNOWN, t))
            rows.sort(key=lambda x: x[:4])
            n = Counter(x[4] for x in rows)
            self._hay = (c, rows, [{"key": f, "label": G.label(f), "count": k} for f, k in n.most_common()])
        _, rows, genres = self._hay
        words = q.lower().split()
        text = " ".join(words)
        hits = [x for x in rows if (not genre or x[4] == genre) and all(w in f"{x[1]} {x[2]}" for w in words)]
        key, after, fit = self._ranking(key if start > 0 else self._list_key())

        def rank(x):  # like the DJ page; equal ones stay by artist
            return (0 if x[2].startswith(text) else 1 if x[1].startswith(text) else 2 if text in f"{x[1]} {x[2]}" else 3) \
                if text else 0, -fit.get(x[3], 0.0)
        hits.sort(key=rank)
        start = max(0, start)
        out = {"ok": True, "total": len(hits), "tracks": [{"id": t["id"], "title": t.get("title"), "artist": t.get("artist"),
                                                           "duration": t["a"]["duration"]} for *_, t in hits[start:start + PAGE]]}
        return {**out, "list": key, "genres": genres, "after": after and not self._secret(after.get("id")) and after.get("title") or None} if start == 0 else out

    def _played_lately(self, tid: int, vid: str | None) -> bool:
        since = time.time() - 60 * prefs.load(self.lib)["again_min"]
        if vid:
            if any(r["video_id"] == vid and (r["played_at"] or 0) > since for r in self.rows.values()):
                return True
            return any(r["video_id"] == vid and r["state"] == "playing" for r in list(self.lib.imports.rows.values()))
        with self.lib.lock:
            return self.lib.db.execute("SELECT 1 FROM plays WHERE track_id=? AND played_at>? LIMIT 1",
                                       (tid, since)).fetchone() is not None

    def _request(self, gid: str, addr: str, body: dict) -> dict:
        link, tid = body.get("url"), body.get("id")
        with self.dj.lock:
            if not self.info:
                return CLOSED
            if gid in self.info["blocked"]:
                return _no("The host has turned off requests from this phone")
            if self.info["paused"]:
                return _no("Requests are paused right now. Try again a bit later.")
            if self.dj.closing:
                return _no("This is the last song. The party ends when it's over.")
            if not self.lib.ready:
                return _no("The DJ is still starting. Try again in a minute.")
            vid = None
            if link is not None:
                vid = video_id(str(link)[:500])
                if vid is None:
                    return _no("Paste the link of one YouTube video")
                if not self.lib.imports.on:
                    return _no("YouTube links are off. Search for a song instead.")
            elif not isinstance(tid, int) or isinstance(tid, bool) or is_import(tid):
                return _no("Pick a song from the list")
            line, may = self.waiting(), prefs.load(self.lib)
            for r in line:
                if (vid and r["video_id"] == vid) or (not vid and r["tid"] == tid):
                    n = self._place(r["tid"])
                    return {"ok": True, "n": n, "note": f"That song is already number {n} in line"}
            if sum(r["guest"] == gid for r in line) >= may["per_guest"]:
                return _no(f"You have {may['per_guest']} songs waiting. Add another when one of them has played." if may["per_guest"] > 1
                           else "You have a song waiting. Add another when it has played.")
            if sum(r["guest"] == gid and r["at"] > time.time() - BURST_S for r in self.rows.values()) >= BURST:
                return _no("That was a lot of requests. Wait a few minutes.")
            for n, s in ADDR_LIMITS:
                if sum(r["addr"] == addr and r["at"] > time.time() - s for r in self.rows.values()) >= n:
                    return _no("Many songs were just added from this Wi-Fi or network. Try again in a minute.")
            if len(line) >= MAX_WAITING:
                return _no("The list is full. Try again after a few songs.")
            if vid and not may["youtube"]:
                return _no("The DJ doesn't take YouTube songs at this party. Search for a song instead.")
            if vid and sum(bool(r["video_id"]) for r in line) >= may["youtube"]:
                return _no("Enough YouTube songs are waiting. Search for a song instead, or try later.")
            t = None if vid else self.dj._by_id().get(tid)
            if not vid and t is None:
                return _no("That song is no longer in the library")
            if self._played_lately(tid, vid):
                return _no("That song was played a short while ago. Pick another one.")
            if vid:
                im = self.lib.imports
                had = {i for i, r in im.rows.items() if r["video_id"] == vid and r["state"] in (*ACTIVE, "parked", "queued")}
                got = im.add(f"https://youtu.be/{vid}", "one")
                if not got["ok"]:
                    return _no("Too many YouTube songs are loading. Try again in a few minutes.")
                tid, title, artist = got["id"], im.rows[got["id"]]["title"], im.rows[got["id"]]["artist"]
                made = tid not in had or tid in self._drops
                self._drops.discard(tid)
                im.unpark(tid)
            else:
                title, artist, made = t.get("title"), t.get("artist"), tid not in self.dj.queue
            r = {**dict.fromkeys(COLS), "guest": gid, "name": self.info["names"][gid], "tid": tid, "video_id": vid, "title": title,
                 "artist": artist, "made": int(made), "state": "waiting", "at": time.time(), "addr": addr, "pub": 1}
            with self.lib.lock:
                r["id"] = self.lib.db.execute(
                    f"INSERT INTO requests({','.join(COLS)}) VALUES({','.join('?' * len(COLS))})",
                    tuple(r[c] for c in COLS)).lastrowid
                self.lib.db.commit()
            self.rows[r["id"]] = r
            self._set(r, pos=max([float(r["id"])] + [x["pos"] + 1 for x in line]))
            if not vid or tid in self.dj.queue:
                self.dj.queue_op("add", tid)
            n = self._place(tid)
            log.info("request %d: %s, number %d", r["id"], f"YouTube {vid}" if vid else f"song {tid}", n)
            return {"ok": True, "n": n, "note": f"You're number {n} in line.", "title": title or "", "artist": artist or "", "roast": self._roast(vid, t)}

    # ---- the fun around it: hype, throwing things at the TV, the mystery song, shaking for the drop
    def _roast(self, vid: str | None, t: dict | None) -> str:
        long = t is not None and t["a"]["duration"] > 420
        if (vid or long) and random.random() < .5:
            return random.choice(fun.ROASTS_YOUTUBE if vid else fun.ROASTS_LONG)
        if not self._bag:
            self._bag = random.sample(fun.ROASTS, len(fun.ROASTS))
        return self._bag.pop()

    def _hype(self, gid: str, rid) -> dict:
        """One hype per guest for a song that another guest is waiting for. Enough of them take it to the front."""
        with self.dj.lock:
            r = self.rows.get(rid) if isinstance(rid, int) else None
            if not self.info:
                return CLOSED
            if gid in self.info["blocked"]:
                return _no("The host has turned off requests from this phone")
            if r is None or r["state"] != "waiting":
                return _no("That song is no longer waiting")
            if r["guest"] == gid:
                return _no("This one is yours. The others do the hyping.")
            if self._new(gid):
                return _no(NEW)
            hypes = (r["hypes"] or "").split()
            if gid not in hypes:
                self._set(r, hypes=" ".join([*hypes, gid]))
            more = self._hypes_left(r)
            if not more and not r["up"]:
                self._lift(r)
            return {"ok": True, "up": bool(r["up"]), "more": more if self._passes(r) else None}

    def _hypes_left(self, r: dict) -> int:
        """How many more hypes take this song to the front."""
        others = len(self._voters() - {r["guest"]})
        given = len(set((r["hypes"] or "").split()) - set(self.info["blocked"]))
        return 0 if r["up"] else max(0, max(HYPES, others // 2 + 1) - given)

    def _passes(self, r: dict) -> dict | None:
        """The first song this one would pass: not the next one, which is fixed, and none that hype took there before."""
        return next((x for x in self.waiting() if x["pos"] < r["pos"] and not x["up"] and not self.dj.on_deck(x["tid"])), None)

    def _lift(self, r: dict):
        first, line = self._passes(r), self.waiting()
        if first:
            i = line.index(first)
            r["pos"] = (line[i - 1]["pos"] + first["pos"]) / 2 if i else first["pos"] - 1
        self._set(r, up=1, pos=r["pos"])
        self.dj.queue_op("sort")
        log.info("request %d: hyped to the front", r["id"])

    def _tv_on(self) -> bool:
        """Whether a TV is there to throw things at. The host's switch for the TV's jokes turns this off too."""
        now = time.time()
        return prefs.load(self.lib)["tv_jokes"] and any(now - self._tv_seen.get(k, 0) < TV_GONE for k in self.info.get("tvs", {}))

    def _throw(self, gid: str, what) -> dict:
        with self.dj.lock:
            if not self.info:
                return CLOSED
            if gid in self.info["blocked"]:
                return _no("The host has turned off requests from this phone")
            if what not in fun.THINGS:
                return _no("That can't be thrown")
            if not self._tv_on():
                return _no("No TV is connected right now")
            now = time.time()
            self._throws = [x for x in self._throws if now - x["at"] < 600][-3000:]
            if any(sum(x["guest"] == gid and now - x["at"] < s for x in self._throws) >= n for n, s in THROW_LIMITS):
                return _no("Your arm needs a rest. Wait a few seconds.")
            if sum(now - x["at"] < THROW_ALL[1] for x in self._throws) >= THROW_ALL[0]:
                return _no("The TV is full. Wait a few seconds.")
            self._thrown += 1
            self._throws.append({"n": self._thrown, "what": what, "name": self._shown(gid), "guest": gid, "at": now})
            return {"ok": True}

    def _tv_lite(self, since) -> dict:
        """The quick question between two full ones: what was thrown, and who shakes. since: the last throw this TV has seen."""
        if not prefs.load(self.lib)["tv_jokes"]:
            return {"ok": True, "n": self._thrown, "throws": [], "shake": None}
        since = since if type(since) is int and 0 <= since <= self._thrown else self._thrown  # a TV that was just opened skips the old ones
        now = time.time()
        return {"ok": True, "n": self._thrown, "shake": self._shake_view(),
                "throws": [{"what": x["what"], "name": x["name"]} for x in self._throws if x["n"] > since and now - x["at"] < 15][-20:]}

    def _secret(self, tid) -> bool:
        g = self._guess
        return bool(g) and g["end"] is None and g["tid"] == tid

    def _riddle(self, line: list[dict]):
        """The mystery song: one that the DJ picked itself, kept secret from the moment it is planned. A song that anyone has
        seen in the line can't become one, and what guests ask for is never secret."""
        if not self.info:
            return
        g, now = self._guess, self.dj.now_playing()
        if g and g["end"] is None:
            x, m = next((x for x in line if x["tid"] == g["tid"]), None), self.dj.mix()
            if now and now["id"] == g["tid"] or x and not x["req"] and m and m["in"] <= GUESS_SHUT and m["to"] == x["title"]:
                right = self.info.setdefault("right", {})
                for gid, n in g["by"].items():
                    if n == g["answer"]:
                        right[gid] = right.get(gid, 0) + 1
                g.update(end="out", at=time.time())
                self._save()
            elif x is None or x["req"]:  # the plan changed, or a guest asked for this very song
                g.update(end="void", at=time.time())
        fresh = [x for x in line if x["tid"] not in self._told]
        if (not g or g["end"] and time.time() - g["at"] > GUESS_SHOW) and self.lib.ready:
            x = next((x for x in fresh if x["req"] is None and x["step"] == "ready" and x["tid"] not in self.dj.queue and not is_import(x["tid"])), None)
            others = x and self._decoys(x, line)
            if others:
                picks = [{"title": x["title"], "artist": x["artist"], "tid": x["tid"]}, *others]
                random.shuffle(picks)
                self._guess = {"id": secrets.randbelow(2**31), "tid": x["tid"], "picks": picks, "by": {}, "end": None, "at": 0.0,
                               "answer": next(i for i, p in enumerate(picks) if p["tid"] == x["tid"])}
        self._told.update(x["tid"] for x in line if not self._secret(x["tid"]))
        if now:
            self._told.add(now["id"])

    def _decoys(self, x: dict, line: list[dict]) -> list[dict] | None:
        """Two wrong answers: songs of the same genre, if there are enough."""
        songs, used = self.lib.candidates(), self._told | {y["tid"] for y in line}
        kind = next((t.get("family") for t in songs if t["id"] == x["tid"]), None)
        fits = [t for t in songs if t["id"] not in used and t.get("title") and t["title"].lower() != x["title"].lower()]
        same = [t for t in fits if t.get("family") == kind]
        got = {}
        for t in random.sample(same if len(same) > 5 else fits, min(12, len(same if len(same) > 5 else fits))):
            got.setdefault(t["title"].lower(), {"title": t["title"], "artist": t.get("artist") or "", "tid": t["id"]})
        return list(got.values())[:2] if len(got) > 1 else None

    def _masked(self, line: list[dict]) -> list[dict]:
        """The line as guests see it, without the title of the mystery song."""
        return [{**x, "title": "Mystery song", "artist": "", "secret": True} if self._secret(x["tid"]) else x for x in line]

    def _masked_mix(self) -> dict | None:
        m, g = self.dj.mix(), self._guess
        if m and g and g["end"] is None and m["to"] == g["picks"][g["answer"]]["title"]:
            return {**m, "to": "Mystery song"}
        return m

    def _pick(self, gid: str, qid, n) -> dict:
        """A guest's guess: one each, and it stays."""
        with self.dj.lock:
            if not self.info:
                return CLOSED
            if gid in self.info["blocked"]:
                return _no("The host has turned off requests from this phone")
            self.lineup()
            g = self._guess
            if not g or g["id"] != qid or g["end"]:
                return _no("Too late, this one is over")
            if type(n) is not int or not 0 <= n < len(g["picks"]):
                return _no("Pick one of the three")
            if gid in g["by"]:
                return _no("You have guessed already")
            g["by"][gid] = n
            return {"ok": True}

    def _guess_view(self, gid: str) -> dict | None:
        g = self._guess
        if not g or g["end"] and (time.time() - g["at"] > GUESS_SHOW or gid not in g["by"]):
            return None
        out = {"id": g["id"], "mine": g["by"].get(gid), "guessed": len(g["by"]), "picks": [{"title": p["title"], "artist": p["artist"]} for p in g["picks"]]}
        if g["end"]:
            out.update(end=g["end"], **({"answer": g["answer"]} if g["end"] == "out" else {}))
        return out

    def _heard(self) -> float:
        return self.dj._heard_t()

    def _next_drop(self) -> float | None:
        """The mix time of the next drop, if the song gets there before the next mix. The TV finds the same one in the same plan."""
        d = self.dj.desk()
        if not d or not d["a"].get("s"):
            return None
        m, t = d["mix"], d["at"]
        if m and t > m["start"] - 8:
            return None
        a = d["a"]
        pos, speed = a["s"][0][0] / 100, a["s"][0][1] / 10 * a["bar"] / 240
        speed = speed if .4 < speed < 2.5 else 1.0
        for (_, _, was), (start, _, kind) in zip(a["parts"], a["parts"][1:]):
            if kind == "drop" and was != "drop" and start > pos:
                at = t + (start - pos) / speed
                return at if not m or start < m["from"] and at + 6 <= m["start"] - 8 else None
        return None

    def _next_shake(self):
        """Plan "shake for the drop", or call it off when the drop won't come. Never under the DJ's lock: the plan may read a file."""
        now = time.time()
        if now - self._drop_at[0] < 2 or not self.info:
            return
        s, busy = self._shake, self._tv_on() and self._here()
        if s is None and (not busy or now - self._shook < SHAKE_GAP):
            return
        self._drop_at = (now, self._next_drop())
        at = self._drop_at[1]
        if s is None and at is None:
            return
        with self.dj.lock:
            if not self.info:
                return
            left = (s["at"] if s else at or 0) - self._heard()
            if s:
                if left < -10 or left > 1.5 and (at is None or abs(at - s["at"]) > 1):
                    if left > 0:
                        self._shook = 0.0  # it never happened: the next drop may have one
                    self._shake = None
            elif at is not None and SHAKE_FROM < left < SHAKE_TO:
                self._shake, self._shook = {"id": secrets.randbelow(2**31), "at": at, "ids": set()}, now

    def _shake_view(self, phone: bool = False) -> dict | None:
        s = self._shake
        if not s:
            return None
        if phone:
            left = s["at"] - self._heard()
            return {"id": s["id"], "in": round(left, 2)} if left > 0 else None
        return {"id": s["id"], "at": round(s["at"], 2), "n": len(s["ids"]), "here": max(len(self._here()), len(s["ids"]))}

    def _shakes(self, gid: str, sid) -> dict:
        with self.dj.lock:
            s = self._shake
            if not self.info:
                return CLOSED
            if gid in self.info["blocked"] or not s or s["id"] != sid or not -2 < s["at"] - self._heard() < 12:
                return _no("Too late for this drop")
            s["ids"].add(gid)
            return {"ok": True}

    def _place(self, tid: int) -> int:
        """The song's number in the line that guests see."""
        self._line = (0.0, [])
        return next((n for n, x in enumerate(self.lineup(), 1) if x["tid"] == tid), len(self._line[1]) + 1)

    def _cancel(self, gid: str, rid) -> dict:
        with self.dj.lock:
            r = self.rows.get(rid) if isinstance(rid, int) else None
            if r is None or r["guest"] != gid or r["state"] != "waiting":
                return _no("That request is gone")
            if self.dj.on_deck(r["tid"]):
                return _no("Too late, it plays next")
            self._remove(r)
            self._set(r, state="cancelled")
            return {"ok": True}
