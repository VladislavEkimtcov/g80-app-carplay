#!/bin/bash
# Emulator E2E of the CarPlay -> HUD relay (docs/43): the shipped receiver code on the guest's own
# Python 2.6, writing the emulator's can0 (docs/41 section 9 shim), checked on the host.
#
#   G80_INSTANCE=9 apps/carplay/hud_emulator_e2e.sh [--boot <overlay> | --navi]
#
# Needs a running instance whose overlay has `g80emu can-install` (and is rebooted since), or --boot:
# creates/boots <overlay> on the instance, installs the CAN shim, reboots. --navi boots overlay navi_probe
# (CAN shim installed) with the OEM map card and a standing GPS, as Excursion 23's E2E: the real UISM, AppNavi
# and micom manager run, so the street text goes the car's way (D-Bus -> micom manager -> MICOM, SHIMS M10).
# Never instance 3.
#   1  can0 is up in the guest
#   2  build apps/carplay (build.sh) and push lib/ + data/hud_profile.txt to /tmp/cplib
#   3  x15_live.hud_relay() + hud_sim(): the demo drive through the iAP2 wire encoding and x6's parser
#      -> real can0 -> host can.log: 7 guidance frames (kinds 0D/46/70/03, docs/43 4.1g) then the
#      idle frame (08)
#      + 0x123 (approach bar, b7 = 100 - progress) and 0x506 (the trip, Excursion 23 layout), both put
#      back at the end; the next street (CAN-TP F0) in the MICOM log via cp_tp.py as meego, then cleared
#   4  another sender (cansend_g80, standing in for AppNavi) overwrites our arrow: the relay re-sends
#      it, and the clear restores the other sender's last frame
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
MICOMLOG="$RUN/micom.log"
SD="${G80_NAVI_SD:-$HOME/Downloads/NaU/oem_sd_card_backup_20261120/oem_sd_32gb_20261120.img.gz}"
PASS=0; FAIL=0
ok()  { PASS=$((PASS + 1)); printf '  PASS %s\n' "$1"; }
bad() { FAIL=$((FAIL + 1)); printf '  FAIL %s\n' "$1"; [ -n "${2:-}" ] && printf '%s\n' "$2" | sed 's/^/       /'; return 0; }
gx()  { "$emu" exec "$1" "${2:-30}" 2>/dev/null | tr -d '\r'; }
lines() { [ -f "$CANLOG" ] && wc -l < "$CANLOG" | tr -d ' ' || echo 0; }
since() { tail -n +$(( $1 + 1 )) "$CANLOG" | grep " ${2:-115}#" | sed "s/.*${2:-115}#//" | awk '{print $1}'; }

if [ "${1:-}" = "--boot" ]; then
    ovl="${2:?overlay name}"
    "$emu" status | grep -q '^running' && { echo "instance $G80_INSTANCE is running; stop it or drop --boot" >&2; exit 2; }
    "$emu" list | grep -q "^$ovl " || "$emu" new "$ovl" >/dev/null
    "$emu" run "$ovl" >/dev/null && "$emu" wait 500 >/dev/null || { echo "boot failed"; exit 1; }
    "$emu" can-install >/dev/null 2>&1; gx sync 20 >/dev/null; "$emu" stop >/dev/null
    "$emu" run "$ovl" >/dev/null && "$emu" wait 500 >/dev/null || { echo "reboot failed"; exit 1; }
fi
if [ "${1:-}" = "--navi" ]; then
    "$emu" status | grep -q '^running' && { echo "instance $G80_INSTANCE is running; stop it or drop --navi" >&2; exit 2; }
    "$emu" run navi_probe --sd "$SD" --gps "--stationary" >/dev/null && "$emu" wait 600 >/dev/null || { echo "boot failed"; exit 1; }
    for _i in $(seq 1 60); do [ -n "$(gx 'pidof AppNavi' 20)" ] && break; sleep 10; done
    sleep 30
fi
"$emu" status | grep -q '^running' || { echo "instance $G80_INSTANCE not running (use --boot <overlay>)" >&2; exit 2; }

# 1
gx 'ifconfig can0 2>/dev/null | grep -q RUNNING && echo UP' | grep -q UP && ok "can0 up in the guest" \
    || { bad "can0 missing (g80emu can-install, then reboot)"; echo "RESULT $PASS passed, $FAIL failed"; exit 1; }
