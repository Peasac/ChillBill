#!/usr/bin/env bash
# Snapshot the whole working tree to the `wip` branch without touching the current
# branch, index or files. Ignored files (.env, node_modules) are never included.
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"
tmp="$(git rev-parse --git-dir)/wip-index"
trap 'rm -f "$tmp"' EXIT
export GIT_INDEX_FILE="$tmp"
git read-tree HEAD
git add -A
tree=$(git write-tree)
git fetch -q origin wip 2>/dev/null && parent=$(git rev-parse FETCH_HEAD) || parent=$(git rev-parse HEAD)
commit=$(git commit-tree "$tree" -p "$parent" -m "wip: unverified snapshot $(date '+%F %H:%M')")
git push -q origin "$commit:refs/heads/wip"
echo "wip $(git rev-parse --short "$commit"): $(git ls-tree -r --name-only "$tree" | wc -l) files"
