#!/bin/bash
# Emulator E2E: CarPlay and Surround share the car's sound (launcher 1.11.0, spec 80 section 11.7). share_e2e_guest.py says
# what it checks. Before it, with this repository's CarPlay on the card and Surround playing:
#   (cd ../g80-platform; G80_E2E_APPS="carplay surround" tests/emulator_e2e.sh --keep E3)
#   (cd ../g80-app-surround; tests/emulator_apps.sh menu)
#   G80_INSTANCE=1 ./share_emulator_e2e.sh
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
gx "$SRC" | grep -q ' 61 ' && ok "Surround plays" || { bad "Surround does not play: $(gx "$SRC")"; exit 1; }
n0=$(gx "wc -l < $LL" | tr -dc 0-9)
"$emu" exec 'python /tmp/share/share_e2e_guest.py' 150 | tr -d '\r' | tee "$t/out"
grep -q 'RESULT .* 0 failed' "$t/out" || BAD=$((BAD + 1))
if ! curl -s -o /dev/null "$W/api/status"; then "$emu" web --port 8080 >/dev/null 2>&1 & w=$!; trap 'rm -rf "$t"; pkill -P $w; kill $w' EXIT; sleep 3; fi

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
for x in on off; do     # the launcher's "SEEK controls app music" (1.18.0, off by default): it starts again for it, and Surround's service with it
    echo "== the wheel's buttons, SEEK controls app music $x, Surround playing"
    part=wheel; [ $x = off ] && part=wheel_off
    gx "python /tmp/keys_e2e_guest.py set $x" 150 | grep -q "PASS the setting is $x" && ok "the setting is $x" || bad "the setting: $(gx "tail -5 $LL")"
    for _ in $(seq 15); do sleep 2; gx "$SRC" | grep -q ' 61 ' && gx 'pgrep aplay' | grep -q . && break
        gx "python -c \"import socket; s = socket.socket(socket.AF_UNIX); s.connect('/tmp/g80surround.sock'); s.sendall('resume\\n')\""; done
    gx "$SRC" | grep -q ' 61 ' || bad "Surround does not play: $(gx "$SRC")"; sleep 2
    "$emu" exec "python /tmp/share/share_e2e_guest.py $part" 150 | tr -d '\r' | tee "$t/$part"
    grep -q 'RESULT .* 0 failed' "$t/$part" || BAD=$((BAD + 1))
done
n=$(gx 'pgrep -f lib/cp_warm.py | wc -l' | tr -dc 0-9); [ "${n:-9}" -le 1 ] && ok "the killed launchers left no video warmer of CarPlay's behind ($n runs)" || bad "$n video warmers run"
gx "tail -n +$((n0 + 1)) $LL | grep -E 'audio:| keys: '"
echo "RESULT $BAD failed"; [ $BAD = 0 ]
