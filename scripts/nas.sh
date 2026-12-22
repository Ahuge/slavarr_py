# Runs on the NAS (plain sh); sent there by deploy.sh.
# Arguments: <image repo> <command> [argument]
set -eu

# --- find docker
fail() { echo "NAS: $*" >&2; exit 1; }
for d in /share/*/.qpkg/container-station/bin /share/*/.qpkg/container-station/usr/bin /usr/local/bin; do
  [ -d "$d" ] && PATH="$PATH:$d"
done
export PATH
command -v docker >/dev/null 2>&1 || fail "docker was not found. Is Container Station installed?"
DOCKER=docker
if ! docker info >/dev/null 2>&1; then
  sudo -n docker info >/dev/null 2>&1 || fail "this user may not use docker. Use a NAS administrator account."
  DOCKER="sudo -n $(command -v docker)"
fi
# --- end

# QNAP's docker wants to keep its settings where only admin can write, so give it a temporary place
DOCKER_CONFIG=$(mktemp -d)
export DOCKER_CONFIG
trap 'rm -rf "$DOCKER_CONFIG"' EXIT

REPO=$1; COMMAND=$2; ARG=${3:-}

label() { $DOCKER inspect -f "{{index .Config.Labels \"com.docker.compose.$1\"}}" "$ID"; }

