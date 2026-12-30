"""An optional password in front of the DJ page (DJ_PASSWORD). The guests' page isn't behind it."""
from __future__ import annotations

import hashlib
import hmac
import html
import os
import secrets
import time
from urllib.parse import parse_qs

from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse

from . import config

WRONG, WRONG_S = 10, 300   # wrong passwords from everybody in this time, then nobody can try
YEAR = 365 * 86400
COOKIE = "dj"
_wrong: list[float] = []


def _token() -> str:
    """The cookie of a signed-in browser. A new password makes every old one worthless."""
    path = os.path.join(config.DATA_DIR, "login.key")
    try:
        with open(path) as f:
            key = f.read()
    except FileNotFoundError:
        key = secrets.token_hex(32)
        with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
            f.write(key)
    return hmac.new(key.encode(), config.DJ_PASSWORD.encode(), hashlib.sha256).hexdigest()


PAGE = """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>DJ Not Found</title><style>
* { box-sizing: border-box; } body { margin: 0; min-height: 100dvh; display: grid; place-items: center; padding: 24px; background: #22090d; color: #fff0ea; font: 18px/1.45 system-ui, sans-serif; }
form { width: 100%; max-width: 360px; display: grid; gap: 14px; } h1 { margin: 0; font-size: 40px; line-height: 1.05; } svg { display: block; width: 48px; height: 48px; margin: 0 0 10px -6px; fill: none; stroke: #ff7a4d; stroke-width: 2.2; stroke-linecap: round; stroke-linejoin: round; } p { margin: 0; }
label { font-weight: 600; } input, button { width: 100%; height: 56px; border-radius: 8px; font: inherit; font-size: 19px; }
input { margin-top: 8px; padding: 0 16px; border: 2px solid #8a4a4c; background: #2e0e14; color: inherit; } button { border: 0; background: #ff7a4d; color: #22090d; font-weight: 600; cursor: pointer; }
</style></head><body><form method="post" action="/login"><h1><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4.5 14.5V12a7.5 7.5 0 0115 0v2.5M4.5 14.5H7V20H5.5a1 1 0 01-1-1zM19.5 14.5H17V20h1.5a1 1 0 001-1z"/></svg>DJ Not Found</h1><label>Password<input name="password" type="password" autocomplete="current-password" autofocus required></label>
<button>Open the DJ page</button><p role="alert">NOTE</p></form></body></html>"""


def _page(note: str = "", status: int = 200) -> HTMLResponse:
    return HTMLResponse(PAGE.replace("NOTE", html.escape(note)), status_code=status, headers={"Cache-Control": "no-store"})


def guard(app):
    if not config.DJ_PASSWORD:
        return app
    token = _token()

    async def check(scope, receive, send):
        if scope["type"] != "http" or scope["path"] == "/api/health":
            return await app(scope, receive, send)
        request = Request(scope, receive)
        if scope["path"] == "/login" and scope["method"] == "POST":
            return await (await _login(request, token))(scope, receive, send)
        if hmac.compare_digest(request.cookies.get(COOKIE, "").encode(), token.encode()):
            return await (RedirectResponse("/", 303) if scope["path"] == "/login" else app)(scope, receive, send)
        r = _page() if scope["path"] in ("/", "/login") else JSONResponse({"ok": False, "reason": "Sign in first"}, status_code=401)
        await r(scope, receive, send)
    return check


async def _login(request: Request, token: str):
    raw = b""
    async for part in request.stream():
        raw += part
        if len(raw) > 2000:
            return _page("That didn't work.", 413)
    now = time.time()
    _wrong[:] = [t for t in _wrong if now - t < WRONG_S]
    if len(_wrong) >= WRONG:
        return _page("Too many wrong passwords. Wait 5 minutes.", 429)
    given = parse_qs(raw.decode("utf-8", "replace")).get("password", [""])[0]
    if not hmac.compare_digest(given.encode(), config.DJ_PASSWORD.encode()):
        _wrong.append(now)
        return _page("That's not the password.", 403)
    r = RedirectResponse("/", 303)
    r.set_cookie(COOKIE, token, max_age=YEAR, httponly=True, samesite="lax",
                 secure=request.headers.get("x-forwarded-proto") == "https")
    return r
