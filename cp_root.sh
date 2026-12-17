#!/bin/bash
# CarPlay app root helper (apps/specs/80_carplay.md section 4.1).
#
#   cp_root.sh g80carplay <app-dir> <data-dir> <wid> <width> <height>
#
# cp_app.py (meego) copies this file to /tmp/AppUpgrade with the factory sudoers' `sudo -n /bin/cp` and
# runs it with `sudo -n /tmp/AppUpgrade ...` (spec 70 section 10 item 7: meego may run that one path as
# root). It frees the factory updater's name at once, copies the engine into RAM and execs it there, so
# pulling the card never pulls files from under the running engine (docs/34 section 0). The engine's
# stdin/stdout stay cp_app.py's pipes (sudo passes fds 0-2). Nothing is written to the unit's flash.
case "$0" in /tmp/AppUpgrade) rm -f /tmp/AppUpgrade ;; esac
PATH=/sbin:/bin:/usr/sbin:/usr/bin
export LANG=C LC_ALL=C
if [ "$1" != g80carplay ] || [ $# -ne 6 ]; then echo "usage: cp_root.sh g80carplay <app> <data> <wid> <w> <h>" >&2; exit 2; fi
APP=$2; DATA=$3; WID=$4; W=$5; H=$6
case "$APP" in */g80apps/carplay) ;; *) echo "not a CarPlay app folder: $APP" >&2; exit 2 ;; esac
case "$WID" in ''|*[!0-9]*) exit 2 ;; esac
case "$W$H" in ''|*[!0-9]*) exit 2 ;; esac
[ -f "$APP/lib/cp_engine.py" ] || { echo "no engine in $APP/lib" >&2; exit 2; }

BASE=${CP_RUN_BASE:-/tmp/g80carplay}      # CP_RUN_BASE: host tests only (sudo drops it on the car)
mkdir -p "$BASE" || exit 3
for d in "$BASE"/run.*; do                # RAM copies of engines that are gone
    [ -d "$d" ] || continue
    p=${d##*.}
    case "$p" in ''|*[!0-9]*) continue ;; esac
    kill -0 "$p" 2>/dev/null || rm -rf "$d"
done
RUN=$BASE/run.$$                          # $$ stays the engine's pid across the exec below
rm -rf "$RUN"
mkdir -p "$RUN/data" || exit 3
if ! cp -r "$APP/lib" "$RUN/lib" 2>/dev/null; then rm -rf "$RUN"; echo "copy failed (/tmp full?)" >&2; exit 3; fi
for f in "$APP"/data/*; do                # the simulated phone's data stays on the card (emulator only)
    case "${f##*/}" in sim) continue ;; esac
    cp -r "$f" "$RUN/data/" 2>/dev/null || { rm -rf "$RUN"; echo "copy failed (/tmp full?)" >&2; exit 3; }
done
[ -d "$APP/data/sim" ] && ln -s "$APP/data/sim" "$RUN/data/sim"
chmod 755 "$RUN/lib/cpstream" 2>/dev/null
export DISPLAY=${DISPLAY:-:0}
[ -z "$XAUTHORITY" ] && [ -f /home/meego/.Xauthority ] && export XAUTHORITY=/home/meego/.Xauthority
exec ${CP_PYTHON:-python} "$RUN/lib/cp_engine.py" "$APP" "$DATA" "$WID" "$W" "$H"
