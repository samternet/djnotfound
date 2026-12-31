"""HTTP: the web page, the live MP3 stream, state (SSE) and controls."""
from __future__ import annotations

import asyncio
import base64
import contextlib
import glob
import hashlib
import json
import logging
import os
import re
import secrets
import socket
import subprocess
import threading
import time

import uvicorn
from starlette.applications import Starlette
from starlette.middleware.gzip import GZipMiddleware
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response, StreamingResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from . import colour, config
from . import genres as G
from . import login, prefs
from .dj import DJ
from .imports import is_import
from .library import Library

logging.basicConfig(level=config.LOG_LEVEL, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("dj.server")


def _sync_logger() -> logging.Logger:
    """Player sync reports go to data/logs/sync.log: a new file every hour, 6 hours kept."""
    from logging.handlers import TimedRotatingFileHandler
    lg = logging.getLogger("dj.sync")
    lg.propagate = False
    lg.setLevel(logging.INFO)
    try:
        d = os.path.join(config.DATA_DIR, "logs")
        os.makedirs(d, exist_ok=True)
        h = TimedRotatingFileHandler(os.path.join(d, "sync.log"), when="H", interval=1, backupCount=5,
                                     encoding="utf-8")
        h.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
        lg.addHandler(h)
    except OSError:
        lg.addHandler(logging.NullHandler())
    return lg


synclog = _sync_logger()

lib: Library | None = None
dj: DJ | None = None


@contextlib.asynccontextmanager
async def lifespan(app):
    global lib, dj
    lib = Library()
    dj = DJ(lib)   # before the background threads start
    lib.start()
    asyncio.get_running_loop().create_task(_trash_loop())
    log.info("DJ Not Found on :%d, music from %s", config.PORT, config.MUSIC_DIR)
    yield


def _ver(name: str) -> str:
    try:
        return str(int(os.path.getmtime(os.path.join(config.WEB_DIR, name))))
    except OSError:
        return "0"


def _pick() -> str:
    return prefs.load(lib)["colour"] if lib else colour.ORANGE


def _icon(file: str) -> str:
    """An icon as an address that holds the picture: iPhones fetch icon files without the sign-in cookie."""
    with open(os.path.join(config.WEB_DIR, file), "rb") as f:
        return "data:image/png;base64," + base64.b64encode(f.read()).decode()


def _paint(text: str) -> str:
    hues = colour.shades(_pick())
    text = colour.paint(text, hues)
    return re.sub(r"data:,((?:icon|tab)\.png)", lambda m: _icon(m[1]), text)


login.paint = _paint


async def style(request: Request):
    with open(os.path.join(config.WEB_DIR, "style.css"), encoding="utf-8") as f:
        return Response(_paint(f.read()), media_type="text/css", headers={"Cache-Control": "no-cache"})


async def colours(request: Request):
    return Response(colour.script(_pick()), media_type="text/javascript", headers={"Cache-Control": "no-cache"})


async def index(request: Request):
    # version the script/style URLs so phones (iOS Safari caches hard) always load the current ones
    with open(os.path.join(config.WEB_DIR, "index.html"), encoding="utf-8") as f:
        html = f.read()
    for name in ("app.js", "style.css"):
        html = html.replace(f"/static/{name}\"", f"/static/{name}?v={_ver(name)}\"")
    html = html.replace("Version {version}", f"Version {config.VERSION}".strip())
    return Response(_paint(html), media_type="text/html", headers={"Cache-Control": "no-cache, no-store"})


async def stream(request: Request):
    loop = asyncio.get_running_loop()
    sid = request.query_params.get("sid")
    try:
        lead = float(request.query_params["lead"]) if "lead" in request.query_params else None
    except ValueError:
        lead = None
    return _mp3(request, loop, sid, None if lead is None or lead != lead else lead,
                start_set=login.speaker(request), begin=request.query_params.get("start"))


async def tv_sound(request: Request):
    """The stream for a TV that the host allowed. Reaches the TV through the guests' page (see Split). Only the DJ page starts a set."""
    try:
        body = await request.json()
        tv = body.get("guest")
        lead = min(max(float(body.get("lead") or 0), 0.0), 3.0)
    except (ValueError, TypeError, AttributeError):
        return JSONResponse({"ok": False}, status_code=400)
    key = dj.party.tv_open(tv)
    if key is None:
        return JSONResponse({"ok": False}, status_code=403)
    return _mp3(request, asyncio.get_running_loop(), dj.party.tv_sid(body.get("sid")), lead,
                lambda: dj.party.tv_hears(tv, key), lambda: dj.party.tv_close(tv, key))


def _mp3(request: Request, loop, sid: str | None, lead: float | None, may=lambda: True, over=lambda: None, start_set: bool = False, begin: str | None = None):
    got = dj.subscribe(loop, sid, lead, start_set, begin)
    if got is None:
        over()
        return JSONResponse({"ok": False, "reason": "nothing plays"}, status_code=409)
    lid, q, burst = got
    synclog.info("stream %s: anchor %s, range %s, %s", sid, dj.anchor(sid or ""), request.headers.get("range"),
             (request.headers.get("user-agent") or "")[:80])

    async def gen():
        try:
            if burst:
                yield burst
            while True:
                chunk = await q.get()
                if chunk is None or not may():
                    break
                yield chunk
        finally:
            dj.unsubscribe(lid)
            over()

    return StreamingResponse(gen(), media_type="audio/mpeg", headers={
        "Cache-Control": "no-cache, no-store", "X-Content-Type-Options": "nosniff",
        "Access-Control-Allow-Origin": "*"})


def _float(v, default=0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


# per-page offset of what its player is actually playing vs the nominal delay (sent by the page)
offsets: dict[str, float] = {}


async def state(request: Request):
    s = await asyncio.to_thread(dj.state, _float(request.query_params.get("off")))
    return JSONResponse({**s, "notice": notice} if notice and time.time() - notice["at"] < 30 else s)


async def sync(request: Request):
    """GET ?sid=: mix time at the player's currentTime 0. POST {cid, off}: the page's measured offset."""
    if request.method == "POST":
        body = await request.json()
        cid = str(body.get("cid", ""))[:40]
        if cid.endswith("-diag"):  # a player's raw report, for the log only
            synclog.info("sync %s: %s", cid[:-5], body.get("diag"))
        elif cid:
            off = _float(body.get("off"))
            if abs(off - offsets.get(cid, 0.0)) > 0.3:
                synclog.info("sync %s: offset %.2f s", cid, off)
            offsets[cid] = off
            while len(offsets) > 256:
                offsets.pop(next(iter(offsets)))
        return JSONResponse({"ok": True})
    a = dj.anchor(request.query_params.get("sid", ""))
    return JSONResponse({"anchor": a[0] if a else None, "conn": a[1] if a else 0, "set": a[2] if a else None})


async def events(request: Request):
    cid = request.query_params.get("cid", "")[:40]

    async def gen():
        try:
            while True:
                if await request.is_disconnected():
                    break
                st = await asyncio.to_thread(dj.state, offsets.get(cid, 0.0))
                yield f"data: {json.dumps(st, separators=(',', ':'))}\n\n"
                await asyncio.sleep(1.0)
        finally:
            offsets.pop(cid, None)

    return StreamingResponse(gen(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})


async def skip(request: Request):
    return JSONResponse(dj.skip())


async def dj_set(request: Request):
    """{op: "stop"}: this song is the last one. {op: "keep"}: take that back. A set starts with the stream (start=1)."""
    op = (await request.json()).get("op")
    if op not in ("stop", "keep"):
        return JSONResponse({"ok": False}, status_code=400)
    return JSONResponse(await asyncio.to_thread(dj.finish if op == "stop" else dj.keep_playing))


async def reshuffle(request: Request):
    return JSONResponse(dj.reshuffle())


async def settings(request: Request):
    try:
        body = await request.json()
        pool = body.get("pool")
        if pool is not None and not (isinstance(pool, dict) and pool.get("type") in ("all", "family", "genre", "folder")
                                     and isinstance(pool.get("value") or "", str)):
            raise ValueError
    except (ValueError, AttributeError):
        return JSONResponse({"ok": False, "reason": "bad request"}, status_code=400)
    return JSONResponse(dj.configure(mode=body.get("mode"), pool=body.get("pool"), beat_only=body.get("beat_only"),
                                     length=body.get("length")))


async def rescan(request: Request):
    lib.request_scan()
    return JSONResponse({"ok": True})


async def party(request: Request):
    """The host's side of the party requests: GET, or POST {op: start|end|pause|resume|remove|block|unname|name_ok|name_no|up|down|tv_ok|tv_no|tv_off, id}."""
    if request.method == "GET":
        return JSONResponse(await asyncio.to_thread(dj.party.view))
    try:
        body = await request.json()
        op, rid = str(body.get("op") or ""), int(body.get("id") or 0)
    except (ValueError, TypeError, AttributeError):
        return JSONResponse({"ok": False, "reason": "bad request"}, status_code=400)
    return JSONResponse(await asyncio.to_thread(dj.party.host, op, rid))


async def party_qr(request: Request):
    """For the address this page was opened on. Through Cloudflare it is always the public one."""
    host = None if "cf-ray" in request.headers else request.headers.get("host")
    return Response(dj.party.qr(host), media_type="image/svg+xml", headers={"Cache-Control": "no-store"})


async def guest(request: Request):
    """The only thing the guests' request page can reach (see Split)."""
    try:
        body = await request.json()
        if not isinstance(body, dict):
            raise ValueError
    except ValueError:
        return JSONResponse({"ok": False, "reason": "bad request"}, status_code=400)
    op, pick = request.path_params["op"], _pick()
    if op == "colours":  # only for the request page itself: guests can't ask for it
        return JSONResponse({"map": colour.shades(pick), "js": colour.script(pick)})
    status, out = await asyncio.to_thread(dj.party.guest, op, body)
    if out.get("set") is False:  # an allowed TV, and nothing plays
        out = {**out, "intro": await asyncio.to_thread(_intro_tag)}
    return JSONResponse({**out, "hue": pick} if op in ("state", "tv") else out, status_code=status)


LOADING = {"loading": True, "reason": "the DJ is still getting your library ready"}


async def facets(request: Request):
    if not lib.ready:
        return JSONResponse(LOADING, status_code=503)
    return JSONResponse(await asyncio.to_thread(lib.facets))


def _jingle() -> str:
    """The start-up music, as a path in the music folder: the one picked on the page, else JINGLE. "" = none."""
    j = lib.get_setting("jingle") if lib else None
    return config.JINGLE if j is None else j


async def settings_page(request: Request):
    """The Settings page. GET, or POST some of prefs.KNOWN, or {"jingle": a song's id, 0 for none}."""
    if request.method == "POST":
        try:
            body = dict(await request.json())
            song = body.pop("jingle", None)
        except (ValueError, TypeError):
            return JSONResponse({"ok": False, "reason": "bad request"}, status_code=400)
        t = await asyncio.to_thread(lib.track, song) if type(song) is int and song else None
        if song and not t or not prefs.save(lib, body):
            return JSONResponse({"ok": False, "reason": "That value isn't allowed"}, status_code=400)
        if song is not None:
            lib.set_setting("jingle", t["rel"] if t else "")
    name = _jingle()
    vpn = await asyncio.to_thread(lib.imports.vpn) if config.IMPORTS_ENABLED else {}
    return JSONResponse({"ok": True, **prefs.load(lib), "shown": colour.shades(_pick()).get(colour.ORANGE, colour.ORANGE), "jingle": await asyncio.to_thread(lib.title_of, name) if name else None,
                         "imports": config.IMPORTS_ENABLED, "vpn_kind": vpn.get("kind")})


async def vpn_test(request: Request):
    return JSONResponse(await asyncio.to_thread(lib.imports.vpn, True) if config.IMPORTS_ENABLED else {})


async def jingle(request: Request):
    """The start-up music the page plays while the DJ gets ready."""
    name = _jingle()
    path = os.path.join(config.MUSIC_DIR, name)
    if not name or not os.path.isfile(path):
        return JSONResponse({"ok": False}, status_code=404)
    return FileResponse(path, headers={"Cache-Control": "no-cache"})


_intro_lock, _intro_bad = threading.Lock(), set()


def _intro_tag() -> str:
    """The start-up music as it is now, in a word: another song or file gives another one. "" = none that plays."""
    name = _jingle()
    path = os.path.join(config.MUSIC_DIR, name)
    if not name or not os.path.isfile(path):
        return ""
    s = os.stat(path)
    tag = hashlib.sha256(f"{name}|{s.st_size}|{s.st_mtime_ns}".encode()).hexdigest()[:16]
    return "" if tag in _intro_bad else tag


def _intro_file() -> str | None:
    """The start-up music as an MP3 without its tags: many TVs can't play the other kinds. Made once, kept until the song changes."""
    folder = os.path.join(config.DATA_DIR, "intro")
    with _intro_lock:
        tag = _intro_tag()
        out = os.path.join(folder, f"{tag}.mp3")
        if not tag or os.path.isfile(out):
            return out if tag else None
        os.makedirs(folder, exist_ok=True)
        for old in os.listdir(folder):
            os.remove(os.path.join(folder, old))
        try:
            p = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", os.path.join(config.MUSIC_DIR, _jingle()), "-vn", "-map_metadata", "-1",
                                "-ar", "44100", "-ac", "2", "-b:a", "192k", "-f", "mp3", out + ".tmp"], capture_output=True, timeout=50)
        except subprocess.TimeoutExpired:
            p = None
        if p is None or p.returncode or not os.path.getsize(out + ".tmp"):
            log.warning("the start-up music can't be played on TVs: %s", p.stderr.decode(errors="replace").strip()[-200:] if p else "it takes too long to convert")
            _intro_bad.add(tag)
            return None
        os.replace(out + ".tmp", out)
        return out


