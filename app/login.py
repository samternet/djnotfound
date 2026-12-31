"""The password in front of the DJ page. The guests' page isn't behind it.

Whoever opens the page first chooses it, and /data/login.json keeps only a hash. Delete that file to choose again.
DJ_PASSWORD, if set, is used instead."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import html
import json
import os
import secrets
import time
from urllib.parse import parse_qs

from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse

from . import config

WRONG, WRONG_ALL, WRONG_S = 10, 100, 300  # wrong passwords in this time from one address (or a browser that signed in before), and from all the others
YEAR = 365 * 86400
COOKIE, KNOWN = "dj", "dj-known"  # KNOWN marks a browser that signed in before: others' wrong passwords can't lock it out
SHORTEST = 8
_wrong: list[tuple] = []   # (time, who)
paint = str   # server.py puts the host's colour in


def _path(name: str) -> str:
    return os.path.join(config.DATA_DIR, name)


def _hash(password: str, salt: str) -> str:
    return hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=2**14, r=8, p=1).hex()


def _saved() -> dict | None:
    """The chosen password's salt and hash, or None before anybody chose one."""
    try:
        with open(_path("login.json")) as f:
            return json.load(f)
    except FileNotFoundError:
        return None


def _choose(password: str) -> bool:
    """False if somebody else was first."""
    salt = secrets.token_hex(16)
    data = json.dumps({"salt": salt, "hash": _hash(password, salt)})
    temp = _path(f"login.{secrets.token_hex(4)}")
    with open(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
        f.write(data)
    try:
        os.link(temp, _path("login.json"))  # whole or not at all, and never over an existing one
        return True
    except FileExistsError:
        return False
    finally:
        os.unlink(temp)


def _right(password: str) -> bool:
    if config.DJ_PASSWORD:
        return hmac.compare_digest(password.encode(), config.DJ_PASSWORD.encode())
    saved = _saved()
    return bool(saved) and hmac.compare_digest(_hash(password, saved["salt"]), saved["hash"])


def token() -> str | None:
    """The cookie of a signed-in browser, None before a password is chosen. A new password makes every old cookie worthless."""
    secret = config.DJ_PASSWORD or (_saved() or {}).get("hash")
    return _sign(secret) if secret else None


def _sign(text: str) -> str:
    path = _path("login.key")
    try:
        with open(path) as f:
            key = f.read()
    except FileNotFoundError:
        key = secrets.token_hex(32)
        with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
            f.write(key)
    return hmac.new(key.encode(), text.encode(), hashlib.sha256).hexdigest()


PAGE = """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>DJ Not Found</title><style>
* { box-sizing: border-box; } body { margin: 0; min-height: 100dvh; display: grid; place-items: center; padding: 24px; background: #22090d; color: #fff0ea; font: 18px/1.45 system-ui, sans-serif; }
form { width: 100%; max-width: 360px; display: grid; gap: 14px; } h1 { margin: 0; font-size: 40px; line-height: 1.05; } svg { display: block; width: 48px; height: 48px; margin: 0 0 10px -6px; fill: none; stroke: #ff7a4d; stroke-width: 2.2; stroke-linecap: round; stroke-linejoin: round; } p { margin: 0; }
p:empty { display: none; } label { font-weight: 600; } input, button { width: 100%; height: 56px; border-radius: 8px; font: inherit; font-size: 19px; }
input { margin-top: 8px; padding: 0 16px; border: 2px solid #8a4a4c; background: #2e0e14; color: inherit; } button { border: 0; background: #ff7a4d; color: #22090d; font-weight: 600; cursor: pointer; }
</style></head><body><form method="post" action="/login"><h1><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4.5 14.5V12a7.5 7.5 0 0115 0v2.5M4.5 14.5H7V20H5.5a1 1 0 01-1-1zM19.5 14.5H17V20h1.5a1 1 0 001-1z"/></svg>DJ Not Found</h1>FIELDS<p role="alert">NOTE</p></form></body></html>"""


SIGN_IN = """<label>Password<input name="password" type="password" autocomplete="current-password" autofocus required></label>
<button>Open the DJ page</button>"""
CHOOSE = f"""<p>Choose a password for this page. Whoever has it can skip and delete your songs. Guests don't need it.</p>
<label>New password<input name="password" type="password" autocomplete="new-password" minlength="{SHORTEST}" autofocus required></label>
<label>The same again<input name="again" type="password" autocomplete="new-password" minlength="{SHORTEST}" required></label>
<button>Save the password</button>"""


def _page(note: str = "", status: int = 200) -> HTMLResponse:
    fields = SIGN_IN if token() else CHOOSE
    return HTMLResponse(paint(PAGE).replace("NOTE", html.escape(note)).replace("FIELDS", fields), status_code=status, headers={"Cache-Control": "no-store"})


def _speaker(request: Request) -> bool:
    """A speaker with the stream key. It can listen and nothing else."""
    return (bool(config.STREAM_KEY) and request.scope["path"] == "/stream.mp3" and request.method in ("GET", "HEAD")
            and hmac.compare_digest(request.query_params.get("key", "").encode(), config.STREAM_KEY.encode()))


def guard(app):
    async def check(scope, receive, send):
        if scope["type"] != "http" or scope["path"] == "/api/health":
            return await app(scope, receive, send)
        request = Request(scope, receive)
        if scope["path"] == "/login" and scope["method"] == "POST":
            return await (await _login(request))(scope, receive, send)
        if _speaker(request):
            return await app(scope, receive, send)
        cookie = token()
        if cookie and hmac.compare_digest(request.cookies.get(COOKIE, "").encode(), cookie.encode()):
            return await (RedirectResponse("/", 303) if scope["path"] == "/login" else app)(scope, receive, send)
        r = _page() if scope["path"] in ("/", "/login") else JSONResponse({"ok": False, "reason": "Sign in first"}, status_code=401)
        await r(scope, receive, send)
    return check


def _known(request: Request) -> str | None:
    """The id of a browser that signed in before."""
    i, _, mark = request.cookies.get(KNOWN, "").partition(".")
    return i if i and hmac.compare_digest(mark.encode(), _sign(f"known {i}").encode()) else None


def _who(request: Request) -> str:
    """The address a password comes from. Behind Cloudflare it is in a header, which anyone at home could make up: WRONG_ALL covers that."""
    h = request.headers
    return (h.get("cf-connecting-ip", "")[:45] if "cf-ray" in h else "") or (request.client.host if request.client else "")


async def _login(request: Request):
    known = None
    raw = b""
    async for part in request.stream():
        raw += part
        if len(raw) > 2000:
            return _page("That didn't work.", 413)
    form = parse_qs(raw.decode("utf-8", "replace"))
    given = form.get("password", [""])[0]
    if token() is None:
        if request.headers.get("sec-fetch-site") == "cross-site":
            return _page("That didn't work.", 403)
        if len(given) < SHORTEST:
            return _page(f"Use at least {SHORTEST} characters.", 400)
        if given != form.get("again", [""])[0]:
            return _page("The two passwords aren't the same.", 400)
        if not await asyncio.to_thread(_choose, given):
            return _page("Somebody has just chosen a password.", 409)
    else:
        now, known = time.time(), _known(request)
        who = f"known {known}" if known else _who(request)
        _wrong[:] = [w for w in _wrong if now - w[0] < WRONG_S]
        if sum(w[1] == who for w in _wrong) >= WRONG or not known and sum(not w[1].startswith("known ") for w in _wrong) >= WRONG_ALL:
            return _page("Too many wrong passwords. Wait 5 minutes.", 429)
        _wrong.append(mine := (now, who))
        if not await asyncio.to_thread(_right, given):
            return _page("That's not the password.", 403)
        if mine in _wrong:
            _wrong.remove(mine)
    r = RedirectResponse("/", 303)
    known = known or secrets.token_hex(8)
    for name, value in ((COOKIE, token()), (KNOWN, f"{known}.{_sign(f'known {known}')}")):
        r.set_cookie(name, value, max_age=YEAR, httponly=True, samesite="lax", secure=request.headers.get("x-forwarded-proto") == "https")
    return r
