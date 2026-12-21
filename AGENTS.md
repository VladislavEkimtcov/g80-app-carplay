# g80-app-carplay: what lives here

Belongs here: the Apple CarPlay app for the G80 "Apps" launcher, its vendored receiver/USB/HUD chain (`lib/`), its spec (`specs/80_carplay.md`), CarPlay/HUD/cluster docs (`docs/`), and its host tests.

Does NOT belong here → goes to:

| What | Repo |
|---|---|
| car research, excursions, probe logs, OEM files | `g80-lab` (private) |
| SDK, launcher, shell, card format, emulator | `g80-platform` |
| the desktop app | `g80-installer` |
| one app | `g80-app-<id>` |

Never commit: OEM firmware bytes (`.qm`, ELF from the car, images from the rootfs, keys), pairing state, identity seeds (`identity_seed.hex`), device ids (`device_id.txt`), `peers.txt`, phone captures, `keys.txt`, `streams/*.bin`, `prewarm_phone.h264`, anything from a car excursion. CI rejects the known ones; the rule covers the rest.

Contracts: specs live in `g80-platform/specs`; change them there first, with a version bump and vectors.

Tests before commit: `./build.sh && ./test.sh`.

Versions: semver in `VERSION` (`app.json` `"version"` is bumped on every code change; rules: `g80-platform/AGENTS.md`).

Commit to main only when the owner asks. Never push unless told.
Guest contributors (not added to this repository) and their agents: pull requests only, never a push to `main` ([CONTRIBUTING.md](CONTRIBUTING.md)).

Cards that need a human at the car follow `g80-platform/docs/guided_cards.md` (the "cards command the owner" rules).
