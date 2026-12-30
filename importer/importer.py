"""Downloads the audio of YouTube videos for the DJ, one at a time.

POST /jobs {"id": 1000000001, "video_id": "..."} or {"id": ..., "playlist": "...", "video_id": first one or "", "shuffle": false}   GET /jobs/<id>   DELETE /jobs/<id>
  with "vpn": false to leave the VPN out, and "strict": true to download nothing when the VPN doesn't work
GET /vpn says which VPN is set up. GET /vpn/test tries it.
Writes <id>.opus (or .m4a) into /imports/audio and the cover into /imports/work/<id>.cover.jpg.
"""
from __future__ import annotations

import json
import logging
import os
import queue
import random
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

logging.basicConfig(level="INFO", format="%(asctime)s %(levelname)s importer: %(message)s")
log = logging.getLogger("importer")

ROOT = os.environ.get("IMPORTS_DIR", "/imports")
AUDIO, WORK = os.path.join(ROOT, "audio"), os.path.join(ROOT, "work")
TMP = os.path.join(AUDIO, ".tmp")
BASE_LIB, LIBS = "/opt/ytdlp", os.environ.get("YTDLP_DIR", "/ytdlp")
MIN_S, MAX_S = 60, int(os.environ.get("IMPORTS_MAX_S", "600"))
LIST_MAX = 20                         # songs taken from a playlist
LIST_SCAN, LIST_SCAN_RANDOM = 300, 1000  # how far into it to look for them
UPDATE_S = 7 * 86400
# A web proxy that leaves through a VPN, as host:port ("" = no VPN): your own, or the vpn container of compose.yaml
VPN = re.sub(r"^https?://|/+$", "", os.environ.get("VPN_PROXY", "").strip())
BUILT_IN = not VPN and "vpn" in os.environ.get("EXTRAS", "").replace(" ", "").split(",")
VPN = "vpn:8888" if BUILT_IN else VPN
VPN_CONTROL = "http://vpn:8000/v1/vpn/status"  # how the built-in one changes its server
ASK = os.environ.get("ROTATE_DIR", "/rotate")  # optional: a script of yours changes the VPN server when "rotate" appears, and answers with "rotated"
VPN_TRY_S = 150                       # one try through the VPN
TURNS, TURNS_UNTIL_S = 2, 150         # new VPN servers per song, and none after this long
TURNS_HOUR = 12 if BUILT_IN else 4    # other apps may share your own VPN, and each change cuts them off for a few seconds
TURN_WAIT_S = 90
VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
LIST_ID = re.compile(r"[A-Za-z0-9_-]{10,80}")

jobs: dict[int, dict] = {}
todo: "queue.Queue[int]" = queue.Queue()
running: dict = {"id": None, "proc": None}
turned: list[float] = []  # when the VPN was asked to change


# ---------------------------------------------------------------- yt-dlp and its updates
def lib_dir() -> str:
    """The newest installed yt-dlp that worked: a dated folder on the volume, else the one in the image."""
    try:
        with open(os.path.join(LIBS, "current")) as f:
            d = os.path.join(LIBS, os.path.basename(f.read().strip()))
        if os.path.isdir(d):
            return d
    except OSError:
        pass
    return BASE_LIB


def _env(lib: str) -> dict:
    return {**os.environ, "PYTHONPATH": lib}


def update(nightly: bool = False) -> bool:
    """Install the latest yt-dlp next to the current one; switch only if it starts."""
    new = os.path.join(LIBS, str(int(time.time())))
    cmd = [sys.executable, "-m", "pip", "install", "-q", "--no-cache-dir", "--target", new, "yt-dlp[default]"]
    try:
        subprocess.run(cmd + (["--pre"] if nightly else []), check=True, capture_output=True, timeout=300)
        v = subprocess.run([sys.executable, "-m", "yt_dlp", "--version"], env=_env(new), check=True, capture_output=True,
                           text=True, timeout=60).stdout.strip()
    except (subprocess.SubprocessError, OSError) as e:
        log.warning("yt-dlp update failed, keeping the current one: %s", e)
        shutil.rmtree(new, ignore_errors=True)
        return False
    old = lib_dir()
    with open(os.path.join(LIBS, "current.tmp"), "w") as f:
        f.write(os.path.basename(new))
    os.replace(os.path.join(LIBS, "current.tmp"), os.path.join(LIBS, "current"))
    for n in os.listdir(LIBS):  # keep this one and the previous one
        if n.isdigit() and os.path.join(LIBS, n) not in (new, old):
            shutil.rmtree(os.path.join(LIBS, n), ignore_errors=True)
    log.info("yt-dlp is now %s", v)
    return True