async def tv_intro(request: Request):
    """The start-up music for a TV that the host allowed. It plays there while the DJ doesn't."""
    if not dj.party.tv_in(request.headers.get("x-tv")):
        return JSONResponse({"ok": False}, status_code=403)
    out = await asyncio.to_thread(_intro_file)
    return FileResponse(out, media_type="audio/mpeg") if out else JSONResponse({"ok": False}, status_code=404)


async def tracks(request: Request):
    """Analysed songs for the library browser: ?q=text&family=house&limit=60. All words of q must match."""
    if not lib.ready:
        return JSONResponse(LOADING, status_code=503)
    words = [w for w in (request.query_params.get("q") or "").lower().split() if w]
    fam = request.query_params.get("family")
    try:
        limit = max(1, min(500, int(request.query_params.get("limit", "60"))))
    except ValueError:
        limit = 60
    anchor, fit = await asyncio.to_thread(dj.fit_scores)
    hits = []
    for t in lib.candidates():
        if fam and t.get("family") != fam:
            continue
        title, artist = (t.get("title") or ""), (t.get("artist") or "")
        hay = f"{artist} {title} {t.get('album') or ''} {t['rel']}".lower()
        if words and not all(w in hay for w in words):
            continue
        q = " ".join(words)
        rank = (0 if q and title.lower().startswith(q) else 1 if q and artist.lower().startswith(q) else
                2 if q and q in f"{artist} {title}".lower() else 3)
        # best fits after the last song lined up first (within the same text match rank)
        hits.append((rank, -fit.get(t["id"], 0.0), artist.lower(), title.lower(), t))
    hits.sort(key=lambda x: x[:4])
    out = []
    for _, _, _, _, t in hits[:limit]:
        a = t["a"]
        out.append({"id": t["id"], "artist": t.get("artist"), "title": t.get("title"), "album": t.get("album"),
                    "genre": t.get("genre"), "family": t.get("family"), "style": t.get("style"),
                    "genre_label": G.label(t.get("family"), t.get("style")), "genre_src": t.get("genre_src"),
                    "genre_conf": t.get("genre_conf"), "duration": a["duration"],
                    "bpm": a["bpm"], "conf": a["bpm_conf"], "key": a["key"], "key_name": a.get("key_name"),
                    "energy": a["energy"], "lufs": a["lufs"], "intro_bars": a["intro_bars"], "outro_bars": a["outro_bars"],
                    "phrase_conf": a.get("phrase_conf"), "four_parts": bool(a.get("sb_drums")),
                    "mapped": lib.has_map(t["id"]), "fit_score": fit.get(t["id"]),
                    "vocal_share": round(sum(a["vocals"]) / max(1, len(a["vocals"])), 2) if "vocals" in a else None})
    after = {"id": anchor["id"], "title": anchor.get("title"), "artist": anchor.get("artist")} if anchor else None
    return JSONResponse({"total": len(hits), "tracks": out, "after": after} if request.query_params.get("v") == "2" else out)


