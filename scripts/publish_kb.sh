#!/usr/bin/env bash
# Publish a single completed phase. A later model failure must not undo it.
set -euo pipefail
message="${1:?commit message required}"
ref="${2:?branch required}"
git config user.name "tk-kb-bot"
git config user.email "tk-kb-bot@users.noreply.github.com"
git add kb/raw kb/meta kb/distilled docs/index.html
if git diff --cached --quiet; then
  echo "No changes in this phase."
  exit 0
fi
git commit -m "$message"
for attempt in 1 2 3; do
  if git push origin "HEAD:$ref"; then
    exit 0
  fi
  echo "Push raced (attempt $attempt); rebasing without force."
  git pull --rebase origin "$ref"
  python3 scripts/distill.py --mode index-only
  git add kb/distilled/INDEX.md
  if ! git diff --cached --quiet; then
    git commit --amend --no-edit
  fi
done
exit 1