def _age() -> float:
    try:
        return time.time() - os.path.getmtime(os.path.join(LIBS, "current"))
    except OSError:
        return float("inf")


# ---------------------------------------------------------------- names and errors
_JUNK = re.compile(r"\s*[(\[][^()\[\]]*\b(official|lyrics?|lyrical|audio|video|visuali[sz]er|hd|hq|4k|mv|m/v)\b[^()\[\]]*[)\]]", re.I)


def names(m: dict) -> tuple[str, str]:
    """(title, artist): YouTube's music fields, else "Artist - Title" from the video's title."""
    ch = re.sub(r"\s+- Topic$", "", m.get("channel") or m.get("uploader") or "")
    if m.get("track") and m.get("artist"):
        return m["track"], m["artist"]
    t = _JUNK.sub("", m.get("title") or "").strip() or (m.get("title") or "Unknown")
    parts = re.split(r"\s+[-\u2013\u2014]\s+", t, maxsplit=1)
    if len(parts) == 2 and all(parts):
        return parts[1].strip(), parts[0].strip()
    return t, ch


REASONS = (
    ("playlist does not exist", "This playlist is private or doesn't exist"),
    ("private playlist", "This playlist is private"),
    ("private video", "This video is private"),
    ("confirm your age", "This video is age-restricted"),
    ("members-only", "This video is for channel members only"),
    ("premieres in", "This video isn't out yet"),
    ("larger than max-filesize", "This file is too large"),
)
BLOCKED = (  # another IP address may help
    ("not a bot", "YouTube asked for a sign-in, try again later"),
    ("in your country", "This video is blocked in your country"),
)
_NET = re.compile(r"http error (403|429|5\d\d)|too many requests|rate-limited|try again later|timed? ?out|connection|proxy|"
                  r"unreachable|ssl|resolve|resolution|remote end closed|incompleteread|captcha")
FAILED = "YouTube download failed"


def reason(err: str) -> tuple[str, str]:
    """(message for the page, "final", "blocked" = another IP may help, or "other" = a newer yt-dlp may help)"""
    low = re.sub(r"\[[\w:+]+\] [\w-]+: ", "", err).lower()  # without the video's id
    for table, kind in ((REASONS, "final"), (BLOCKED, "blocked")):
        for k, msg in table:
            if k in low:
                return msg, kind
    if _NET.search(low):
        return FAILED, "blocked"
    if "unavailable" in low:
        return "This video is unavailable", "final"
    return FAILED, "other"


# ---------------------------------------------------------------- the way out: VPN, another VPN server, normal connection
def vpn_state() -> str:
    """"up", "down" (no internet through it: another server may help) or "gone" (the proxy isn't running)."""
    host, _, port = VPN.rpartition(":")
    try:
        with socket.create_connection((host, int(port)), 5) as s:
            s.settimeout(15)
            s.sendall(b"CONNECT www.youtube.com:443 HTTP/1.1\r\n\r\n")
            head = s.recv(100)
    except TimeoutError:
        return "down"
    except (OSError, ValueError):
        return "gone"
    return "up" if b" 200 " in head else "down" if head else "gone"


def _exit(proxy: str) -> dict:
    """Where the internet sees us: {"ip", "loc"}."""
    o = urllib.request.build_opener(urllib.request.ProxyHandler({"https": proxy} if proxy else {}))
    with o.open("https://www.cloudflare.com/cdn-cgi/trace", timeout=15) as f:
        return dict(x.split("=", 1) for x in f.read(4000).decode().splitlines() if "=" in x)


def test_vpn() -> dict:
    """{"state": "up", "down" or "gone", "country": of the VPN's exit, "hidden": it isn't the normal connection's address}"""
    out = {"state": vpn_state() if VPN else "gone", "country": None, "hidden": None}
    if out["state"] != "up":
        return out
    try:
        there = _exit("http://" + VPN)
        out["country"] = there.get("loc")
        out["hidden"] = there.get("ip") != _exit("").get("ip")
    except (OSError, ValueError) as e:
        log.warning("VPN test: %s", e)
        if out["country"] is None:
            out["state"] = "down"
    return out


