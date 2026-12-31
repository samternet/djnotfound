#!/usr/bin/env bash
# Starts the app with 6 made-up songs on other ports, and checks that it studies them, plays, mixes one song into
# the next, and serves the guests' page. Uses the images named in install/compose.yaml.
set -euo pipefail
cd "$(dirname "$0")/.."
T=$(mktemp -d); chmod 777 "$T"
export MUSIC_FOLDER=$T/music DJ_PORT=19150 GUEST_PORT=19160 COMPOSE_PROFILES=${EXTRAS:-youtube}
DC="docker compose --env-file /dev/null -p djnotfound-test -f install/compose.yaml"
[ -n "${COMPOSE_EXTRA:-}" ] && DC="$DC -f $COMPOSE_EXTRA"
stop() { code=$?; [ $code = 0 ] || $DC logs --tail 40; kill "${LISTEN:-}" 2>/dev/null || true; $DC down -v >/dev/null 2>&1; rm -rf "$T"; exit $code; }
trap stop EXIT
get() { curl -fsS -b "$T/cookies" --noproxy localhost -m 10 "http://localhost:$1"; }
# until_true <seconds> <what> <python expression on the DJ's state d>
until_true() {
  for _ in $(seq "$1"); do
    if get 19150/api/state 2>/dev/null | python3 -c "import json,sys; d=json.load(sys.stdin); sys.exit(not ($3))" 2>/dev/null; then echo "ok: $2"; return; fi
    sleep 1
  done
  echo "FAILED: $2"; get 19150/api/state | head -c 1500; return 1
}
mkdir -p "$MUSIC_FOLDER"
docker run --rm --user "$(id -u):$(id -g)" -v "$T:/out" -v "$PWD/tests:/tests:ro" -e PYTHONDONTWRITEBYTECODE=1 --entrypoint python \
  "ghcr.io/samternet/djnotfound:${VERSION:-latest}" /tests/songs.py /out/music
$DC up -d --no-build
for _ in $(seq 60); do get 19150/api/health >/dev/null 2>&1 && break; sleep 1; done
[ "$(curl -s --noproxy localhost -o /dev/null -w '%{http_code}' http://localhost:19150/api/state)" = 401 ] || { echo "FAILED: the DJ page is open without a password"; exit 1; }
curl -fsS --noproxy localhost -c "$T/cookies" -d "password=made-up-one&again=made-up-one" http://localhost:19150/login
get 19150/api/state >/dev/null && echo "ok: chose a password and signed in"
until_true 180 "studied the songs" "d['library']['analyzed'] >= 6"
curl -sN -b "$T/cookies" --noproxy localhost "http://localhost:19150/stream.mp3?start=$(get 19150/api/state | python3 -c "import json,sys; print(json.load(sys.stdin)['set_id'])")" -o "$T/set.mp3" & LISTEN=$!
until_true 60 "is playing" "d['running'] and d['set_tracks'] >= 1"
sleep 15; curl -fsS -b "$T/cookies" --noproxy localhost -X POST http://localhost:19150/api/skip; echo
until_true 200 "mixed into the next song" "d['set_tracks'] >= 2 and any(h.get('mix_id') for h in d['history'])"
# page <what> <address> <text it must hold>
page() { if [[ "$(get "$2")" == *"$3"* ]]; then echo "ok: $1"; else echo "FAILED: $1"; return 1; fi; }
if [ "$(stat -c %s "$T/set.mp3")" -lt 500000 ]; then echo "FAILED: the stream is nearly empty"; exit 1; fi
echo "ok: the stream has sound data"
page "the DJ page" 19150/ "Up next"
page "the guests' page" 19160/ "<title>"
page "the TV page" 19160/tv "<title>"
$DC ps --format '{{.Service}} {{.State}}'
if [ -n "$($DC ps -a -q --status exited --status restarting)" ]; then echo "FAILED: a part has stopped"; exit 1; fi
echo "ok: every part is running"