async def queue(request: Request):
    """The listener's queue: GET it, or POST {op: add|remove|move|clear, id, index}."""
    if request.method == "GET":
        return JSONResponse({"queue": dj._queue_view()})
    try:
        body = await request.json()
        tid = int(body["id"]) if body.get("id") is not None else None
        index = int(body["index"]) if body.get("index") is not None else None
    except (ValueError, TypeError, KeyError):
        return JSONResponse({"ok": False, "reason": "bad request"}, status_code=400)
    op = body.get("op")
    if op not in ("add", "remove", "move", "clear"):
        return JSONResponse({"ok": False, "reason": "unknown op"}, status_code=400)
    if op == "clear":
        await asyncio.to_thread(lib.imports.clear)
    return JSONResponse(dj.queue_op(op, tid, index))


async def imports(request: Request):
    """YouTube imports: GET the list, or POST {url, order} to add one, or {op: "cancel"|"retry", id}."""
    im = lib.imports
    if request.method == "GET":
        return JSONResponse({"on": im.on, "imports": im.view()})
    try:
        body = await request.json()
        op, tid = body.get("op") or "add", int(body.get("id") or 0)
    except (ValueError, TypeError, AttributeError):
        return JSONResponse({"ok": False, "reason": "bad request"}, status_code=400)
    if op == "add":
        return JSONResponse(await asyncio.to_thread(im.add, str(body.get("url") or "")[:500], str(body.get("order") or "")))
    if op == "retry":
        return JSONResponse({"ok": await asyncio.to_thread(im.retry, tid)})
    if op == "cancel":
        return JSONResponse({"ok": await asyncio.to_thread(im.cancel, tid) is not None})
    return JSONResponse({"ok": False, "reason": "unknown op"}, status_code=400)


