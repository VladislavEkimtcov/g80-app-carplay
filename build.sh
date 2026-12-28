#!/usr/bin/env bash
# build.sh — CarPlay cartridge app (specs/80_carplay.md section 7).
#   ./build.sh                     target: build/carplay/ = the g80apps/carplay/ folder of the card
#   G80_CARPLAY_SIM=1 ./build.sh   the same plus data/sim and SIMULATE=1 (emulator only: no phone, the
#                                  receiver replays a capture from G80X8_REPORT). Never take it to the car.
# The CarPlay receiver chain is vendored in lib/ (and g80guide from G80_PLATFORM); cpchacha/cpstream are
# linked here (ld.lld against the g80-platform sysroot) and also shipped as objects (*.obj) for the unit's
# gcc if the Mac link does not run there.
set -euo pipefail
D="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
G80_PLATFORM="${G80_PLATFORM:-$D/../g80-platform}"
case "${1:-target}" in
    target) ;;
    *) echo "usage: build.sh [target]" >&2; exit 2 ;;
esac
if [ "${G80_SYSROOT:-}" != "rootfs" ] && [ ! -d "$G80_PLATFORM/tools/sysroot/build/sysroot/usr/include" ]; then
    "$G80_PLATFORM/build.sh"
fi
# shellcheck source=../g80-platform/tools/toolchain.sh
source "$G80_PLATFORM/tools/toolchain.sh"
OUT="$D/build/carplay"
LIB="$D/lib"
GUIDE="$G80_PLATFORM/sdk/python/g80guide"
LABEL=stream110_C1_10

if [ "${G80_CARPLAY_SIM:-0}" = 1 ]; then
    if [ -z "${G80X8_REPORT:-}" ]; then
        echo "G80_CARPLAY_SIM=1 requires G80X8_REPORT (path to a phone capture directory)" >&2
        exit 1
    fi
    REP="$G80X8_REPORT"
    [ -f "$REP/keys.txt" ] && [ -f "$REP/streams/screen_$LABEL.bin" ] || { echo "missing the phone capture $REP" >&2; exit 1; }
fi
rm -rf "$OUT"
mkdir -p "$OUT/bin" "$OUT/lib" "$OUT/data" "$OUT/obj"

cp "$D/app.json" "$OUT/app.json"
cp "$D/carplay.sh" "$OUT/bin/carplay"
cp "$D/cp_root.sh" "$OUT/bin/cp_root.sh"
cp "$D/carplay_service.sh" "$OUT/bin/carplay-service"      # app.json "service" (launcher 1.6.0, spec 30 section 10)
chmod 755 "$OUT/bin/carplay" "$OUT/bin/cp_root.sh" "$OUT/bin/carplay-service"
bash -n "$OUT/bin/cp_root.sh"; sh -n "$OUT/bin/carplay"; sh -n "$OUT/bin/carplay-service"

# python: app + vendored receiver chain + g80guide from G80_PLATFORM
cp "$D"/cp_proto.py "$D"/cp_app.py "$D"/cp_engine.py "$D"/cp_view.py "$D"/cp_hud.py "$D"/cp_can.py "$D"/cp_tp.py "$D"/cp_snd.py "$D"/cp_music.py "$D"/cp_siri.py "$D"/cp_share.py "$D"/cp_tile.py "$D"/cp_service.py "$D"/cp_warm.py "$D"/cp_prime.py "$OUT/lib/"
cp "$G80_PLATFORM/tools/qm_patch.py" "$OUT/lib/"            # cp_tile.py: one text of the car's own label file
cp "$GUIDE/x15_common.py" "$GUIDE/x15_guide.py" "$OUT/lib/"
cp "$LIB/x15_live.py" "$LIB/x15_view.py" "$LIB/x14_live.py" \
   "$LIB/x8_receiver.py" "$LIB/cp_crypto.py" "$LIB/bplist.py" \
   "$LIB/x8_offline.py" "$LIB/x6_carplay.py" \
   "$LIB/osd.py" "$LIB/iap2auth.py" \
   "$LIB/g80usb.py" "$LIB/mdns.py" "$LIB/roleswitch.py" "$LIB/ucs.py" \
   "$LIB/dcard.py" "$LIB/xraise.py" "$LIB/cp_clock.py" "$OUT/lib/"
python3 "$GUIDE/py26_lint.py" "$D"/cp_proto.py "$D"/cp_app.py "$D"/cp_engine.py "$D"/cp_view.py "$D"/cp_hud.py "$D"/cp_can.py "$D"/cp_tp.py "$D"/cp_snd.py "$D"/cp_music.py "$D"/cp_siri.py "$D"/cp_share.py "$D"/cp_tile.py "$D"/cp_service.py "$D"/cp_warm.py "$D"/cp_prime.py | tail -1 \
    | grep -q 'py26_lint PASS' || { echo "py26_lint failed on carplay" >&2; exit 1; }
(cd "$OUT/lib" && python3 x8_receiver.py selftest) | tail -1 | grep -q 'x8_receiver SELFTEST PASS' \
    || { echo "x8 selftest failed" >&2; exit 1; }

# native: decrypt library + screen-stream data plane (docs/13 section 18.3, 20.5)
clang -target i686-linux-gnu -march=i686 -O2 -fPIC -ffreestanding -fno-stack-protector -Wall -Werror \
      -c -o "$OUT/obj/cpchacha.o" "$LIB/cpchacha.c"
clang --target=i686-linux-gnu --sysroot="$G80_R" -march=i686 -O2 -fPIC -fno-stack-protector -Wall -Wextra -Werror \
      -Wa,-mrelax-relocations=no -c -o "$OUT/obj/cpstream.o" "$LIB/cpstream.c"
