"""The guests' request page: search, ask for a song, see the line. The only part of the DJ that may go public.

It holds no songs, no database and no secrets. It can only call a few fixed functions on the DJ (OPS), and pass on the
stream to a TV that the host allowed (sound)."""
import asyncio
import base64
import contextlib
import ipaddress
import json
import os
import random
import re
import secrets
import socket
import time

import httpx
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response, StreamingResponse
from starlette.routing import Route

DJ = os.environ.get("DJ_URL", "http://dj-party:9161")
EDGE = os.environ.get("EDGE_HOST", "")  # only for a proxy of your own that sends the guest's address as x-guest-ip ("" = none)
DOOR = os.environ.get("DOOR_HOST", "party-screen")  # door.py: guests at home come through it
WEB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")
OPS = {"enter", "state", "search", "request", "cancel", "vote", "fire", "name", "rename", "tv", "hype", "throw", "guess", "shake"}
FIELDS = {"enter": ("code", "key"), "state": (), "search": ("q", "genre", "start", "list"), "request": ("id", "url"), "cancel": ("id",), "vote": ("song",),
          "fire": ("song",), "name": ("name",), "rename": ("name",), "tv": ("fresh", "sid", "off", "lite", "since", "call"),
          "hype": ("id",), "throw": ("what",), "guess": ("id", "pick"), "shake": ("id", "hits")}
FONTS = {f for f in os.listdir(os.path.join(WEB, "fonts")) if f.endswith(".woff2")}
BODY_MAX = 2048
HEX = re.compile(r"#[0-9a-f]{6}")
GUEST = re.compile(r"[A-Za-z0-9_-]{22}")
DAY = 24 * 3600
HEADERS = {
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; font-src 'self'; img-src data:; media-src 'self'; "
                               "base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer",
    "X-Robots-Tag": "noindex, nofollow", "Cache-Control": "no-store",
}


class Limit:
    """At most n calls per key in s seconds."""

    def __init__(self, n: int, s: float):
        self.n, self.s, self.hits = n, s, {}

    def ok(self, key: str) -> bool:
        now = time.monotonic()
        if len(self.hits) > 5000:
            self.hits = {k: v for k, v in self.hits.items() if now - v[0] < self.s}
            if len(self.hits) > 5000 and key not in self.hits:  # who is here already goes on
                return False
        t, c = self.hits.get(key, (now, 0))
        if now - t >= self.s:
            t, c = now, 0
        self.hits[key] = (t, c + 1)
        return c < self.n


# Guests on one Wi-Fi share an address, so the limit per address is loose
per_ip, per_guest = Limit(1200, 60), Limit(90, 60)
per_guest_add, all_adds = Limit(6, 20), Limit(60, 60)
per_tv_sound, per_tv_intro = Limit(20, 60), Limit(40, 60)
client = httpx.AsyncClient(base_url=DJ, timeout=8, trust_env=False)


door = {"ip": None}


async def find_door() -> None:
    """Keeps door.py's address up to date: its container can restart with another one."""
    while True:
        try:
            door["ip"] = (await asyncio.get_running_loop().getaddrinfo(DOOR, None, family=socket.AF_INET))[0][4][0]
        except OSError:
            pass
        await asyncio.sleep(30)


def at_home(request: Request) -> bool:
    """Came through port 9160 of the PC. Nothing on that way sets headers but the guest's own browser."""
    return bool(request.client and door["ip"] and request.client.host == door["ip"])


def ip(request: Request) -> str:
    """The guest's internet address, set by Cloudflare when the page is behind it, or by your own proxy (EDGE_HOST). An IPv6 phone
    can change the second half of its address itself. Guests at home all share the door's address."""
    if at_home(request):
        return request.client.host
    own = "x-guest-ip" if EDGE and request.headers.get("host") == EDGE else "cf-connecting-ip"
    a = (request.headers.get(own) or (request.client.host if request.client else ""))[:45]
    try:
        v = ipaddress.ip_address(a)
        return a if v.version == 4 else str(ipaddress.ip_network((v, 64), strict=False))
    except ValueError:
        return ""


def no(status: int, reason: str) -> JSONResponse:
    return JSONResponse({"ok": False, "reason": reason}, status_code=status)


async def ask(op: str, body: dict) -> JSONResponse:
    try:
        r = await client.post(f"/guest/{op}", content=json.dumps(body))
        return JSONResponse(r.json(), status_code=r.status_code if r.status_code in (200, 400) else 502)
    except (httpx.HTTPError, ValueError):
        return no(503, "The DJ isn't answering. It may be restarting, try again in a minute.")


tally = {"id": None, "hits": 0, "who": set()}  # how often the phones shook before this drop. The DJ only counts who did; the TV wants to know how hard