def _cover_for(path: str, out: str) -> bool:
    """The song's cover as the file out: whole, or not at all."""
    temp = f"{out[:-4]}.{secrets.token_hex(4)}.tmp.jpg"
    try:
        if not _cover(path, temp) or not os.path.getsize(temp):
            return False
        os.replace(temp, out)
        return True
    except subprocess.TimeoutExpired:
        return False
    finally:
        with contextlib.suppress(OSError):
            os.remove(temp)


def _cover(path: str, out: str) -> bool:
    d = os.path.dirname(path)
    for name in ("cover", "folder", "front", "album", "Cover", "Folder", "Front"):
        for ext in ("jpg", "jpeg", "png", "webp"):
            f = os.path.join(d, f"{name}.{ext}")
            if os.path.isfile(f):
                subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", f, "-vf", "scale=400:-2", "-frames:v", "1", out],
                               capture_output=True, timeout=20)
                return os.path.isfile(out)
    p = subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", path, "-an", "-map", "0:v:0", "-vf", "scale=400:-2",
                        "-frames:v", "1", out], capture_output=True, timeout=20)
    if p.returncode == 0 and os.path.isfile(out):
        return True
    imgs = sorted(glob.glob(os.path.join(glob.escape(d), "*.jpg")))
    if imgs:
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", imgs[0], "-vf", "scale=400:-2", "-frames:v", "1", out],
                       capture_output=True, timeout=20)
        return os.path.isfile(out)
    return False


