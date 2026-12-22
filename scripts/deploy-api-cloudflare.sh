#!/usr/bin/env bash
# Build the API Worker from a clean export of HEAD, and deploy it. Needs uv and `npm ci`.
# Usage: scripts/deploy-api-cloudflare.sh [build|deploy|receive]   (default: deploy)
# `receive` also gives the Worker a public address, for moving data in; deploy again to remove it.
set -euo pipefail
mode="${1:-deploy}"
repo="$(cd "$(dirname "$0")/.." && pwd)"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
git -C "$repo" archive HEAD services/api evals/fixtures.json | tar -x -C "$work"
"$repo/scripts/assemble-api-worker.sh" "$work" "$work/build"
cd "$work/build"
ln -s "$repo/node_modules" node_modules  # pywrangler looks for wrangler here
export PATH="$repo/node_modules/.bin:$PATH" WRANGLER_SEND_METRICS=false
uv run pywrangler sync
"$repo/scripts/slim-api-packages.sh" .  # later steps keep the packages as they are
case "$mode" in
  build) uv run pywrangler deploy --dry-run ;;
  receive) sed -i.bak 's/"workers_dev": false/"workers_dev": true/' wrangler.jsonc; uv run pywrangler deploy ;;
  deploy) uv run pywrangler deploy ;;
  *) echo "unknown mode: $mode" >&2; exit 2 ;;
esac
