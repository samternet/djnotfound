"""The Settings page, the password and the VPN choices. Run: EXTRAS=youtube python tests/prefs_test.py"""
import http.server, importlib, json, os, sys, tempfile, threading, urllib.request
T = tempfile.mkdtemp(); os.environ.update(DATA_DIR=T, IMPORTS_DIR=T + "/im", YTDLP_DIR=T, VPN_PROXY="http://127.0.0.1:8899/", DJ_PASSWORD="pä ss&1")
R = os.path.dirname(os.path.dirname(os.path.abspath(__file__))); sys.path[:0] = [R, R + "/importer"]
from starlette.testclient import TestClient
from app import login, prefs, server
import importer as I
n = 0
def ok(x, what):
    global n; n += 1; assert x, what; print("ok", what)
class Lib:
    d = {}
    def get_setting(s, k, v=None): return s.d.get(k, v)
    def set_setting(s, k, v): s.d[k] = v
l = Lib()
ok(prefs.load(l)["per_guest"] == 2 and prefs.save(l, {"per_guest": 3, "vpn": False}) and prefs.load(l)["per_guest"] == 3 and prefs.load(l)["youtube"] == 15, "saved, the rest unchanged")
for bad in ({"per_guest": 0}, {"per_guest": True}, {"per_guest": "3"}, {"vpn": 1}, {"x": 1}, {"again_min": 1e3}, {"youtube": 41}, {"vpn": None}, {"youtube": [1]}):
    assert not prefs.save(l, bad), bad
ok(prefs.load(l)["per_guest"] == 3, "bad values are refused")
c = TestClient(server.app)
for p in ("/api/state", "/stream.mp3", "/static/app.js", "/api/prefs", "/jingle", "/api/health/"):
    assert c.get(p).status_code == 401, p
assert c.post("/api/skip").status_code == 401
r = c.get("/"); ok("Password" in r.text and "deck" not in r.text, "without the password: only the login")
ok(c.post("/login", data={"password": "no"}).status_code == 403 and not c.cookies, "wrong password")
r = c.post("/login", data={"password": "pä ss&1"}); ok(r.status_code == 200 and "setdlg" in r.text and c.get("/static/app.js").status_code == 200, "right password")
new = next(s[3:].strip() for s in open(R + "/CHANGELOG.md", encoding="utf-8") if s.startswith("## "))
ok(f'href="https://github.com/samternet/djnotfound" target="_blank" rel="noopener noreferrer">Version {new}</a>' in r.text and "{version}" not in c.get("/").text, "the settings show the newest version in CHANGELOG.md")
c2 = TestClient(server.app, cookies={"dj": "0" * 64}); ok(c2.get("/api/state").status_code == 401, "a made-up cookie")
for _ in range(9): c2.post("/login", data={"password": "x"})
ok(c2.post("/login", data={"password": "pä ss&1"}).status_code == 429 and c.get("/static/app.js").status_code == 200, "too many wrong: wait, others stay in")
# ---- the downloader
ok(I.VPN == "127.0.0.1:8899" and not I.BUILT_IN and I.vpn_state() == "gone", "address cleaned, not running")
for d in (I.AUDIO, I.WORK, I.TMP): os.makedirs(d, exist_ok=True)
def job(vpn=True, strict=True): j = {"playlist": "", "video_id": "v" * 11, "via": "vpn" if vpn else "direct", "strict": strict, "error": None}; I.jobs[1] = j; return j
used = []
def attempt(j, proxy, s): used.append(proxy); return ""
j = job(); e = I.fetch(1, j, attempt); ok(e and not used and "VPN isn't working" in j["error"], "VPN required: nothing downloaded")
j = job(strict=False); ok(I.fetch(1, j, attempt) == "" and used == [""] and j["via"] == "home", "normal connection when allowed")
used.clear(); j = job(vpn=False); ok(I.fetch(1, j, attempt) == "" and used == [""] and j["via"] == "direct", "VPN switched off")
I.vpn_state = lambda: "up"; used.clear(); j = job(); ok(I.fetch(1, j, attempt) == "" and used == ["http://127.0.0.1:8899"] and j["via"] == "vpn", "through the VPN")
I.turn_vpn = lambda jid: False; j = job(); e = I.fetch(1, j, lambda *a: "ERROR: not a bot"); ok(e and not j["error"] and I.reason(e)[0].startswith("YouTube asked"), "refused by YouTube: says so, no leak")
calls = []
class H(http.server.BaseHTTPRequestHandler):
    def do_PUT(s):
        calls.append(json.loads(s.rfile.read(int(s.headers["Content-Length"])))["status"]); s.send_response(200); s.end_headers(); s.wfile.write(b"{}")
    def log_message(s, *a): pass
h = http.server.HTTPServer(("127.0.0.1", 0), H); threading.Thread(target=h.serve_forever, daemon=True).start()
I.VPN_CONTROL = f"http://127.0.0.1:{h.server_port}/"; ok(I._another_server(1) and calls == ["stopped", "running"], "the built-in VPN changes its server")
print(n, "checks passed")
