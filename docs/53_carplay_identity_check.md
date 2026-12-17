# 53. Excursion 25: CarPlay with its own pairing identity and a made-up black clip

Status: **built 2026-12-13; host tests and emulator E11 (simulated phone, 38/38) pass (§6); car run pending.**
Code: `apps/carplay/cp_engine.py` (class `X25`), `tools/excursion8/x8_receiver.py` (`Store`),
`tools/excursion15/make_prewarm.py synth`, card `tools/excursion25/make_x25.sh`.
Plan context: `SPLIT_PLAN.md` B3, B4, T0.4 (the public CarPlay app must ship nothing of the owner's).

## 1. Why

Until now every CarPlay build shipped two things that came from the owner's car and iPhone:

* **B3, the pairing identity.** `data/state_seed/` held the Excursion 8 identity seed, peer list and
  attempts. Every user would have had the same accessory identity, and the owner's pairing would leak.
  The receiver's AirPlay device id was also fixed for everyone (`0A:47:38:30:00:01`).
* **B4, the pre-warm clip.** `data/prewarm.h264` was cut from the Excursion 8 capture of the owner's
  iPhone (its opening black pictures). It is fed to the hardware decoder before the role switch, so MIX
  is awake when the phone's stream starts (the Excursion 14 link drop, docs/13 §19.5).

## 2. What changes in the app (what T2.1 takes over)

* **Identity per car.** `x8_receiver.Store` makes a new identity when `state/` has none: the device id
  first (`state/device_id.txt`, a random locally administered unicast MAC, first byte `xxxxxx10`), then
  the 32-byte seed. The device id is the `/info` deviceID, the `_airplay` TXT `pi`, the pairing
  identifier and x6's mDNS device id. An identity made before this (seed but no `device_id.txt`) keeps
  the old fixed id, so a phone that paired with it still knows it. `data/state_seed/` now holds only
  `setup_codes.txt` (3939). The first pairing with each phone costs about 2.5 s once (docs/13 §19).
* **Made-up clip.** `make_prewarm.py synth`: ffmpeg's libx264, 30 black 1280x720 pictures (one IDR,
  then P), High profile level 3.2, CABAC, 8x8 transform, 4 reference frames, no B pictures, full-range
  BT.709. That is the iPhone's SPS/PPS (dumped from the capture) except `pic_order_cnt_type` 2
  instead of 0 (x264 always uses 2 without B pictures) and timing info present. x264's version SEI is
  stripped. 1582 bytes; the same bytes on every run with the same ffmpeg (md5 `8da0c098...`).
  `build.sh` needs the Excursion 8 capture only for `G80_CARPLAY_SIM=1` builds now.

Open question for the car: **does MIX take POC type 2?** If not, the fallback below keeps CarPlay working
and the next step is a clip with one B picture (POC type 0) or a hand-built SPS.

## 3. The check (config `X25=1`, Excursion 25 card only)

Once per card. Nothing for the owner to do but use CarPlay as usual.

1. **Arm** (first engine start): `Documents/carplay/state/` moves to `state_x8/` (kept; `state_x8_<time>`
   if that exists) and only its `setup_codes.txt` comes back, so the receiver makes a new identity.
2. **Watch each session.** From the session start to the first picture the app screen and the picture
   show `CarPlay check: new pairing, please wait...` / `Step 1 of 1   Leave the iPhone plugged in.   N s`
   (90 s, `cp_proto.X25_STEPS`). The step starts only after `connecting` went out (the app's
   jump-to-front on the first picture needs that word).
   * **identity:** the first picture with a new identity in `state/` (`device_id.txt` + seed) = pass, with
     the device id, the setup code that worked and the peer count in the report. A picture without a new
     identity, or two sessions past the role switch with no picture, = fail.
   * **clip:** a pre-warm in front that counted `PREWARM_PICS` (5) decoded pictures = pass. Fewer = fail,
     and later sessions use `data/prewarm_phone.h264` (the old clip, on this lab card only).
     A session that started with CarPlay not in front has no pre-warm: judged at a later session.
   * **link:** 30 s of picture after the first one is noted (`link held`), or how the session ended.
3. **Safe ends.** An identity fail puts the old `state/` back (the tried one is kept as
   `state_x25_<time>`), so the car pairs exactly as before. A unit restart during a check session
   (ignition off, a crash) before the identity was judged counts as a fail with the same put-back.
   `x25_RUNNING` marks a session past the role switch; `x25_state` keeps the verdicts across engine starts.
