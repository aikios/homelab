#!/usr/bin/env bash
# Send committed work from the dev machine to every host in the inventory, and restart
# only what changed. Goes straight over ssh: publishing to GitHub stays a separate
# `git push`, so unpublished work can be deployed too.
#
#   deploy/ship.sh              # show the plan for each host, ask, then deploy
#   deploy/ship.sh -n           # plan only
#   deploy/ship.sh -y           # don't ask
#   deploy/ship.sh [-n|-y] <branch>   # ship another branch (merged into the host's main)
#
# Per-host work is in apply.sh. Hosts are deploy-only: commit here, not there.
set -euo pipefail
cd "$(dirname "$0")/.."

mode=ask
while getopts ny o; do
  case $o in n) mode=plan ;; y) mode=yes ;; *) exit 2 ;; esac
done
shift $((OPTIND - 1))
current=$(git branch --show-current)
branch=${1:-$current}
git rev-parse --verify -q "refs/heads/$branch" >/dev/null || { echo "no such branch: $branch" >&2; exit 2; }
inv() { .venv/bin/python deploy/_inventory.py "$@"; }

echo "shipping $branch: $(git log -1 --format='%h %s' "$branch")"
[ -z "$(git status --porcelain)" ] || echo "note: uncommitted changes here are NOT shipped"

# Run the shipped version of apply.sh, so changes to it take effect at once.
REMOTE='cd ~/homelab && f=$(mktemp) && trap "rm -f $f" EXIT &&
  git show refs/homelab/incoming:deploy/apply.sh >"$f" && bash "$f"'

failed=()
for host in $(inv --hosts); do
  echo; echo "=== $host"
  if [ "$host" = "$(hostname)" ]; then
    if [ "$branch" != "$current" ]; then echo "skipped: $branch isn't checked out here"; continue; fi
    run() { bash deploy/apply.sh "$1" HEAD; }
  else
    addr=$(inv "$host" address)
    if ! git push -q --force --no-verify "$addr:homelab" "refs/heads/$branch:refs/homelab/incoming" ||
       ! git fetch -q "$addr:homelab" "+refs/heads/main:refs/remotes/$host/main" \
         "+refs/homelab/deployed:refs/remotes/$host/deployed"; then
      echo "can't reach $host, or it isn't set up (needs refs/homelab/deployed)" >&2; failed+=("$host"); continue
    fi
    # Commits made on the host since the last ship that no branch here has.
    mapfile -t others < <(git for-each-ref --format='^%(refname)' refs/heads)
    stray=$(git log --oneline --no-merges "$host/deployed..$host/main" "${others[@]}")
    [ -z "$stray" ] || printf 'note: commits only on %s (git cherry-pick them here):\n%s\n' "$host" "$stray"
    run() { ssh "$addr" "$REMOTE $1 refs/homelab/incoming" </dev/null; }
  fi

  rc=0; run plan || rc=$?
  [ $rc -eq 10 ] && continue                      # nothing to do
  [ $rc -eq 0 ] || { failed+=("$host"); continue; }
  [ $mode = plan ] && continue
  if [ $mode = ask ]; then
    read -rp "deploy to $host? [y/N] " a </dev/tty || a=n
    [[ $a == [yY]* ]] || { echo skipped; continue; }
  fi
  run apply || failed+=("$host")
done

echo
[ ${#failed[@]} -eq 0 ] || { echo "FAILED: ${failed[*]}" >&2; exit 1; }
ahead=$(git rev-list --count "origin/$branch..$branch" 2>/dev/null || echo "")
[ -z "$ahead" ] || [ "$ahead" = 0 ] || echo "$ahead commit(s) not on GitHub yet: git push"
