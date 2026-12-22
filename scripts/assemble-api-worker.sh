#!/usr/bin/env bash
# Put the API Worker's files together: assemble-api-worker.sh <repository> <build folder>
set -euo pipefail
from="$1/services/api" to="$2"
mkdir -p "$to/src/evals"
cp "$from/worker/wrangler.jsonc" "$from/worker/pyproject.toml" "$to/"
rm -rf "$to/src/maxx"
cp "$from/worker/entry.py" "$from/worker/node_crypto.py" "$to/src/"
cp -R "$from/maxx" "$to/src/maxx"
cp "$1/evals/fixtures.json" "$to/src/evals/"
# Command-line tools that need Postgres, a shell or a checkout.
cd "$to/src/maxx"
rm -f copy_database.py migrate_legacy.py evaluate.py verify_*.py
find . -name __pycache__ -prune -exec rm -rf {} +
