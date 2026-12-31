import os

MUSIC_DIR = os.environ.get("MUSIC_DIR", "/music")
DATA_DIR = os.environ.get("DATA_DIR", "/data")
WEB_DIR = os.environ.get("WEB_DIR", os.path.join(os.path.dirname(os.path.dirname(__file__)), "web"))


def _version() -> str:
    """The app's version: the newest one in CHANGELOG.md ("" if the file is missing)."""
    try:
        with open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "CHANGELOG.md"), encoding="utf-8") as f:
            return next((s[3:].strip() for s in f if s.startswith("## ")), "")
    except OSError:
        return ""


VERSION = _version()
PORT = int(os.environ.get("PORT", "9150"))
ANALYSIS_WORKERS = int(os.environ.get("ANALYSIS_WORKERS", "2"))
RESCAN_HOURS = float(os.environ.get("RESCAN_HOURS", "6"))
MP3_BITRATE = os.environ.get("MP3_BITRATE", "320k")
# stop mixing this many seconds after the last listener leaves
IDLE_STOP_S = float(os.environ.get("IDLE_STOP_S", "60"))
LOG_LEVEL = os.environ.get("LOG_LEVEL", "INFO")
# Move types to switch off (comma-separated). A forced type (app.render --type) still plays.
PAUSED_MOVES = {m.strip() for m in os.environ.get("PAUSED_MOVES", "").split(",") if m.strip()}
STEMS_DIR = os.environ.get("STEMS_DIR", os.path.join(DATA_DIR, "stems"))
# YouTube imports: a folder of their own, and the container that downloads them
IMPORTS_DIR = os.environ.get("IMPORTS_DIR", os.path.join(DATA_DIR, "imports"))
IMPORTER_URL = os.environ.get("IMPORTER_URL", "http://yt-importer:9200")
# A password for the DJ page ("" = none). The guests' page has the party code instead.
DJ_PASSWORD = os.environ.get("DJ_PASSWORD", "")
# Plays /stream.mp3?key=... without the password, for speakers that can't sign in ("" = off). Opens nothing else.
STREAM_KEY = os.environ.get("STREAM_KEY", "")
IMPORTS_ENABLED = "youtube" in os.environ.get("EXTRAS", "").replace(" ", "").split(",")
# Party requests: guests' own page (the requests container) reaches the DJ only at PARTY_HOST:PARTY_PORT
PARTY_URL = os.environ.get("PARTY_URL", "http://localhost:9160").rstrip("/")  # what the QR code opens
PARTY_HOST = os.environ.get("PARTY_HOST", "")
PARTY_PORT = int(os.environ.get("PARTY_PORT", "9161"))
HOME_PORT = int(os.environ.get("HOME_PORT", "9160"))  # the guests' page on the home network
# played on the page while the DJ starts up: a file in the music folder, relative path ("" = nothing); the Settings page can pick another
JINGLE = os.environ.get("JINGLE", "")
