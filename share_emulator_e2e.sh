#!/bin/bash
# Emulator E2E: CarPlay and Surround share the car's sound (launcher 1.11.0, spec 80 section 11.7). share_e2e_guest.py says
# what it checks. Before it, with this repository's CarPlay on the card and Surround playing:
#   (cd ../g80-platform; G80_E2E_APPS="carplay surround" tests/emulator_e2e.sh --keep E3)
#   (cd ../g80-app-surround; tests/emulator_apps.sh menu)
#   G80_INSTANCE=1 ./share_emulator_e2e.sh [tile]        tile: only the last part, CarPlay from its tile
# With G80X8_REPORT=<a phone capture's folder> (as build.sh's G80_CARPLAY_SIM=1) it also runs CarPlay with the simulated phone the way the
# car does: from its tile, through sudo, to the receiver. The parts below start the receiver's halves by themselves, which hid until
# 1.12.0 that sudo drops what the launcher says (spec 80 section 4.1). The capture is not in this repository.
set -u
here=$(cd "$(dirname "$0")" && pwd)
export G80_PLATFORM="${G80_PLATFORM:-$here/../g80-platform}"
export G80_INSTANCE=${G80_INSTANCE:-1}
[ "$G80_INSTANCE" = 1 ] || { echo "instance 1 only" >&2; exit 2; }
emu="$G80_PLATFORM/emulator/g80emu"; W=http://127.0.0.1:8080; LL=/usr_data/g80/log/launcher.log
"$emu" status | grep -q '^running' || { echo "instance $G80_INSTANCE is not running" >&2; exit 2; }
"$here/build.sh" >/dev/null 2>&1 || { echo "build.sh failed" >&2; exit 1; }
t=$(mktemp -d); trap 'rm -rf "$t"' EXIT
BAD=0; ok() { echo "  PASS $*"; }; bad() { echo "  FAIL $*"; BAD=$((BAD + 1)); }
gx() { "$emu" exec "$1" "${2:-30}" 2>/dev/null | tr -d '\r'; }
SRC="grep -a 'MW to Micom(6) *: *01 10 00 02' /log_data/log/log.log | tail -1"
key() { curl -s -XPOST "$W/api/key" -d "{\"id\":\"$1\",\"action\":\"tap\"}" >/dev/null; }
mkdir "$t/share"; L="$here/build/carplay/lib"
cp "$L"/{cp_clock,cp_siri,cp_music,cp_share,cp_snd,cp_tp,dcard}.py "$L"/{cpaudio,cpsiri,cpkeys,libcpchacha.so} \
   "$here"/{test_rt,test_cp_siri,siri_e2e_guest,audio_e2e_guest,share_e2e_guest}.py "$t/share/"
(cd "$t" && COPYFILE_DISABLE=1 tar --format ustar -cf share.tar share)
python3 -c "import sys, zlib; open(sys.argv[2], 'wb').write(zlib.compress(open(sys.argv[1], 'rb').read(), 9))" "$t/share.tar" "$t/share.z"
"$emu" push "$t/share.z" /tmp/share.z >/dev/null || { echo "push failed" >&2; exit 1; }
gx 'rm -rf /tmp/share; cd /tmp && python -c "import zlib;open(\"/tmp/share.tar\",\"wb\").write(zlib.decompress(open(\"/tmp/share.z\",\"rb\").read()))" && tar xf share.tar && chmod 755 share/cpaudio share/cpsiri share/cpkeys && rm share.tar share.z'
n0=$(gx "wc -l < $LL" | tr -dc 0-9)
if ! curl -s -o /dev/null "$W/api/status"; then "$emu" web --port 8080 >/dev/null 2>&1 & w=$!; trap 'rm -rf "$t"; pkill -P $w; kill $w' EXIT; sleep 3; fi
if [ "${1:-}" != tile ]; then
gx "$SRC" | grep -q ' 61 ' && ok "Surround plays" || { bad "Surround does not play: $(gx "$SRC")"; exit 1; }
"$emu" exec 'python /tmp/share/share_e2e_guest.py' 150 | tr -d '\r' | tee "$t/out"
grep -q 'RESULT .* 0 failed' "$t/out" || BAD=$((BAD + 1))

