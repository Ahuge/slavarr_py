# Shared by the jobs; not run by itself.
CONFIG=${CONFIG:-/share/CACHEDEV1_DATA/PlexRoot/ContainerConfig}
APPS_DIR=${APPS_DIR:-/share/CACHEDEV1_DATA/.qpkg/container-station/data/application}
HOME_DIR=${HOME_DIR:-$CONFIG/nas-jobs}
BACKUPS=$HOME_DIR/backups
STATE=$HOME_DIR/state
BOT_ENV=${BOT_ENV:-$CONFIG/slavarr/.env}
mkdir -p "$BACKUPS" "$STATE"

log() { echo "$(date '+%Y-%m-%d %H:%M:%S') $(basename "$0" .sh): $*"; }

setting() { sed -n "s/^$1=//p" "$BOT_ENV" | tail -n 1 | tr -d "\r\"'"; }

# Message the owner on Discord, straight from here so it works when the bot is down. Never fails.
notify() {
  log "$1"
  owner=$(setting OWNER_DISCORD_ID)
  [ -n "$owner" ] || return 0
  # The token goes in on stdin, so it doesn't show in the process list
  discord() {
    printf 'header = "Authorization: Bot %s"\n' "$(setting DISCORD_TOKEN)" |
      curl -fsS -m 30 -K - -H 'Content-Type: application/json' -d "$2" "https://discord.com/api/v10$1"
  }
  channel=$(discord /users/@me/channels "$(jq -nc --arg id "$owner" '{recipient_id: $id}')" | jq -r .id) &&
    discord "/channels/$channel/messages" "$(jq -nc --arg t "$1" '{content: $t[0:1900], allowed_mentions: {parse: []}}')" >/dev/null ||
    log "couldn't send that message on Discord"
  return 0
}