async def art(request: Request):
    tid = int(request.path_params["tid"])
    if is_import(tid):
        cover = lib.imports.cover(tid)
        return FileResponse(cover, headers={"Cache-Control": "max-age=3600"}) if cover else Response(status_code=404)
    cache = os.path.join(config.DATA_DIR, "art")
    os.makedirs(cache, exist_ok=True)
    out = os.path.join(cache, f"{tid}.jpg")
    miss = os.path.join(cache, f"{tid}.none")
    if not os.path.isfile(out) and not os.path.isfile(miss):
        t = lib.track(tid)
        ok = False
        if t:
            ok = await asyncio.to_thread(_cover_for, t["path"], out)
        if not ok:
            open(miss, "w").close()
    if os.path.isfile(out):
        return FileResponse(out, headers={"Cache-Control": "max-age=86400"})
    return Response(status_code=404)


async def song_wave(request: Request):
    w = await asyncio.to_thread(lib.wave, int(request.path_params["tid"]))
    if w is None:
        return JSONResponse({"ok": False}, status_code=404)
    return JSONResponse(w, headers={"Cache-Control": "max-age=600"})


async def song_map(request: Request):
    """GET a song's map (dj-stems), with the current analysis' sections and the listener's corrections."""
    tid = int(request.path_params["tid"])
    m = await asyncio.to_thread(lib.song_map, tid)
    if m is None:
        return JSONResponse({"ok": False, "reason": "unknown song"}, status_code=404)
    return JSONResponse(m)


