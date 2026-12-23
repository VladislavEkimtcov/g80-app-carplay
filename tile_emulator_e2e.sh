#!/bin/bash
# Emulator E2E: the CarPlay tile in Home > Media (spec 80 section 13) with the car's real menu, UISM, session bus and
# mount, and the shipped files on its Python. tile_e2e_guest.py says what it checks; the tap is made here.
#
#   G80_INSTANCE=4 ./tile_emulator_e2e.sh [folder for the screenshots]
#
# The instance must be running a prepared overlay (g80emu fixup, gl-install, micom-rule, restart) for 2 minutes.
set -u
here=$(cd "$(dirname "$0")" && pwd)
export G80_PLATFORM="${G80_PLATFORM:-$here/../g80-platform}"
export G80_INSTANCE=${G80_INSTANCE:-1}
[ "$G80_INSTANCE" = 3 ] && { echo "instance 3 belongs to another agent" >&2; exit 2; }
emu="$G80_PLATFORM/emulator/g80emu"
web=http://127.0.0.1:${G80_WEB_PORT:-$((8080 + G80_INSTANCE - 1))}
"$emu" status | grep -q '^running' || { echo "instance $G80_INSTANCE is not running" >&2; exit 2; }
curl -s -o /dev/null "$web/api/status" || { echo "start its panel first: g80emu web (the tap goes through it)" >&2; exit 2; }
"$here/build.sh" >/dev/null 2>&1 || { echo "build.sh failed" >&2; exit 1; }
t=$(mktemp -d); trap 'rm -rf "$t"' EXIT
shots=${1:-$t}
mkdir -p "$t/tile/carplay/lib" "$t/tile/carplay/bin" "$t/tile/carplay/data" "$shots"
B="$here/build/carplay"
cp "$B"/lib/{cp_clock,cp_service,cp_tile,cp_app,cp_proto,qm_patch}.py "$t/tile/carplay/lib/"
cp "$B/bin/carplay-service" "$t/tile/carplay/bin/"
cp -r "$B/data/tile" "$B/data/config.txt" "$t/tile/carplay/data/"
cp "$here/tile_e2e_guest.py" "$t/tile/"
(cd "$t" && COPYFILE_DISABLE=1 tar --format ustar -cf tile.tar tile)
python3 -c "import sys, zlib; open(sys.argv[2], 'wb').write(zlib.compress(open(sys.argv[1], 'rb').read(), 9))" "$t/tile.tar" "$t/tile.z"
"$emu" push "$t/tile.z" /tmp/tile.z >/dev/null || { echo "push failed" >&2; exit 1; }
# the guest half runs in the background and is asked for its result: a check that waits never blocks the console
part() {
    gx "cd /tmp; rm -f tile_$1.txt; (python -B tile/tile_e2e_guest.py $1 >tile_$1.txt 2>&1 </dev/null; echo END >>tile_$1.txt) >/dev/null 2>&1 &" 10
    local end=$((SECONDS + $2))
    while [ $SECONDS -lt $end ]; do sleep 2; gx "tail -1 /tmp/tile_$1.txt" 10 | grep -q '^END' && break; done
    gx "grep -v '^END' /tmp/tile_$1.txt" 15
}
gx() { "$emu" exec "$1" "${2:-30}" | tr -d '\r'; }
key() { curl -s -XPOST "$web/api/key" -d "{\"id\":\"$1\",\"action\":\"tap\"}" >/dev/null; }
tap() { for a in down up; do curl -s -XPOST "$web/api/touch" -d "{\"x\":$1,\"y\":$2,\"action\":\"$a\"}" >/dev/null; sleep 0.12; done; }
{
gx 'rm -rf /tmp/tile; cd /tmp && python -c "import zlib;open(\"/tmp/tile.tar\",\"wb\").write(zlib.decompress(open(\"/tmp/tile.z\",\"rb\").read()))" && tar xf tile.tar && rm tile.tar tile.z && chown -R meego tile && chmod 755 tile/carplay/bin/*; (python -B tile/tile_e2e_guest.py launcher >/tmp/tile_l.txt 2>&1 </dev/null &)' 20
part part1 60
key ccp_home; sleep 3                      # HOME, whatever is in front (Apps after an install run)
tap 72 44; sleep 2.5                       # the on-screen Home button (does nothing on Home itself)
tap 812 520; sleep 4                       # Home > Media
"$emu" shot "$shots/tile_media.png" >/dev/null
tap 760 620; sleep 1.5                     # its fifth row
"$emu" shot "$shots/tile_tapped.png" >/dev/null
part part2 110
} | tee "$t/out"
"$emu" shot "$shots/tile_after.png" >/dev/null
[ "$(grep -c 'RESULT .* 0 failed' "$t/out")" = 2 ]
