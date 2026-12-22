#!/usr/bin/env bash
# test.sh — build target and run all host tests and lib/ selftests. Exit 0 = all pass.
set -euo pipefail

D="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export G80_PLATFORM="${G80_PLATFORM:-$D/../g80-platform}"

echo "== build.sh"
"$D/build.sh"
bash -n "$D/hud_emulator_e2e.sh" "$D/hud_yield_e2e.sh" "$D/siri_emulator_e2e.sh" "$D/tile_emulator_e2e.sh"
python3 "$G80_PLATFORM/sdk/python/g80guide/py26_lint.py" "$D/tile_e2e_guest.py"

echo "== lib/ selftests"
for m in cp_crypto.py bplist.py iap2auth.py mdns.py x6_carplay.py x8_receiver.py; do
    echo "--- $m selftest"
    (cd "$D/lib" && python3 "$m" selftest)
done

echo "== lib/test_cpstream.py"
python3 "$D/lib/test_cpstream.py"

echo "== lib/test_x15.py"
python3 "$D/lib/test_x15.py"

echo "== test_cp_music.py"
python3 "$D/test_cp_music.py"

echo "== test_cp_siri.py"
python3 "$D/test_cp_siri.py"

echo "== test_cp_tile.py"
python3 "$D/test_cp_tile.py"

echo "== test_cp_hud.py"
python3 "$D/test_cp_hud.py"

echo "== test_cp_service.py"
python3 "$D/test_cp_service.py"

echo "== test_carplay.py"
python3 "$D/test_carplay.py"

echo "ALL CARPLAY TESTS PASSED"
