# 51. Excursion 23: HUD and cluster extras check card (2026-12-12)

The CarPlay → HUD relay (`apps/carplay/cp_hud.py`, docs/43) sends only the turn arrow on `0x115`. Excursion 22
(docs/50 §8) showed that the cluster draws no arrows; it shows the trip from `0x506`. On the owner's
CarPlay drives, the HUD also lacked things AppNavi shows: the "approaching turn" bar, street names and speed
limits (owner, 2026-12-12). This card finds out which of those the relay can add, and which frame each display
reads. Each answer comes from the car's own frames on the bus, parked, before any relay change.

Code: `tools/excursion23/` (built from Excursion 22, with the same Guard, band and question plumbing).
Drive folder: `build/images/excursion23_sd` (`make_sd.sh`). Written to the `G80X18` USB stick (§7). It needs
no iPhone.

## 1. What it answers

| Test | Question | Why it is open | What the card sends |
| :-- | :-- | :-- | :-- |
| `bar` | Which run showed the approaching-turn bar? (Only run 1 / Only run 2 / Both runs / Neither run / The HUD is off) | AppNavi sends two approach counts: `0x115` b7 high nibble (A → 1, which the relay already sends) and `0x123` b7 (metres × 100 / 488, which the relay does not send; docs/43 §4.1j). The bar was missing on CarPlay drives. | The car's own right-turn approach from Excursion 18, drive 2: 24 `0x115` frames from 0.3 mi to 30 ft, each with the `0x123` AppNavi sent in the same second. Run 1 sends `0x115` only (what the relay sends). After a 3 s gap with AppNavi's own `0x115`, run 2 sends the same frames plus `0x123`. Each step lasts 0.7 s, so each run takes 17 s. |
| `trip` | What trip does the cluster show? (12.3 mi and 1:25 / 12.3 mi and 1:37 / 12.3 mi, other time / Other numbers / No trip shown) | The cluster showed the trip on a guided drive. Is that `0x506`, so that the relay could fill it from CarPlay's distance and time remaining? Is b1-2 hours and minutes, and in BCD or binary? The car only ever sent b1 = `00` and b2 < 10. | `506#23012500000C0A00`: miles, tenth digit 3, whole part 12, b1-2 = `01 25` (BCD reads 1:25, binary 1:37). It goes with a right turn 0.3 mi ahead (`0x115` + `0x123` `61`), as AppNavi sends them while guiding. |
| `street` | Where do you see TEST STREET? (cluster / HUD / both / nowhere) | Excursion 22 run 1 showed `F0` on the HUD. Runs 2 and 3 sent it while the HUD was off (docs/50 §8). Does the cluster show it when the trip set is on? | One `LgeDBus_CANTPSendMsg` with `049B 17 F0 'Test Street'`, sent on top of the trip set. The HUD stays on: this card has no HUD-off step. |
| `limit` | Where do you see a speed limit sign? (On the HUD, 65 / On the cluster, 65 / On both, 65 / A different number / No limit sign) | `0x1E5` b7 looks like the posted limit in mph (25 or 30 in every capture, with and without a route), but no display has been checked. CarPlay has no speed-limit field, so this only says what AppNavi's own frame already does during CarPlay. | `1E5#FFF01F0F030F9941`: the car's own frame (`FFF01F0F030F99` + `19`/`1E`) with b7 = 65, on top of the trip set |
| `warning` | Did any new warning light or message appear? | safety | — |

## 2. What the owner does (the card commands it, docs/31 §5.9)

The FAT32 USB drive goes in the centre-console port, and the OEM map card stays in the dash. **Update** starts
the card. Every instruction is shown in the x18 band (1280×88 over the status bar), and nothing covers AppNavi.
The questions are full-screen windows: the owner looks at the HUD or the cluster at that moment, so it does not
matter what they cover. No step asks the owner to change a setting, so the band has no DONE button.

