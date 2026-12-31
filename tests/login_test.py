"""The password of the DJ page: choosing it, signing in, and what stays shut.

Run it where the DJ's packages and httpx are, for example:  python -m tests.login_test"""
import asyncio
import os
import tempfile

import httpx

os.environ["DATA_DIR"] = tempfile.mkdtemp()
os.environ.pop("DJ_PASSWORD", None)
from app import config, login  # noqa: E402

config.DATA_DIR, config.DJ_PASSWORD = os.environ["DATA_DIR"], ""


async def inner(scope, receive, send):
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"INSIDE"})


def browser():
    return httpx.AsyncClient(transport=httpx.ASGITransport(login.guard(inner)), base_url="http://dj")


async def sign(b, password, again=None, **headers):
    return (await b.post("/login", data={"password": password, **({"again": again} if again is not None else {})}, headers=headers)).status_code


async def main():
    a, b = browser(), browser()
    assert (await a.get("/api/health")).text == "INSIDE"
    for path in ("/api/state", "/stream.mp3", "/static/app.js", "/api/prefs"):
        assert (await a.get(path)).status_code == 401, path
    assert (await a.post("/api/skip")).status_code == 401
    assert "The same again" in (await a.get("/")).text
    assert await sign(a, "short", "short") == 400
    assert await sign(a, "long enough", "something else") == 400
    assert await sign(a, "long enough", "long enough", **{"sec-fetch-site": "cross-site"}) == 403
    assert login.token() is None
    assert await sign(a, "long enough", "long enough") == 303
    assert (await a.get("/")).text == "INSIDE" and (await a.get("/api/state")).status_code == 200
    kept = open(os.path.join(config.DATA_DIR, "login.json")).read()
    assert "long enough" not in kept and os.stat(os.path.join(config.DATA_DIR, "login.json")).st_mode & 0o077 == 0
    assert not login._choose("another one")

    assert "The same again" not in (await b.get("/")).text
    assert await sign(b, "another one", "another one") == 403, "nobody can choose again"
    assert (await b.get("/api/state")).status_code == 401
    assert await sign(b, "long enough") == 303 and (await b.get("/")).text == "INSIDE"

    config.DJ_PASSWORD = "from the settings"
    assert (await a.get("/api/state")).status_code == 401, "a new password signs everybody out"
    c = browser()
    assert await sign(c, "long enough") == 403 and await sign(c, "from the settings") == 303
    config.DJ_PASSWORD = ""

    d = browser()
    assert (await d.get("/stream.mp3?key=")).status_code == 401, "no key set, no way in"
    config.STREAM_KEY = "speaker-key"
    assert (await d.get("/stream.mp3?key=speaker-key")).text == "INSIDE"
    for path in ("/stream.mp3", "/stream.mp3?key=", "/stream.mp3?key=wrong", "/api/state?key=speaker-key", "/api/prefs?key=speaker-key"):
        assert (await d.get(path)).status_code == 401, path
    assert (await d.post("/api/skip?key=speaker-key")).status_code == 401
    assert (await d.post("/stream.mp3?key=speaker-key")).status_code == 401
    config.STREAM_KEY = ""

    os.unlink(os.path.join(config.DATA_DIR, "login.json"))
    assert (await b.get("/api/state")).status_code == 401 and "The same again" in (await b.get("/")).text
    assert await sign(b, "the second one", "the second one") == 303
    assert (await a.get("/api/state")).status_code == 401
    login._wrong.clear()

    def at(address):  # a browser at this address, through Cloudflare
        return httpx.AsyncClient(transport=httpx.ASGITransport(login.guard(inner)), base_url="http://dj", headers={"cf-ray": "x", "cf-connecting-ip": address})
    tries = [await sign(at("9.9.9.9"), "nope") for _ in range(11)]
    assert tries == [403] * 10 + [429] and await sign(at("9.9.9.9"), "the second one") == 429
    assert await sign(at("8.8.8.8"), "the second one") == 303, "other addresses still sign in"
    b.cookies.delete("dj")
    b.headers.update({"cf-ray": "x", "cf-connecting-ip": "9.9.9.9"})
    assert await sign(b, "the second one") == 303, "a browser that signed in before too"
    forged = at("9.9.9.9")
    forged.cookies.set("dj-known", "somebody.0000")
    assert await sign(forged, "the second one") == 429, "nobody can make that mark up"
    b.cookies.delete("dj")
    assert [await sign(b, "nope") for _ in range(11)] == [403] * 10 + [429], "it can't guess for ever either"
    login._wrong.clear()
    assert [await sign(at(f"1.1.{i // 9}.{i % 9}"), "nope") for i in range(101)] == [403] * 100 + [429], "100 from everybody"
    print("ALL OK")


asyncio.run(main())
