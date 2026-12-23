#!/bin/sh
# Weekly: back up, then update the media apps one at a time, putting the old version back if one doesn't start.
set -eu
JOBS=${JOBS:-$(dirname "$0")}
. "$JOBS/common.sh"
TRIES=${TRIES:-36}

NO_REMINDER=1 flock /tmp/backup.lock "$JOBS/backup.sh" || { notify "The weekly app updates were skipped, because the backup before them failed."; exit 1; }
# Last week's old versions; not needed any more
docker image prune -f >/dev/null

compose() { docker compose -p torrents -f "$APPS_DIR/torrents/docker-compose.yml" -f "$APPS_DIR/torrents/docker-compose.resource.yml" "$@"; }

url() {
  case "$1" in
    sonarr) echo http://sonarr:8989/ping ;;
    radarr) echo http://radarr:7878/ping ;;
    prowlarr) echo http://prowlarr:9696/ping ;;
    transmission) echo http://transmission:9091/ ;;
  esac
}

works() {
  tries=0
  while [ "$tries" -lt "$TRIES" ]; do
    sleep "${WAIT:-5}"
    tries=$((tries + 1))
    code=$(curl -s -m 10 -o /dev/null -w '%{http_code}' "$(url "$1")" || true)
    # Transmission answers 401 because it wants a password
    case "$1 $code" in *" 200"|"transmission 401"|"transmission 301") return 0 ;; esac
  done
  return 1
}

updated="" problems=""
for app in sonarr radarr prowlarr transmission; do
  [ "$(docker inspect -f '{{.State.Running}}' "$app" 2>/dev/null)" = true ] || { log "$app isn't running; skipped"; continue; }
  image=$(docker inspect -f '{{.Config.Image}}' "$app")
  old=$(docker inspect -f '{{.Image}}' "$app")
  docker pull -q "$image" >/dev/null || { problems="$problems
- $app: couldn't download the update"; continue; }
  [ "$(docker image inspect -f '{{.Id}}' "$image")" != "$old" ] || continue
  log "updating $app"
  if compose up -d --no-deps "$app" && works "$app"; then
    updated="$updated $app"
    continue
  fi
  docker tag "$old" "$image"
  if compose up -d --no-deps "$app" && works "$app"; then
    problems="$problems
- $app: the new version didn't start, so the old one is back"
  else
    problems="$problems
- $app: IT IS DOWN. Neither the new nor the old version starts. Its settings from just before are in the newest file in nas-jobs/backups"
  fi
done
[ -z "$updated$problems" ] || notify "Weekly app updates.${updated:+ Updated:$updated.}${problems:+ Problems:$problems}"
log "finished"