async def mix_note(request: Request):
    """POST {note, rating: -1|0|1}: the listener's note on a played mix (kept with that mix's plan)."""
    mid = request.path_params["mid"]
    try:
        body = await request.json()
        note = str(body.get("note") or "").strip()[:4000]
        rating = max(-1, min(1, int(body.get("rating") or 0)))
    except (ValueError, TypeError):
        return JSONResponse({"ok": False, "reason": "bad request"}, status_code=400)
    ok = await asyncio.to_thread(lib.set_mix_note, mid, note, rating)
    if not ok:
        return JSONResponse({"ok": False, "reason": "unknown mix"}, status_code=404)
    dj.notes_rev = getattr(dj, "notes_rev", 0) + 1
    return JSONResponse({"ok": True})


async def mix_notes(request: Request):
    return JSONResponse(await asyncio.to_thread(lib.noted_mixes))


def _move_week() -> dict:
    import time
    from . import planner as P
    with lib.lock:
        rows = lib.db.execute("SELECT type, rating, COALESCE(note_at, played_at) FROM mixes WHERE rating != 0 "
                              "ORDER BY COALESCE(note_at, played_at)").fetchall()
    rows = [(r[0], r[1], r[2]) for r in rows]
    return {"rated": len(rows), "moves": P.move_summary(rows, time.time())}


async def move_week(request: Request):
    """GET the last 7 days of rated mixes per move type, and which moves rose or fell."""
    return JSONResponse(await asyncio.to_thread(_move_week))


async def map_label(request: Request):
    """POST {bar, label, map: "map"|"old"}: the listener says what a section really is ("" removes it)."""
    tid = int(request.path_params["tid"])
    try:
        body = await request.json()
        bar = int(body["bar"])
        label = str(body.get("label") or "")
        which = body.get("map") if body.get("map") in ("map", "old") else "map"
    except (ValueError, TypeError, KeyError):
        return JSONResponse({"ok": False, "reason": "bad request"}, status_code=400)
    from .library import MAP_LABELS
    if label and label not in MAP_LABELS:
        return JSONResponse({"ok": False, "reason": "unknown label"}, status_code=400)
    await asyncio.to_thread(lib.set_label_fix, tid, bar, label, which)
    return JSONResponse({"ok": True, "fixes": lib.label_fixes(tid)})


async def genre_fix(request: Request):
    """POST {value: "house/deep"}: 2.3, the listener's genre for this song ("" goes back to automatic)."""
    tid = int(request.path_params["tid"])
    try:
        value = str((await request.json()).get("value") or "").strip()
    except (ValueError, TypeError, AttributeError):
        return JSONResponse({"ok": False, "reason": "bad request"}, status_code=400)
    if is_import(tid):  # gone after it has played: nothing to remember
        fs = G.family_from_label(value) if value else None
        label = G.label(*fs) if fs else None
    else:
        label = await asyncio.to_thread(lib.set_genre_fix, tid, value)
    if label is None:  # also a style that the family doesn't have
        return JSONResponse({"ok": False, "reason": "unknown genre"}, status_code=400)
    fs = G.family_from_label(value) if value else None
    if fs:  # show it on the decks right away
        for p in (dj.cur, dj.nxt):
            if p is not None and p.track.get("id") == tid:
                p.track.update(family=fs[0], style=fs[1], genre_src="you")
    return JSONResponse({"ok": True, "label": label})


def _on_deck(tid: int) -> bool:
    return any(p is not None and p.track.get("id") == tid for p in (dj.cur, dj.nxt))


async def delete_track(request: Request):
    """POST: move a song to .dj-trash; one on a deck goes once it has finished."""
    tid = int(request.path_params["tid"])
    if is_import(tid):
        res = await asyncio.to_thread(lib.imports.cancel, tid)
        return JSONResponse({"ok": res is not None, "when": res, "youtube": True}, status_code=200 if res else 404)
    res = await asyncio.to_thread(lib.delete_song, tid, _on_deck(tid))
    if res is None:
        return JSONResponse({"ok": False, "reason": "unknown song"}, status_code=404)
    if res == "failed":
        return JSONResponse({"ok": False, "reason": f"Couldn't delete that song: {lib.trash_failed.get(tid)}"})
    if tid in dj.queue:
        dj.queue[:] = [q for q in dj.queue if q != tid]
    return JSONResponse({"ok": True, "when": res})


notice: dict = {}  # something to tell the host later on: {"at", "text"}


