#!/usr/bin/env bash
# For the Publish workflow: tag.sh "<names>" "<tags line of plan.sh>" gives the images of a build these names. Nothing is uploaded.
set -euo pipefail
for t in $2; do
  part=${t%%=*} src=${t#*=} end=""; [[ "$src" == *-rtx50 ]] && end=-rtx50
  names=(); for n in $1; do names+=(-t "$IMAGE$part:$n$end"); done
  docker buildx imagetools create "${names[@]}" "$IMAGE$part:$src" & pids+=($!)
done
for p in "${pids[@]}"; do wait "$p"; done
