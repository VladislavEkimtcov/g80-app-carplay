#!/usr/bin/env bash
# test.sh — build target and run all host tests and lib/ selftests. Exit 0 = all pass.
set -euo pipefail

D="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export G80_PLATFORM="${G80_PLATFORM:-$D/../g80-platform}"

echo "== build.sh"
"$D/build.sh"
bash -n "$D/hud_emulator_e2e.sh" "$D/hud_yield_e2e.sh" "$D/siri_emulator_e2e.sh" "$D/tile_emulator_e2e.sh"
python3 "$G80_PLATFORM/sdk/python/g80guide/py26_lint.py" "$D/tile_e2e_guest.py"

# every suite runs, also after a failure: one that fails must not hide the next
failed=()
suite() {
    echo "== $1"
    (cd "$D/$(dirname "$1")" && python3 "$(basename "$1")" ${2:+"$2"}) || failed+=("$1")
}
for m in cp_crypto.py bplist.py iap2auth.py mdns.py x6_carplay.py x8_receiver.py; do
    suite "lib/$m" selftest
done
for t in test_cp_clock.py lib/test_leaks.py lib/test_cpstream.py lib/test_x15.py test_cp_music.py test_cp_siri.py test_cp_tile.py test_cp_hud.py \
         test_cp_service.py test_carplay.py; do
    suite "$t"
done
if [ ${#failed[@]} -gt 0 ]; then
    echo "FAILED: ${failed[*]}" >&2
    exit 1
fi
echo "ALL CARPLAY TESTS PASSED"
