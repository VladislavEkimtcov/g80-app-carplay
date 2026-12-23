#!/bin/bash
# Emulator E2E: directions over the car's own source, MUTE and SEEK on the wheel, a call and the music relay (spec 80
# sections 11, 12) against the car's real Xorg, UISM and MICOM manager. audio_e2e_guest.py says what it checks. The
# iPhone and the microphone are stand-ins.
#
#   G80_INSTANCE=4 ./audio_emulator_e2e.sh        the instance must be running a prepared overlay
#                                                 (g80emu fixup, gl-install, micom-rule, restart) for 2 minutes
set -u
here=$(cd "$(dirname "$0")" && pwd)
export G80_PLATFORM="${G80_PLATFORM:-$here/../g80-platform}"
export G80_INSTANCE=${G80_INSTANCE:-1}
[ "$G80_INSTANCE" = 3 ] && { echo "instance 3 belongs to another agent" >&2; exit 2; }
emu="$G80_PLATFORM/emulator/g80emu"
"$emu" status | grep -q '^running' || { echo "instance $G80_INSTANCE is not running" >&2; exit 2; }
"$here/build.sh" >/dev/null 2>&1 || { echo "build.sh failed" >&2; exit 1; }
t=$(mktemp -d); trap 'rm -rf "$t"' EXIT
mkdir "$t/siri"
L="$here/build/carplay/lib"
cp "$L"/{cp_clock,cp_siri,cp_music,cp_snd,cp_tp,dcard}.py "$L"/{cpaudio,cpsiri,cpkeys,libcpchacha.so} \
   "$here"/{test_rt,test_cp_siri,siri_e2e_guest,audio_e2e_guest}.py "$t/siri/"
# the guest has no gzip: one zlib file, unpacked by its Python
(cd "$t" && COPYFILE_DISABLE=1 tar --format ustar -cf siri.tar siri)
python3 -c "import sys, zlib; open(sys.argv[2], 'wb').write(zlib.compress(open(sys.argv[1], 'rb').read(), 9))" "$t/siri.tar" "$t/siri.z"
"$emu" push "$t/siri.z" /tmp/siri.z >/dev/null || { echo "push failed" >&2; exit 1; }
"$emu" exec 'rm -rf /tmp/siri; cd /tmp && python -c "import zlib;open(\"/tmp/siri.tar\",\"wb\").write(zlib.decompress(open(\"/tmp/siri.z\",\"rb\").read()))" && tar xf siri.tar && chmod 755 siri/cpaudio siri/cpsiri siri/cpkeys && rm siri.tar siri.z && python siri/audio_e2e_guest.py' 150 | tee "$t/out"
grep -q 'RESULT .* 0 failed' "$t/out"
