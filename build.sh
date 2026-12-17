#!/usr/bin/env bash
# build.sh — CarPlay cartridge app (apps/specs/80_carplay.md section 7).
#   apps/carplay/build.sh          target: apps/build/carplay/ = the g80apps/carplay/ folder of the card
#   G80_CARPLAY_SIM=1 build.sh     the same plus data/sim and SIMULATE=1 (emulator only: no phone, the
#                                  receiver replays the excursion 8 v2 capture). Never take it to the car.
# The CarPlay chain itself is the excursion 15 card's, copied unchanged (tools/excursion15, 14, 8, 6, 2,
# decodecard, carplay/hu); cpchacha/cpstream are linked here (ld.lld against the rootfs) and also shipped
# as objects (*.obj: the cartridge builder drops *.o) for the unit's gcc if the Mac link does not run there.
set -euo pipefail
D="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APPS="$(dirname "$D")"
REPO="$(dirname "$APPS")"
# shellcheck source=../tools/toolchain.sh
source "$APPS/tools/toolchain.sh"
OUT="$APPS/build/carplay"
REP=${G80X8_REPORT:-$REPO/excursion8/x8_20261117_122818}     # the simulated phone's capture (SIM builds only)
X15="$REPO/tools/excursion15"
LABEL=stream110_C1_10

if [ "${G80_CARPLAY_SIM:-0}" = 1 ]; then
    [ -f "$REP/keys.txt" ] && [ -f "$REP/streams/screen_$LABEL.bin" ] || { echo "missing the excursion 8 capture $REP" >&2; exit 1; }
fi
rm -rf "$OUT"
mkdir -p "$OUT/bin" "$OUT/lib" "$OUT/data" "$OUT/obj"

cp "$D/app.json" "$OUT/app.json"
cp "$D/carplay.sh" "$OUT/bin/carplay"
cp "$D/cp_root.sh" "$OUT/bin/cp_root.sh"
cp "$D/carplay_service.sh" "$OUT/bin/carplay-service"      # app.json "service" (launcher 1.6.0, spec 30 section 10)
chmod 755 "$OUT/bin/carplay" "$OUT/bin/cp_root.sh" "$OUT/bin/carplay-service"
bash -n "$OUT/bin/cp_root.sh"; sh -n "$OUT/bin/carplay"; sh -n "$OUT/bin/carplay-service"

# python: ours + the card's chain (the same files tools/excursion15/make_sd.sh puts on the card)
cp "$D"/cp_proto.py "$D"/cp_app.py "$D"/cp_engine.py "$D"/cp_view.py "$D"/cp_hud.py "$D"/cp_tp.py "$D"/cp_service.py "$OUT/lib/"
cp "$X15"/x15_common.py "$X15"/x15_live.py "$X15"/x15_view.py "$X15"/x15_guide.py "$OUT/lib/"
cp "$REPO/tools/excursion14/x14_live.py" \
   "$REPO/tools/excursion8/x8_receiver.py" "$REPO/tools/excursion8/cp_crypto.py" "$REPO/tools/excursion8/bplist.py" \
   "$REPO/tools/excursion8/x8_offline.py" "$REPO/tools/excursion6/x6_carplay.py" \
   "$REPO/tools/excursion2/osd.py" "$REPO/tools/excursion2/iap2auth.py" "$REPO"/carplay/hu/*.py \
   "$REPO/tools/decodecard/dcard.py" "$REPO/tools/decodecard/xraise.py" "$OUT/lib/"
python3 "$X15/py26_lint.py" "$D"/cp_proto.py "$D"/cp_app.py "$D"/cp_engine.py "$D"/cp_view.py "$D"/cp_hud.py "$D"/cp_tp.py "$D"/cp_service.py | tail -1 \
    | grep -q 'py26_lint PASS' || { echo "py26_lint failed on apps/carplay" >&2; exit 1; }
(cd "$OUT/lib" && python3 x8_receiver.py selftest) | tail -1 | grep -q 'x8_receiver SELFTEST PASS' \
    || { echo "x8 selftest failed" >&2; exit 1; }

# native: decrypt library + screen-stream data plane (docs/13 section 18.3, 20.5)
clang -target i686-linux-gnu -march=i686 -O2 -fPIC -ffreestanding -fno-stack-protector -Wall -Werror \
      -c -o "$OUT/obj/cpchacha.o" "$REPO/tools/decodecard/cpchacha.c"
clang --target=i686-linux-gnu --sysroot="$G80_R" -march=i686 -O2 -fPIC -fno-stack-protector -Wall -Wextra -Werror \
      -Wa,-mrelax-relocations=no -c -o "$OUT/obj/cpstream.o" "$X15/cpstream.c"
"$G80_LLD" -m elf_i386 -shared --build-id=sha1 -z noexecstack -soname libcpchacha.so \
      -o "$OUT/lib/libcpchacha.so" "$OUT/obj/cpchacha.o"
"$G80_LLVM/llvm-readelf" --dyn-syms "$OUT/lib/libcpchacha.so" | grep -q ' cp_version$' \
    || { echo "libcpchacha.so does not export cp_version" >&2; exit 1; }
xlink "$OUT/lib/cpstream" "$OUT/obj/cpstream.o" "$OUT/obj/cpchacha.o" -- pthread
cp "$OUT/obj/cpchacha.o" "$OUT/lib/cpchacha.obj"
cp "$OUT/obj/cpstream.o" "$OUT/lib/cpstream.obj"
rm -rf "$OUT/obj" "$OUT/lib/__pycache__"

# data: decoder pre-warm clip, setup codes, defaults (SPLIT_PLAN.md B3/B4: nothing of the owner's iPhone
# or pairing ships: the clip is made from nothing, and each car makes its own identity and device id
# at its first CarPlay start, x8_receiver.Store)
python3 "$X15/make_prewarm.py" synth "$OUT/data/prewarm.h264" | tail -1 | grep -q '^prewarm OK' \
    || { echo "prewarm clip failed its checks" >&2; exit 1; }
mkdir -p "$OUT/data/state_seed"
printf '# one setup code per line, tried in order; a code that worked is kept\n3939\n' > "$OUT/data/state_seed/setup_codes.txt"
cp "$D/config.txt" "$OUT/data/config.txt"
cp "$D/hud_profile.txt" "$OUT/data/hud_profile.txt"
python3 "$D/make_icon.py" "$OUT/data/icon.png"

if [ "${G80_CARPLAY_SIM:-0}" = 1 ]; then
    mkdir -p "$OUT/data/sim"
    cp "$REP/streams/screen_$LABEL.bin" "$OUT/data/sim/stream.bin"
    awk '$2 == "pair-verify" && $3 == "shared" {print $4; exit}' "$REP/keys.txt" > "$OUT/data/sim/shared.hex"
    awk -v l="$LABEL" '$1 == l {for (i = 1; i < NF; i++) if ($i == "scid") print $(i + 1)}' "$REP/keys.txt" > "$OUT/data/sim/scid"
    printf '\n# emulator build: simulated phone (G80_CARPLAY_SIM=1); never on the car\nSIMULATE=1\n' >> "$OUT/data/config.txt"
    echo "SIMULATE build: emulator only"
fi
echo "NEEDED cpstream: $(elf_needed "$OUT/lib/cpstream" | tr '\n' ' ')"
echo "target: $OUT ($(du -sk "$OUT" | cut -f1) KB)"
