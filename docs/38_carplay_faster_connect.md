# 38. CarPlay: connecting faster (ideas, 2026-12-04)

Owner, 2026-12-03: "the startup sequence is taking a while, likely a remnant of the prototype." This file
collects ideas for a shorter time from **plug-in to picture** in the Apps CarPlay app (`apps/carplay/`,
spec `apps/specs/80_carplay.md`). **Built 2026-12-05 (host-tested, not yet in the emulator or the car):**
§3 timing line, §2.1, §2.2, §2.3 (receiver part); see §5. The rest is not built. Numbers marked *measured* come from the
excursion 15 car run (2026-11-26 23:02, `~/Downloads/NaU/x15_results_20261126/`, docs/13 §20.4); the app
itself has no car timing log yet, so its totals are *estimated* from its code plus those measurements.

## 1. Where the time goes today

The app's session is a serial chain (`cp_proto.EngineCore` + `cp_engine.Session.step`). Every stage waits
for the one before it:

| # | Stage | Time | Kind | Source |
|---|---|---|---|---|
| 1 | iPhone seen on the bus → `PLUG_SETTLE` | 4 s | fixed wait | config, "the car's own iPod check finishes first" |
| 2 | viewer process start (Python + PyGTK import, window) | ~1 s | startup cost | estimated |
| 3 | pre-warm: black clip fed to the MIX decoder (`PREWARM_SECS`) | 4 s (+~2 s until `done`) | fixed wait | *measured* "prewarm: done after 6s" |
| 3a | decoder restart after the 720 clip (new with `PHONE_H=624`, 2026-12-03) | ~0.5-1 s | startup cost | estimated |
| 4 | `PREWARM_SETTLE`: watch that the phone stays on the bus | 8 s | fixed wait | config; an excursion 15 experiment (H1) |
| 5 | receiver start (Python imports, chip certificate read) → `ready` | ~1-2 s | startup cost | *measured* ~2 s |
| 6 | role switch: phone leaves the bus → gadget up → `ncm0` carrier | 1.4 s | protocol | *measured* (roleswitch session.txt) |
| 7 | iAP2: detect, MFi certificate + challenge (chip signs 0.34 s), identification | ~1.0 s | protocol | *measured* rx 2.7 → 3.5 s |
| 8 | link-local address, mDNS, connect-out `200 OK` | ~1.3 s | protocol | *measured* rx 3.5 → 4.8 s |
| 9 | pair-verify (2 × ~0.23 s), auth-setup (chip signs, 0.60 s) | ~1.2 s | protocol | *measured* rx 4.86 → 6.0 s |
| 10 | SETUP, `/info`, RECORD, event channel, `modesChanged` | ~1.9 s | protocol (phone) | *measured* rx 6.0 → 7.9 s |
| 11 | screen stream SETUP → first video frame decrypted | 0.15 s | protocol | *measured* rx 7.93 → 8.07 s |
| 12 | MIX decode + engine/viewer polling (5 Hz) | ~0.3 s | startup cost | estimated |

**Estimated total ≈ 26 s, of which 16 s (stages 1, 3, 4) are fixed waits** carried over from the excursion
15 card, where they were experiments, not requirements. The protocol part (stages 6-11, ~7 s) is the floor
unless the phone side gets quicker; most of it is the phone's own pace.

## 2. Ideas, ranked (biggest gain per risk first)

### 2.1 Drop `PREWARM_SETTLE` (8 s → 0-1 s) — gain ~7-8 s, low risk

The 8 s settle existed to *observe* H1 (does starting the MSVDX decoder knock the phone off the bus?). H1 is
settled: both pre-warmed MIX runs kept the link (docs/13, "H1 verdict: stands, twice proven"). The
check stays useful as a guard, but it can be an instant check (`phone_present()` right before the role
switch), not an 8 s wait. Change: config default `PREWARM_SETTLE=1`, nothing else.

### 2.2 End the pre-warm on the first decoded picture, not on a timer (4-6 s → ~1 s) — gain ~4 s, low-medium risk