find_bot() {
  ID=$($DOCKER ps -a --format '{{.ID}} {{.Image}}' | awk -v r="$REPO:" 'index($2, r) == 1 {print $1}')
  [ -n "$ID" ] || fail "no container uses $REPO."
  [ "$(echo "$ID" | wc -l)" -eq 1 ] || fail "more than one container uses $REPO."
  IMAGE=$($DOCKER inspect -f '{{.Config.Image}}' "$ID")
  PROJECT=$(label project)
  SERVICE=$(label service)
  FILES=$(label project.config_files)
  DIR=$(label project.working_dir)
  [ -n "$PROJECT" ] && [ -n "$FILES" ] || fail "the bot wasn't started from a compose file."
  # Container Station uses several files, separated by commas. FILE is the one that names the image.
  FILE=""
  old_ifs=$IFS; IFS=,
  for f in $FILES; do
    case "$f" in /*) ;; *) f="$DIR/$f" ;; esac
    [ -f "$f" ] || fail "its compose file is not at $f."
    if grep -q "^[[:space:]]*image:.*$REPO:" "$f"; then
      [ -z "$FILE" ] || fail "more than one compose file names $REPO."
      FILE=$f
    fi
  done
  IFS=$old_ifs
  [ -n "$FILE" ] || fail "none of its compose files name $REPO."
}

compose() {
  # Put "-f <file>" for each compose file in front of the arguments, in their original order
  count=$#
  old_ifs=$IFS; IFS=,
  for f in $FILES; do
    case "$f" in /*) ;; *) f="$DIR/$f" ;; esac
    set -- "$@" -f "$f"
  done
  IFS=$old_ifs
  while [ "$count" -gt 0 ]; do
    set -- "$@" "$1"; shift
    count=$((count - 1))
  done
  if $DOCKER compose version >/dev/null 2>&1; then
    $DOCKER compose -p "$PROJECT" "$@"
  else
    command -v docker-compose >/dev/null 2>&1 || fail "docker compose was not found."
    # shellcheck disable=SC2086 # may include "sudo -n"
    ${DOCKER%docker}docker-compose -p "$PROJECT" "$@"
  fi
}

# Point the compose file at a tag, keeping its owner and permissions
set_tag() {
  new=$(sed "s#^\([[:space:]]*image:[[:space:]]*[\"']\{0,1\}$REPO:\)[^\"'[:space:]]*#\1$1#" "$FILE")
  [ "$(echo "$new" | grep -c "$REPO:$1")" -eq 1 ] || fail "couldn't find the image line in $FILE."
  echo "$new" > "$FILE"
}

# Wait until the bot is healthy; images without a health check must just keep running
wait_healthy() {
  tries=0
  while [ $tries -lt "${HEALTH_TRIES:-36}" ]; do
    sleep 5
    tries=$((tries + 1))
    ID=$($DOCKER ps -aq --filter "label=com.docker.compose.project=$PROJECT" --filter "label=com.docker.compose.service=$SERVICE" | head -n 1)
    [ -n "$ID" ] || continue
    state=$($DOCKER inspect -f '{{.State.Status}} {{.RestartCount}} {{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$ID")
    case "$state" in
      "running 0 healthy") return 0 ;;
      "running 0 none") [ $tries -lt 6 ] || return 0 ;;
      "running 0 starting") ;;
      *) echo "The bot is not healthy: $state"; return 1 ;;
    esac
  done
  echo "The bot did not become healthy in time."
  return 1
}

backup_database() {
  $DOCKER exec "$ID" python -c '
import os, sqlite3
path = os.environ.get("DB_PATH", "/app/data/slavarr.db")
if os.path.exists(path):
    source, copy = sqlite3.connect(path), sqlite3.connect(path + ".bak")
    source.backup(copy)
    print("Database backed up to", path + ".bak")
' || echo "Warning: the database could not be backed up."
}

# Writes the backup to stdout, but only if it was made in the last 10 minutes, so an old one is never passed off as new.
send_backup() {
  $DOCKER exec "$ID" python -c '
import os, sys, time
path = os.environ.get("DB_PATH", "/app/data/slavarr.db") + ".bak"
if not os.path.exists(path) or time.time() - os.path.getmtime(path) > 600:
    sys.exit(1)
with open(path, "rb") as f:
    sys.stdout.buffer.write(f.read())
'
}

case "$COMMAND" in
  has)
    $DOCKER image inspect "$ARG" >/dev/null 2>&1
    ;;
  current)
    find_bot
    echo "${IMAGE##*:}"
    ;;
  backup)
    find_bot
    backup_database
    ;;
  send-backup)
    find_bot
    send_backup
    ;;
  previous)
    find_bot
    [ -s "$FILE.previous-tag" ] || exit 1
    cat "$FILE.previous-tag"
    ;;
  status)
    find_bot
    echo "Running:      $IMAGE"
    echo "State:        $($DOCKER inspect -f '{{.State.Status}}{{if .State.Health}} ({{.State.Health.Status}}){{end}}' "$ID")"
    echo "Compose file: $FILE"
    names=$($DOCKER inspect -f '{{range .Config.Env}}{{println .}}{{end}}' "$ID" | sed -n 's/^\([A-Z_]*\)=..*/\1/p')
    for name in DISCORD_TOKEN DISCORD_CLIENT_ID RADARR_URL RADARR_API_KEY SONARR_URL SONARR_API_KEY; do
      echo "$names" | grep -qx "$name" || echo "Warning: $name is not set in the NAS .env"
    done
    ;;
  deploy)
    find_bot
    old=${IMAGE##*:}
    $DOCKER image inspect "$REPO:$ARG" >/dev/null 2>&1 || fail "$REPO:$ARG is not on the NAS."
    [ -w "$FILE" ] || fail "no permission to change $FILE."
    backup_database
    cp -p "$FILE" "$FILE.before-deploy"
    set_tag "$ARG"
    if compose up -d "$SERVICE" && wait_healthy; then
      echo "$old" > "$FILE.previous-tag"
      echo "The bot is running and healthy."
      exit 0
    fi
    echo "--- last log lines"
    [ -z "$ID" ] || $DOCKER logs --tail 25 "$ID" 2>&1 || true
    echo "--- putting $old back"
    cat "$FILE.before-deploy" > "$FILE"
    if compose up -d "$SERVICE" && wait_healthy; then
      echo "The previous version is running again."
    else
      echo "WARNING: the previous version did not start either. Check Container Station."
    fi
    exit 1
    ;;
  *) fail "unknown command $COMMAND" ;;
esac
