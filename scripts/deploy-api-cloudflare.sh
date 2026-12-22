#!/usr/bin/env bash
# Build the API Worker from a clean export of HEAD, and deploy it. Needs uv and `npm ci`.
# Usage: scripts/deploy-api-cloudflare.sh [build|deploy]   (default: deploy)
set -euo pipefail
mode="${1:-deploy}"
repo="$(cd "$(dirname "$0")/.." && pwd)"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
git -C "$repo" archive HEAD services/api evals/fixtures.json | tar -x -C "$work"
"$repo/scripts/assemble-api-worker.sh" "$work" "$work/build"
cd "$work/build"
export PATH="$repo/node_modules/.bin:$PATH" WRANGLER_SEND_METRICS=false
if [ "$mode" = deploy ]; then uv run pywrangler deploy; else uv run pywrangler deploy --dry-run; fi
