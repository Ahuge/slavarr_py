#!/bin/sh
# Save the settings of every app in one file, keeping the newest 14. The computer copies them off the NAS.
# Not included: media, artwork, logs. The file holds passwords and API keys, so only its owner may read it.
set -eu
umask 077
JOBS=${JOBS:-$(dirname "$0")}
. "$JOBS/common.sh"
PLEX=${PLEX:-/plex}
work=$(mktemp -d "$BACKUPS/.work.XXXXXX")
done_ok=""
trap 'rm -rf "${work:?}"; [ -n "$done_ok" ] || notify "The settings backup on the NAS failed. The older backups are still there."' EXIT

# A safe copy of a database that is in use
copy_db() {
  sqlite3 "$1" ".timeout 60000" ".backup '$2'"
  [ "$(sqlite3 "$2" 'PRAGMA quick_check')" = ok ] || { log "$1 is damaged"; return 1; }
}

for app in sonarr radarr prowlarr; do
  mkdir "$work/$app"
  copy_db "$CONFIG/$app/$app.db" "$work/$app/$app.db"
  cp "$CONFIG/$app/config.xml" "$work/$app/"
done
mkdir "$work/transmission" "$work/slavarr" "$work/unpackerr" "$work/plex" "$work/compose"
for item in settings.json resume torrents; do cp -R "$CONFIG/transmission/$item" "$work/transmission/"; done
copy_db "$CONFIG/slavarr/data/slavarr.db" "$work/slavarr/slavarr.db"
cp "$BOT_ENV" "$work/slavarr/env"
cp "$CONFIG/unpackerr/docker-compose.yml" "$work/unpackerr/"
cp "$CONFIG/unpackerr/.env" "$work/unpackerr/env"
for app in torrents slavarr; do mkdir "$work/compose/$app"; cp "$APPS_DIR/$app"/docker-compose*.yml "$work/compose/$app/"; done
# Plex copies its own library (what was watched, posters picked, ...) every 3 days; take the newest copy
plex_db=$(ls -1 "$PLEX/Plug-in Support/Databases/"com.plexapp.plugins.library.db-20??-??-?? | sort | tail -n 1)
cp "$plex_db" "$work/plex/"
cp "$PLEX/Preferences.xml" "$work/plex/"

name="nas-settings-$(date +%Y-%m-%d-%H%M%S).tar.gz"
tar -czf "$BACKUPS/.partial" -C "$work" .
gzip -t "$BACKUPS/.partial"
mv "$BACKUPS/.partial" "$BACKUPS/$name"
chown -R "${OWNER:-1000:100}" "$BACKUPS" "$STATE"
done_ok=1
log "saved $name ($(du -h "$BACKUPS/$name" | cut -f1))"
ls -1 "$BACKUPS" | grep -E '^nas-settings-.*\.tar\.gz$' | sort -r | tail -n +15 |
  while read -r old; do rm -f "${BACKUPS:?}/${old:?}"; done

# copy-backups.sh touches this file each time it copies them to the computer
# The weekly update runs this again the same morning, and turns the reminder off so it is only sent once
if [ -z "${NO_REMINDER:-}" ] && [ "$(date +%u)" = 7 ] && [ -z "$(find "$STATE/last-copied" -mtime -7 2>/dev/null)" ]; then
  notify "The NAS settings backups haven't been copied to your computer for over a week. They only exist on the NAS."
fi
