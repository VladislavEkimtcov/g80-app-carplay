# 50. Excursion 22: cluster arrow check card (2026-12-11)

The CarPlay → HUD relay (`apps/carplay/cp_hud.py`, docs/43) puts its turn arrows on CAN `0x115`. In Excursion 20 the HUD drew all five test arrows as meant (docs/43 §4.1i). The instrument cluster sits on the same MM-CAN bus and receives the same `0x115`, but nobody has looked at it while the relay was sending. This card finds out whether the cluster shows the relay's arrows, what it needs if it does not, and whether it shows the next street name the way the factory navigation sends it. The goal is the owner's: the cluster should get the same CarPlay updates as the HUD.

Code: `tools/excursion22/`. Drive folder: `build/images/excursion22_sd` (`make_sd.sh`). Written to the `G80X18` USB stick (§7). It needs no iPhone.

## 1. What it answers

| Question | Why it is open | How the card answers it |
| :-- | :-- | :-- |
| Does the cluster draw the relay's `0x115` alone, with AppNavi idle? | Excursion 18: the owner saw cluster arrows while the **factory map** guided, so AppNavi's full set (`0x115` + `0x123` + `0x506`, plus CAN-TP text) works. The relay sends only `0x115`; the HUD needs nothing more (docs/43 §4.1i). The cluster was never asked. | Test `alone`: the car's own frame `0D00000C01F43040` (right, 500 ft) |
| If not: does it need AppNavi's `0x123` / `0x506`? | AppNavi sends `0x123` (turn proximity, b7 = 100 − progress) and `0x506` (b0 ≠ FF while a route is set) alongside `0x115`. The cluster may wait for them to switch to its navigation view. | Test `set`: `0x115` plus `123#000000C0FFFF0F20` and `506#2800030800000A00`, the exact frames AppNavi sent at the same instant at the 500 ft mark of a right turn (Excursion 18, drive 1) |
| If still not: does the HUD keep it off the cluster? | The owner's manual (as quoted on the web, 2017 G80): choosing turn-by-turn for the HUD means it no longer appears on the LCD. That contradicts the Excursion 18 answer, so it is tested, not assumed. | Steps `hud_off` / `hudoff` / `hud_on`: the owner turns the HUD off, the full set is shown again, the owner turns it back on |
| Does the cluster show the next street name under the arrow? | AppNavi sends it as CAN-TP `0x49B` opcode `F0` through the micom manager (docs/43 §4.1b). The relay does not send it yet; the phone gives the road name in its route guidance. | Test `street`: the arrow plus the text `Test Street`, sent with the D-Bus call and the framing AppNavi uses. The question also asks whether it shows on the HUD. |
| Does the cluster draw the engine's arrow kinds? | The HUD drew right, slight right, U-turn `1F`, roundabout `20` and exit `11` (Excursion 20). The cluster draws from its own icon set (docs/49 §8.1). | Test `kinds`: the five Excursion 20 frames in turn, 3 s each, asked only if the cluster drew an arrow at all |
| Does the cluster or the bus object? (safety) | Excursion 20: 0 error frames, warning answer "not sure". | CAN error frames and `can0` counters watched all the time, bus ids first heard after the first send, the warning question |

## 2. What the owner does (the card commands it, docs/31 §5.9)

A FAT32 USB drive goes in the centre-console port; the OEM map card stays in the dash. **Update** starts the card (`.lge.upgrade.xml` version + 1, `-USB`, as Excursions 13, 18 and 20). Every instruction is the x18 band (`x18_strip.py`, 1280×88 over the status bar). Questions are full-screen windows: the owner looks at the cluster then, so it does not matter what they cover. The HUD steps use the band only, with a green **DONE** button in it, and open no window: if the HUD setting turns out to be on the head unit's screen rather than the cluster's menu, nothing covers it.

