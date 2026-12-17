#!/usr/bin/env bash
# package.sh — build target app and pack dist/<id>-<version>.g80pkg (spec 90).
set -euo pipefail

D="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
G80_PLATFORM="${G80_PLATFORM:-$D/../g80-platform}"
export G80_PLATFORM

[ -f "$D/VERSION" ] || { echo "package.sh: missing $D/VERSION" >&2; exit 1; }
[ -f "$D/package.cfg" ] || { echo "package.sh: missing $D/package.cfg" >&2; exit 1; }
[ -f "$D/app.json" ] || { echo "package.sh: missing $D/app.json" >&2; exit 1; }

VERSION="$(tr -d '[:space:]' < "$D/VERSION")"
[ -n "$VERSION" ] || { echo "package.sh: empty VERSION" >&2; exit 1; }

APP_ID="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1], encoding="utf-8"))["id"])' "$D/app.json")"
[ -n "$APP_ID" ] || { echo "package.sh: missing id in app.json" >&2; exit 1; }

trim() {
    local s="$1"
    s="${s#"${s%%[![:space:]]*}"}"
    s="${s%"${s##*[![:space:]]}"}"
    printf '%s' "$s"
}

cfg_args=()
while IFS= read -r raw_line || [ -n "$raw_line" ]; do
    line="$(trim "${raw_line%$'\r'}")"
    [ -z "$line" ] && continue
    case "$line" in
        \#*) continue ;;
    esac
    case "$line" in
        *=*) ;;
        *) echo "package.sh: invalid line in package.cfg: $line" >&2; exit 1 ;;
    esac
    key="$(trim "${line%%=*}")"
    val="$(trim "${line#*=}")"
    if [[ ( "$val" == \"*\" && "$val" == *\" ) || ( "$val" == \'*\' && "$val" == *\' ) ]] && [ "${#val}" -ge 2 ]; then
        val="${val:1:${#val}-2}"
    fi
    case "$key" in
        media)         cfg_args+=(--media "$val") ;;
        cars)          cfg_args+=(--cars "$val") ;;
        requires_core) cfg_args+=(--requires-core "$val") ;;
        description)   cfg_args+=(--description "$val") ;;
        maintainer)    cfg_args+=(--maintainer "$val") ;;
        homepage)      cfg_args+=(--homepage "$val") ;;
        *) echo "package.sh: unknown key in package.cfg: $key" >&2; exit 1 ;;
    esac
done < "$D/package.cfg"

"$D/build.sh" target

OUT="$D/dist/${APP_ID}-${VERSION}.g80pkg"
mkdir -p "$D/dist"

PYTHONPATH="$G80_PLATFORM/g80card" python3 -m g80card pack-app \
    "$D/build/$APP_ID" "$OUT" \
    --version "$VERSION" \
    ${cfg_args[@]+"${cfg_args[@]}"}

PYTHONPATH="$G80_PLATFORM/g80card" python3 -m g80card check "$OUT"

SIZE="$(wc -c < "$OUT" | tr -d ' ')"
if command -v shasum >/dev/null 2>&1; then
    SHA256="$(shasum -a 256 "$OUT" | awk '{print $1}')"
else
    SHA256="$(sha256sum "$OUT" | awk '{print $1}')"
fi

echo "path:   $OUT"
echo "size:   $SIZE bytes"
echo "sha256: $SHA256"