# The TV calls a guest by name: a song, or anything else on the page, within CALL_S earns a cheer, and nothing a roast
CALL_S, SAID_S, CALL_HERE = 75, 60, 40  # seconds: the call, how long its end is told, and since when the guest's page must have asked for news
DID = {"request", "throw", "fire", "hype", "guess", "vote", "shake"}
CHEERS_SONG = ("{0} added a song. Give it up for {0}!", "A song from {0}! Make some noise.", "{0} understood the assignment. Applause!", "{0} saved the party. Hands up!")
CHEERS = ("{0} showed up. Make some noise!", "{0} answered the call. Applause!", "Everybody cheer for {0}!")
SLOW = ("{0} is still loading.", "We asked {0} for a song and got a moment of silence.", "{0} left the DJ on read.", "Breaking news: {0} pressed nothing.",
        "{0} had one job. The job says hi.", "The DJ chair waited for {0}. It got cold.", "{0} is still scrolling. Send help.", "{0} played the sound of silence. Bold set.")
names: dict[str, tuple] = {}  # guest -> (name, when the page last asked)
call = {"id": 0, "name": "", "state": "", "until": 0.0, "end": 0.0, "say": ""}  # state: "wait", then "won" or "lost"


def calls(op: str, guest: str, s: dict, name=None) -> bool:
    """Follows the call, and tells the TVs and that guest's phone about it: True when s got news. name: whom a TV wants to call."""
    now = time.time()

    def end(state: str, lines: tuple):
        call.update(state=state, end=now, say=random.choice([x for x in lines if x.format(call["name"]) != call["say"]]).format(call["name"]))

    if call["state"] == "wait" and now > call["until"]:
        end("lost", SLOW)
    if not s.get("ok"):
        return False
    if op == "state":
        if len(names) > 3000:
            names.clear()
        names[guest] = (s.get("name"), now)
    me = names.get(guest, ("", 0))[0] == call["name"] != ""
    if op in DID and me and call["state"] == "wait":
        end("won", CHEERS_SONG if op == "request" else CHEERS)
    if op == "tv" and name and call["state"] != "wait" and now - call["end"] > 10 and any(n == name and now - at < CALL_HERE for n, at in names.values()):
        call.update(id=call["id"] + 1 if call["id"] else int(now), name=name, state="wait", until=now + CALL_S)
    if not (op == "tv" or op == "state" and me) or not call["state"] or call["state"] != "wait" and now - call["end"] > SAID_S:
        return False
    s["call"] = {"id": call["id"], "name": call["name"], "state": call["state"], "left": max(0, round(call["until"] - now)), "say": call["say"] if call["state"] != "wait" else ""}
    return True


def eve(s: dict) -> bool:
    """The heads-up 5 minutes before the New Year, by TZ: the DJ itself speaks up only for the last 2."""
    now = time.time()
    year = time.localtime(now).tm_year + 1
    left = time.mktime((year, 1, 1, 0, 0, 0, 0, 0, -1)) - now
    if (s.get("year") or {}).get("test"):  # an older DJ can still send a try-out: nothing shows it any more
        s["year"] = None
        return True
    if not 110 < left < 330 or not s.get("ok") or s.get("year"):
        return False
    s["year"] = {"year": year, "in": round(left, 2)}
    return True


def shaken(guest: str, body: dict) -> JSONResponse:
    tally["hits"] += max(0, min(60, body.get("hits") if isinstance(body.get("hits"), int) else 0))
    return JSONResponse({"ok": True, "wait": round(max(.7, len(tally["who"]) * .12), 2)})  # more phones, fewer messages from each


hues = {"at": -9.0, "map": {}, "js": ""}


HOLD, HOLDS = 50, 300  # seconds a phone's question about the colour can stay open, and how many phones can have one open
turn = asyncio.Condition()
held, watcher = 0, None


async def colours() -> None:
    """Asks the DJ for the host's colour, and tells the phones that wait for a new one. Without an answer the last one stays."""
    hues["at"], old = time.monotonic(), hues["js"]
    try:
        r = await client.post("/guest/colours", content="{}", timeout=2)
        if r.status_code == 200 and "js" in r.json():
            hues.update(r.json())
    except (httpx.HTTPError, ValueError):
        pass
    if hues["js"] != old:
        async with turn:
            turn.notify_all()


def pick() -> str:
    m = re.search(r'w\.hues = "(#[0-9a-f]{6})"', hues["js"])
    return m[1] if m else "#ff7a4d"


async def watch() -> None:
    """One question a second to the DJ, however many phones wait, and none when no phone does."""
    while held:
        await colours()
        await asyncio.sleep(1)


