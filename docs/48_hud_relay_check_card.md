# 48. Excursion 20: HUD relay check card (2026-12-09)

The CarPlay → HUD relay (`apps/carplay/cp_hud.py`, docs/43) has so far been tested only on the host and in the emulator. In the car, every 0x115 frame has come from AppNavi itself (Excursion 18). This card puts the relay's own frames on the car's bus, safely, and has the owner say what the HUD shows. It answers the relay's open questions that the car can answer without a phone.

Code: `tools/excursion20/`. Drive image: `build/images/excursion20_sd` (`make_sd.sh`). Written to the `G80X18` USB stick (§7). It needs no iPhone.

## 1. What it answers

| Question (docs/43) | How the card answers it | Where in the report |
| :-- | :-- | :-- |
| Does the HUD draw a 0x115 frame sent by another process on the head unit, without AppNavi's 0x123/0x506? (**the core assumption**, §4.2) | Test 1 sends the car's own `0D00000C01F43040` (right, 500 ft) with AppNavi idle; the owner says what the HUD shows | `SUMMARY.txt` phase A `right`, `answers.txt` |
| Distance and unit bytes as encoded (§4.1g) | Test 1's answer options: "Right arrow, 500 ft" / "other number" / "no number" | same |
| What the HUD draws for an angle other than 90°/270° (the default `engine_kinds=0` uses `0D` + angle for slight and sharp turns, keeps and exits) | Test 2: `0D00000601F43040` (slight right) | phase A `slight` |
| What the HUD draws for the engine-only kinds (§4.1f) | Test 3 U-turn `1F/24`; test 4 roundabout `20/0C`; test 5 highway family 2 `11/0C` | phase A `uturn`, `roundabout`, `exit` |
| Which highway family is the exit and which the keep (§4.1f) | Test 5's options: "Exit ramp" / "Fork, keep right" | phase A `exit` |
| The relay yields to the built-in navigation with a **real route set and cancelled on the map screen**; the emulator could only restart AppNavi (§4.1h) | Phase B: the shipped relay with a simulated phone; the owner sets a destination, keeps it 15 s, cancels it | `relay_frames_while_map_guided` (must be 0), `resume_after_s` |
| Do AppNavi's idle `08` frames follow the heading while driving with no route? (§4.1d item 2) | Phase C: a drive around the block; nothing is sent; AppNavi's 0x115 frames are counted | `drive_idle_heading_changes` |
| Does the HUD, cluster or bus object to our frames? (safety) | CAN error frames and `can0` error counters, watched all the time; bus ids first heard after our first frame; one question: new warning light? | SAFETY block, `warning` answer |

Not answered here (they need a phone): the iAP2 enum numbers (maneuver type, units, driving side, exit-angle sign), the highway approach length. A later CarPlay card with `HUD=1` logs those.

## 2. What the owner does (the card commands it, docs/31 §5.9)

A FAT32 USB drive goes in the centre-console port, and the OEM map card stays in the dash. **Update** starts the card (`.lge.upgrade.xml` version + 1, `-USB`, as on Excursions 13 and 18). Every screen is the x18 band (`x18_strip.py`, 1280×88 over the status bar), except the touch questions, which are asked only while the car stands still.

| Step | Text on screen | Time | Detected by the card |
| :-- | :-- | :-- | :-- |
| intro | `G80 HUD relay check` (band: "About 12 minutes: parked first, then a short drive") | 8 s | — |
| park | `Park in P with the engine running` | 30 s | standing still: a fresh GPS fix ≤ 100 cm/s, or 0x56E speed 0 (§3) |
| — | `Is the car parked in P?` (question, only if nothing could measure it) | 12 s | the answer; motion still stops everything |
| cancel0 | `Cancel the route on the map` (only if the map guides at the start) | 30 s | AppNavi idle ≥ 4 s; otherwise phases A and B are skipped |
| tests 1-5 | `Look at the HUD now`, then the question **while the test frame stays on the HUD** | 4 s + 12 s each | — |
| — | (car moves during a test) `Stop the car to go on` | 30 s | standing still again: the test is shown again |
| route | `Press MAP and set a destination` (band: the HUD shows test arrows until the map guides) | 150 s | AppNavi's own 0x115 / 0x506 |
| keep | `Leave the route on for now` | 15 s | — |
| cancel | `Cancel the route on the map` | 30 s | AppNavi idle ≥ 4 s |
| resume | `Wait - checking the HUD` | 12 s | the relay's first frame after AppNavi went idle |
| warning | `Did any new warning light or message appear?` | 12 s | — |
| drive | `Drive around the block, no route` (band: nothing is sent while driving, STOP ends it) | 300 s | moved ≥ 30 s, then stopped ≥ 5 s; or STOP |
| end | `Finished. Remove the USB drive.` | 12 s | — |