clang --target=i686-linux-gnu --sysroot="$G80_R" -march=i686 -O2 -fPIC -fno-stack-protector -Wall -Wextra -Werror \
      -Wa,-mrelax-relocations=no -c -o "$OUT/obj/cpaudio.o" "$LIB/cpaudio.c"
# cpsiri with its echo canceller: SpeexDSP's files (third_party/speexdsp) and ours in one object, SSE2 (every Atom)
# because x87 arithmetic is several times slower
SPX="$D/third_party/speexdsp"
DSPO=()
for f in "$LIB/cpsiri.c" "$LIB/cpdsp.c" "$SPX/mdf.c" "$SPX/preprocess.c" "$SPX/fftwrap.c" "$SPX/smallft.c" "$SPX/filterbank.c"; do
    case "$f" in "$SPX"/*) warn=-w ;; *) warn="-Wall -Wextra -Werror" ;; esac
    o="$OUT/obj/dsp_$(basename "$f" .c).o"
    # shellcheck disable=SC2086
    clang --target=i686-linux-gnu --sysroot="$G80_R" -march=i686 -msse2 -mfpmath=sse -O2 -fPIC -fno-stack-protector $warn \
          -DHAVE_CONFIG_H -I"$SPX" -I"$LIB" -Wa,-mrelax-relocations=no -c -o "$o" "$f"
    DSPO+=("$o")
done
"$G80_LLD" -m elf_i386 -r -o "$OUT/obj/cpsiri.o" "${DSPO[@]}"
clang --target=i686-linux-gnu --sysroot="$G80_R" -march=i686 -O2 -fPIC -fno-stack-protector -Wall -Wextra -Werror \
      -Wa,-mrelax-relocations=no -c -o "$OUT/obj/cpkeys.o" "$LIB/cpkeys.c"
"$G80_LLD" -m elf_i386 -shared --build-id=sha1 -z noexecstack -soname libcpchacha.so \
      -o "$OUT/lib/libcpchacha.so" "$OUT/obj/cpchacha.o"
"$G80_LLVM/llvm-readelf" --dyn-syms "$OUT/lib/libcpchacha.so" | grep -q ' cp_version$' \
    || { echo "libcpchacha.so does not export cp_version" >&2; exit 1; }
xlink "$OUT/lib/cpstream" "$OUT/obj/cpstream.o" "$OUT/obj/cpchacha.o" -- pthread
xlink "$OUT/lib/cpaudio" "$OUT/obj/cpaudio.o" "$OUT/obj/cpchacha.o" -- pthread rt
xlink "$OUT/lib/cpsiri" "$OUT/obj/cpsiri.o" "$OUT/obj/cpchacha.o" -- pthread rt m
xlink "$OUT/lib/cpkeys" "$OUT/obj/cpkeys.o" -- rt
cp "$OUT/obj/cpsiri.o" "$OUT/lib/cpsiri.obj"
cp "$OUT/obj/cpkeys.o" "$OUT/lib/cpkeys.obj"
cp "$OUT/obj/cpchacha.o" "$OUT/lib/cpchacha.obj"
cp "$OUT/obj/cpaudio.o" "$OUT/lib/cpaudio.obj"
cp "$OUT/obj/cpstream.o" "$OUT/lib/cpstream.obj"
rm -rf "$OUT/obj" "$OUT/lib/__pycache__"
cp "$SPX/COPYING" "$OUT/lib/speexdsp-COPYING.txt"

# data: decoder pre-warm clip, setup codes, defaults (SPLIT_PLAN.md B3/B4: nothing of the owner's iPhone
# or pairing ships: the clip is made from nothing, and each car makes its own identity and device id
# at its first CarPlay start, x8_receiver.Store)
python3 "$LIB/make_prewarm.py" synth "$OUT/data/prewarm.h264" | tail -1 | grep -q '^prewarm OK' \
    || { echo "prewarm clip failed its checks" >&2; exit 1; }
mkdir -p "$OUT/data/state_seed"
printf '# one setup code per line, tried in order; a code that worked is kept\n3939\n' > "$OUT/data/state_seed/setup_codes.txt"
cp "$D/config.txt" "$OUT/data/config.txt"
cp "$D/hud_profile.txt" "$OUT/data/hud_profile.txt"
python3 "$D/make_icon.py" "$OUT/data/icon.png"
mkdir -p "$OUT/data/tile"
python3 "$D/make_icon.py" tile "$OUT/data/tile"

if [ "${G80_CARPLAY_SIM:-0}" = 1 ]; then
    mkdir -p "$OUT/data/sim"
    cp "$REP/streams/screen_$LABEL.bin" "$OUT/data/sim/stream.bin"
    awk '$2 == "pair-verify" && $3 == "shared" {print $4; exit}' "$REP/keys.txt" > "$OUT/data/sim/shared.hex"
    awk -v l="$LABEL" '$1 == l {for (i = 1; i < NF; i++) if ($i == "scid") print $(i + 1)}' "$REP/keys.txt" > "$OUT/data/sim/scid"
    printf '\n# emulator build: simulated phone (G80_CARPLAY_SIM=1); never on the car\nSIMULATE=1\n' >> "$OUT/data/config.txt"
    echo "SIMULATE build: emulator only"
fi
echo "NEEDED cpaudio: $(elf_needed "$OUT/lib/cpaudio" | tr '\n' ' ')"
echo "NEEDED cpstream: $(elf_needed "$OUT/lib/cpstream" | tr '\n' ' ')"
echo "target: $OUT ($(du -sk "$OUT" | cut -f1) KB)"
