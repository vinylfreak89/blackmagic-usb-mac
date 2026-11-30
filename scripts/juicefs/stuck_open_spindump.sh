#!/bin/bash
# Root half of stuck_open_watch.py: one system-wide spindump (user AND kernel stacks of every process, blocked threads
# only, text only) while a JuiceMount NFS request is stuck, written into that incident's folder and handed to the user.
# Run only through ~/.claude/bin/sudo_run.sh with this file pinned in the project's .claude/sudo-allow.
#
#   stuck_open_spindump.sh <incident folder> <JuiceMount pid>
#
# The folder must be an incident folder the watcher made: directly under ~/Library/Logs/juicemount-stuck-open of the user
# who ran sudo, a real directory (not a link) owned by that user. The pid must still be JuiceMount: if JuiceMount was
# restarted before the password was entered, the stall it would show is gone and nothing is sampled.
# Reads only; writes one file (and spindump's own temporary files) and changes nothing else.
set -euo pipefail

die() { echo "stuck_open_spindump: $*" >&2; exit 1; }

[ "$(id -u)" = 0 ] || die "must run as root (through sudo_run.sh)"
[ $# = 2 ] || die "usage: stuck_open_spindump.sh <incident folder> <JuiceMount pid>"
INC="$1"; PID="$2"
[[ "$PID" =~ ^[0-9]+$ ]] || die "pid not numeric: $PID"
[[ "${SUDO_UID:-}" =~ ^[0-9]+$ ]] || die "SUDO_UID not set: run through sudo"
USERHOME=$(dscl . -read "/Users/$(id -un "$SUDO_UID")" NFSHomeDirectory | awk '{print $2}')
BASE="$USERHOME/Library/Logs/juicemount-stuck-open"

[ ! -L "$INC" ] || die "refusing a symlink: $INC"
[ -d "$INC" ] || die "not a directory: $INC"
REAL=$(cd "$INC" && pwd -P)
[ "$(dirname "$REAL")" = "$(cd "$BASE" && pwd -P)" ] || die "not an incident folder under $BASE: $INC"
[[ "$(basename "$REAL")" =~ ^[0-9]{8}T[0-9]{6}Z$ ]] || die "not an incident folder name: $REAL"
[ "$(stat -f %u "$REAL")" = "$SUDO_UID" ] || die "incident folder not owned by uid $SUDO_UID"

COMM=$(ps -o comm= -p "$PID" || true)
case "$COMM" in
  */JuiceMount|JuiceMount) ;;
  *) echo "JuiceMount pid $PID is gone (now: '${COMM:-none}'); the stall it belonged to has ended, nothing sampled."
     exit 0 ;;
esac

OUT="$REAL/spindump.txt"
[ ! -e "$OUT" ] || die "already exists: $OUT"
echo "$(date -u +%FT%TZ) spindump of all processes, target JuiceMount $PID"
# 3 s at 100 ms: a stall does not change between samples; -onlyBlocked keeps waiting threads, which is what decides it
spindump "$PID" 3 100 -onlyBlocked -noBinary -o "$OUT"
chown "$SUDO_UID" "$OUT"
chmod 600 "$OUT"
echo "$(date -u +%FT%TZ) wrote $OUT ($(stat -f %z "$OUT") bytes)"