| Step | Text on screen | Time | Detected by the card |
| :-- | :-- | :-- | :-- |
| intro | `G80 HUD and cluster extras check` (band: "About 4 minutes, parked, HUD on.") | 8 s | — |
| park | `Park in P with the engine running` | 30 s | a fresh GPS fix ≤ 100 cm/s or 0x56E speed 0 |
| — | `Is the car parked in P?` (only if nothing can measure it) | 12 s | the answer; motion still stops everything |
| cancel0 | `Cancel the route on the map` (only if the map guides) | 30 s | AppNavi idle ≥ 4 s; otherwise every test is skipped |
| bar | `Watch the HUD: two turn approaches`; live line "Run 1 starts in a moment" / "Run 1 of 2: a right turn comes closer" / "Run 2 …"; then the question | 4 + 17 + 3 + 17 s, then 12 s | — |
| trip | `Look at the cluster now` + the question | 4 s + 12 s | — |
| street | `Look at the HUD and the cluster` + the question | 4 s + 12 s | the D-Bus call's result (no call means no question) |
| limit | `Look at the HUD and the cluster` + the question | 4 s + 12 s | — |
| warning | the question | 12 s | — |
| — | (car moves during a test) `Stop the car to go on` | 30 s | standing still again; the test starts again (the bar test from run 1) |
| end | `Finished. Remove the USB drive.` | 12 s | — |

* **Five questions** (at most six, plus "parked" when nothing can measure it). The order is fixed; no test
  depends on an earlier answer.
* **Unattended** (parked, nobody there): every question times out. The run takes about 3.5 minutes
  (`x23_guide.unattended_secs()` = 187 s), then the report.
* The bar step needs no action, only watching, so it gets 4 s of reading time before run 1.

## 3. Safety

Every CAN frame goes through `x23_run.Guard`, which is Excursion 22's with one more id:

* **Ids `0x115`, `0x123`, `0x506`, `0x1E5` only.**
  * `0x115`: the shapes the car or the engine produces (as Excursions 20 and 22). Every approach frame is a car
    frame, and the host test checks each against the Excursion 18 capture.
  * `0x123`: only the 24 car approach counts (`000000C0FFFF0F` + b7).
  * `0x506`: only the test trip.
  * `0x1E5`: only the test limit.
* **At most 300 frames** per run (an attended run sends about 90), at least 0.15 s apart on each id.
* **Only while standing still and while the map has no route** (0x56E and the eavesdropped GPS speed; AppNavi's
  `0x115` kind or `0x506` b0). If the map starts a route during a test, the tests end and AppNavi's frames win.
* **Stops for good** on any CAN error frame, any `can0` error counter rise after the first send, 3 failed
  writes, or STOP.