async def hue(request: Request):
    """Answers as soon as the colour isn't the phone's any more, or after HOLD seconds."""
    global held, watcher
    if held >= HOLDS or not per_ip.ok(ip(request)):
        return no(429, "Too many requests. Wait a minute.")
    has = request.query_params.get("c", "")
    held += 1
    try:
        if watcher is None or watcher.done():
            watcher = asyncio.create_task(watch())
        async with turn:
            await asyncio.wait_for(turn.wait_for(lambda: hues["js"] and pick() != "#" + has), HOLD)
    except asyncio.TimeoutError:
        pass
    finally:
        held -= 1
    return JSONResponse({"hue": pick() if hues["js"] else None})


def icon(file: str) -> str:
    """An icon as an address that holds the picture: iPhones fetch icon files without the sign-in cookie."""
    with open(os.path.join(WEB, file), "rb") as f:
        return "data:image/png;base64," + base64.b64encode(f.read()).decode()


async def paint(name: str) -> str:
    """A file of the page in the host's colour."""
    if time.monotonic() - hues["at"] > 2:
        await colours()
    with open(os.path.join(WEB, name), encoding="utf-8") as f:
        text = f.read()
    if name == "colours.js":
        return text.replace("MAP,", json.dumps(hues["map"]) + ",").replace("PICK\"", pick() + "\"")
    text = HEX.sub(lambda m: hues["map"].get(m[0], m[0]), text)
    text = re.sub(r"data:,((?:icon|tab)\.png)", lambda m: icon(m[1]), text)
    return re.sub(r"/(colours|style|tv)\.(js|css)\"", lambda m: m[0] if m[0] == '/tv.js"' else f'/{m[1]}-{pick()[1:]}.{m[2]}"', text) if name.endswith(".html") else text


async def painted(request: Request):
    """A file with a colour in its name. Only ever in that colour, because Cloudflare may keep it."""
    name, c = request.path_params["name"], request.path_params["c"]
    kind = {"colours.js": "text/javascript", "style.css": "text/css", "tv.css": "text/css"}.get(f"{name}.{request.path_params['kind']}")
    if not kind or not per_ip.ok(ip(request)):
        return no(404, "unknown")
    if pick() != "#" + c and time.monotonic() - hues["at"] > .2:
        await colours()
    text = await paint(f"{name}.{request.path_params['kind']}")
    return Response(text, media_type=kind) if pick() == "#" + c else no(404, "unknown")


async def page(request: Request):
    """The guests' page, and the TV's (/tv). A TV has a cookie of its own: it is no guest, and it can only look and play the stream."""
    tv = request.url.path == "/tv"
    kind = "tv" if tv else "guest"
    r = Response(await paint("tv.html" if tv else "index.html"), media_type="text/html")
    if not GUEST.fullmatch(request.cookies.get(kind, "")):
        r.set_cookie(kind, secrets.token_urlsafe(16), max_age=DAY, httponly=True, samesite="lax",
                     secure=request.headers.get("x-forwarded-proto") == "https")
    return r


async def api(request: Request):
    op = request.path_params["op"]
    if op not in OPS:
        return no(404, "unknown")
    if not per_ip.ok(ip(request)):
        return no(429, "Too many requests. Wait a minute.")
    if request.headers.get("content-type", "").split(";")[0].strip() != "application/json":  # no cross-site forms
        return no(415, "bad request")
    guest = request.cookies.get("tv" if op == "tv" else "guest", "")
    if not GUEST.fullmatch(guest):
        return no(403, "Your browser blocks cookies. Allow them for this page and reload it.")
    if not per_guest.ok(guest):
        return no(429, "Too fast. Wait a minute.")
    if op == "request" and not (per_guest_add.ok(guest) and all_adds.ok("")):
        return no(429, "Too fast. Wait a few seconds.")
    raw = b""
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > BODY_MAX:
            return no(413, "bad request")
    try:
        sent = json.loads(raw or b"{}")
        if not isinstance(sent, dict):
            raise ValueError
    except (ValueError, RecursionError):
        return no(400, "bad request")
    body = {k: sent[k] for k in FIELDS[op] if isinstance(sent.get(k), (str, int))}
    if op == "tv" and (at_home(request) or "cf-ray" not in request.headers):  # opened at home: the DJ checks it, and the QR code follows it
        body["host"] = request.headers.get("host", "")[:40]
    name = body.pop("call", None)
    if op == "shake" and body.get("id") == tally["id"] and guest in tally["who"]:
        return shaken(guest, body)
    r = await ask(op, {**{k: v for k, v in body.items() if k != "hits"}, "guest": guest, "addr": ip(request)})
    if op == "shake" and json.loads(r.body).get("ok"):
        if body.get("id") != tally["id"]:
            tally.update(id=body.get("id"), hits=0, who=set())
        tally["who"].add(guest)
        calls(op, guest, {"ok": True})
        return shaken(guest, body)
    if op in ("tv", "state") or op in DID:
        s = json.loads(r.body)
        new = calls(op, guest, s, name)
        if op in ("tv", "state"):
            new = eve(s) or new
        if op == "tv" and s.get("shake"):
            s["shake"]["hits"], new = tally["hits"] if s["shake"]["id"] == tally["id"] else 0, True
        if new:
            return JSONResponse(s, status_code=r.status_code)
    return r


