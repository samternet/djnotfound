#!/usr/bin/env bash
# Every test that needs no Docker, about 10 minutes. Needs ffmpeg and:  pip install -r requirements.txt httpx opencv-python-headless
set -euo pipefail
cd "$(dirname "$0")/.."
export EXTRAS=youtube PYTHONPATH=. PYTHONDONTWRITEBYTECODE=1
for t in colour login crowd jokes fun prefs lineup library deadair set imports party; do
  echo "== $t"
  timeout -k 5 600 python "tests/${t}_test.py" > "/tmp/$t.log" 2>&1 < /dev/null || { tail -40 "/tmp/$t.log"; echo "FAILED: $t"; exit 1; }
done
echo "ALL TESTS PASSED"