There are at most 6 questions (5 tests + warning); "parked" is asked only when nothing can measure it. Unattended runs:
* With the car parked and measurable, the run ends by itself after about 10 minutes.
* With nothing measurable and no answer, the tests and phase B are skipped; the run ends after the drive step times out.

## 3. Safety

Every frame the card sends goes through `x20_run.Guard`:

* **Only id 0x115, only known shapes.**
  * The car's own kinds (`08 0D 43 46 70 72 03`) are allowed from any sender.
  * The engine kinds `1F 20 11` are allowed only for the five test frames.
  * Every frame must have b1-2 = 0, b3 a multiple of 3 below 48, b6 one of `00 10 20 30`, a bar ≤ A or F, and a tenth digit ≤ 9.
* **At most 300 frames** per run, at least 0.15 s apart. The relay keeps 0.2 s itself; AppNavi sends a few hundred frames per drive.
* **Only while the car stands still** (`Senses.moving`):
  * 0x56E byte 0 > 0, or a fresh GPS speed above 100 cm/s, means moving, and either one is enough.
  * 0x56E byte 0 follows the speed in both Excursion 18 drives; it is 0 at every stop and sent only on change.
  * The GPS speed comes from AppNavi's own 1 Hz `SetGPSRawData`, eavesdropped (cm/s, Excursion 13).
  * A stale fix (> 3 s) or an invalid one (32768) proves nothing.
* **Only while the map has no route**: AppNavi's own 0x115 b0 other than 08/01, or 0x506 b0 other than FF, ends phase A. The relay is never started while the map guides, because AppNavi sends only on change and the relay could miss the route.
* **Stops for good** on:
  * any CAN error frame (the reader receives them);
  * any rise of a `can0` error counter after the first send (both car drives had 0 error frames and all counters 0);
  * 3 failed writes;
  * STOP;
  * the drive step.
* **Restores** AppNavi's own last 0x115 (or its idle frame `08000000000A00F0`) whenever a test ends, the car moves, the relay stops, the card ends, crashes or gets SIGTERM. A restore may only send a frame AppNavi itself sent; it is allowed while moving, because it puts AppNavi's frame back.
* As on Excursion 18: the D-Bus side is match rules plus a filter that swallows calls not addressed to it, with no OEM method called. The card never opens `/dev/micom` or `/dev/ttyPCH1` and never writes `/navi`. It writes only `/tmp/g80x20`, `/log_data/g80x20` and the drive's `g80x20/reports/`. Nothing it sends is stored by the head unit; a restart undoes everything.

**What could still go wrong:** a wrong or blank arrow on the HUD for up to the test's 16 s. Whether the HUD or cluster logs a fault code for a frame it does not know is unknown; the warning question and the bus ids first heard after our first frame are there to notice it. The engine kinds `1F/20/11` are frames AppNavi itself would send for those maneuvers (§4.1f), so they lie in the cluster's code space.

## 4. What it records (`g80x20/reports/x20_<stamp>/`)

| File | Content |
| :-- | :-- |
| `SUMMARY.txt` | SAFETY (frames sent / refused, why sending stopped, error frames, `can0` counters at start and end, new bus ids, the warning answer); phase A (frame, answer, re-sends); phase B (route seen, relay frames in total and while the map guided, resume time, relay stats); phase C (moved seconds, AppNavi frames, heading changes); steps; `RESULT` line |
| `facts.txt`, `answers.txt`, `guide.txt` | the numbers above; the owner's answers (x15_ask values); every step's outcome and reason |
| `sent.txt` | every frame the card sent: time, sender (`test`, `relay`, `…/restore`), bytes |
| `can.log` | every `can0` frame with T/R direction (x18 format) |
| `timeline.txt` | stages, AppNavi state changes, sends, restores, the relay's own log lines |
| `gps.csv`, `bus.log` | GPS speed / fix / heading at 1 Hz (no position), listener result |
| `snap_start.txt`, `snap_end.txt` | the x18 `can0` infrastructure snapshot |

## 5. Turning the result into the relay

