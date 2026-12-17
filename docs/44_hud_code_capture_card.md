# 44. Excursion 18: capture the factory HUD / cluster turn-arrow codes (2026-12-06)

The CarPlay → HUD relay (`docs/43`) knows the *layout* of AppNavi's `0x115` frame from the
disassembly, but not the *values*: which turn code means which arrow, the status byte while guiding,
the unit nibble, and whether anything else must be on the bus first for the HUD to draw an arrow (a
"priming" frame such as `0x506`, `0x1E5`, `0x197`, the cluster's `0x5D7`). The emulator cannot
produce them, because AppNavi never guides there (`docs/43` §4.1a). This card measures them in the
car with the factory navigation doing the guiding. It is `docs/40` Phase B, built.

Code: `tools/excursion18/`. Drive image: `build/images/excursion18_sd` (`make_sd.sh`).

## 1. What the owner does (the card commands it, docs/31 §5.9)

A FAT32 USB drive in the centre-console port, the OEM map card left in the dash slot. **Update** →
the card starts (as the excursion 13 GPS drive: `.lge.upgrade.xml` version + 1, `-USB`).

| Step | Text on screen | Time (4 s reading + action) | Detected by the card |
| :--- | :--- | :--- | :--- |
| intro | `G80 HUD arrow capture` (band, "pick a destination 5 to 10 minutes away") | 8 s | — |
| 0 | `Cancel the route on the map` — only if a route runs at the start | 30 s | guidance off ≥ 4 s |
| 1 | `Press MAP and set a destination` | 150 s | guidance on |
| 2 | `Drive the route on the map` (band shows `Arrows seen: n`, STOP button) | 1500 s | arrival (guidance off ≥ 4 s), or STOP |
| 3 | `Cancel the route on the map` — only if still guiding after step 2 | 30 s | guidance off ≥ 4 s |
| ask | ≤ 5 touch questions, only after a guided route (HUD arrows? cluster arrows? HUD distance? street names? HUD arrows match the map?) | 12 s each | — |
| end | `Finished. Remove the USB drive.` (band) | 12 s | — |

**Nothing covers the map while the owner uses it** (owner, 2026-12-06: "nav controls are all in the
center"; earlier cards' centred pop-ups ate taps). Every screen except the closing questions is one
band, `x18_strip.py`: 1280×88 at the top of the front display, inside dhavn_wm's 93 px status bar,
never grabbing; two lines (instruction in Sans Bold 22, then step / countdown / `Arrows seen` in 16),
a STOP button at the right during the drive. AppNavi's controls (car screenshot, excursion 13: the
compass / Nav volume / zoom column at the left edge from y ≈ 100, `Menu` / search / street bar at the
bottom, the map in between) stay uncovered. The intro, "Plug the USB drive back in" and the closing
screen use the same band; there is no centred window on this card. The touch questions are full screen,
but only after guidance has ended (arrival or STOP) and for at most 5 × 12 s. "Guidance on" is either signal: AppNavi's own `0x115` with
a non-zero turn code or a status other than its idle values (`08`, `09`, `0A`, `03`), or AppNavi's
`[PosShare]SetETAInfo remainTime:…, remainDist:N` log line with `N > 0` (car-proven line, excursion
13: one per second). Unattended: no route → ends after about 3 minutes with a complete report;
a route already running and nobody there → ends after at most about 27 minutes.

## 2. What it records (report `g80x18/reports/x18_<stamp>/` on the drive)

| File | Content |
| :--- | :--- |
| `can.log` | **every frame on `can0`**, candump `-L` format + `T` (sent by a process on the HU: the CAN core's local loopback, `MSG_DONTROUTE`) or `R` (came from the bus through the MICOM). Error frames too (this socket only). |
| `timeline.txt` | card events: new CAN ids, each new `0x115` (status, code), guidance on/off, ETA changes, screenshots with the `0x115` at that moment, owner steps |
| `shots/sNNN_<status><code>.png` | the front display at every new `0x115` (status, code) while guiding, at guidance on/off, every 90 s while guiding (≤ 80). **The map's own arrow names each code.** The band hides during a shot. |
| `bus_cantp.txt` | AppNavi's `LgeDBus_CANTPSendMsg` payloads (CAN-TP id `0x49B`, `F0` crossing name / `F4` destination, UTF-16LE): the HUD/cluster text route. Other senders are only counted (phone and media text never kept). |
| `bus_eta.txt`, `bus_tally.txt` | AppNavi → MOSTManager `SetETAInfo` changes; every call AppNavi made and every call to `com.lge.car.micom` (counts) |
| `navi_log.txt` | AppNavi's log.log lines (ETA lines deduplicated) and any line about hud / cluster / CAN-TP / qcan |
| `snap_{start,guiding,off,end}.txt` | the CAN infrastructure: `ip -d -s link can0`, `/sys/class/net/can0/statistics`, `/proc/net/can/{stats,rcvlist_*}` (which ids each socket listens for), `/proc/net/can-bcm/*` (**periodic transmit jobs**, with the owning process by socket inode), CAN-socket counts per process, AppNavi / UISM command lines, the variant store (`uish.db`, read from a copy: `variant.hud`, `variant.AdvancedCluster`), micom module parameters |
| `guide.txt`, `facts.txt`, `answers.txt` | step outcomes with reasons; guided / codes / shots; the owner's touch answers |
| `SUMMARY.txt` | `x18_cap.py analyze`: per-id table (direction, count, period, distinct payloads, DLC); the `0x115` table by (status, code) with b3 / distance range / unit nibble / b6 and the screenshots; the `0x115` sequence with the ETA; **every payload change of any id 15 s around guidance start and end** (the priming question; counter ids such as `0x11F` listed once); every change of `0x123`/`0x1E5`/`0x506`/`0x197`; the frames from the bus; decoded CAN-TP texts; profile hints for `apps/carplay/hud_profile.txt` |

`x18_cap.py analyze <report>` re-runs the analysis on the Mac.

## 3. Safety

* The CAN reader (`x18_cap.CanReader`) has no send path: one `CAN_RAW` socket, no filter, read with
  `recvmsg`. A socket that reads too slowly drops only its own frames. The car's `can0` carries tens
  of frames per minute to the HU (excursions 1/2: RX 41-44, TX 71-606 since boot), so the loop idles.
* D-Bus: match rules and a filter only, which returns HANDLED for every method call not addressed to
  it (as `gpslisten.py`, car-proven). No OEM method is called.
* Never opens `/dev/micom` or `/dev/ttyPCH1`, never writes `/navi`, `uish.db` is copied before it is
  read. Writes `/tmp/g80x18`, `/log_data/g80x18` (the report, until it is on the drive) and the
  drive's `g80x18/reports/` (remounted read-write only while copying, checked with `diff -rq`).
* One run at a time (`/tmp/g80x18/worker.pid`). Every step is timed; a run with nobody there ends.

## 4. Turning the result into the relay profile

1. Open `SUMMARY.txt` → `0x115 (TBT) by (status, turn code)`; for each code open its screenshot and read
   the arrow AppNavi drew. Write `code.<kind>=0x....` into `apps/carplay/hud_profile.txt` (kinds:
   `cp_hud.KINDS`), `status_guiding` from the profile hints, `unit.*` from the unit nibble next to the
   distances (the ETA column and the shot's distance text give the unit).
2. The priming windows say whether AppNavi changes `0x506` / `0x1E5` / `0x123` / `0x197` when a route
   starts and ends. If it does and the owner's answers say the HUD showed arrows, the relay must send
   those frames too (`docs/43` §4.2): add them to `cp_hud.py` before `HUD=1`.
3. `R` frames (`0x5D7`, `0x531`, anything new) are the cluster / HUD talking back.
4. Update `docs/39` §4, `docs/43` §4.2/§6 and this document with the measured facts.

## 5. Tests

* `python3 tools/excursion18/test_x18.py` (`X18_TEST_PY=<python2.7>` also runs the self-test there):
  self-test, owner texts (≤ 8 words / 60 characters) and time budgets, the step runner (unattended,
  route + arrival, route already running, STOP while guiding), every screen in the band (< 93 px, no
  centred window, no grab, line 1 ≤ 60 characters), a whole capture loop on a simulated bus
  and log through to `SUMMARY.txt`, the no-send / no-device / no-`/navi` rules, py26_lint of every
  file on the drive, `make_sd.sh`.
* `G80_INSTANCE=9 tools/excursion18/emulator_e2e.sh` — real UISM / AppNavi / micommanager, OEM map
  card, the emulator `can0` (SHIMS R14/H15). AppNavi does not guide in the emulator, so
  `apps/carplay/cp_hud.py demo` in the guest stands in for it (a local process sending guiding
  `0x115` frames with test codes); the host injects a `0x5D7` from the bus. A host screendump before
  the card and one during the route step must differ in the top 88 px (the band) and not below the
  status bar (y 96-719). Results in §7.

## 6. Not known until the car run

* Whether the car's `micomspi` netdev loops sent frames back to other sockets the way the CAN core
  does for drivers without `IFF_ECHO` (the emulator's does). If the report has no `T` frames, the
  `0x115` codes are missing from `can.log` and only the ETA signal, the screenshots and the CAN-TP
  text remain; `snap_*.txt` (`/proc/net/can/stats` transmit counts) then shows whether AppNavi sent.
* Whether AppNavi's guidance panel is in the screenshot (excursion 13's car screenshots show the map,
  so the method works; where the arrow panel sits while guiding is not known).
* AppNavi has a route simulation (`GVwClusterLogSimul`, `VMapView::GSimul` with cluster prev/next
  controls, `SIMUL_SPEED_*` strings) that would give every code while parked, but no menu path to it
  is known, so the card does not ask for it.

## 7. Status

| Part | State |
| :--- | :--- |
| Card (`tools/excursion18/`), host tests | done: `test_x18.py` 83 checks (Python 3; self-test also on 2.7) |
| Emulator E2E | 29/29 (instance 9, overlay `hud_e2e`, 2026-12-06): the step band in the top 88 px only (host screendump: nothing below the status bar changed, an OEM dialog's buttons stayed reachable), route and arrival detected from the stand-in's frames, 5 codes, `0x115` marked T and the injected `0x5D7` R, 7 screenshots named after the code shown, BCM sockets resolved to their owners (UISM, AppInfo, AppMediaPlayer, AppIBox, AppNavi, AppRadio, AppStandBy), 30 AppNavi CAN-TP `0x49B`/`F4` calls decoded, questions time out to no-answer, report saved and verified on the drive; unattended run ends by itself with no questions; map card untouched. Stand-in: SHIMS 5.10 |
| Car | 2026-12-07: two drives, both complete (route and arrival detected, report saved, all questions answered). `T`/`R` works on the car. Results: `docs/43` §4.1b. The first `SUMMARY.txt` grouped `0x115` by bytes 1-2, which the car leaves at 0; `x18_cap.py analyze` now groups by byte 0 (kind) and byte 3 (direction) and decodes AppNavi's `F4` text (one byte after the opcode). Guidance flipped off/on at each recalculation (AppNavi resets the ETA to 0 for a second and sends `0A`), costing screenshots but not the arrival detection (4 s rule). |

Fixed during the emulator runs: queued screenshots were dropped when the route ended (now taken
before the card finishes, each named after the code on screen at that moment); the worker wrote its
last log lines into the report after copying it, so the drive's copy differed (the report is now
final once `DONE` is written). The intro and closing screens were a centred 1100×320 window that ate taps on the map, and the
step strip was 112 px (19 px into AppNavi's area): all are now the 88 px band (§1). The stand-in's
`cp_hud.py` timer thread could wake during Python 2 shutdown (`'NoneType' object is not callable`);
`Relay.stop()` now joins it.
