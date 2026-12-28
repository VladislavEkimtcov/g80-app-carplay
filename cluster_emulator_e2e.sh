#!/bin/bash
# Emulator E2E: the Jukebox source on the instrument cluster (spec 80 section 11.8). cluster_e2e_guest.py says what it checks.
# The unit runs (instance 1), can0 is up, and nothing of ours plays.      G80_INSTANCE=1 ./cluster_emulator_e2e.sh
set -u
here=$(cd "$(dirname "$0")" && pwd)
export G80_PLATFORM="${G80_PLATFORM:-$here/../g80-platform}" G80_INSTANCE=${G80_INSTANCE:-1}
emu="$G80_PLATFORM/emulator/g80emu"; W=http://127.0.0.1:$((8079 + G80_INSTANCE))
"$emu" status | grep -q '^running' || { echo "instance $G80_INSTANCE is not running" >&2; exit 2; }
gx() { "$emu" exec "$1" "${2:-30}" 2>/dev/null | tr -d '\r'; }
SRC="grep -a 'MW to Micom(6) *: *01 10 00 02' /log_data/log/log.log | tail -1"
t=$(mktemp -d); trap 'rm -rf "$t"' EXIT
gx 'ifconfig can0 2>/dev/null | grep -q RUNNING && echo UP' | grep -q UP || { echo "no can0 (g80emu can-install, then a restart)" >&2; exit 2; }
gx "$SRC" | grep -q ' 61 ' && { echo "an app of ours plays: stop it first" >&2; exit 2; }
if ! gx "$SRC" | grep -qE ' 02 (10|11|12|b0|B0) '; then
    for k in ccp_home ccp_radio; do                              # HOME: the pop-up about the map card takes the keys
        curl -s -XPOST "$W/api/key" -d "{\"id\":\"$k\",\"action\":\"tap\"}" >/dev/null || echo "no web panel (g80emu web): $k not pressed"; sleep 3
    done
fi
mkdir "$t/cluster"
cp "$here"/{cp_can,cp_music,cp_snd,cp_tp,cluster_e2e_guest}.py "$here/lib/cp_clock.py" "$t/cluster/"
(cd "$t" && COPYFILE_DISABLE=1 tar --format ustar -cf cluster.tar cluster)
"$emu" push "$t/cluster.tar" /tmp/cluster.tar >/dev/null || { echo "push failed" >&2; exit 1; }
gx 'rm -rf /tmp/cluster; cd /tmp && tar xf cluster.tar && rm cluster.tar && chmod -R a+rX cluster'
n=$(gx 'wc -l < /log_data/log/log.log' | tr -dc 0-9)
"$emu" exec 'python -B /tmp/cluster/cluster_e2e_guest.py' 90 | tr -d '\r' | tee "$t/out"
BAD=0; grep -q 'RESULT 0 failed' "$t/out" || BAD=1
c=$(gx "tail -n +$((n + 1)) /log_data/log/log.log | grep -a 'MW to Micom' | grep -acE '04 [Ee]2 '")
[ "${c:-0}" -ge 4 ] && echo "  PASS MICOM got the line: $c times" || { echo "  FAIL MICOM got the line ${c:-0} times"; BAD=1; }
gx 'rm -rf /tmp/cluster'
echo "RESULT $BAD"; exit $BAD