def _another_server(jid: int) -> bool:
    """The built-in VPN picks another server when it is stopped and started."""
    t0 = time.time()
    try:
        for status in ("stopped", "running"):
            req = urllib.request.Request(VPN_CONTROL, method="PUT", data=json.dumps({"status": status}).encode())
            with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=30):
                pass
    except OSError as e:
        log.warning("the VPN container doesn't answer: %s", e)
        return False
    while time.time() - t0 < TURN_WAIT_S and jid in jobs:
        if vpn_state() == "up":
            log.info("VPN: another server after %.0f s", time.time() - t0)
            return True
        time.sleep(2)
    return False


def turn_vpn(jid: int) -> bool:
    """Ask for another VPN server and wait for it."""
    now = time.time()
    turned[:] = [t for t in turned if now - t < 3600]
    if len(turned) >= TURNS_HOUR:
        log.warning("VPN already changed %d times this hour, not again", TURNS_HOUR)
        return False
    if BUILT_IN:
        turned.append(now)
        return _another_server(jid)
    ask, answer = os.path.join(ASK, "rotate"), os.path.join(ASK, "rotated")
    try:
        if os.path.exists(answer):
            os.remove(answer)
        open(ask, "w").close()
        turned.append(now)
        log.info("asked the VPN script for another server")
        while time.time() - now < TURN_WAIT_S and jid in jobs:
            time.sleep(1)
            if os.path.exists(answer):
                with open(answer) as f:
                    ok = f.read().strip() == "ok"
                log.info("VPN script: %s after %.0f s", "new server" if ok else "no server works", time.time() - now)
                return ok
        os.remove(ask)
    except OSError as e:
        log.warning("VPN script not reachable: %s", e)
        return False
    log.warning("the VPN script didn't answer")
    return False


def fetch(jid: int, j: dict, attempt) -> str:
    """attempt(j, proxy, seconds) by the best way that works. Returns the last error text."""
    what, t0, turns, updated, err = j["playlist"] or j["video_id"], time.time(), 0, False, ""
    vpn = VPN and j["via"] == "vpn"
    while vpn and jid in jobs:
        state = vpn_state()
        err = attempt(j, "http://" + VPN, VPN_TRY_S) if state == "up" else f"VPN {state}: no connection"
        if not err:
            return ""
        kind = reason(err)[1]
        log.warning("%s: through the VPN: %s", what, err)
        if kind == "final" or jid not in jobs:
            return err
        if state == "gone":
            break
        if kind == "other":
            if updated or not update(nightly=True):
                break
            updated = True
        elif turns >= TURNS or time.time() - t0 > TURNS_UNTIL_S or not turn_vpn(jid):
            break
        else:
            turns += 1
        _clean(jid)
    if jid not in jobs:
        return err
    if vpn and j["strict"]:
        log.warning("%s: not downloaded, because the VPN is required", what)
        if reason(err)[1] == "blocked" and vpn_state() != "up":
            j["error"] = "The VPN isn't working, so nothing was downloaded"
        return err
    if vpn:
        log.warning("%s: NOT THROUGH THE VPN, using the normal connection", what)
        j["via"] = "home"
        _clean(jid)
    err = attempt(j, "", 600)
    if err and jid in jobs:
        log.warning("%s: %s", what, err)
        if reason(err)[0] == FAILED and not updated and update(nightly=True) and jid in jobs:
            err = attempt(j, "", 600)
    return err


# ---------------------------------------------------------------- one download
def _clean(jid: int):
    for d in (TMP, AUDIO, WORK):
        for n in os.listdir(d):
            if n.split(".", 1)[0] == str(jid):
                try:
                    os.remove(os.path.join(d, n))
                except OSError:
                    pass


