#!/bin/sh
# Starts Plex again after a crash or a power cut. Runs on the NAS itself, as admin, every 5 minutes.
#
# A sudden stop leaves Plex's .pid file behind. When Plex's own start script finds one, it stops every process with
# Plex's folder in its command line, which includes itself, so Plex stays down. Removing the file first avoids that.
PATH="$PATH:/sbin:/usr/sbin:/bin:/usr/bin"
conf="${QPKG_CONF:-/etc/config/qpkg.conf}"
proc="${PROC:-/proc}"
tries_file="${TRIES_FILE:-/root/.plex-recover-tries}"
max_tries=3

setting() { getcfg PlexMediaServer "$1" -d "" -f "$conf"; }
running() { cat "$proc"/[0-9]*/comm 2>/dev/null | grep -q '^Plex Media Serv'; }

# Stopped on purpose in App Center, or not installed
[ "$(setting Enable)" = TRUE ] || exit 0
dir="$(setting Install_Path)"
[ -n "$dir" ] && [ -f "$dir/plex.sh" ] || exit 0
pid_file="$dir/Library/Plex Media Server/plexmediaserver.pid"

down() { [ -f "$pid_file" ] && ! running; }
down || exit 0
# Let the NAS finish starting, and don't get in the way of a restart or an update
[ "$(cut -d. -f1 "$proc/uptime")" -ge 600 ] || exit 0
sleep 60
down || exit 0

today="$(date +%F)"
tries=0
read -r day count 2>/dev/null < "$tries_file" && [ "$day" = "$today" ] && tries="$count"
[ "$tries" -lt "$max_tries" ] || exit 0
tries=$((tries + 1))
echo "$today $tries" > "$tries_file"

rm -f "$pid_file"
/bin/sh "$dir/plex.sh" start </dev/null >/dev/null 2>&1
sleep 30
if running; then
  rm -f "$tries_file" # only failed tries count
  log_tool -t 0 -a "[Plex recovery] Plex stopped unexpectedly and was started again."
elif [ "$tries" -lt "$max_tries" ]; then
  # Without the file, the next run would take this for a normal stop
  [ -f "$pid_file" ] || echo 0 > "$pid_file"
  log_tool -t 1 -a "[Plex recovery] Plex is down and didn't start. Trying again in 5 minutes."
else
  log_tool -t 2 -a "[Plex recovery] Plex is down and didn't start after $max_tries tries. Start it in App Center; if it stays down, delete $pid_file first."
fi