* `right` = "Right arrow, 500 ft": the relay's frames work as sent; keep `HUD=1` for the next CarPlay card. Any other answer stops the relay work until it is understood.
* `slight`:
  * "Slight right arrow": `FRAMES_CAR` stays as it is.
  * "Right arrow": the HUD has no slight arrows; nothing to change.
  * "Straight" or "No arrow": the car-mode slight, sharp, keep and exit rows must go back to `0C`/`24`.
* `uturn`, `roundabout`, `exit`: every engine kind the HUD draws correctly can move into `FRAMES_CAR` (or set `engine_kinds=1`). `exit` = "Exit ramp" confirms family 2 = exit (§4.1f).
* `relay_frames_while_map_guided` = 0 and a `resume_after_s` of about 3 s confirm §4.1h in the car.
* `drive_idle_heading_changes` > 0 confirms the idle-frame fight of §4.1d item 2; the relay already re-sends.

## 6. Tests

* `python3 tools/excursion20/test_x20.py` (130 checks) covers:
  * the owner texts and time budgets;
  * the test frames against the shipped encoder and the car's frame;
  * every Guard refusal;
  * the motion and AppNavi sensing, with the car sequences;
  * whole runs on a simulated bus in real time: full run, car moving during the tests, CAN error frame, nothing measurable, owner says parked, map guiding at the start.
* `make_sd.sh` runs it, plus `test_cp_hud.py` and py26_lint of every file on the drive.
* `G80_INSTANCE=9 tools/excursion20/emulator_e2e.sh --boot`:
  * Setup: the real AppNavi with the OEM map card, the real UISM staging the drive's AppUpgrade, the real D-Bus GPS listener, overlay `navi_probe`.
  * The host plays the owner: 0x56E motion during test 2; a real route sent to AppNavi; AppNavi restarted without its route; a drive simulated through 0x56E.
  * Checks: the host's own view of `can0`, the report on the drive, nothing left running. Results in §8.

## 7. The stick

The `G80X18` stick already had the Excursion 18 card. Its two reports were already in `excursion18/`: every raw file is identical; the two `SUMMARY.txt` files there are newer re-analyses. The stick's `g80x18/` folder (code and reports) is left as it was. Without its `AppUpgrade` it is inert. The root `AppUpgrade`, `.lge.upgrade.xml` and `.ver` are replaced by Excursion 20's, and `g80x20/` is added.

## 8. Status

| Part | State |
| :-- | :-- |
| Card (`tools/excursion20/`), host tests | done: `test_x20.py` 130 checks |
| Emulator E2E | **30/30** (2026-12-10, instance 9, overlay `navi_probe`, real car timing, time scale 1). The real UISM staged the drive; GPS from AppNavi's own `SetGPSRawData` proved "parked"; all 5 test frames reached the bus. Host 0x56E motion during test 2 restored AppNavi's frame and paused the test, which went on when the car stopped. The real AppNavi took the route (`09`): 0 relay frames while it guided, confirmed both by the card's count and by the host's view of the bus. After AppNavi went idle, the relay came back 3.2 s later. The drive was detected, and nothing was sent from then on. 15 frames sent, 0 refused, 0 CAN error frames, counters unchanged. The bus was left on AppNavi's `08000000000A00F0`, the report was saved to the drive (`diff -rq` clean), and nothing was left running. The OEM map card was untouched. |
| Fixed during the emulator runs | The end snapshot ran on after the run ended, so the drive copy differed: the card now waits up to 15 s for its snapshots. The test driver's timing (it counted loop passes, not seconds). The emulator's AppNavi restart, standing in for the cancel, needs ~33 s before its first frame, so the E2E runs at car timing. |
| Car | **Run 2026-12-11, complete** (report `g80x20/reports/x20_20261211_183418` on the stick, copied to `excursion20/`, gitignored). The HUD drew all five test frames as meant: right arrow 500 ft, slight right, U-turn, roundabout, exit ramp. Route set on the map: 0 relay frames while it guided, back 3.0 s after the cancel. Drive: 6 AppNavi idle frames, 5 heading changes. 27 frames sent, 0 refused, 0 CAN error frames, counters 0. Warning question: "not sure". What it changed in the relay: docs/43 §4.1i (`FRAMES_CAR` takes `1F`/`20`/`11`, the heading in far frames, `resume_s` 5, `HUD=1`). |
| Stick | `G80X18`, written 2026-12-10 00:12 (card `x20-821f4fd9e577`, the build the 30/30 run tested). Verified with `cmp` / `diff -rq`, then ejected. `g80x18/` with the Excursion 18 reports was left as it was. |
| Car | not run |