def download(jid: int, j: dict, proxy: str, limit: int) -> str:
    """Runs yt-dlp once. Returns its error text ("" = the file is in TMP)."""
    cmd = [sys.executable, "-m", "yt_dlp", "--ignore-config", "--no-playlist", "--no-simulate", "--no-mtime",
           "-f", "bestaudio[acodec^=opus]/bestaudio[ext=m4a]/bestaudio", "-x", "--audio-format", "best",
           "--match-filters", f"!is_live & duration>={MIN_S} & duration<={MAX_S}", "--max-filesize", "60M",
           "--socket-timeout", "20", "--retries", "3", "--write-thumbnail", "--convert-thumbnails", "jpg",
           "--proxy", proxy, "--newline", "--progress", "--progress-template", "download:PCT %(progress._percent_str)s",
           "--print", "pre_process:META %(.{title,artist,track,duration,uploader,channel,is_live})j",
           "-o", os.path.join(TMP, f"{jid}.%(ext)s"), "--", f"https://www.youtube.com/watch?v={j['video_id']}"]
    p = subprocess.Popen(cmd, env=_env(lib_dir()), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                         errors="replace")
    running.update(id=jid, proc=p)
    err = []

    def stop():
        err.append("ERROR: timed out")
        p.kill()
    killer = threading.Timer(limit, stop)
    killer.start()
    try:
        for line in p.stdout:
            line = line.strip()
            if line.startswith("META "):
                m = json.loads(line[5:])
                j["title"], j["artist"] = names(m)
                j["duration"] = m.get("duration")
                if m.get("is_live"):
                    j["error"] = "Live streams can't be imported"
                elif not m.get("duration") or m["duration"] > MAX_S:
                    j["error"] = f"Longer than {MAX_S // 60} minutes"
                elif m["duration"] < MIN_S:
                    j["error"] = "Shorter than a minute"
            elif line.startswith("PCT "):
                try:
                    j["percent"] = int(float(line[4:].strip().rstrip("%")))
                except ValueError:
                    pass
            elif "ERROR" in line or "max-filesize" in line:
                err.append(line)
        p.wait()
    finally:
        killer.cancel()
        running.update(id=None, proc=None)
    if j.get("error"):
        return ""
    if any(audio_file(jid)):
        return ""
    return "\n".join(err)[-1500:] or f"yt-dlp ended with code {p.returncode} and no file"


def read_list(j: dict, proxy: str, limit: int) -> str:
    """Lists a playlist without downloading: up to LIST_MAX songs of a fitting length. Returns the error text."""
    cmd = [sys.executable, "-m", "yt_dlp", "--ignore-config", "--flat-playlist", "-J", "--proxy", proxy,
           "--playlist-end", str(LIST_SCAN_RANDOM if j["shuffle"] else LIST_SCAN), "--socket-timeout", "20", "--retries", "3", "--", f"https://www.youtube.com/playlist?list={j['playlist']}"]
    try:
        p = subprocess.run(cmd, env=_env(lib_dir()), capture_output=True, text=True, errors="replace", timeout=min(limit, 180))
        m = json.loads(p.stdout or "null")
    except subprocess.TimeoutExpired:
        return "timed out"
    except ValueError:
        m = None
    if not m or not m.get("entries"):
        return "\n".join(x for x in p.stderr.splitlines() if "ERROR" in x)[-1500:] or "empty playlist"
    songs = [e for e in m["entries"] if e and VIDEO_ID.fullmatch(e.get("id") or "")]
    first = next((i for i, e in enumerate(songs) if e["id"] == j["video_id"]), 0)
    out, long = {}, 0
    if j["shuffle"]:
        first = 0
        random.shuffle(songs)
    for e in songs[first:]:
        d = e.get("duration") or 0  # none: private, deleted or live
        if d > MAX_S:
            long += 1
        elif d >= MIN_S and e.get("live_status") in (None, "not_live", "was_live") and e["id"] not in out:
            title, artist = names(e)
            out[e["id"]] = {"video_id": e["id"], "title": title, "artist": artist, "duration": d}
            if len(out) == LIST_MAX:
                break
    j.update(title=m.get("title"), entries=list(out.values()), skipped=long)
    if not out:
        j["error"] = f"No songs of 1 to {MAX_S // 60} minutes in this playlist"
    return ""


def audio_file(jid: int) -> tuple[str, str]:
    for ext in ("opus", "m4a", "ogg", "mp3", "webm"):
        f = os.path.join(TMP, f"{jid}.{ext}")
        if os.path.isfile(f):
            return f, ext
    return "", ""


