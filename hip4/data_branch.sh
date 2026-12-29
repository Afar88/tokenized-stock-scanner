#!/usr/bin/env bash
# Restore / save the HIP-4 paper market-maker data kept on the orphan branch `hip4-data`.
#
#   hip4/data_branch.sh restore <dir>   copy the branch's files into <dir> (empty if the branch does not exist yet)
#   hip4/data_branch.sh save <dir> [row-file]
#                                     replace the branch with one fresh commit holding <dir>
#
# The branch is a snapshot, not a history: each save writes a single parentless
# commit and force-pushes it with a lease on the commit we restored from, so the
# repo does not grow by a new SQLite blob every run. Per-run history is
# kept as rows in reports/YYYY-MM-DD.md.
#
# Push conflict (someone else updated the branch after we restored): we never
# overwrite their data. We re-restore the newer branch, append this run's report
# row to its daily file marked "ledger not saved (push conflict)", and retry.
set -euo pipefail
BRANCH="${DATA_BRANCH:-hip4-data}"
STATE="${RUNNER_TEMP:-/tmp}/${BRANCH}-base"
cmd="$1"; dir="$2"

remote_sha() { git ls-remote --heads origin "$BRANCH" | awk '{print $1}'; }

restore_into() {
  local d="$1" sha
  rm -rf "$d"; mkdir -p "$d"
  sha="$(remote_sha)"
  if [ -n "$sha" ]; then
    git fetch --quiet --depth=1 origin "+refs/heads/$BRANCH:refs/remotes/origin/$BRANCH"
    git archive "$sha" | tar -x -C "$d"
    echo "restored $BRANCH @ $sha"
  else
    echo "$BRANCH does not exist yet; starting a fresh ledger"
  fi
  echo "$sha" > "$STATE"
}

case "$cmd" in
  restore)
    restore_into "$dir"
    ;;
  save)
    row_file="${3:-}"
    export GIT_AUTHOR_NAME="github-actions[bot]" GIT_AUTHOR_EMAIL="41898282+github-actions[bot]@users.noreply.github.com"
    export GIT_COMMITTER_NAME="$GIT_AUTHOR_NAME" GIT_COMMITTER_EMAIL="$GIT_AUTHOR_EMAIL"
    for attempt in 1 2 3 4; do
      base="$(cat "$STATE" 2>/dev/null || true)"
      idx="$(mktemp)"; rm -f "$idx"
      tree="$(GIT_INDEX_FILE="$idx" git --work-tree="$dir" add -A . >/dev/null && GIT_INDEX_FILE="$idx" git write-tree)"
      rm -f "$idx"
      commit="$(git commit-tree "$tree" -m "${BRANCH}: run $(date -u +%Y-%m-%dT%H:%MZ) (${GITHUB_RUN_ID:-local})")"
      if git push --quiet --force-with-lease="refs/heads/$BRANCH:$base" origin "$commit:refs/heads/$BRANCH"; then
        echo "$commit" > "$STATE"   # the next save (the daemon saves every 10 min) leases on what we just pushed
        echo "saved $BRANCH @ $commit (attempt $attempt)"; exit 0
      fi
      now="$(remote_sha)"
      if [ "$now" != "$base" ]; then
        echo "push conflict: $BRANCH moved $base -> $now; keeping the newer data and adding this run's row"
        restore_into "$dir"
        if [ -n "$row_file" ] && [ -s "$row_file" ]; then
          day="$(date -u +%Y-%m-%d)"; mkdir -p "$dir/reports"
          sed 's/ |$/ ledger not saved (push conflict) |/' "$row_file" >> "$dir/reports/$day.md"
          row_file=""   # only once
        fi
      else
        echo "push failed (attempt $attempt), retrying"
      fi
      sleep $((attempt * 5))
    done
    echo "::warning::could not save $BRANCH after 4 attempts; the next run will retry from the last saved state"
    exit 0
    ;;
  *) echo "usage: $0 restore|save <dir> [row-file]" >&2; exit 2 ;;
esac
