# g80-app-carplay

Apple CarPlay over USB for the Genesis G80 "Apps" launcher (`g80app/1`, [spec 80](specs/80_carplay.md)). Uses the map SD card only (`media=sd`): the console USB port belongs to the iPhone.

## Pairing identity

No pairing identity, device ID, or phone capture ships in this repo or in built packages. Only `data/state_seed/setup_codes.txt` (`3939`) is shipped; on first start in a car, `x8_receiver.Store` generates that car's own Ed25519 identity (`identity_seed.hex`) and locally administered `device_id.txt` under `Documents/carplay/state/`, and `make_prewarm.py synth` generates a synthetic black `prewarm.h264` clip at build time.

## Building

Clone alongside `g80-platform` (or set `G80_PLATFORM` to its path):

```bash
./build.sh              # -> build/carplay/{app.json,bin/{carplay,cp_root.sh,carplay-service},lib/,data/}
```

If the `g80-platform` sysroot is missing, `build.sh` invokes `$G80_PLATFORM/build.sh` automatically.

For emulator-only simulated-phone builds (`SIMULATE=1`, never for a car), set `G80X8_REPORT` to a phone capture directory:

```bash
G80_CARPLAY_SIM=1 G80X8_REPORT=/path/to/capture ./build.sh
```

## Configuration (`config.txt`)

Copy [`config.txt`](config.txt) to `Documents/carplay/config.txt` on the map card to override defaults (every key is whitelisted in [`cp_proto.py`](cp_proto.py)):

- **Startup & pre-warm:** `PREWARM` (`1`), `PREWARM_SECS` (`4`), `PREWARM_PICS` (`5`), `PREWARM_SETTLE` (`1`), `OVERLAP` (`1`), `PLUG_SETTLE` (`4`)
- **Video & input:** `DECODER` (`auto`), `VIDEO_MAP` (`scale`), `PHONE_H` (`0` = window height in 16 px blocks), `JOG` (`none`|`swipe`), `JOG_AXIS` (`v`|`h`), `PARK` (`1`), `AUTO_FG` (`1`)
- **Native data plane & link timing:** `NATIVE` (`1`), `NATIVE_QUEUE` (`4`), `NATIVE_AUD` (`1`), `MAX_FPS` (`30`), `LINK_GRACE` (`6`), `PHONE_SILENT_WARN` (`8`), `PHONE_SILENT_EXIT` (`25`)
- **HUD / cluster relay:** `HUD` (`1` = forward turn arrows, approach bar, and trip info to `can0`, yielding to built-in navigation), `HUD_METRIC` (`0` = ft/mi, `1` = m/km)
- **Cable ride-out:** `RIDE_OUT` (`1`), `RIDE_OUT_SECS` (`20`) — after a lost USB link, keep the port, receiver, and warm decoder ready for `RIDE_OUT_SECS` seconds so a flaky cable reconnects quickly instead of falling back to iPod mode
- **Boot service (`bin/carplay-service`, launcher 1.6.0+):** `CARPLAY_ON_PLUG` (`0` = tap CarPlay tile; `1` = open CarPlay automatically when an iPhone is plugged into the console USB port, taking the port from iPod/USB audio), `WARM_AT_BOOT` (`0`, reserved)
- **Diagnostics:** `REPORT` (`0`), `LOG_SECS` (`600`)

## Testing

```bash
./test.sh               # builds target, runs host test suites and lib/ selftests
```

Tests that require lab-only data (e.g. a phone capture via `G80X8_REPORT`, firmware sysroot via `G80_FW_DIR`, or CAN logs via `G80_LAB`) skip with a message when that data is absent.

## Releasing

1. Bump [`VERSION`](VERSION) to `X.Y.Z`, commit, tag `vX.Y.Z`, and push the tag:

   ```bash
   git tag vX.Y.Z
   git push origin main vX.Y.Z
   ```

   The release workflow checks that the tag equals `v$(cat VERSION)`, runs `./test.sh` and `./package.sh`, and attaches `dist/carplay-X.Y.Z.g80pkg` to the GitHub Release.
2. List the release in `g80-source` with:

   ```bash
   tools/g80source.py add <Release asset URL>
   ```
