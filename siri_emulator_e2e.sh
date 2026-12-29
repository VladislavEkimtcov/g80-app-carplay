#!/bin/bash
# Emulator E2E: Siri on the steering wheel's voice button (spec 80 section 12) against the car's real Xorg, UISM,
# AppVR and MICOM manager. siri_e2e_guest.py says what it checks. The iPhone and the microphone are stand-ins.
#
#   G80_INSTANCE=4 ./siri_emulator_e2e.sh        the instance must be running a prepared overlay
#                                                 (g80emu fixup, gl-install, micom-rule, restart) for 2 minutes,
#                                                 without the Apps launcher: from 1.19.0 on its helper always holds the button device.
#                                                 This is about our own lib/cpkeys and the sound; share_emulator_e2e.sh has the launcher's
set -u
here=$(cd "$(dirname "$0")" && pwd)
export G80_PLATFORM="${G80_PLATFORM:-$here/../g80-platform}"
export G80_INSTANCE=${G80_INSTANCE:-1}
[ "$G80_INSTANCE" = 3 ] && { echo "instance 3 belongs to another agent" >&2; exit 2; }
emu="$G80_PLATFORM/emulator/g80emu"
"$emu" status | grep -q '^running' || { echo "instance $G80_INSTANCE is not running" >&2; exit 2; }
[ -z "$("$emu" exec 'pidof g80launcher' 20 2>/dev/null | tr -dc 0-9)" ] || { echo "the Apps launcher runs: it holds the buttons" >&2; exit 2; }
"$here/build.sh" >/dev/null 2>&1 || { echo "build.sh failed" >&2; exit 1; }
t=$(mktemp -d); trap 'rm -rf "$t"' EXIT
mkdir "$t/siri"
L="$here/build/carplay/lib"
cp "$L"/{cp_clock,cp_siri,cp_music,cp_snd,cp_tp,dcard}.py "$L"/{cpsiri,cpkeys,libcpchacha.so} \
   "$here"/{test_rt,test_cp_siri,siri_e2e_guest}.py "$t/siri/"
# the guest has no gzip: one zlib file, unpacked by its Python
(cd "$t" && COPYFILE_DISABLE=1 tar --format ustar -cf siri.tar siri)
python3 -c "import sys, zlib; open(sys.argv[2], 'wb').write(zlib.compress(open(sys.argv[1], 'rb').read(), 9))" "$t/siri.tar" "$t/siri.z"
"$emu" push "$t/siri.z" /tmp/siri.z >/dev/null || { echo "push failed" >&2; exit 1; }
"$emu" exec 'rm -rf /tmp/siri; cd /tmp && python -c "import zlib;open(\"/tmp/siri.tar\",\"wb\").write(zlib.decompress(open(\"/tmp/siri.z\",\"rb\").read()))" && tar xf siri.tar && chmod 755 siri/cpsiri siri/cpkeys && rm siri.tar siri.z && python siri/siri_e2e_guest.py' 150 | tee "$t/out"
grep -q 'RESULT .* 0 failed' "$t/out"