| Step | Text on screen | Time | Detected by the card |
| :-- | :-- | :-- | :-- |
| intro | `G80 cluster arrow check` (band: "About 6 minutes, parked. Look at the cluster.") | 8 s | — |
| park | `Park in P with the engine running` | 30 s | a fresh GPS fix ≤ 100 cm/s or 0x56E speed 0 (as docs/48 §3) |
| — | `Is the car parked in P?` (only if nothing can measure it) | 12 s | the answer; motion still stops everything |
| cancel0 | `Cancel the route on the map` (only if the map guides) | 30 s | AppNavi idle ≥ 4 s; otherwise every test is skipped |
| alone | `Look at the cluster now`, then **What does the cluster show now?** while the frame stays | 4 s + 12 s | — |
| set | the same, with the companions (only if `alone` drew no arrow) | 4 s + 12 s | — |
| hud_off | `Turn the HUD off, then touch DONE` (only if `set` drew no arrow) | 49 s | DONE in the band |
| hudoff | `Look at the cluster now` + the question (adds "The HUD is still on") | 4 s + 12 s | — |
| street | `Look at the cluster now` + **Where do you see TEST STREET?** (cluster / HUD / both / nowhere) | 4 s + 12 s | the D-Bus call's result (no call, no question) |
| kinds | `Watch the cluster: five arrows in turn` + **Did the cluster show five different arrows?** (only after an arrow) | 19 s + 12 s | — |
| hud_on | `Turn the HUD back on, then touch DONE` (only after hud_off) | 49 s | DONE in the band |
| warning | **Did any new warning light or message appear?** | 12 s | — |
| — | (car moves during a test) `Stop the car to go on` | 30 s | standing still again: the test is shown again |
| end | `Finished. Remove the USB drive.`, or `Finished. Turn the HUD back on.` if DONE never came after hud_on | 12-15 s | — |

* **At most 6 questions.** The longest path is alone, set, hudoff, street, kinds, warning. The warning question is always kept: the counter keeps one place for it. "parked" is asked only when nothing measures it.
* **Unattended** (parked, nobody there): the longest path with every question and DONE timing out (alone, set, hud_off, hudoff, street, hud_on, warning), about 5 minutes, then the report. The end screen reminds about the HUD, because hud_off was shown.
* **Time allowance** follows AGENTS.md: 4 s reading + the action. Changing the HUD setting through the cluster's menu with the steering-wheel keys is given 45 s.

## 3. Safety

Every CAN frame goes through `x22_run.Guard`:

* **Ids `0x115`, `0x123`, `0x506` only.**
  * `0x115` in the shapes the car or the engine produce, as Excursion 20: kinds `08 0D 43 46 70 72 03` and the HUD-drawn `1F 20 11`. b1-2 = 0, b3 a multiple of 3 below 48, a known unit, a bar ≤ A or F, a tenth ≤ 9.
  * `0x123` and `0x506`: exactly one frame each, the bytes AppNavi itself sent (§1).
* **At most 300 frames** per run, at least 0.15 s apart on each id. AppNavi itself sends its three ids within 2 ms.
* **Only while standing still and while the map has no route.** Same senses as Excursion 20: 0x56E and the eavesdropped GPS speed; AppNavi's `0x115` kind or `0x506` b0. The card's own `0x506` echo is told apart by id and bytes.
* **Stops for good** on any CAN error frame, any `can0` error counter rise after the first send, 3 failed writes, or STOP.
* **Restores AppNavi's own frames** on every id the card touched:
  * when the tests end, the car moves, STOP is pressed, the card ends, crashes or gets SIGTERM;
  * the frame is AppNavi's last one, or its idle frame as the car sent it (`08000000000A00F0`, `000000C0FFFF0F64`, `FFFFFF00FFFF0F00`);
  * a restore may send only a frame AppNavi sent on that id.
* **CAN-TP (new in this card): one OEM D-Bus method**, `LgeDBus_CANTPSendMsg` on `com.lge.car.micom` `/Dtc`, the call AppNavi makes for its next street.
  * `x22_bus.py` (as meego, on the session bus) makes it. It accepts only two payloads (`x22_guide.tp_ok`): the test street `049B 17 F0 'Test Street'` and AppNavi's own clear `049B 03 F0 00 00`.
  * At most 12 calls, at least 1 s apart.
  * The same interface has DTC-clear and MOST-reset methods; the code never names them, and a test checks that.
  * The street text is cleared after its question, when the car moves, and at the end. The report says whether the clear went out.
* The D-Bus listener is the car-proven one: match rules and a filter that swallows calls not addressed to it.
* The card never opens `/dev/micom` or `/dev/ttyPCH1` and never writes `/navi`. It writes only `/tmp/g80x22`, `/log_data/g80x22` and the drive's `g80x22/reports/`. Nothing it sends is stored by the head unit or the cluster as far as known; a restart undoes the rest.

**What could still go wrong:**
* A wrong or blank arrow, or a stray "Test Street", on the cluster or HUD for up to a test's ~30 s.
* With the HUD turned off, the owner must turn it back on. The step, and if needed the end screen, says so.
* Whether the cluster logs a fault for a frame it does not like is unknown. The warning question and the new-id list are there to notice it.

