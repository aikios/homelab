#!/usr/bin/env bash
# Host side of ship.sh: merge a commit into this checkout and restart what it changed.
#
#   deploy/apply.sh plan|apply <commit>
#
# refs/homelab/deployed records the last commit that was fully applied, so a failed or
# postponed restart is picked up by the next run. `plan` exits 10 when nothing is due.
set -euo pipefail
action=$1 incoming=$2
REF=refs/homelab/deployed
REPO=$(git rev-parse --show-toplevel); cd "$REPO"

git rev-parse -q --verify $REF >/dev/null || {
  echo "first run here: once services run the current code, mark it with" >&2
  echo "  git update-ref $REF HEAD" >&2; exit 1; }

# Due: merged but not yet applied, plus what the incoming commit adds.
files=$( { git diff --name-only $REF HEAD; git diff --name-only "HEAD...$incoming"; } | sort -u)
new=$(git log --oneline --no-merges "HEAD..$incoming")
if [ -z "$files" ] && [ -z "$new" ]; then echo "up to date"; exit 10; fi

entries=$(.venv/bin/python deploy/_inventory.py "$(hostname)" services)
shared=$(grep -E '^(libs/.*\.(py|toml)|uv\.lock|pyproject\.toml)$' <<<"$files" | grep -v /tests/ || true)
due=()
for e in $entries; do
  # Docs, tests, examples and static pages (read from disk per request) need no restart.
  own=$(grep "^services/${e%%:*}/" <<<"$files" | grep -vE '\.md$|/tests/|\.example|/static/' || true)
  if [ -n "$shared$own" ]; then due+=("$e"); fi
done
stacks=$(sed -n 's|^stacks/\([^/]*\)/.*|\1|p' <<<"$files" | sort -u)

# Long-running units of an inventory entry that are installed here.
units() {
  local svc=${1%%:*} f u
  for f in services/"$svc"/systemd/*; do
    u=$(basename "$f")
    [ -e "/etc/systemd/system/$u" ] || continue
    if [[ $u != *.service ]] || grep -q '^Restart=always' "$f"; then echo "$u"; fi
  done
}
# Restarting mid-encode would orphan the claimed job.
busy() {
  local u cg
  for u in $(units "$1"); do
    cg=$(systemctl show "$u" -p ControlGroup --value)
    [ -n "$cg" ] && [ -f "/sys/fs/cgroup$cg/cgroup.procs" ] || continue
    if xargs -r ps -o comm= -p <"/sys/fs/cgroup$cg/cgroup.procs" | grep -q ffmpeg; then return 0; fi
  done
  return 1
}

if [ "$action" = plan ]; then
  [ -z "$new" ] || printf 'new commits:\n%s\n' "$(sed 's/^/  /' <<<"$new")"
  echo "restart: ${due[*]:-nothing}"
  for e in "${due[@]}"; do
    if [ "$e" = tv-launcher ]; then echo "  (if the TV is on outside our app, tv-launcher will reopen it)"; fi
    if busy "$e"; then echo "  ($e is encoding: its restart will wait for the next ship)"; fi
  done
  [ -z "$stacks" ] || echo "stacks changed, apply by hand: $(tr '\n' ' ' <<<"$stacks")"
  exit 0
fi

if ! git merge-base --is-ancestor "$incoming" HEAD; then
  [ "$(git branch --show-current)" = main ] || { echo "this checkout isn't on main" >&2; exit 1; }
  [ -z "$(git status --porcelain -uno)" ] || { echo "uncommitted edits here:" >&2; git status -s -uno >&2; exit 1; }
  git merge -q --no-edit -m "Merge shipped changes" "$incoming" || {
    git merge --abort 2>/dev/null || true
    echo "merge failed, nothing changed" >&2; exit 1; }
fi

complete=true
for e in "${due[@]}"; do
  if busy "$e"; then echo "$e is encoding: not restarted, run ship again later"; complete=false; continue; fi
  cmds=(); [ "$e" = "${e%%:*}" ] || IFS=, read -ra cmds <<<"${e#*:}"
  out=$(deploy/install.sh "${e%%:*}" "${cmds[@]}" 2>&1) || { echo "$out"; echo "install failed: $e" >&2; exit 1; }
  mapfile -t us < <(units "$e")
  [ ${#us[@]} -eq 0 ] || sudo -n systemctl restart "${us[@]}"
  echo "restarted: ${us[*]:-none}"
done
if [ ${#due[@]} -gt 0 ]; then
  sleep 8
  for e in "${due[@]}"; do
    for u in $(units "$e"); do
      systemctl is-active -q "$u" || { echo "NOT RUNNING: $u (journalctl -u $u)" >&2; exit 1; }
    done
  done
fi
if $complete; then git update-ref $REF HEAD; fi
echo "done: $(git log -1 --format='%h %s')"