4. **Report:** `Documents/carplay/trial/x25_<time>.txt` (result line, verdicts, every check line) and
   `x25_DONE`. Progress lines are also in `carplay.log` (`check: ...`). The card also has `REPORT=1`
   (receiver logs: pair-setup, pair-verify, `LOG_SECS=600`) and `UNIT_LOGS=1`.

After a pass the car keeps the new identity for good (the normal build behaves the same).

## 4. The card

`tools/excursion25/make_x25.sh [out-dir]` (default `build/images/excursion25_card`): runs test_carplay and
the x8 selftest, builds the cartridge (not armed), keeps carplay, durak, q20, adds `X25=1 REPORT=1
LOG_SECS=600 UNIT_LOGS=1` to carplay's shipped config and `data/prewarm_phone.h264`, and checks: config
parses, `state_seed` holds only `setup_codes.txt`, no `data/sim`, `prewarm.h264` passes `check` and is not
the phone clip, the engine has the check and the receiver the per-car id. Copy `out-dir/g80apps/` over the
card's `g80apps/` (launcher and shell unchanged: no install needed).

## 5. Tests

* `x8_receiver.py selftest` (`selftest_device_id`): a new store gets a random locally administered id kept
  with it; two stores differ; an identity without `device_id.txt` keeps the old id and writes nothing.
  Python 3 and 2.7; py26_lint.
* `test_carplay.py` (`test_engine_x25`, real engine through cp_root.sh with the fakes, Python 3 and the
  engine on 2.7): pass (old pairing in `state_x8`, new in `state`, setup codes carried, report, DONE,
  not re-armed on the next start); a picture without a new identity (fail, put back, tried one kept); two
  sessions without a picture with a clip that counted 2 of 5 (the second session pre-warms with
  `prewarm_phone.h264`; fail, put back, `x25_RUNNING` cleared); a unit restart during a session (fail, put
  back, not repeated). Step text against the length rules.
* Emulator: `apps/tools/emulator_e2e.sh E3 E11` (instance 1). The simulated phone does not pair, so E11
  runs the put-back path on the unit's own Python 2.6. Result: §6.

## 6. Results

**Emulator 2026-12-13 (instance 1, `apps/tools/emulator_e2e.sh E3 E11`): 38/38 PASS, 0 UISM hangs**
(evidence `scratch/apps_e2e/20261213_230520/`). E3 installed the Apps launcher the owner's way; E11 with the
SIMULATE CarPlay from its tile, nobody touching anything: armed (stand-in pairing moved to `state_x8`), the
step on the app screen (engine `state test CarPlay check: ...` lines; the emulator's screenshots of the video
overlay are black, as always), picture 7 s after the session start, the simulated receiver's store made
`EE:C0:17:C5:FF:03` on the unit's Python 2.6 (random, locally administered), identity FAIL as expected (the
simulated phone does not pair) -> stand-in pairing back in `state/` (byte for byte), the tried one in
`state_x25_*`, report + `x25_DONE` on the card, no `x25_RUNNING`; Stop CarPlay left no engine, receiver, role
switch or viewer; opened again: not re-armed. Not covered in the emulator: a real pairing and the pre-warm
(no phone, no MIX): car only.

**Car 2026-12-16 (owner's drives, card G80X24): identity PASS, clip PASS.** Report
`trial/x25_20261216_175941.txt`, copy in `~/Downloads/NaU/x25_results_20261216/`. Session 1: pre-warm with
the made-up clip (POC type 2) decoded 6 pictures in 4.7 s (5 needed: MIX takes it), then the USB link dropped
18 s in, before any pairing (carrier lost; the owner: a bad cable, the phone asked nothing). Session 2: pair-setup with code 3939, picture 9 s
after the start, a new random device id (the car's own: kept in its report, not published); the USB link dropped again 9 s after the picture (`USB disconnect`,
the cable), and the check ended 24 s after the picture. Pair-setup is silent on the iPhone: no prompt, no
new "Welcome to CarPlay" (owner). The old pairing stays in `state_x8`. Later sessions on the new identity (pair-verify against `state/`, which holds only the new pairing): picture 9 s
after the start, pre-warm 7 pictures in 3.5 s, one 15 min drive ended by the owner (app-closed). T2.1 is
unblocked. Owner: the step text now reads "new pairing, please wait..." (it said "nothing to do").
