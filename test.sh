#!/usr/bin/env bash
# test.sh — build target and run all host tests and lib/ selftests. Exit 0 = all pass.
set -euo pipefail

D="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export G80_PLATFORM="${G80_PLATFORM:-$D/../g80-platform}"

echo "== build.sh"
"$D/build.sh"
bash -n "$D/hud_emulator_e2e.sh" "$D/hud_yield_e2e.sh" "$D/siri_emulator_e2e.sh" "$D/audio_emulator_e2e.sh" "$D/tile_emulator_e2e.sh" "$D/share_emulator_e2e.sh"
python3 "$G80_PLATFORM/sdk/python/g80guide/py26_lint.py" "$D/tile_e2e_guest.py" "$D/siri_e2e_guest.py" "$D/audio_e2e_guest.py" "$D/share_e2e_guest.py"

# Every suite runs, also after a failure: one that fails must not hide the next. The lanes run side by side; inside a
# lane one after the other. The sound suites work in real time and share a lane, so they do not disturb each other.
logs=$(mktemp -d)
trap 'rm -rf "$logs"' EXIT
lane() {
    local s
    for s in "$@"; do
        (cd "$D/$(dirname "${s%%:*}")" && if [ "$s" = "${s%%:*}" ]; then python3 "$(basename "$s")"; else python3 "$(basename "${s%%:*}")" "${s##*:}"; fi) \
            > "$logs/${s//\//_}" 2>&1 && echo ok > "$logs/${s//\//_}.rc" || echo "exit $?" > "$logs/${s//\//_}.rc"
    done
}
QUICK=(lib/cp_crypto.py:selftest lib/bplist.py:selftest lib/iap2auth.py:selftest lib/mdns.py:selftest lib/x6_carplay.py:selftest
       lib/x8_receiver.py:selftest test_cp_clock.py lib/test_x15.py test_cp_tile.py test_cp_hud.py test_cp_share.py)
SOUND=(lib/test_cpstream.py test_cp_music.py test_cp_siri.py)
SERVICE=(test_cp_service.py)
REST=(lib/test_leaks.py test_carplay.py)
lane "${QUICK[@]}" &
lane "${SOUND[@]}" &
lane "${SERVICE[@]}" &
lane "${REST[@]}" &
wait
failed=()
for s in "${QUICK[@]}" "${SOUND[@]}" "${SERVICE[@]}" "${REST[@]}"; do
    echo "== ${s/:/ }"
    cat "$logs/${s//\//_}"
    [ "$(cat "$logs/${s//\//_}.rc" 2>/dev/null)" = ok ] || failed+=("$s")
done
if [ ${#failed[@]} -gt 0 ]; then
    echo "FAILED: ${failed[*]}" >&2
    exit 1
fi
echo "ALL CARPLAY TESTS PASSED"
