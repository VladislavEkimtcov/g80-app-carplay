# g80-app-carplay

Apple CarPlay over USB for the Genesis G80 "Apps" launcher (`g80app/1`, [spec 80](specs/80_carplay.md)). Uses the map SD card only (`media=sd`): the console USB port belongs to the iPhone.

Also works on a 2016 Hyundai Genesis 3.8 Ultimate AWD (US, 9.2" screen, software `DH16MY.USA.SOP.11.031`), with no changes
needed: [an owner reported](https://github.com/VladislavEkimtcov/g80-platform/issues/1#issuecomment-8223490413) maps, music, calls, Siri and Apple Maps turns on the HUD with CarPlay 1.11.1 (2026-12-30).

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
- **Video & input:** `DECODER` (`auto`), `VIDEO_MAP` (`scale`), `PHONE_H` (`0` = window height in 16 px blocks), `JOG` (`knob`|`swipe`|`none`, default `knob`), `JOG_AXIS` (`v`|`h`), `PARK` (`1`), `AUTO_FG` (`1`)
- **Native data plane & link timing:** `NATIVE` (`1`), `NATIVE_QUEUE` (`4`), `NATIVE_AUD` (`1`), `MAX_FPS` (`30`), `LINK_GRACE` (`6`), `PHONE_SILENT_WARN` (`8`), `PHONE_SILENT_EXIT` (`25`)
- **HUD / cluster relay:** `HUD` (`1` = forward turn arrows, approach bar, and trip info to `can0`, yielding to built-in navigation; the speed limit is the built-in navigation's own and needs the map card in the slot, [docs/43](docs/43_carplay_hud_relay.md) 4.1o), `HUD_METRIC` (`0` = ft/mi, `1` = m/km)
- **Bad cable guard:** `RIDE_OUT` (`1`), `RIDE_OUT_SECS` (`20`): a lost USB link never ends CarPlay. The port stays in CarPlay mode with the warm decoder for `RIDE_OUT_SECS` s. After that it re-acquires the iPhone (host mode only to find it again, then straight back), power-cycling the port while the iPhone stays away (never with a USB stick on it). It ends only by Stop CarPlay, ACC off or the iPhone's own stop (spec §4.5).
- **Audio relay** (MENU → `Enable audio relay`): music on the car's speakers, `Title · Artist`, time and track on the instrument cluster, SEEK on the wheel and the panel = next / previous (the launcher sends it to the app that has the music, from 1.13.0); phone calls and voice apps through the car's microphone, with an echo canceller (spec §12). `MUSIC` (`0`; **off until proven on a car**), `MUSIC_HOLD` (`15` s of silence before the car's own source is back), `MUSIC_DEV` (`hw:0,1`). The car's source is switched to its Jukebox while the iPhone plays; picking any other source in the car always wins and pauses the phone (spec §11).
- **CarPlay in Home > Media** (with the audio relay): while the iPhone is plugged in, the car's Media menu has a
  CarPlay tile; a tap opens CarPlay. It takes the place of the Jukebox, which the car hides while it is empty. Nothing
  of the car is changed: our pictures lie over the car's from memory, never during a card update, and a restart
  leaves nothing. Spec 80 §13.
- **Directions over radio** (MENU → `Directions over radio`, `NAVI`, `0`; **off until proven on a car**): spoken directions while the car plays its own source. MUTE on the wheel is always the car's own. MENU → `CarPlay directions` (`NAVI_VOICE`, `1`) silences CarPlay's directions only; the talking head behind the car map's `NAVI` speaker icon silences the car's map only; spec §11.6
- **Volumes** (MENU → `Siri and call volume`, `Directions volume`): pick one, then turn the knob, tap `-` / `+` or drag the bar; push or `OK` when done. Heard at once and saved. `SIRI_LEVEL`, `NAVI_LEVEL` (`0` dB, -12 to 12), against what the iPhone sends (needs system 1.12.0; before it each tap is the next step: -6, 0, +6, +10 dB); loud peaks are rounded, not cut. The volume knob works as ever.
- **Siri on the voice button** (MENU → `Siri on voice button`): hold the steering wheel's voice button for CarPlay's Siri, press it for the car's own voice command. Works while the iPhone runs CarPlay, whatever is on the screen. `SIRI` (`1`), `SIRI_HOLD_MS` (`500`), `SIRI_DUPLEX` (`0` = the microphone is closed while Siri speaks until the echo canceller has learned the car); spec §12
- **Boot service (`bin/carplay-service`, launcher 1.6.0+):** `CARPLAY_ON_PLUG` (`1` = open CarPlay automatically when an iPhone is plugged into the console USB port, taking the port from iPod/USB audio; `0` = tap the CarPlay tile) and `WARM_AT_BOOT` (`1` = at boot, warm the video decoder out of sight and run the boot prime: the engine staged and compiled in RAM, the native helpers checked, the console port readied and the MFi certificate read once; a USB stick on the port cancels the port part). Neither runs while the car is off and the unit is on the battery (MICOM ACC/IGN; spec §10.2-10.3).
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
