#!/usr/bin/env bash
# Install or update the NAS jobs, and the daily timer on this computer that copies the backups. Safe to run again.
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
. "${DEPLOY_CONFIG:-$here/../deploy.env}"
opts=(-p "${NAS_PORT:-22}" -o ConnectTimeout=20)
[ -z "${NAS_SSH_KEY:-}" ] || opts+=(-i "$NAS_SSH_KEY")

echo "==> Installing on the NAS"
tar -C "$here" -cf - Dockerfile crontab docker-compose.yml common.sh auto-deploy.sh backup.sh update-apps.sh -C .. nas.sh \
  | ssh "${opts[@]}" "$NAS_USER@$NAS_HOST" "$(sed -n '/^# --- find docker/,/^# --- end/p' "$here/../nas.sh")"'
set -e
dir=/share/CACHEDEV1_DATA/PlexRoot/ContainerConfig/nas-jobs
umask 077
mkdir -p "$dir/app" "$dir/backups" "$dir/state"
tar -C "$dir/app" -xf -
export DOCKER_CONFIG="$dir/state/docker"
mkdir -p "$DOCKER_CONFIG"
$DOCKER compose -f "$dir/app/docker-compose.yml" up -d --build'

echo "==> Installing the daily copy on this computer"
units="$HOME/.config/systemd/user"
mkdir -p "$units"
cat > "$units/nas-backups.service" <<UNIT
[Unit]
Description=Copy the NAS settings backups to this computer
[Service]
Type=oneshot
ExecStart="$here/copy-backups.sh"
UNIT
cat > "$units/nas-backups.timer" <<'UNIT'
[Unit]
Description=Copy the NAS settings backups every day
[Timer]
OnCalendar=*-*-* 09:00
Persistent=true
[Install]
WantedBy=timers.target
UNIT
systemctl --user daemon-reload
systemctl --user enable --now nas-backups.timer
echo "Done"
