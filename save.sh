#!/usr/bin/env bash
# Save a run to GitHub: export CSVs, commit, push, and CONFIRM the commit is on GitHub.
# Usage: bash save.sh "Morning 2026-11-30"
# Last line printed is either "SAVED <sha>" or "NOT SAVED: <reason>" (plus a patch path to send to Amith).
set -u
cd "$(dirname "$0")"
msg="${1:?usage: bash save.sh \"<Morning|Midday|Evening> YYYY-MM-DD\"}"
branch="main"
log=/tmp/save.log; : > "$log"

python3 agent.py export-csv >>"$log" 2>&1
git add -A
if ! git diff --cached --quiet; then
  git -c user.name="Intraday Agent" -c user.email="noreply@anthropic.com" commit -q -m "$msg" >>"$log" 2>&1
fi

on_github() {  # true when GitHub's main is exactly our HEAD
  local remote; remote="$(git ls-remote origin "refs/heads/$branch" 2>>"$log" | cut -f1)"
  [ -n "$remote" ] && [ "$remote" = "$(git rev-parse HEAD)" ]
}
push() { git -c push.negotiate=true push origin "HEAD:$branch" >>"$log" 2>&1; }

if [ "$(git rev-parse HEAD)" = "$(git rev-parse "origin/$branch" 2>/dev/null)" ]; then
  echo "SAVED $(git rev-parse --short HEAD) (nothing new)"; exit 0
fi

for attempt in 1 2 3; do
  push
  if on_github; then echo "SAVED $(git rev-parse --short HEAD)"; exit 0; fi
  if grep -qiE "rejected|fetch first|non-fast-forward" "$log"; then
    # Someone else pushed first: replay only our commit on top of theirs.
    git fetch -q --depth=50 origin "$branch" >>"$log" 2>&1
    if ! git rebase -q "origin/$branch" >>"$log" 2>&1; then
      git rebase --abort >>"$log" 2>&1
      break   # binary database conflict: needs a human, don't guess
    fi
  fi
  sleep $((attempt * 10))   # covers HTTP 429 and brief network/proxy errors
done

mkdir -p /tmp/unsaved
git format-patch "origin/$branch..HEAD" --stdout > /tmp/unsaved/unsaved-run.patch 2>>"$log"
patch=/tmp/unsaved/unsaved-run.patch
reason="$(grep -iE "error|fatal|denied|403|404|413|429|rejected" "$log" | grep -vi "push negotiation" | tail -1)"
echo "NOT SAVED: ${reason:-unknown error, see /tmp/save.log}"
echo "PATCH: $patch"
exit 1
