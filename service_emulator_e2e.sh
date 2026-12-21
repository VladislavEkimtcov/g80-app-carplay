#!/bin/bash
# Emulator E2E of the CarPlay service's 1.3.0 guards (spec 80 sections 10.2, 10.3) on the guest's own
# Python 2.6, the real launcher, the real sudoers route and the MICOM simulator.
#
#   G80_INSTANCE=1 ./service_emulator_e2e.sh
#
# Needs a running instance with the Apps launcher installed and this CarPlay (1.3.0+) on the card in /navi
# (for example g80-platform `tests/emulator_e2e.sh --keep E3`, which packages this repo). Never instance 3.
#   1  the service runs with the defaults (CARPLAY_ON_PLUG=1, WARM_AT_BOOT=1) and asked MICOM: car on
#   2  the boot prime ran through the sudoers route: RAM stage made and compiled, status done, the port
#      part ran (no chip in QEMU: "not read"), nothing left in /tmp/AppUpgrade
#   3  the boot warm-up started
#   4  battery guard: MICOM says ACC/IGN off -> "car off", the warm decoder released, no gst-launch left;
#      ACC on again -> warm-up again
#   5  a USB stick on the console port: a new prime (service restarted, stage removed) runs --no-port
set -u
here=$(cd "$(dirname "$0")" && pwd)
G80_PLATFORM="${G80_PLATFORM:-$here/../g80-platform}"
emu="$G80_PLATFORM/emulator/g80emu"
export G80_INSTANCE=${G80_INSTANCE:-1}
[ "$G80_INSTANCE" = 3 ] && { echo "instance 3 belongs to another agent" >&2; exit 2; }
if [ "$G80_INSTANCE" -gt 1 ]; then MICOM_PORT=$((4560 + (G80_INSTANCE - 1) * 100)); else MICOM_PORT=4560; fi
CTL=${G80_MICOM_CTL_PORT:-$((MICOM_PORT + 1))}
EV=${EV:-$here/build/service_e2e/$(date +%Y%m%d_%H%M%S)}
mkdir -p "$EV"
PASS=0; FAIL=0
ok()  { PASS=$((PASS + 1)); printf '  PASS %s\n' "$1"; }
bad() { FAIL=$((FAIL + 1)); printf '  FAIL %s\n' "$1"; [ -n "${2:-}" ] && printf '%s\n' "$2" | sed 's/^/       /'; return 0; }
gx()  { "$emu" exec "$1" "${2:-30}" 2>/dev/null | tr -d '\r'; }
SLOG=/navi/Documents/carplay/service.log
# only this boot's lines: service.log lives on the card and keeps earlier boots' lines (a reused card made
# the waits below match an old "boot prime ended" and check a prime that was still running)
BOOT_AT=$(gx 'u=$(cut -d. -f1 /proc/uptime); date -d "@$(( $(date +%s) - u - 2 ))" "+%Y-%m-%d %H:%M:%S"')
slog() { gx "awk -v b='$BOOT_AT' 'substr(\$0, 1, 19) >= b' $SLOG 2>/dev/null"; }
micom_reply() { printf 'reply 0202 %s\n' "$1" | nc -w 2 127.0.0.1 "$CTL" >/dev/null 2>&1; }
wait_log() {   # wait_log <text> <secs>
    local end=$((SECONDS + $2))
    while [ $SECONDS -lt $end ]; do slog | grep -q -- "$1" && return 0; sleep 3; done
    return 1
}

"$emu" status | grep -q '^running' || { echo "instance $G80_INSTANCE not running" >&2; exit 2; }
micom_reply '00 22 03'                    # the simulator's default: ACC | ALT, IGN off (car on)

# 1
wait_log 'service start' 240 || bad "no service start in $SLOG (launcher installed? card in /navi?)"
L=$(slog); printf '%s\n' "$L" > "$EV/service_1.log"
echo "$L" | grep -q 'service start 1: CARPLAY_ON_PLUG=1 WARM_AT_BOOT=1' && ok "service runs with the defaults on" \
    || bad "defaults not on" "$(echo "$L" | head -5)"
wait_log 'power: ' 60
L=$(slog)
if echo "$L" | grep -q 'power: car on (MICOM)'; then ok "asked MICOM over D-Bus: car on"
else bad "MICOM power state not read" "$(echo "$L" | grep 'power' | head -3)"; fi

