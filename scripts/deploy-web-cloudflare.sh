#!/usr/bin/env bash
# Build the web app for Cloudflare Workers from a clean export of HEAD, and deploy it.
# The export matters: the build bundles any .env file it finds, and the local root .env has secrets.
# Usage: scripts/deploy-web-cloudflare.sh [build|deploy]   (default: deploy)
set -euo pipefail
mode="${1:-deploy}"
repo="$(cd "$(dirname "$0")/.." && pwd)"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
git -C "$repo" archive HEAD | tar -x -C "$work"
cd "$work"
npm ci --no-audit --no-fund
cd apps/web
# Read at build time by next.config.ts, robots.txt and the sitemap; the Worker gets wrangler.jsonc's vars.
export PUBLIC_BASE_URL="https://maxx.msvai.space" PAYPAL_MODE=simulator NEXT_TELEMETRY_DISABLED=1
npx opennextjs-cloudflare build
if [ "$mode" = deploy ]; then npx opennextjs-cloudflare deploy; else npx wrangler deploy --dry-run; fi