## 4. What it records (`g80x22/reports/x22_<stamp>/`)

| File | Content |
| :-- | :-- |
| `SUMMARY.txt` | SAFETY (frames sent / refused, why sending stopped, error frames, `can0` counters, new bus ids, CAN-TP calls and whether the street was cleared, the warning answer); TESTS (answer and re-sends per test, HUD steps); WHAT IT MEANS (the verdict, §5); STEPS; `RESULT` line |
| `facts.txt` | the numbers, plus `draws_0x115_alone`, `needs`, `street_on_cluster`, `street_on_hud`, `cluster_kinds`, `hud_back_on` |
| `answers.txt`, `guide.txt` | the owner's answers; every step's outcome and reason |
| `sent.txt`, `tp.txt` | every CAN frame the card sent (time, sender, id, bytes); every CAN-TP request and its result |
| `can.log` | every `can0` frame with T/R direction (x18 format) |
| `bus_cantp.txt` | AppNavi's and the card's `0x49B` CAN-TP calls as seen on the session bus (other senders only counted, never their text) |
| `timeline.txt`, `gps.csv`, `bus.log`, `snap_start.txt`, `snap_end.txt` | as Excursion 20 |

## 5. Turning the result into the relay

* `alone` = right arrow: the shipped relay already feeds the cluster. Nothing to change for the arrows.
* `set` = right arrow (and `alone` not): the relay must also send `0x123` (b1-2 = distance / 10, b7 = 100 − progress, docs/43 §4.1c) and a route-shaped `0x506` while it shows an arrow. It must restore AppNavi's own frames on clear, as it does for `0x115`. This is a relay change with its own emulator test before any car run.
* `hudoff` = right arrow (and neither before): the cluster shows turn-by-turn only while the HUD does not. The relay needs no change; the owner chooses where the arrows go in the HUD setting. Write that in spec 80.
* No arrow anywhere: the cluster needs something the car did not show us. A capture of the cluster's navigation view with the factory map (which page, which frames) comes next.
* `street` on the cluster or the HUD: the relay can send the phone's next road name as CAN-TP `0x49B` `F0` (docs/43 §4.1a, "a later relay version"). Like the card, it would make the one `LgeDBus_CANTPSendMsg` call per change, capped at 32 characters, and clear it when guidance ends or AppNavi takes over. "Nowhere" means the text needs AppNavi's companion frames or a page that was not shown.
* `kinds`: "five different" means the cluster draws the engine kinds like the HUD; "always the same arrow" means it draws only from b3 or only the plain turn. Either way, the relay's `FRAMES_CAR` stays as it is for the HUD.

## 6. Tests

* `python3 tools/excursion22/test_x22.py`: 189 checks, about 45 s. It covers:
  * the owner texts and time budgets, and the at-most-6-questions rule on the longest path;
  * the frames against the shipped encoder, Excursion 20 and the car;
  * the CAN-TP framing, checked against the car's (length = 1 + 2n, the clear `049B03F00000`), and the two allowed payloads;
  * every Guard refusal, including per-id rate and restore only on the id AppNavi used;
  * the bus side's `TpGate`;
  * motion and navigation sensing, including the card's own `0x506` echo;
  * the verdict, and that no restore repeats a frame already on the bus;
  * whole runs on a simulated bus with a stand-in for `x22_bus.py`: arrow from `0x115` alone; needs the set; needs the HUD off; nobody there; car moving during the street test; CAN error frame; map guiding at the start; nothing measurable; no session bus; STOP.
* `make_sd.sh` runs the tests above, plus `test_cp_hud.py`, `test_x18.py` (the band) and py26_lint of every file on the drive.
* `G80_INSTANCE=9 tools/excursion22/emulator_e2e.sh --boot`:
  * Setup: the real AppNavi with the OEM map card, the real UISM staging the drive, the real D-Bus and micom manager, the MICOM stand-in decoding CAN-TP (SHIMS M10). The touch questions are answered by a stand-in along the longest path. The band's DONE is tapped through the web panel's touch input.
  * The host plays the owner: 0x56E motion during `set`; a screenshot during the HUD-off step; no tap in the HUD-back-on step.
  * Checks: the frames on the host's view of `can0`; "Test Street" in the MICOM log; the HUD step in the top band only; the end screen's HUD reminder; the bus left on AppNavi's frames; the report on the drive; nothing left running. Results in §7.