# 2
wait_log 'boot prime ended' 90 || bad "no boot prime"
L=$(slog)
pl=$(echo "$L" | grep 'boot prime ended' | tail -1)
echo "$pl" | grep -q 'state=done' && ok "boot prime done: ${pl#*: }" || bad "prime not done" "$pl"
echo "$pl" | grep -q 'port=' && ok "the port part ran" || bad "no port part" "$pl"
st=$(gx 'cat /tmp/g80carplay/stage/prime.txt; ls /tmp/g80carplay/stage/lib | grep -c "\.pyc$"; ls -ld /tmp/g80carplay/stage | (read m n o rest; echo "owner=$o"); ls /tmp/AppUpgrade 2>&1 | head -1')
printf '%s\n' "$st" > "$EV/prime.txt"
n_pyc=$(echo "$st" | grep -E '^[0-9]+$' | tail -1)
[ "${n_pyc:-0}" -ge 10 ] && ok "RAM stage compiled by the unit's Python ($n_pyc .pyc)" || bad "stage not compiled" "$st"
echo "$st" | grep -q 'No such file' && ok "/tmp/AppUpgrade freed after the prime" || bad "/tmp/AppUpgrade left behind" "$st"
echo "$st" | grep -q '^owner=root' && ok "stage owned by root" || bad "stage owner" "$st"

# 3
wait_log 'boot warm started' 60 && ok "boot warm-up started" || bad "no boot warm-up" "$(slog | tail -8)"
sleep 8
gx 'pidof gst-launch-0.10 gst-launch >/dev/null && echo GST' | grep -q GST && ok "the parked decoder runs" \
    || bad "no parked decoder" "$(slog | grep 'boot warm' | tail -4)"

# 4
micom_reply '00 20 00'                    # ACC, ALT, IGN off: the unit runs on the battery
wait_log 'power: car off (MICOM)' 40 && ok "car off seen (MICOM)" || bad "car off not seen" "$(slog | tail -6)"
wait_log 'boot warm stopped (disabled)' 20 && ok "car off: the warm decoder released" || bad "warm not released" "$(slog | tail -6)"
gx 'for i in 1 2 3 4 5 6 7 8 9 10 11 12; do pidof gst-launch-0.10 gst-launch >/dev/null || { echo NONE; exit; }; sleep 0.5; done; echo GST' \
    | grep -q NONE && ok "car off: no decoder left" \
    || bad "a decoder still runs with the car off"
n0=$(slog | grep -c 'boot warm started')
sleep 15
[ "$(slog | grep -c 'boot warm started')" = "$n0" ] && ok "car off: no warm-up for 15 s" || bad "warmed with the car off"
micom_reply '00 22 03'
wait_log 'power: car on (MICOM)' 40
sleep 10
[ "$(slog | grep -c 'boot warm started')" -gt "$n0" ] && ok "car on again: warm-up again" || bad "no warm-up after car on" "$(slog | tail -6)"

# 5
STICK=$EV/stick.img
mkdir -p "$EV/stick/Music"; echo x > "$EV/stick/Music/readme.txt"
G80_FAT_LABEL=MUSIC "$emu" fatimg "$EV/stick" "$STICK" 64 >/dev/null 2>&1
"$emu" usb plug "$STICK" >/dev/null 2>&1
sleep 8
gx 'for d in /sys/bus/usb/devices/1-1:*; do cat $d/bInterfaceClass; done 2>/dev/null' | grep -q '^08' \
    && ok "a USB stick on the console port 1-1" || bad "the stick is not on 1-1"
n0=$(slog | grep -c 'boot prime ended')
gx 'rm -rf /tmp/g80carplay/stage; pkill -f cp_service.py; echo done' >/dev/null
end=$((SECONDS + 120))
while [ $SECONDS -lt $end ] && [ "$(slog | grep -c 'boot prime ended')" = "$n0" ]; do sleep 4; done
L=$(slog)
echo "$L" | grep -q 'USB storage device is on the console port' && ok "stick seen: the port is left to the car" \
    || bad "stick not seen" "$(echo "$L" | tail -6)"
echo "$L" | grep 'boot prime ended' | tail -1 | grep -q 'port=cancelled' && ok "prime ran with --no-port" \
    || bad "prime not --no-port" "$(echo "$L" | grep 'boot prime ended' | tail -1)"
gx 'grep -c front_usb /proc/mounts' | grep -q '^[1-9]' && ok "the car mounted the stick (front_usb)" \
    || bad "the stick is not mounted by the car" "$(gx 'cat /proc/mounts | grep -i usb')"
"$emu" usb unplug >/dev/null 2>&1
printf '%s\n' "$(slog)" > "$EV/service_end.log"

echo "evidence: $EV"
echo "RESULT $PASS passed, $FAIL failed"
[ "$FAIL" = 0 ]