def run(jid: int):
    j = jobs.get(jid)
    if j is None or j["state"] != "waiting":
        return
    j["state"] = "downloading"
    t0 = time.time()
    _clean(jid)
    err = fetch(jid, j, read_list if j["playlist"] else partial(download, jid))
    if err and jid in jobs:
        j["error"] = j["error"] or reason(err)[0]
    if jid not in jobs or j["error"]:  # cancelled, or no luck
        _clean(jid)
        j["state"] = "failed"
        return
    if j["playlist"]:
        j["state"] = "done"
        log.info("playlist %s: %d songs, %d too long", j["playlist"], len(j["entries"]), j["skipped"])
        return
    src, ext = audio_file(jid)
    if os.path.isfile(os.path.join(TMP, f"{jid}.jpg")):
        os.replace(os.path.join(TMP, f"{jid}.jpg"), os.path.join(WORK, f"{jid}.cover.jpg"))
    os.replace(src, os.path.join(AUDIO, f"{jid}.{ext}"))
    for n in os.listdir(TMP):
        if n.split(".", 1)[0] == str(jid):
            os.remove(os.path.join(TMP, n))
    j.update(state="done", percent=100, ext=ext)
    log.info("%s: %s - %s in %.0f s, %s", j["video_id"], j["artist"], j["title"], time.time() - t0,
             "through the VPN" if j["via"] == "vpn" else "normal connection")


def worker():
    while True:
        try:
            jid = todo.get(timeout=600)
        except queue.Empty:
            if _age() > UPDATE_S:
                update()
            continue
        try:
            run(jid)
        except Exception:  # noqa: BLE001
            log.exception("job %s failed", jid)
            if jid in jobs:
                jobs[jid].update(state="failed", error="YouTube download failed")


# ---------------------------------------------------------------- HTTP (internal network only)
class Handler(BaseHTTPRequestHandler):
    def _send(self, code: int, body: dict):
        b = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def _jid(self) -> int | None:
        m = re.fullmatch(r"/jobs/(\d{10})", self.path)
        return int(m.group(1)) if m else None

    def do_GET(self):
        if self.path == "/vpn":
            return self._send(200, {"kind": "built-in" if BUILT_IN else "own" if VPN else ""})
        if self.path == "/vpn/test":
            return self._send(200, test_vpn())
        j = jobs.get(self._jid())
        self._send(200, j) if j else self._send(404, {"error": "unknown job"})

    def do_POST(self):
        try:
            b = json.loads(self.rfile.read(min(2000, int(self.headers.get("Content-Length") or 0))))
            jid, vid, lst = int(b["id"]), str(b["video_id"]), str(b.get("playlist") or "")
        except (ValueError, KeyError, TypeError):
            return self._send(400, {"error": "bad request"})
        if self.path != "/jobs" or not re.fullmatch(r"\d{10}", str(jid)) or not (VIDEO_ID.fullmatch(vid) or lst and not vid) \
                or lst and not LIST_ID.fullmatch(lst):
            return self._send(400, {"error": "bad request"})
        j = jobs.get(jid)
        if j is None or j["state"] == "failed":
            jobs[jid] = {"id": jid, "video_id": vid, "state": "waiting", "percent": 0, "error": None, "title": None,
                         "artist": None, "duration": None, "ext": None, "playlist": lst, "via": "vpn" if VPN and b.get("vpn", True) else "direct",
                         "strict": bool(b.get("strict")),
                         "shuffle": bool(b.get("shuffle"))}
            todo.put(jid)
        self._send(200, jobs[jid])

    def do_DELETE(self):
        jid = self._jid()
        jobs.pop(jid, None)
        if jid is not None and running["id"] == jid and running["proc"]:
            running["proc"].kill()
        self._send(200, {"ok": True})

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    for d in (AUDIO, WORK, TMP):
        os.makedirs(d, exist_ok=True)
    open(os.path.join(ROOT, ".ignore"), "a").close()  # Jellyfin and other players skip a folder with this file
    for n in os.listdir(TMP):  # half-finished downloads of an earlier run
        os.remove(os.path.join(TMP, n))
    threading.Thread(target=worker, daemon=True).start()
    log.info("ready (max %d min, VPN %s)", MAX_S // 60, vpn_state() if VPN else "off")
    ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("PORT", "9200"))), Handler).serve_forever()
