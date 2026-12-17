#!/bin/bash
# Emulator E2E: the CarPlay -> HUD relay yields to the REAL built-in navigation (docs/43 4.1h).
#
#   G80_INSTANCE=9 apps/carplay/hud_yield_e2e.sh [--boot]
#
# Real AppNavi from the OEM map card (overlay navi_probe, SHIMS 5.11) on the guest's can0, the relay
# (shipped receiver code, guest Python 2.6) fed by the simulated phone's demo drive (x15_live.hud_sim):
#   1  AppNavi running, can0 up; relay lib and the navi_probe scripts pushed
#   2  AppNavi restarted with no route (stand-in MOSTManager, start position = AppNavi's own default)
#   3  relay on: its CarPlay arrows reach the host (AppNavi idle)
#   4  a destination is sent to AppNavi (onSearchRoute, as the iBox does): AppNavi's 09/02 frames,
#      the relay logs the yield, and no CarPlay frame reaches the host while AppNavi guides
#   5  AppNavi restarted without the route (08): the relay resumes, CarPlay arrows reach the host again
# --boot: start the overlay with the OEM map card first. Never instance 3.
set -u
here=$(cd "$(dirname "$0")" && pwd)
G80_PLATFORM="${G80_PLATFORM:-$here/../g80-platform}"
export G80_PLATFORM
emu="$G80_PLATFORM/emulator/g80emu"
export G80_INSTANCE=${G80_INSTANCE:-9}
[ "$G80_INSTANCE" = 3 ] && { echo "instance 3 belongs to another agent" >&2; exit 2; }
WORK="${G80_EMU_DIR:-$HOME/Downloads/NaU/g80_emu}"
if [ "$G80_INSTANCE" -gt 1 ]; then RUN="$WORK/run_$G80_INSTANCE"; else RUN="$WORK/run"; fi
CANLOG="$RUN/can.log"
SD="${G80_NAVI_SD:-$HOME/Downloads/NaU/oem_sd_card_backup_20261120/oem_sd_32gb_20261120.img.gz}"
# AppNavi's built-in default start position (no ConfigMap.dat) and a destination ~1 km north of it
START="42.274686 -83.625311"
DEST="42.283700 -83.625311"
PASS=0; FAIL=0
ok()  { PASS=$((PASS + 1)); printf '  PASS %s\n' "$1"; }
bad() { FAIL=$((FAIL + 1)); printf '  FAIL %s\n' "$1"; [ -n "${2:-}" ] && printf '%s\n' "$2" | sed 's/^/       /'; return 0; }
gx()  { "$emu" exec "$1" "${2:-30}" 2>/dev/null | tr -d '\r'; }
lines() { [ -f "$CANLOG" ] && wc -l < "$CANLOG" | tr -d ' ' || echo 0; }
since() { tail -n +$(( $1 + 1 )) "$CANLOG" | grep ' 115#' | sed 's/.*115#//'; }
range() { sed -n "$(( $1 + 1 )),$2p" "$CANLOG" | grep ' 115#' | sed 's/.*115#//'; }
carplay() { grep -E '^(0D|43|46|70|72|03)'; }      # the demo drive's kinds (AppNavi here sends only 08/09/0A/02)
push() { for try in 1 2 3; do "$emu" push "$1" "$2" >/dev/null 2>&1 && break; gx "rm -f $2" >/dev/null; done
         gx "test -s $2 && echo Y" | grep -q Y; }

if [ "${1:-}" = "--boot" ]; then
    "$emu" status | grep -q '^running' && { echo "instance $G80_INSTANCE is running; stop it or drop --boot" >&2; exit 2; }
    "$emu" run navi_probe --sd "$SD" --gps "--stationary" >/dev/null && "$emu" wait 600 >/dev/null \
        || { echo "boot failed"; exit 1; }
fi
"$emu" status | grep -q '^running' || { echo "instance $G80_INSTANCE not running (use --boot)" >&2; exit 2; }

# 1
p=""; for i in $(seq 1 60); do p=$(gx 'pidof AppNavi' 20); [ -n "$p" ] && break; sleep 10; done
[ -n "$p" ] && ok "AppNavi running (pid $p)" || { bad "AppNavi not running"; echo "RESULT $PASS passed, $FAIL failed"; exit 1; }
gx 'ifconfig can0 2>/dev/null | grep -q RUNNING && echo UP' | grep -q UP && [ -f "$CANLOG" ] && ok "can0 up, host CAN log" \
    || { bad "can0 / host CAN log missing"; exit 1; }