## 7. Status

| Part | State |
| :-- | :-- |
| Card (`tools/excursion22/`), host tests | done: `test_x22.py` 189 checks; py26_lint clean (9 files) |
| Band DONE button (`tools/excursion18/x18_strip.py`, optional 4th argument) | done; without it the band is unchanged (`test_x18.py` 83 checks) |
| Emulator E2E | **36/36** (2026-12-11, instance 9, overlay `navi_probe`, car timing). The real UISM staged the drive. GPS from AppNavi's own `SetGPSRawData` proved "parked". Steps ran in the order alone, set, hud_off, hudoff, street, kinds, hud_on, warning. All seven test frames reached the bus (`0x115` ×5 kinds, `0x123`, `0x506`), and the card sent on no other id. Motion (0x56E) restored AppNavi's frames and paused the test. During the HUD-off step only the top band changed (below it 0.000), and a real tap on the band's DONE was detected. With no tap in the HUD-back-on step, the end screen said `Finished. Turn the HUD back on.` The MICOM stand-in got `CAN-TP tp=0x49B len=23 opcode=0xF0 text="Test Street"` through the real micom manager; the clear followed. 25 frames sent, 0 refused, 0 CAN error frames, counters unchanged. The bus was left on AppNavi's `08000000000A00F0` / `000000C0FFFF0F64` / `FFFFFF00FFFF0F00`. The report was saved to the drive (`diff -rq` clean), nothing was left running, and the OEM map card was untouched. |
| Fixed during the emulator runs | The first run's "before" screenshot caught the OEM start-up disclaimer, which UISM replaces with Home when the update starts: the shot is now taken at the first test. A restore at the card's end re-sent an idle frame already on the bus: restores now skip a frame that is already there (host check added). |
| Drive folder | `build/images/excursion22_sd`, card 22.1 (`x22-a79c2c3368b3`, the build the 36/36 run tested) |
| Stick | `G80X18`, written 2026-12-11 23:40: the root `AppUpgrade`, `.lge.upgrade.xml` and `.ver` replaced by Excursion 22's, `g80x22/` added. Checked with `cmp` / `diff -rq` after `sync`, then ejected. `g80x18/` and `g80x20/` (with the Excursion 20 report, already in `excursion20/`) were left as they were; without their `AppUpgrade` they are inert. |
| Car | run 3 times 2026-12-12, results in §8; reports in `excursion22/` (not in git) |

## 8. Car results (2026-12-12)

Three runs within 5 minutes, parked, engine on, the map card in the dash, no route, no phone. The
reports are `excursion22/x22_20261212_171835`, `…_172001` and `…_172258`.

| Run | alone | with `0x123`+`0x506` | HUD off | street (`F0`) | kinds |
| :-- | :-- | :-- | :-- | :-- | :-- |
| 1 | right arrow, 500 ft | (skipped: arrow seen) | (skipped) | on the HUD | five different |
| 2 | no arrow | no arrow | no arrow | nowhere | (skipped) |
| 3 | no arrow | no arrow | other picture | nowhere | (skipped) |

**Reading [owner, 2026-12-12]:** the cluster shows no turn arrows. In run 1 the owner answered for the
HUD, then looked at the cluster in runs 2 and 3. On a short drive with the built-in map, the cluster
showed the whole trip (distance and time to the destination). The HUD is the more precise of the two.
Run 3's "other picture" with the HUD off was most likely that trip view: the card's `0x506`
(`2800030800000A00`) means 0.8 mi and 3 min (docs/43 §4.1j).

**The street test was wrong in runs 2 and 3.** The card sent `F0` after the HUD-off step and before
"turn the HUD back on", so "nowhere" in those runs tells us nothing. Run 1 (HUD on) is the result: the
HUD shows the next street from CAN-TP `F0`. A later card must test the street before the HUD-off step. (Excursion 23, docs/51, has no HUD-off step.)

**Safety, all three runs:**
* 9, 12 and 12 frames sent, none refused;
* no CAN error frames, and the `can0` counters were the same at the start and the end;
* the CAN-TP calls were the street and its clear;
* the warning answer was "no" each time;
* the only new id heard was `0x5D7`, the trip computer.

**What it changes:** the relay's arrow is for the HUD only. The cluster can take the trip (distance and
time) from `0x506`, which CarPlay also sends (docs/43 §7).