* **Restores AppNavi's own frames** on every id the card touched: between and after the bar runs, after the
  last test, when the car moves, on STOP, at the end, on a crash or SIGTERM. The frame put back is AppNavi's
  last one, or else its idle frame (`08000000000A00F0`, `000000C0FFFF0F64`, `FFFFFF00FFFF0F00`, and for
  `0x1E5` AppNavi's own idle `FFFC1F0FF30FFFFF`, docs/43 §4.1a).
* **CAN-TP:** as Excursion 22. One OEM D-Bus method, `LgeDBus_CANTPSendMsg`, called by `x23_bus.py` (a copy of
  the car-proven `x22_bus.py`) with only the test street and AppNavi's own clear. At most 12 calls, at least
  1 s apart.
* The card never opens `/dev/micom` or `/dev/ttyPCH1` and never writes `/navi`. It writes only `/tmp/g80x23`,
  `/log_data/g80x23` and the drive's `g80x23/reports/`.

**What could still go wrong:**
* A stray arrow, trip, "Test Street" or 65 sign on the HUD or the cluster for up to a test's ~20 s.
* **The speed limit after the card.** AppNavi sends `0x1E5` only when the limit changes, and it sent none in
  the Excursion 22 parked runs. So the card usually cannot know the last limit and puts back AppNavi's idle
  frame (no limit), never a guessed number. A limit sign that showed before may stay blank until the road's
  limit changes or the car is restarted. The report records what was put back (`limit_restored_to`).
* Whether the cluster logs a fault for a frame it does not like is unknown. The warning question and the
  new-id list are there to notice it.

## 4. What it records (`g80x23/reports/x23_<stamp>/`)

The files are the same as Excursion 22's (docs/50 §4): `SUMMARY.txt`, `facts.txt`, `answers.txt`, `guide.txt`,
`sent.txt`, `tp.txt`, `can.log`, `bus_cantp.txt`, `timeline.txt` (with `bar read/run1/gap/run2/end`),
`gps.csv`, `bus.log`, and the snapshots. New facts: `approach_bar`, `cluster_trip`, `street_on_hud`,
`street_on_cluster`, `speed_limit_on`, `bar_run1_frames`, `bar_run2_frames`, `limit_restored_to` and
`navi_limit_seen`.

## 5. Turning the result into the relay

* **bar = only run 2:** the HUD's bar needs `0x123`. The relay must send `0x123` b7 = metres × 100 / `near_m`
  (min 1, `64` with no turn, `FF` on the destination approach) next to its `0x115`, and restore AppNavi's
  `0x123` on clear. That is a relay change with its own emulator test first.
* **only run 1 / both runs:** `0x115` alone draws the bar. If the bar was missing on CarPlay drives, the
  relay's far / near switch (`near_m` 488) or the phone's distance updates are the cause; that needs the first
  logged phone drive.
* **neither run:** the bar needs something this card did not send, such as the CAN-TP texts or
  AppNavi's `0x197`.
* **trip = 12.3 mi and a time:** the relay can fill `0x506` from `0x5201` 7 DistanceRemaining and 6
  TimeRemainingToDestination. 1:25 means b1-2 are BCD hours and minutes; 1:37 means binary. "Other numbers"
  means the layout guess (docs/43 §4.1j) is wrong; the report's frame and the owner's answer go back into
  §4.1j. "No trip shown" means the trip view needs more than these three frames.
* **street:** on the HUD again = the relay sends `0x5202` 4 AfterManeuverRoadName as `F0` (docs/43 §7). On the
  cluster too = one send serves both.
* **limit:** says which display draws AppNavi's limit. The relay cannot add a limit (CarPlay has none), but
  if AppNavi's limit already shows during CarPlay, the relay must leave `0x1E5` alone.

## 6. Tests

* `python3 tools/excursion23/test_x23.py`: 296 checks, about 1.5 minutes. It covers:
  * the owner texts, question sizes and time budgets;
  * the bar plan: two runs of 24 steps, run 1 with no `0x123`, the same `0x115` in both runs, the counts going
    down, and every step visited at car speed with the 0.1 s tick;
  * every approach frame and the `0x1E5` prefix found in the Excursion 18/20 captures (skipped if the captures
    are not on the machine), and the shipped encoder's 500 ft right turn being one of them;
  * the CAN-TP framing, every Guard refusal, the bus side's `TpGate`, and the sensing;
  * a verdict for every answer;
  * whole runs on a simulated bus:
    * every answer given, with AppNavi's heading frame during the trip;
    * AppNavi's own `0x1E5` before and during the limit test;
    * nobody there;
    * the car moving during the bar runs and during the street question;
    * a CAN error frame;
    * the map guiding at the start, and the map starting a route mid-test;
    * nothing measurable;
    * no session bus;
    * STOP.
* `make_sd.sh` runs it plus `test_cp_hud.py`, `test_x18.py` and py26_lint of every file on the drive.
* `G80_INSTANCE=9 tools/excursion23/emulator_e2e.sh --boot` runs the real UISM, AppNavi with the OEM map card,
  D-Bus, micom manager and MICOM stand-in, as Excursion 22. The host plays the owner. It checks:
  * the frames on the host's view of `can0`, including that run 1 has no `0x123`;
  * the band-only screen during the bar runs;
  * the pause on motion;
  * "Test Street" in the MICOM log;
  * the bus left on AppNavi's frames;
  * the report on the drive.

## 7. Status

| Part | State |
| :-- | :-- |
| Card (`tools/excursion23/`), host tests | done: `test_x23.py` 303 checks (after the §8 answer fix); py26_lint clean |
| Emulator E2E | **35/35** (2026-12-12, instance 9, overlay `navi_probe`, car timing). The real UISM staged the drive. GPS from AppNavi's own `SetGPSRawData` proved "parked". The steps ran in the order park, bar, trip, street, limit, warning. Every test frame reached the host's `can0`, run 1 had 24 `0x115` frames and no `0x123`, and the card sent on no other id. During the bar runs only the top band changed (below it 0.000). Motion (0x56E) during the trip restored AppNavi's frames and paused the test. The MICOM stand-in got `CAN-TP tp=0x49B len=23 opcode=0xF0 text="Test Street"`, and the clear followed. 114 frames sent, 0 refused, 0 CAN error frames, counters unchanged. The bus was left on AppNavi's `08000000000A00F0` / `000000C0FFFF0F64` / `FFFFFF00FFFF0F00` / `FFFC1F0FF30FFFFF`. The report was saved to the drive (`diff -rq` clean), nothing was left running, and the OEM map card was untouched. |
| Seen in that run | In the gap between the bar runs the card logged "paused: car moving" for 1.1 s and then ran the bar test again from the start (hence 114 frames, not about 90). No motion was sent then. The emulator has no `0x56E` until the host sends one, so "parked" rests on the GPS fix alone, and a fix older than 3 s proves nothing. The same rule applies in the car, where none of the three Excursion 22 runs paused (no GPS gap over 2 s). The pause is safe: frames restored, test repeated. The timeline's "car moving" wording also covers "no longer provably parked". |
| Drive folder | `build/images/excursion23_sd`, card 23.1 (`x23-2862ecf21082`, the build the 35/35 run tested) |
| Stick | `G80X18`, written 2026-12-12 20:13. The root `AppUpgrade`, `.lge.upgrade.xml` and `.ver` were replaced by Excursion 23's, and `g80x23/` was added. The copy was checked with `cmp` / `diff -rq` after `sync`, then the stick was ejected. `g80x18/`, `g80x20/` and `g80x22/` (with the Excursion 22 reports, already in `excursion22/`) were left as they were; without their `AppUpgrade` they are inert. |
| Car | **run 2026-12-13, clean** (§8) |

## 8. Car result (2026-12-13)

One run, `x23_20261213_160234` (copied to `excursion23/`, not in git). Parked (GPS), HUD on, no route.
All four tests ran and were answered; the run took 99 s.

| Test | Owner's answer | Meaning |
| :-- | :-- | :-- |
| bar | only run 2 | the HUD's approach bar needs `0x123` (24 `0x115` frames alone drew none; 48 with `0x123` did) |
| trip | 12.3 mi and 1:37 | the cluster draws `0x506`; b1-2 are binary hours and minutes; the distance layout is right |
| street | on the HUD | `F0` shows on the HUD, not on the cluster |
| limit | on both, 65 | `0x1E5` b7 = mph, drawn on the HUD **and** the cluster (owner confirmed again afterwards) |
| warning | no | |

**Safety:** 83 frames, 0 refused, 0 send failures, 0 CAN error frames, `can0` counters unchanged. Both
CAN-TP calls ok and the street text was cleared. The bus was left on AppNavi's idle frames, `0x1E5` on
`FFFC1F0FF30FFFFF` (AppNavi sent no limit of its own during the run).

**Ids first heard after the first send: `0C7 131 132 133 134 531`.** Not caused by the card. At 18.9 s
the head unit's own clock frame `0x12F` changed and the dash clock answered once with `0x0C7` (motor
status). At 20.0 s the head unit's AppInfo sent a climate command `0x034` and the climate unit answered
once with its status frames `0x531` and `0x131`-`0x134` (docs/49 §2.3-3.2). Both exchanges are on-change
traffic between OEM modules; the card sends only `0x115`/`0x123`/`0x1E5`/`0x506`.

**Summary-line bug (fixed after the run):** the summary said `speed limit drawn on: unknown`. `x15_ask`
writes the button "On both, 65" as `on-both,-65` (comma kept); the verdict table had `on-both-65`.
`verdict()` now drops commas, `x23_guide.answer_value` matches `x15_ask`, and a test checks every answer
as `x15_ask` writes it, plus the car's own answers. The recorded answers were right all along.

**Next for the relay (docs/43 §4.1j):** send `0x123` with the approach (b7 = metres × 100 / `near_m`, `64`
with no turn, AppNavi's restored on clear), and fill `0x506` from CarPlay's distance and time remaining
(binary h:mm), and send the phone's next street (`0x5202` 4 AfterManeuverRoadName) as CAN-TP `F0` (the
relay does not send `F0` yet; only the Excursion 22/23 cards did). `0x1E5` is left to AppNavi.
