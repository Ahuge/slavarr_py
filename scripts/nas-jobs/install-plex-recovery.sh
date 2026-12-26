#!/usr/bin/env bash
# Install or update plex-recover.sh on the NAS. Needs your NAS password, because only the admin account can start Plex.
# Safe to run again. To undo it: install-plex-recovery.sh --remove
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
. "${DEPLOY_CONFIG:-$here/../deploy.env}"
opts=(-p "${NAS_PORT:-22}" -o ConnectTimeout=20)
[ -z "${NAS_SSH_KEY:-}" ] || opts+=(-i "$NAS_SSH_KEY")

script=""
case "${1:-}" in
  "") script="$(base64 -w0 "$here/plex-recover.sh")" ;;
  --remove) ;;
  *) echo "Usage: $0 [--remove]" >&2; exit 1 ;;
esac

# /etc/config is kept across restarts and firmware updates, and only admin can write to it.
# This is passed inside single quotes, so it can't contain any.
remote='set -e
script="'"$script"'"
target=/etc/config/plex-recover.sh
tab=/etc/config/crontab
[ -s "$tab" ] || { echo "No $tab on this NAS" >&2; exit 1; }
if [ -n "$script" ]; then
  echo "$script" | openssl base64 -d -A > "$target.new"
  [ -s "$target.new" ]
  sh -n "$target.new"
  chmod 700 "$target.new"
  mv "$target.new" "$target"
fi
cp -p "$tab" "$tab.before-plex-recover"
grep -vF "$target" "$tab" > "$tab.new"
[ -z "$script" ] || echo "*/5 * * * * $target" >> "$tab.new"
cat "$tab.new" > "$tab"
rm -f "$tab.new"
[ -n "$script" ] || rm -f "$target"
crontab "$tab"
/etc/init.d/crond.sh restart >/dev/null 2>&1 </dev/null
if [ -n "$script" ]; then crontab -l | grep -F "$target"; else echo "Removed"; fi'

if [ -t 0 ]; then
  ssh -t "${opts[@]}" "$NAS_USER@$NAS_HOST" "sudo /bin/sh -c '$remote'"
else # the password comes from standard input
  ssh "${opts[@]}" "$NAS_USER@$NAS_HOST" "sudo -S -p '' /bin/sh -c '$remote'"
fi
