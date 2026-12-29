#!/bin/bash
# CarPlay app root helper (apps/specs/80_carplay.md section 4.1).
#
#   cp_root.sh g80carplay <app-dir> <data-dir> <wid> <width> <height> [audio,keys]
#                                                          (what the launcher shares out: sudo drops G80_AUDIO and G80_KEYS)
#   cp_root.sh g80carplay-prime <app-dir> [--no-port]      (the boot prime, below)
#
# cp_app.py (meego) copies this file to /tmp/AppUpgrade with the factory sudoers' `sudo -n /bin/cp` and
# runs it with `sudo -n /tmp/AppUpgrade ...` (spec 70 section 10 item 7: meego may run that one path as
# root). It frees the factory updater's name at once, copies the engine into RAM and execs it there, so
# pulling the card never pulls files from under the running engine (docs/34 section 0). The engine's
# stdin/stdout stay cp_app.py's pipes (sudo passes fds 0-2). Nothing is written to the unit's flash.
# A card update UISM staged in /tmp/AppUpgrade before we took the route (cp_app.take_route set it aside) goes
# back first, so the owner's OK / Update still runs it (car 2026-12-21); otherwise the name is freed.
# CP_ROUTE / CP_ROUTE_KEEP: host tests only (sudo drops them on the car).
ROUTE=${CP_ROUTE:-/tmp/AppUpgrade}; ROUTE_KEEP=${CP_ROUTE_KEEP:-/tmp/g80carplay_staged_AppUpgrade}
if [ "$0" = "$ROUTE" ]; then
    if [ -f "$ROUTE_KEEP" ]; then mv -f "$ROUTE_KEEP" "$ROUTE" || rm -f "$ROUTE"; else rm -f "$ROUTE"; fi
fi
PATH=/sbin:/bin:/usr/sbin:/usr/bin
export LANG=C LC_ALL=C
BASE=${CP_RUN_BASE:-/tmp/g80carplay}      # CP_RUN_BASE: host tests only (sudo drops it on the car)

# what of the card the RAM stage was made from: the listing of lib/ and data/ (names, sizes, mtimes);
# compiled files and the block totals are left out (an older bin/carplay left a cp_proto.pyc on the card)
card_stamp() { (cd "$1" && ls -ln lib data 2>/dev/null | grep -v -e '\.py[co]$' -e '^total '); }

#   cp_root.sh g80carplay-prime <app-dir> [--no-port]
# The boot prime (spec 80 section 10.3; cp_service.py runs it once per boot with the car on): copy the
# engine into RAM (<base>/stage), compile its Python there once, then cp_prime.py checks the native helpers
# and readies the console port. Every later engine start copies from the stage instead of the card.
if [ "$1" = g80carplay-prime ]; then
    APP=$2; NOPORT=${3:-}
    case "$APP" in */g80apps/carplay) ;; *) echo "not a CarPlay app folder: $APP" >&2; exit 2 ;; esac
    case "$NOPORT" in ''|--no-port) ;; *) exit 2 ;; esac
    [ -f "$APP/lib/cp_prime.py" ] || { echo "no cp_prime.py in $APP/lib" >&2; exit 2; }
    mkdir -p "$BASE" || exit 3
    NEW=$BASE/stage.new.$$
    rm -rf "$NEW"
    mkdir -p "$NEW/data" || exit 3
    STAMP=$(card_stamp "$APP")
    if ! cp -rp "$APP/lib" "$NEW/lib" 2>/dev/null; then rm -rf "$NEW"; echo "copy failed (/tmp full?)" >&2; exit 3; fi
    for f in "$APP"/data/*; do
        case "${f##*/}" in sim) continue ;; esac
        cp -rp "$f" "$NEW/data/" 2>/dev/null || { rm -rf "$NEW"; echo "copy failed (/tmp full?)" >&2; exit 3; }
    done
    rm -rf "$NEW/lib/__pycache__"
    ${CP_PYTHON:-python} -c 'import compileall, sys; compileall.compile_dir(sys.argv[1], 0, None, 0, None, 1)' "$NEW/lib" >/dev/null 2>&1
    chmod 755 "$NEW/lib/cpstream" 2>/dev/null
    [ -f "$BASE/stage/chip_cert.der" ] && cp -p "$BASE/stage/chip_cert.der" "$NEW/chip_cert.der"
    printf '%s\n' "$STAMP" > "$NEW/stamp"
    rm -rf "$BASE/stage.old"
    [ -d "$BASE/stage" ] && mv "$BASE/stage" "$BASE/stage.old"
    mv "$NEW" "$BASE/stage" || exit 3
    rm -rf "$BASE/stage.old"
    exec ${CP_PYTHON:-python} "$BASE/stage/lib/cp_prime.py" "$BASE/stage" $NOPORT
fi
if [ "$1" != g80carplay ] || [ $# -lt 6 ] || [ $# -gt 7 ]; then echo "usage: cp_root.sh g80carplay <app> <data> <wid> <w> <h> [audio,keys]" >&2; exit 2; fi
APP=$2; DATA=$3; WID=$4; W=$5; H=$6
case "$APP" in */g80apps/carplay) ;; *) echo "not a CarPlay app folder: $APP" >&2; exit 2 ;; esac
case "$WID" in ''|*[!0-9]*) exit 2 ;; esac
case "$W$H" in ''|*[!0-9]*) exit 2 ;; esac
[ -f "$APP/lib/cp_engine.py" ] || { echo "no engine in $APP/lib" >&2; exit 2; }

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
STAGED=0
# the boot prime's RAM stage, if it was made from exactly these card files: compiled once, no card reads
if [ -f "$BASE/stage/stamp" ] && [ -d "$BASE/stage/lib" ] && [ "$(card_stamp "$APP")" = "$(cat "$BASE/stage/stamp")" ]; then
    if cp -rp "$BASE/stage/lib" "$RUN/lib" 2>/dev/null && cp -rp "$BASE/stage/data/." "$RUN/data/" 2>/dev/null \
            && [ -f "$RUN/lib/cp_engine.py" ]; then
        STAGED=1
    else
        rm -rf "$RUN/lib" "$RUN/data"; mkdir -p "$RUN/data" || exit 3
    fi
fi
if [ $STAGED = 0 ]; then
    if ! cp -r "$APP/lib" "$RUN/lib" 2>/dev/null; then rm -rf "$RUN"; echo "copy failed (/tmp full?)" >&2; exit 3; fi
    for f in "$APP"/data/*; do            # the simulated phone's data stays on the card (emulator only)
        case "${f##*/}" in sim) continue ;; esac
        cp -r "$f" "$RUN/data/" 2>/dev/null || { rm -rf "$RUN"; echo "copy failed (/tmp full?)" >&2; exit 3; }
    done
fi
export CP_STAGED=$STAGED
case ",${7:-}," in *,audio,*) export G80_AUDIO=1 ;; esac
case ",${7:-}," in *,keys,*) export G80_KEYS=1 ;; esac
[ -d "$APP/data/sim" ] && ln -s "$APP/data/sim" "$RUN/data/sim"
chmod 755 "$RUN/lib/cpstream" 2>/dev/null
export DISPLAY=${DISPLAY:-:0}
[ -z "$XAUTHORITY" ] && [ -f /home/meego/.Xauthority ] && export XAUTHORITY=/home/meego/.Xauthority
exec ${CP_PYTHON:-python} "$RUN/lib/cp_engine.py" "$APP" "$DATA" "$WID" "$W" "$H"