[ -f "$CANLOG" ] || { bad "host CAN log $CANLOG missing (CAN simulator not running?)"; exit 1; }

# 2
bash "$here/build.sh" >/dev/null 2>&1 && ok "build.sh" || { bad "build.sh failed"; exit 1; }
gx 'rm -rf /tmp/cplib; mkdir -p /tmp/cplib' >/dev/null
pushed=1
for f in "$here"/build/carplay/lib/*.py "$here/build/carplay/data/hud_profile.txt"; do
    for try in 1 2 3; do "$emu" push "$f" "/tmp/cplib/$(basename "$f")" >/dev/null 2>&1 && break
                         gx "rm -f /tmp/cplib/$(basename "$f")*" >/dev/null; done
    gx "test -s /tmp/cplib/$(basename "$f") && echo Y" | grep -q Y || pushed=0
done
[ "$pushed" = 1 ] && ok "receiver lib pushed to /tmp/cplib" || { bad "push failed"; exit 1; }
cat > "${TMPDIR:-/tmp}/hud_guest_e2e.py" <<'EOF'
import os, sys, time
sys.path.insert(0, '/tmp/cplib')
os.environ['X15_HUD'] = '1'
os.environ['X15_HUD_PROFILE'] = '/tmp/cplib/hud_profile.txt'
import iap2auth as A
A.LOGF = open('/tmp/cplib/x8_receiver.txt', 'w')
import x15_live as XL
r = XL.hud_relay()
if r is None:
    print('NO RELAY'); sys.exit(1)
t_end = time.time() + float(sys.argv[1])
XL.hud_sim(r, lambda: time.time() > t_end)
r.stop()
A.log(r.stats())
A.LOGF.close()
print(open('/tmp/cplib/x8_receiver.txt').read())
EOF
"$emu" push "${TMPDIR:-/tmp}/hud_guest_e2e.py" /tmp/cplib/hud_guest_e2e.py >/dev/null 2>&1

# 3
n0=$(lines); m0=$([ -f "$MICOMLOG" ] && wc -l < "$MICOMLOG" | tr -d ' ' || echo 0)
out=$(gx 'cd /tmp && python /tmp/cplib/hud_guest_e2e.py 14 2>&1' 60)
sleep 2
got=$(since "$n0")
got123=$(since "$n0" 123); got506=$(since "$n0" 506)
arrows=$(printf '%s\n' "$got" | grep -vc '^08')
echo "$out" | grep -q 'hud: relay on (can0)' && ok "x15_live.hud_relay on with X15_HUD=1 (guest Python 2.6, ctypes CAN)" \
    || bad "relay did not start" "$out"
echo "$out" | grep -q 'errors 0' && ok "no send errors" || bad "send errors" "$(echo "$out" | tail -3)"
[ "$arrows" -ge 7 ] && ok "host saw $arrows guidance frames (kind not 08)" || bad "host saw $arrows guidance frames" "$got"
printf '%s\n' "$got" | grep -q '^0D00000C01F43040$' && ok "500 ft right = the car's own frame 0D00000C01F43040" \
    || bad "500 ft frame missing" "$got"
[ "$(printf '%s\n' "$got" | tail -1)" = "08000000000A00F0" ] && ok "ends with AppNavi's measured idle frame" \
    || bad "last frame not the idle frame" "$got"
printf '%s\n' "$got123" | grep -q '^000000C0FFFF0F21$' && ok "0x123 at 500 ft = b7 33 (000000C0FFFF0F21, car 30-33)" \
    || bad "0x123 500 ft frame missing" "$got123"
# 0x123 goes out on change only, after its 0x115: what stands when the next 0x115 comes is the far turn's bar
far=$(tail -n +$(( n0 + 1 )) "$CANLOG" | grep -oE ' (115|123)#[0-9A-F]{16}' | awk '/123#/{b=substr($1,19)} /115#/{if(f)print b0; f=/115#4[36]/} {b0=b}' | sort -u | tr '\n' ' ')
[ "$far" = "FF " ] && ok "0x123 FF (no bar) with every far turn 43/46, as AppNavi (docs/43 4.1n)" || bad "0x123 with a far turn: '$far'" "$got123"
printf '%s\n' "$got123" | grep -q 'FF$' && ok "0x123 FF on the destination approach" || bad "no 0x123 FF" "$got123"
[ "$(printf '%s\n' "$got123" | tail -1)" = "000000C0FFFF0F64" ] && ok "0x123 put back to 64 at the end" \
    || bad "0x123 not put back" "$got123"
printf '%s\n' "$got506" | grep -q '^24000D0000050A00$' && ok "0x506 trip 5.4 mi, 0:13 = 24000D0000050A00" \
    || bad "0x506 trip frame missing" "$got506"
printf '%s\n' "$got506" | tail -1 | grep -q '^FFFFFF' && ok "0x506 put back to a no-route frame ($(printf '%s\n' "$got506" | tail -1))" \
    || bad "0x506 not put back" "$got506"
ids=$(tail -n +$(( n0 + 1 )) "$CANLOG" | grep -o ' [0-9A-F]\{3\}#' | sort -u | tr -d ' #' | tr '\n' ' ')
echo "$ids" | grep -qv '1E5' && ok "relay ids: $ids(no 0x1E5: the speed limit stays AppNavi's)" || bad "0x1E5 written" "$ids"
ml=$([ -f "$MICOMLOG" ] && sed -n "$((m0 + 1)),\$p" "$MICOMLOG")
echo "$out" | grep -q 'street helper started (su meego)' && ok "street helper started as meego (su)" \
    || bad "street helper not started as meego" "$(echo "$out" | grep 'street' | head -8)"
printf '%s\n' "$ml" | grep -q 'opcode=0xF0 text="Main St"' \
    && ok "MICOM got the street: $(printf '%s\n' "$ml" | grep -m1 'text="Main St"' | sed 's/^ *//' | cut -c1-100)" \
    || bad "street not in the MICOM log" "$(printf '%s\n' "$ml" | grep -i 'CAN-TP' | tail -6; echo "$out" | grep street | head -8)"
