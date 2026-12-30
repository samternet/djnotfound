"""The guests' request page: search, ask for a song, see the line. The only part of the DJ that may go public.

It holds no songs, no database and no secrets. It can only call a few fixed functions on the DJ (OPS), and pass on the
stream to a TV that the host allowed (sound)."""
import ipaddress
import json
import os
import re
import secrets
import time

import httpx
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response, StreamingResponse
from starlette.routing import Route

DJ = os.environ.get("DJ_URL", "http://dj-party:9161")
EDGE = os.environ.get("EDGE_HOST", "")  # only for a proxy of your own that sends the guest's address as x-guest-ip ("" = none)
WEB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")
OPS = {"enter", "state", "search", "request", "cancel", "vote", "fire", "name", "rename", "tv", "hype", "throw", "guess", "shake"}
FIELDS = {"enter": ("code", "key"), "state": (), "search": ("q", "genre", "start", "list"), "request": ("id", "url"), "cancel": ("id",), "vote": ("song",),
          "fire": ("song",), "name": ("name",), "rename": ("name",), "tv": ("fresh", "sid", "off", "lite", "since"),
          "hype": ("id",), "throw": ("what",), "guess": ("id", "pick"), "shake": ("id",)}
FONTS = {f for f in os.listdir(os.path.join(WEB, "fonts")) if f.endswith(".woff2")}
BODY_MAX = 2048
HEX = re.compile(r"#[0-9a-f]{6}")
GUEST = re.compile(r"[A-Za-z0-9_-]{22}")
DAY = 24 * 3600
HEADERS = {
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; font-src 'self'; media-src 'self'; "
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
            if len(self.hits) > 5000:
                return False
        t, c = self.hits.get(key, (now, 0))
        if now - t >= self.s:
            t, c = now, 0
        self.hits[key] = (t, c + 1)
        return c < self.n


# Guests on one Wi-Fi share an address, so the limit per address is loose
per_ip, per_guest = Limit(1200, 60), Limit(90, 60)
per_guest_add, all_adds = Limit(6, 20), Limit(60, 60)
per_tv_sound = Limit(20, 60)
client = httpx.AsyncClient(base_url=DJ, timeout=8, trust_env=False)


def ip(request: Request) -> str:
    """The guest's internet address, set by Cloudflare when the page is behind it, or by your own proxy (EDGE_HOST). An IPv6 phone
    can change the second half of its address itself."""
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


hues = {"at": -9.0, "map": {}, "js": "window.hue=function(h){return h};window.tone=function(h){return[1,3,5].map(function(i){return parseInt(h.substr(i,2),16)/255})};window.repaint=function(p){if(p)location.reload()};"}


async def paint(name: str) -> str:
    """A file of the page in the host's colour. Without an answer from the DJ it keeps the last one."""
    if time.monotonic() - hues["at"] > 2:
        hues["at"] = time.monotonic()
        try:
            r = await client.post("/guest/colours", content="{}", timeout=2)
            if r.status_code == 200 and "js" in r.json():
                hues.update(r.json())
        except (httpx.HTTPError, ValueError):
            pass
    if name == "colours.js":
        return hues["js"]
    with open(os.path.join(WEB, name), encoding="utf-8") as f:
        return HEX.sub(lambda m: hues["map"].get(m[0], m[0]), f.read())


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
    if op == "tv" and "cf-ray" not in request.headers:  # opened at home: the DJ checks it, and the QR code follows it
        body["host"] = request.headers.get("host", "")[:40]
    return await ask(op, {**body, "guest": guest, "addr": ip(request)})


async def sound(request: Request):
    """The DJ's stream for a TV. The DJ checks before each piece that the host still allows it."""
    tv = request.cookies.get("tv", "")
    if not GUEST.fullmatch(tv):
        return no(403, "not allowed")
    if not (per_ip.ok(ip(request)) and per_tv_sound.ok(tv)):
        return no(429, "Too fast. Wait a minute.")
    body = {"guest": tv, "sid": request.query_params.get("sid", "")[:24], "lead": request.query_params.get("lead", "")[:8]}
    try:
        r = await client.send(client.build_request("POST", "/guest/sound", content=json.dumps(body), timeout=httpx.Timeout(8, read=60)), stream=True)
    except httpx.HTTPError:
        return no(503, "The DJ isn't answering.")
    if r.status_code != 200:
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
    return StreamingResponse(pieces(), media_type="audio/mpeg")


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


app = Starlette(routes=[
    Route("/", page), Route("/tv", page), Route("/tv/sound", sound), Route("/tv.js", static("tv.js", "text/javascript")), Route("/tv.css", static("tv.css", "text/css")), Route("/orb.js", static("orb.js", "text/javascript")),
    Route("/colours.js", static("colours.js", "text/javascript")), Route("/app.js", static("app.js", "text/javascript")),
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
            await send(m)
        await app(scope, receive, out if scope["type"] == "http" else send)


if __name__ == "__main__":
    uvicorn.run(Headers(), host="0.0.0.0", port=int(os.environ.get("PORT", "9160")), log_level="warning",
                server_header=False, limit_concurrency=200, timeout_keep_alive=10)