echo "== the phone plays, then play is pressed in Surround"
"$emu" exec 'python /tmp/share/share_e2e_guest.py live' 100 > "$t/live" 2>&1 & p=$!
for _ in $(seq 40); do grep -q PLAYS "$t/live" && break; sleep 0.5; done; sleep 2
key ccp_push; wait $p
grep -q 'PLAYS True' "$t/live" && grep -q "LETGO True.*pause" "$t/live" && grep -q 'GRANT None' "$t/live" && ok "CarPlay lets go, the phone is paused" || { bad "it does not let go"; tail -25 "$t/live"; }
sleep 2; gx "$SRC" | grep -q ' 61 ' && ok "Surround plays again" || bad "no music: $(gx "$SRC")"

echo "== CarPlay is killed while its music plays"
"$emu" exec 'python /tmp/share/share_e2e_guest.py die' 60 > "$t/die" 2>&1; sleep 2.5
grep -q 'PLAYS True' "$t/die" || { bad "no music before it"; tail -20 "$t/die"; }
gx "$SRC" | grep -q ' 61 ' && bad "the source is still CarPlay's" || ok "the car's own source is back"
key ccp_push; sleep 4; gx "$SRC" | grep -q ' 61 ' && ok "and Surround gets the sound when asked" || bad "no music: $(gx "$SRC")"
"$emu" push "$G80_PLATFORM/tests/keys_e2e_guest.py" /tmp/keys_e2e_guest.py >/dev/null
for x in on off; do     # the launcher's "SEEK controls app music": it starts again for it, and Surround's service with it
    echo "== the wheel's buttons, SEEK controls app music $x, Surround playing"
    part=wheel; [ $x = off ] && part=wheel_off
    gx "python /tmp/keys_e2e_guest.py set $x" 150 | grep -q "PASS the setting is $x" && ok "the setting is $x" || bad "the setting: $(gx "tail -5 $LL")"
    for _ in $(seq 15); do sleep 2; gx "$SRC" | grep -q ' 61 ' && gx 'pgrep aplay' | grep -q . && break
        gx "python -c \"import socket; s = socket.socket(socket.AF_UNIX); s.connect('/tmp/g80surround.sock'); s.sendall('resume\\n')\""; done
    gx "$SRC" | grep -q ' 61 ' || bad "Surround does not play: $(gx "$SRC")"; sleep 2
    "$emu" exec "python /tmp/share/share_e2e_guest.py $part" 300 | tr -d '\r' | tee "$t/$part"
    grep -q 'RESULT .* 0 failed' "$t/$part" || BAD=$((BAD + 1))
done
fi
if [ -n "${G80X8_REPORT:-}" ]; then
    echo "== CarPlay from its tile, a simulated phone"
    A=/navi/g80apps/carplay; D=/navi/Documents/carplay;
    G80_CARPLAY_SIM=1 "$here/build.sh" target > "$t/b.log" 2>&1 || { bad "the build with the simulated phone"; tail -3 "$t/b.log"; }
    # its first frames are enough, and the serial line is slow (header 128 bytes, body size first: lib/dcard.py)
    cp -R "$here/build/carplay/data/sim" "$t/sim"; python3 -c "
import struct, sys
d, n = open(sys.argv[1], 'rb').read(), 0
while n + 128 <= len(d) and n < 500000: n += 128 + struct.unpack('<I', d[n:n + 4])[0]
open(sys.argv[1], 'wb').write(d[:n])" "$t/sim/stream.bin"
    (cd "$t" && COPYFILE_DISABLE=1 tar --format ustar -cf "$t/sim.tar" sim)
    "$here/build.sh" target >/dev/null 2>&1; [ -d "$here/build/carplay/data/sim" ] && bad "the simulated phone stays in build/"
    python3 -c "import sys, zlib; open(sys.argv[2], 'wb').write(zlib.compress(open(sys.argv[1], 'rb').read(), 9))" "$t/sim.tar" "$t/sim.z"
    "$emu" push "$t/sim.z" /tmp/sim.z >/dev/null 2>&1 || bad "the simulated phone did not reach the unit"
    gx "mount -o remount,rw /navi; cd $A/data && python -c \"import zlib;open('/navi/sim.tar','wb').write(zlib.decompress(open('/tmp/sim.z','rb').read()))\" && tar xf /navi/sim.tar 2>/dev/null; rm -f /navi/sim.tar /tmp/sim.z
        mkdir -p $D; cp $D/config.txt $D/config.e2e 2>/dev/null; printf 'SIMULATE=1\nMUSIC=1\n' > $D/config.txt; rm -f $D/siri_last.txt $D/music_last.txt $D/guidance_last.txt; sync" 60
    # the car's button device: there before the session, and held once when /tmp/hold comes
    gx 'rm -f /tmp/hold; ( python -c "