bash "$here/build.sh" >/dev/null 2>&1 || { bad "build.sh failed"; exit 1; }
gx 'rm -rf /tmp/cplib; mkdir -p /tmp/cplib' >/dev/null
pushed=1
for f in "$here"/build/carplay/lib/*.py "$here/build/carplay/data/hud_profile.txt"; do
    push "$f" "/tmp/cplib/$(basename "$f")" || pushed=0
done
for f in fake_most.py setpos.py navi_relaunch.sh setup_route.sh; do push "$G80_PLATFORM/emulator/navi_probe/$f" "/tmp/$f" || pushed=0; done
[ "$pushed" = 1 ] && ok "relay lib + navi_probe scripts pushed" || { bad "push failed"; exit 1; }
cat > "${TMPDIR:-/tmp}/hud_yield_guest.py" <<'EOF'
import os, sys, time
sys.path.insert(0, '/tmp/cplib')
os.environ['X15_HUD'] = '1'
os.environ['X15_HUD_PROFILE'] = '/tmp/cplib/hud_profile.txt'
import iap2auth as A
A.LOGF = open('/tmp/cplib/yield.log', 'w', 0)
import x15_live as XL
r = XL.hud_relay()
if r is None:
    A.log('NO RELAY'); sys.exit(1)
t_end = time.time() + float(sys.argv[1])
XL.hud_sim(r, lambda: time.time() > t_end)
r.stop()
A.log(r.stats())
A.log('GUEST DONE')
EOF
push "${TMPDIR:-/tmp}/hud_yield_guest.py" /tmp/cplib/hud_yield_guest.py || { bad "push guest script"; exit 1; }

# 2
gx 'sh /tmp/navi_relaunch.sh' 60 >/dev/null
out=$(gx "sh /tmp/setup_route.sh $START" 90)
echo "$out" | grep -q 'name owner: .*fake_most' && ok "stand-in MOSTManager owns the bus name" || bad "stand-in MOSTManager" "$out"
p=""; for i in $(seq 1 30); do p=$(gx 'pidof AppNavi' 20); [ -n "$p" ] && break; sleep 5; done
[ -n "$p" ] && ok "AppNavi restarted without a route (pid $p)" || { bad "AppNavi did not restart"; exit 1; }
sleep 40                                                    # map loading

# 3
n_start=$(lines)
gx '(cd /tmp && nohup python /tmp/cplib/hud_yield_guest.py 170 >/tmp/cplib/yield.out 2>&1 &) ; echo started' 20 >/dev/null
sleep 25
n_route=$(lines)
pre=$(range "$n_start" "$n_route")
[ "$(printf '%s\n' "$pre" | carplay | wc -l | tr -d ' ')" -ge 3 ] && ok "relay's CarPlay arrows on the bus while AppNavi is idle" \
    || bad "no CarPlay arrows before the route" "$pre"

# 4
out=$(gx "su meego -c \"DBUS_SESSION_BUS_ADDRESS=\$(cat /tmp/navi_bus) python /tmp/fake_most.py route $DEST Test 1\"" 30)
echo "$out" | grep -q sent && ok "destination sent to AppNavi (onSearchRoute)" || bad "route request" "$out"
sleep 50
n_mid=$(lines)
during=$(range "$n_route" "$n_mid")
first=$(printf '%s\n' "$during" | grep -nE '^(09|0A|02)' | head -1 | cut -d: -f1)
[ -n "$first" ] && ok "AppNavi guides: $(printf '%s\n' "$during" | grep -E '^(09|0A|02)' | sort -u | head -3 | tr '\n' ' ')" \
    || bad "no AppNavi route frames (09/0A/02)" "$during"
log=$(gx 'cat /tmp/cplib/yield.log' 20)
echo "$log" | grep -q 'yield to the built-in navigation' && ok "relay logged: $(echo "$log" | grep -m1 'yield to the built-in' | sed 's/.*hud: //')" \
    || bad "relay did not yield" "$(echo "$log" | grep 'hud:' | tail -8)"
if [ -n "$first" ]; then
    # one frame of grace: the relay sees AppNavi's first frame after it is on the bus
    after=$(printf '%s\n' "$during" | tail -n +$(( first + 2 )) | carplay)
    [ -z "$after" ] && ok "no CarPlay frame on the bus while AppNavi guides ($(printf '%s\n' "$during" | tail -n +$(( first + 1 )) | wc -l | tr -d ' ') AppNavi frames)" \
        || bad "CarPlay frames while AppNavi guides" "$after"
fi
eta=$(sed -n "$(( n_route + 1 )),${n_mid}p" "$CANLOG" | grep ' 506#' | sed 's/.*506#//' | sort -u | head -3 | tr '\n' ' ')
[ -n "$eta" ] && ok "AppNavi 0x506 with the route: $eta" || bad "no 0x506 from AppNavi during the route"

# 5
gx 'P=$(pidof AppNavi); kill $P; sleep 3; pidof AppNavi >/dev/null && kill -9 $(pidof AppNavi); sleep 1;
    rm -f /rw_data/data/AppNavi/UserData/NA/Route/Recent.rp2; su meego -c "nohup /tmp/navi_launch.sh >/tmp/navi_run.out 2>&1 &"; sleep 2; pidof AppNavi' 40 >/dev/null
sleep 60
n_end=$(lines)
post=$(range "$n_mid" "$n_end")
log=$(gx 'cat /tmp/cplib/yield.log' 20)
echo "$log" | grep -q 'relay resumes' && ok "relay resumed after AppNavi went idle" \
    || bad "relay did not resume" "$(echo "$log" | grep 'hud:' | tail -6; printf '%s\n' "$post" | sort | uniq -c | head)"
[ "$(printf '%s\n' "$post" | carplay | wc -l | tr -d ' ')" -ge 2 ] && ok "CarPlay arrows on the bus again" \
    || bad "no CarPlay arrows after the resume" "$post"
for i in $(seq 1 12); do gx 'grep -q "GUEST DONE" /tmp/cplib/yield.log && echo D' 20 | grep -q D && break; sleep 5; done
log=$(gx 'cat /tmp/cplib/yield.log' 20)
echo "$log" | grep -q 'errors 0' && ok "relay ended: $(echo "$log" | grep -m1 'hud frames sent' | sed 's/.*hud frames/hud frames/')" \
    || bad "relay end / errors" "$(echo "$log" | tail -4)"
echo "RESULT $PASS passed, $FAIL failed"
[ "$FAIL" = 0 ]