async def leftovers(request: Request):
    """Stems of songs that left the library. GET: how many and how much; POST deletes them."""
    done = await asyncio.to_thread(lib.clear_leftovers) if request.method == "POST" else {}
    return JSONResponse({"ok": True, **await asyncio.to_thread(lib.leftovers), **({"done": done} if done else {})})


async def _trash_loop():
    """Songs deleted while playing: move them once they are off both decks."""
    while True:
        await asyncio.sleep(10)
        for tid in list(lib.trash_pending):
            if not _on_deck(tid):
                try:
                    title = (await asyncio.to_thread(lib.track, tid) or {}).get("title")
                    if not await asyncio.to_thread(lib.trash_now, tid):
                        notice.update(at=time.time(), text=f"Couldn't delete {title}: {lib.trash_failed.get(tid)}")
                except Exception:  # noqa: BLE001
                    log.exception("trash: song %d", tid)


async def health(request: Request):
    return JSONResponse({"ok": True, "running": dj.running})


routes = [
    Route("/", index),
    Route("/stream.mp3", stream),
    Route("/api/state", state),
    Route("/api/events", events),
    Route("/api/sync", sync, methods=["GET", "POST"]),
    Route("/api/dj", dj_set, methods=["POST"]),
    Route("/api/skip", skip, methods=["POST"]),
    Route("/api/reshuffle", reshuffle, methods=["POST"]),
    Route("/api/settings", settings, methods=["POST"]),
    Route("/api/prefs", settings_page, methods=["GET", "POST"]),
    Route("/api/vpn/test", vpn_test, methods=["POST"]),
    Route("/api/leftovers", leftovers, methods=["GET", "POST"]),
    Route("/api/rescan", rescan, methods=["POST"]),
    Route("/api/facets", facets),
    Route("/api/tracks", tracks),
    Route("/api/queue", queue, methods=["GET", "POST"]),
    Route("/api/imports", imports, methods=["GET", "POST"]),
    Route("/api/party", party, methods=["GET", "POST"]),
    Route("/api/party/qr.svg", party_qr),
    Route("/api/art/{tid:int}", art),
    Route("/api/health", health),
    Route("/jingle", jingle),
    Route("/api/map/{tid:int}", song_map),
    Route("/api/wave/{tid:int}", song_wave),
    Route("/api/map/{tid:int}/label", map_label, methods=["POST"]),
    Route("/api/track/{tid:int}/genre", genre_fix, methods=["POST"]),
    Route("/api/track/{tid:int}/delete", delete_track, methods=["POST"]),
    Route("/api/mix/{mid}/note", mix_note, methods=["POST"]),
    Route("/api/notes", mix_notes),
    Route("/api/moves/week", move_week),
    Mount("/static", GZipMiddleware(Starlette(routes=[Route("/style.css", style), Route("/colours.js", colours), Mount("/", StaticFiles(directory=config.WEB_DIR))])), name="static"),
]

app = login.guard(Starlette(routes=routes, lifespan=lifespan))


guest_app = Starlette(routes=[Route("/guest/sound", tv_sound, methods=["POST"]), Route("/guest/intro", tv_intro), Route("/guest/{op}", guest, methods=["POST"])])


class Split:
    """The guests' request page shares a network of its own with the DJ. Whatever arrives on the DJ's address there gets
    guest_app and nothing else, on any port; the DJ page and its controls answer on every other address."""

    def __init__(self, party_ip: str | None):
        self.party_ip = party_ip

    async def __call__(self, scope, receive, send):
        ours = scope["type"] == "lifespan" or self.party_ip is None or (scope.get("server") or ("",))[0] != self.party_ip
        await (app if ours else guest_app)(scope, receive, send)


def main():
    def listen(host: str, port: int) -> socket.socket:
        s = socket.socket()
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind((host, port))
        return s
    socks, ip = [listen("0.0.0.0", config.PORT)], None
    if config.PARTY_HOST:
        for _ in range(5):
            try:
                ip = socket.gethostbyname(config.PARTY_HOST)
                socks.append(listen(ip, config.PARTY_PORT))
                break
            except OSError as e:
                log.warning("the guests' request page can't reach the DJ yet: %s", e)
                time.sleep(1)
    uvicorn.Server(uvicorn.Config(Split(ip), log_level="warning", timeout_graceful_shutdown=2)).run(sockets=socks)


if __name__ == "__main__":
    main()