import os, sys, time; sys.path.insert(0, \"/tmp/share\"); import siri_e2e_guest as G
b, end = G.Buttons(), time.time() + 240
while time.time() < end and not os.path.exists(\"/tmp/hold\"): time.sleep(0.2)
b.hold(1.6); time.sleep(20)" ) </dev/null >/dev/null 2>&1 &'; sleep 8
    s0=$(gx "wc -l < $D/service.log" | tr -dc 0-9); c0=$(gx "wc -l < $D/carplay.log" | tr -dc 0-9); l0=$(gx "wc -l < $LL" | tr -dc 0-9)
    n=$(gx "grep scan: $LL | tail -1" | sed 's/.*apps (\(.*\) ).*/\1/' | tr ' ' '\n' | grep -v '^$' | grep -n -x carplay | cut -d: -f1)
    jog() { curl -s -XPOST "$W/api/jog" -d "{\"dial\":\"ccp\",\"steps\":$1}" >/dev/null; sleep 1.5; }
    touch_at() { curl -s -XPOST "$W/api/touch" -d "{\"x\":$1,\"y\":$2,\"action\":\"$3\"}" >/dev/null; sleep 0.12; }
    tile() { key ccp_home; sleep 3; touch_at 365 240 down; touch_at 365 240 up; sleep 4; jog -12; sleep 2; [ "${n:-1}" -gt 1 ] && jog $((n - 1)); key ccp_push; sleep 5; }
    gx 'pgrep -f lib/cp_app.py' | grep -q . && bad "CarPlay runs already"
    for _ in 1 2 3; do tile
        gx "tail -n +$((${c0:-0} + 1)) $D/carplay.log" | grep -q 'engine start' && break; key ccp_back; sleep 1; done
    sleep 25; gx "tail -n +$((${s0:-0} + 1)) $D/service.log" > "$t/slog"; gx "tail -n +$((${c0:-0} + 1)) $D/carplay.log" > "$t/clog"
    grep -q 'engine start.*shares out: sound buttons' "$t/clog" && ok "the engine knows what the launcher shares out" || bad "engine start: $(grep 'engine start' "$t/clog")"
    grep -q 'audio: the receiver asks through this service' "$t/slog" && ok "the receiver asks the launcher" || { bad "it does not"; cat "$t/slog"; tail -20 "$t/clog"; }
    grep -q 'wheel: ready' "$t/slog" && ok "the launcher holds the buttons for it" || { bad "no buttons"; cat "$t/slog"; }
    grep -q 'voice button held: ours' "$t/slog" && ok "a held voice button is Siri's, with SIRI's default" || bad "the voice button is not ours"
    key ccp_home; sleep 3; gx 'touch /tmp/hold'; sleep 5
    gx "tail -n +$((${s0:-0} + 1)) $D/service.log" | grep -q 'press: hold' && ok "held on the car's home screen: it comes to CarPlay" || bad "the hold did not come"
    # stopped as when the launcher's patience ends (SIGTERM to the app)
    gx "pkill -TERM -f lib/cp_app.py && sleep 3; cat $D/siri_last.txt" > "$t/siri"
    grep -q 'button: hold\|keys: hold\|hold' "$t/siri" && ok "siri_last.txt has it, after CarPlay was closed" || { bad "siri_last.txt"; cat "$t/siri"; }
    gx "cat $D/guidance_last.txt" 
    gx "mount -o remount,rw /navi; rm -rf $A/data/sim $D/config.txt; mv $D/config.e2e $D/config.txt 2>/dev/null; sync; mount -o remount,ro /navi"
fi
n=$(gx 'pgrep -f lib/cp_warm.py | wc -l' | tr -dc 0-9); [ "${n:-9}" -le 1 ] && ok "the killed launchers left no video warmer of CarPlay's behind ($n runs)" || bad "$n video warmers run"
gx "tail -n +$((n0 + 1)) $LL | grep -E 'audio:| keys: '"
echo "RESULT $BAD failed"; [ $BAD = 0 ]
