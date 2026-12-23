#!/bin/sh
# Install the newest build of dev, once. nas.sh puts the old version back if the new one isn't healthy.
# A version is only ever tried once, so going back by hand (deploy.sh --rollback) lasts until the next merge.
set -eu
JOBS=${JOBS:-$(dirname "$0")}
. "$JOBS/common.sh"
# GitHub publishes to SOURCE, which anyone can read, so the NAS needs no password. The compose file, deploy.sh and
# nas.sh use REPO, so each build gets that name too.
REPO=${IMAGE_REPO:-ghcr.io/ahuge/slavarr_py}
SOURCE=${IMAGE_SOURCE:-ghcr.io/ahuge/slavarr-bot}
nas() { sh "$JOBS/nas.sh" "$REPO" "$@"; }
label() { docker image inspect -f "{{index .Config.Labels \"$1\"}}" "$SOURCE:dev"; }

if ! error=$(docker pull -q "$SOURCE:dev" 2>&1); then
  fails=$(($(cat "$STATE/pull-fails" 2>/dev/null || echo 0) + 1))
  echo "$fails" > "$STATE/pull-fails"
  log "couldn't check for a new version: $error"
  # Checks run every 5 minutes: say so once, after 6 hours
  [ "$fails" -ne 72 ] || notify "I haven't been able to check for new versions of the bot for 6 hours. Merges won't go live until this is fixed."
  exit 1
fi
echo 0 > "$STATE/pull-fails"

new=$(label org.opencontainers.image.revision)
echo "$new" | grep -qxE '[0-9a-f]{40}' || { log "the dev image doesn't say which commit it is"; exit 1; }
[ "$new" != "$(cat "$STATE/last-tried" 2>/dev/null || true)" ] || exit 0
current=$(nas current)
echo "$new" > "$STATE/last-tried"
[ "$new" != "$current" ] || exit 0

short=$(echo "$new" | cut -c1-7)
change=$(label slavarr.change)
log "deploying $new over $current"
docker tag "$SOURCE:dev" "$REPO:$new"
if output=$(nas deploy "$new" 2>&1); then
  echo "$output"
  notify "The bot was updated to $short: $change"
  # Keep this version and the one before it; docker refuses to remove any that is in use
  previous=$(nas previous || true)
  docker images "$REPO" --format '{{.Tag}}' | grep -vxE "$new|${previous:-$new}|<none>" |
    while read -r tag; do docker rmi "$REPO:$tag" >/dev/null 2>&1 || true; done
else
  echo "$output"
  if echo "$output" | grep -q "previous version is running again"; then
    notify "Version $short didn't start properly, so I put the previous one back. Change: $change"
  else
    notify "Deploying version $short failed and the bot may be down. Check Container Station. Change: $change"
  fi
  exit 1
fi