What warms the hardware is the decoder's first start (firmware upload, power-up), not 4 s of black. The
viewer already counts decoded pictures (`identity name=cnt`); report `prewarm=done` after N pictures have
come out of the decoder (say 5), with the 4 s timer as the ceiling. Needs one car run to confirm the link
still holds (H1 again), which the guard in 2.1 records anyway.

### 2.3 Run the stages side by side instead of in a row — gain ~4-6 s, medium risk

Only one ordering is a real constraint: **the decoder must have started before the role switch** (H1).
Everything else can overlap:

* Start the receiver (stage 5) together with the viewer, not after the settle. It only listens on a
  socket and reads the chip certificate until the role switch happens; `ready` is then waiting already.
* Start `roleswitch.py` early, blocked on a "go" file, so its Python startup is paid in parallel.
* Start the pre-warm **during** `PLUG_SETTLE` (stage 1). The phone is still on the host bus then, which
  is where H1 says the decoder start is harmless.

The role switch then fires at `max(plug settle, pre-warm done, receiver ready)` instead of their sum.

### 2.4 Make `PLUG_SETTLE` event-driven (4 s → as short as the car allows) — gain 0-3 s, medium risk

The 4 s gives the factory iPod stack time to finish its own authentication before we take the phone away
(switching mid-authentication was never tested). Instead of a timer: watch for the factory stack's end
of authentication (the iPod controller's log line, or the `/dev/mfd` chip going idle), with 4 s as the
ceiling. Needs research in the OEM sources (`DHAVN_*iPod*`) and one emulator run with the real iPhone
pass-through (`g80emu phone plug`, docs memory "iPhone pass-through").

### 2.5 Keep processes alive between sessions — gain ~2-3 s per re-plug, medium effort

The app is resident; today each session starts a new viewer, receiver and role-switch process (three
Python starts on a 2-thread Atom). Keep a viewer and a receiver parked between sessions (the viewer
already knows `suspend`/`resume`; the receiver would need a "next session" command). Python imports and
the GTK setup then happen once per app start.

### 2.6 Pre-warm once per boot, not once per session — gain ~4-6 s on later plug-ins, needs a measurement

Open question: is H1 about the **first** MSVDX start after boot only? The resume path (BACK, then CarPlay
again) starts the decoder while the link is up, and it was used on the road trip without a reported link drop (docs/33 §6; not measured). If the
hardware stays warm, the pre-warm is needed only for the first session of a drive (or once at app start,
when the app is in front). Measure: two sessions in one drive without pre-warm on the second, watching
`ncm0` carrier (health log) as excursion 15 did.

The background plug-in path (§4) depends on the same answer.

### 2.7 A 1280×624 pre-warm clip — gain ~0.5-1 s, low risk

The `PHONE_H=624` change (2026-12-03) restarts the decoder after the 720 clip. A black clip at the size
asked of the phone avoids the restart. Either re-encode a black 1280×624 High-profile clip on the Mac
(`make_prewarm.py` would need a `--size` and the MIX decoder would see an x264 stream instead of the
phone's own), or record one from the phone after the first car run at 624 (`NATIVE_SAVE_KB` on a
`REPORT=1` run).

### 2.8 Protocol-side trims — gain < 1 s each

* pair-verify: 2 × ~0.23 s on the head unit; the X25519/Ed25519 steps could move into the native library
  (`cpchacha.c` already holds ChaCha20-Poly1305). ~0.3 s.
* Answer mDNS before the phone asks (announce `_airplay._tcp` the moment `ncm0` has its link-local
  address). Possibly ~0.2-0.5 s; the phone's pace dominates.
* The MFi chip's signing (0.34 s + 0.60 s) is a fixed hardware cost.

### 2.9 Make it *feel* faster

The stage text in the middle of the screen (`describe_status`) already shows progress. One step further: a
simple counter ("Connecting... 3 of 5") so a 10 s wait reads as moving, not stuck.

## 3. Measure first

Before and after any of this, the app needs a timing line in the permanent log (`Documents/carplay/carplay.log`,
written without `REPORT=1`), one per session:

```
startup: plug 0.0 settle 4.0 viewer 4.9 prewarm 10.8 rx_ready 12.1 switch 19.0 ncm 20.4 rtsp 23.6 stream 26.9 picture 27.2
```

(seconds after the plug-in; field names are the stages of §1). One ordinary drive then gives the real
numbers, and every idea above can be checked against them. Cheapest first step: this log line plus §2.1
(a config default), then §2.2 and §2.3 together after one car run confirms the link still holds.

| Idea | Gain | Risk | Needs the car |
|---|---|---|---|
| 3. timing line | 0 (enables the rest) | none | the next drive |
| 2.1 settle 8 → 1 s | ~7 s | low | confirm the link holds |
| 2.2 pre-warm ends on first picture | ~4 s | low-medium | yes (H1 guard) |
| 2.3 overlap stages | ~4-6 s | medium | yes |
| 2.4 event-driven plug settle | 0-3 s | medium | emulator first (pass-through) |
| 2.5 resident processes | ~2-3 s per re-plug | medium | no (emulator) |
| 2.6 pre-warm once per boot | ~4-6 s later sessions | needs a measurement | yes |
| 2.7 624 pre-warm clip | ~0.5-1 s | low | yes |
| 2.8 protocol trims | < 1 s each | low | yes |

With 2.1-2.3 the estimate drops from ~26 s to about **12-14 s** (plug settle + ~1 s pre-warm, overlapped,
then the ~7-8 s protocol floor).

## 4. Open issue: a plug-in while CarPlay is hidden skips the pre-warm (found 2026-12-04, code reading)

**What the code does.** `cp_engine.Session.step` (`start`) pre-warms only when the app is in front:
`self.prewarm = cfg['PREWARM'] == 1 and self.e.fg and not self.e.sim`. When the iPhone is plugged in while
the owner is on another screen (radio, map, Home), which is probably the usual case, the session runs:

1. viewer started with `CP_START=suspended`: no window, no decoder; it drains the FIFO;
2. no pre-warm, no settle: receiver → role switch → link up → the phone streams;
3. first picture → `cp_app.py` sends `want-fg` (`AutoFront`, `AUTO_FG=1`) → the launcher brings CarPlay to
   the front → viewer `resume` → **the MIX decoder makes its first start with the iPhone link already up.**

Step 3 is the H1 case. In excursion 14 the link dropped 4.7 s after the MSVDX decoder started with the
gadget link up (docs/13 §19.5: `ncm0` carrier lost, `pch_udc` suspend). The pre-warm was the fix, and it
was proven only for the in-front path. The same can happen when the owner opens CarPlay by hand after a
background plug-in (`AUTO_FG=0`, or BACK before the first picture).

**What is not known.** Whether H1 applies to every decoder start with the link up, or only to the
**first MSVDX start after boot**. The road trip (docs/33 §6, excursion 15 card) minimized and restored
CarPlay, which restarts the decoder with the link up, and no link drop was reported. But that was never
measured, and those sessions had always pre-warmed first. If only the first start matters, a hidden
plug-in early in a drive (the decoder not yet started since boot) is the risky case.

**What the owner would see.** CarPlay jumps to the front, the picture appears or freezes within ~5 s,
then "phone silent" / link-lost ends the session. The phone stays plugged in, so the app does not retry
by itself (`EngineCore` waits for an unplug or a tap after a session ended).

**Ways out (pick after a measurement):**

* **a. Come to the front before the role switch.** On a hidden plug-in, send `want-fg` at once (not on the
  first picture), pre-warm as usual, then switch. Simple and uses the proven path, but it takes the
  screen ~10 s earlier, before there is a picture. The owner plugged a phone in, so that is probably
  acceptable, and the stage text says what is happening.
* **b. Pre-warm without being in front.** MIX needs an X window (`WID`). A hidden or 1×1 window still
  shows the overlay (docs/30 §3.1: an unmapped window keeps it), so this risks a flash over the
  factory screen. Needs emulator + car proof, so this is the least attractive option.
* **c. Pre-warm once per boot** (§2.6): when the app is first in front (or at its start, if allowed to
  show), run the decoder once; later starts would then be warm. Depends on the measurement below.
* **d. Recover by itself.** If the link drops within ~10 s of a resume-time decoder start, the engine
  ends the session cleanly and starts one new session with the pre-warm (the app is in front by then).
  A safety net under a, b or c, not a fix by itself.

**Measurement (next car drive, no extra steps for the owner):** log, per session, whether it was a
background plug-in, when the decoder first started relative to `ncm0` carrier-up, and whether the carrier
dropped in the 10 s after (`health` carrier column as in excursion 15, kept to one line in `carplay.log`
via the §3 timing line). Two or three ordinary plug-ins, one of them while on the radio screen, answer it.
Until then, **a** is the safe default and costs ~10 s of earlier screen takeover, not any connect time.

## 5. What was built (2026-12-05)

All of it is in `apps/carplay/` and can be turned off in `Documents/carplay/config.txt` without a rebuild.
Host tests: `python3 apps/carplay/test_carplay.py` (126 checks; also with Python 2.7 children). Not run in the
emulator (no MIX decoder there, and the emulator was left to other agents), not on the car.

| Idea | Built as | Off switch |
|---|---|---|
| §3 timing line | `startup: plug 0.0 settle .. viewer .. decoder .. prewarm .. rx_start .. rx_ready .. switch .. ncm .. carrier .. st_waiting .. st_session .. picture .. front 0/1 carrier_drops n [carrier_lost ..] end <reason>` in `carplay.log`, at the first picture and at the end (`cp_proto.StartupTimes`) | none needed (2 lines per session) |
| §2.1 | `PREWARM_SETTLE` default 8 → 1; the phone-still-on-the-bus check stays right before the switch | `PREWARM_SETTLE=8` |
| §2.2 | The pre-warm decoder's `identity name=cnt` runs non-silent; its stdout on a pty, `cp_view.PicCounter` counts the `last-message` lines; after `PREWARM_PICS` (5) pictures the clip feeder stops, and the decoder is always replaced by a silent one. `PREWARM_SECS` (4) stays the ceiling, so if gst prints no such lines nothing gets slower than before | `PREWARM_PICS=0` |
| §2.3 (receiver) | `OVERLAP=1`: the receiver starts with the viewer; the role switch fires at pre-warm done + settle + receiver ready. Fall-backs: certificate not read → stopped, started again 2 s later (once); receiver older than 15 s at switch time (its gadget-tty wait is 30 s) → replaced | `OVERLAP=0` |

Not built: the pre-warm during `PLUG_SETTLE` and an early `roleswitch.py` (§2.3, the rest), §2.4-2.9, and
the §4 fix (a hidden plug-in still skips the pre-warm; the timing line's `front 0` + `carrier_drops` now
record what happens, which is the §4 measurement).

**Expected** (estimate): in front, plug-in → role switch ≈ 4 s settle + ~1.5-2.5 s pre-warm (gst start,
5 pictures, decoder restart) + 1 s settle ≈ 7 s instead of ≈ 19 s; plug-in → picture ≈ 14-15 s instead of
≈ 26 s.

**Risks the car must check** (the timing line shows each one):

1. H1 with a shorter pre-warm: `carrier_drops` must stay 0 with `front 1`. If not: `PREWARM_PICS=0` (4 s
   again), then `PREWARM_SETTLE=8`.
2. The early chip-certificate read meeting the car's own iPod check (receiver now ~4 s after the plug-in
   instead of ~18 s): `once more in 2 s` in `carplay.log` shows it happened; the retry covers one collision.
   If it shows up often: `OVERLAP=0`.
3. The picture counter's line format on the unit's gst 0.10: `decoded pictures counted` in the `pre-warm`
   line of `carplay.log` says `no` when it never saw a line (the 4 s timer then ended it). `REPORT=1` keeps
   the first 40 lines of the pre-warm decoder's output in `reports/.../gst_1_mix.txt`.