async def sound(request: Request):
    """The DJ's stream for a TV. The DJ checks before each piece that the host still allows it.
    ?intro=...: the start-up music instead (the same address, so a proxy in front that lets only known ones through needs no change)."""
    if "intro" in request.query_params:
        return await intro(request)
    body = {k: request.query_params.get(k, "")[:n] for k, n in (("sid", 24), ("lead", 8))}
    return await music(request, per_tv_sound, lambda tv: client.build_request("POST", "/guest/sound", content=json.dumps({**body, "guest": tv}), timeout=httpx.Timeout(8, read=60)))


async def intro(request: Request):
    """The start-up music for a TV, while nothing plays. Browsers ask for it in ranges."""
    part = {k: request.headers[k][:100] for k in ("range", "if-range") if k in request.headers}
    return await music(request, per_tv_intro, lambda tv: client.build_request("GET", "/guest/intro", headers={**part, "x-tv": tv}, timeout=httpx.Timeout(8, read=60)))


async def music(request: Request, limit: Limit, ask_for):
    tv = request.cookies.get("tv", "")
    if not GUEST.fullmatch(tv):
        return no(403, "not allowed")
    if not (per_ip.ok(ip(request)) and limit.ok(tv)):
        return no(429, "Too fast. Wait a minute.")
    try:
        r = await client.send(ask_for(tv), stream=True)
    except httpx.HTTPError:
        return no(503, "The DJ isn't answering.")
    if r.status_code not in (200, 206):
        await r.aclose()
        return no(403, "not allowed")

    async def pieces():
        try:
            async for piece in r.aiter_raw():
                yield piece
        except httpx.HTTPError:
            pass  # the DJ restarted: the page asks again
        finally:
            await r.aclose()
    return StreamingResponse(pieces(), r.status_code, {k: r.headers[k] for k in ("content-length", "content-range", "accept-ranges", "etag") if k in r.headers}, "audio/mpeg")


def static(name: str, kind: str):
    async def f(request: Request):
        if name.endswith(".css") or name == "colours.js":
            return Response(await paint(name), media_type=kind)
        return FileResponse(os.path.join(WEB, name), media_type=kind)
    return f


async def font(request: Request):
    name = request.path_params["name"]
    return FileResponse(os.path.join(WEB, "fonts", name), media_type="font/woff2") if name in FONTS else no(404, "unknown")


async def health(request: Request):
    return Response("ok")


@contextlib.asynccontextmanager
async def life(app):
    task = asyncio.create_task(find_door())
    yield
    task.cancel()


app = Starlette(lifespan=life, routes=[
    Route("/", page), Route("/tv", page), Route("/tv/sound", sound), Route("/tv.js", static("tv.js", "text/javascript")), Route("/tv.css", static("tv.css", "text/css")), Route("/orb.js", static("orb.js", "text/javascript")),
    Route("/{name}-{c}.{kind}", painted), Route("/api/hue", hue, methods=["POST"]), Route("/colours.js", static("colours.js", "text/javascript")), Route("/app.js", static("app.js", "text/javascript")),
    Route("/style.css", static("style.css", "text/css")), Route("/healthz", health), Route("/fonts/{name}", font),
    Route("/api/{op}", api, methods=["POST"]),
])


class Headers:
    """The security headers, on every answer."""

    async def __call__(self, scope, receive, send):
        async def out(m):
            if m["type"] == "http.response.start":
                own = {k.lower().encode() for k in HEADERS}
                m["headers"] = [h for h in m["headers"] if h[0].lower() not in own] \
                    + [(k.lower().encode(), v.encode()) for k, v in HEADERS.items()]
                if m["status"] == 200 and scope["path"].startswith("/fonts/"):  # these never change
                    m["headers"] = [h for h in m["headers"] if h[0] != b"cache-control"] + [(b"cache-control", b"public, max-age=2592000")]
                if m["status"] in (200, 206) and scope["path"] == "/tv/sound" and b"intro=" in scope["query_string"]:  # its address changes with the song
                    m["headers"] = [h for h in m["headers"] if h[0] != b"cache-control"] + [(b"cache-control", b"private, max-age=86400")]
            await send(m)
        await app(scope, receive, out if scope["type"] == "http" else send)


if __name__ == "__main__":
    uvicorn.run(Headers(), host="0.0.0.0", port=int(os.environ.get("PORT", "9160")), log_level="warning",
                server_header=False, limit_concurrency=200 + HOLDS, timeout_keep_alive=10)