printf '%s\n' "$ml" | grep -q 'opcode=0xF0 text="Pine Rd"' && ok "no road name: the street from the description (Make a U-turn onto Pine Rd)" \
    || bad "description fallback not in the MICOM log" "$(printf '%s\n' "$ml" | grep 'tp=0x49B' | tail -8)"
printf '%s\n' "$ml" | grep 'tp=0x49B' | tail -1 | grep -q 'text=(clear)' && ok "the street was cleared last (049B03F00000)" \
    || bad "street not cleared last" "$(printf '%s\n' "$ml" | grep 'tp=0x49B' | tail -4)"
echo "$out" | grep -q 'hud: street ok 049B' && ok "D-Bus calls answered ($(echo "$out" | grep -c 'hud: street ok') ok)" \
    || bad "no D-Bus answer" "$(echo "$out" | grep street | tail -6)"

# 4
n0=$(lines)
cat > "${TMPDIR:-/tmp}/hud_guest_other.sh" <<'EOF'
cd /tmp && (python /tmp/cplib/hud_guest_e2e.py 7 > /tmp/cplib/other.log 2>&1 &)
sleep 2.6; cansend_g80 send 115#08000005000A00F0 >/dev/null; sleep 6; cat /tmp/cplib/other.log
EOF
"$emu" push "${TMPDIR:-/tmp}/hud_guest_other.sh" /tmp/cplib/other.sh >/dev/null 2>&1
out=$(gx 'sh /tmp/cplib/other.sh' 60)
sleep 1
got=$(since "$n0")
echo "$out" | grep -q 'other sender 115 08000005000A00F0' && ok "relay received the other sender's 0x115 (CAN loopback)" \
    || bad "other sender not seen" "$out"
after=$(printf '%s\n' "$got" | awk '/^08000005000A00F0$/{f=1; next} f && !/^08/{print; exit}')
[ -n "$after" ] && ok "our arrow re-sent after the overwrite ($after)" || bad "arrow not re-sent" "$got"
[ "$(printf '%s\n' "$got" | tail -1)" = "08000005000A00F0" ] && ok "clear restored the other sender's last frame" \
    || bad "clear did not restore" "$got"

echo "RESULT $PASS passed, $FAIL failed"
[ "$FAIL" = 0 ]
