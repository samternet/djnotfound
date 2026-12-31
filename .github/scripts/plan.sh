#!/usr/bin/env bash
# For the Publish workflow. An image is named after the content of the files it is made of, so a part that didn't change is
# already there. Prints  tags: every part as suffix=tag   small: the parts to build, suffix=tag=folder   stems: the same as JSON
set -euo pipefail
cd "$(dirname "$0")/../.."
key() { git ls-tree -r HEAD -- "$@" | sha256sum | cut -c1-16; }
there() { [ "${FRESH:-false}" != true ] && docker buildx imagetools inspect "$1" >/dev/null 2>&1; }
again=""; [ "${FRESH:-false}" = true ] && again="-$GITHUB_RUN_ID"
tags="" small="" stems=""
part() {  # suffix, folder, files
  local t; t=src-$(key "${@:3}")$again
  tags+="$1=$t "; there "$IMAGE$1:$t" || small+="$1=$t=$2 "
}
part "" . Dockerfile .dockerignore requirements.txt CHANGELOG.md app web
part -guests requests requests
part -youtube importer importer
for v in cu126: cu130:-rtx50; do
  t=src-$(key stems)$again${v#*:}
  tags+="-stems=$t "; there "$IMAGE-stems:$t" || stems+="{\"cuda\":\"${v%:*}\",\"tag\":\"$t\"},"
done
echo "tags=${tags% }"; echo "small=${small% }"; echo "stems=[${stems%,}]"
