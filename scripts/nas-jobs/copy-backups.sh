#!/usr/bin/env bash
# Runs on the computer: copy new settings backups from the NAS, keeping the newest 14.
set -euo pipefail
umask 077
here="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)"
. "${DEPLOY_CONFIG:-$here/../deploy.env}"
dir="${NAS_BACKUP_DIR:-$HOME/nas-backups}"
remote=/share/CACHEDEV1_DATA/PlexRoot/ContainerConfig/nas-jobs
opts=(-p "${NAS_PORT:-22}" -o BatchMode=yes -o ConnectTimeout=20)
[ -z "${NAS_SSH_KEY:-}" ] || opts+=(-i "$NAS_SSH_KEY")
nas() { ssh -n "${opts[@]}" "$NAS_USER@$NAS_HOST" "$@"; }
mkdir -p "$dir"
names="$(nas "ls -1 $remote/backups" | grep -E '^nas-settings-[0-9-]+\.tar\.gz$' | sort | tail -n 14)"
while IFS= read -r name; do
  [ ! -s "$dir/$name" ] || continue
  nas "cat $remote/backups/$name" > "$dir/.partial"
  gzip -t "$dir/.partial"
  mv "$dir/.partial" "$dir/$name"
  echo "Copied $name"
done <<< "$names"
nas "touch $remote/state/last-copied"
ls -1 "$dir" | grep -E '^nas-settings-[0-9-]+\.tar\.gz$' | sort -r | tail -n +15 |
  while IFS= read -r old; do rm -f -- "${dir:?}/${old:?}"; done
