# 47. CarPlay app: drives of 2026-12-09 (reboot, drops without reconnect, slow resume)

Source: the owner's report and `Documents/carplay/carplay.log` from the nav SD card (head-unit clock).
The unit's own `/usr_data/g80/log/{shell,launcher}.log` were **not** read (they stay on the unit).

## 1. Reboot "just as I started driving away" (18:33:47)

```
18:32:29 state live
18:33:47 quit (asked)
18:33:47 session: exit: app-closed at 87 s
18:33:47 state closing
18:33:47 session: startup: ... end app-closed
18:34:41 engine start: pid 586 ...            <- next line: a fresh boot
```

* The app was **asked to quit** while CarPlay was live and in front; the log ends in the teardown (no
  `before the switch back`, no `engine end`), and the next line is a new engine 54 s later (a boot).
* `quit (asked)` comes from the launcher's `quit`. Its senders: power-off broadcast (`EVT 801/3211`,
  launcher.c `power off`), BACK held, another app opened, card pulled, shell quit. The same line ends
  every drive at ACC off (18:43:37, 19:21:28, 19:34:12). **[I]** the 18:33:47 quit was a power broadcast
  sent as the unit went down for another reason, or the quit's own teardown took the unit down (the
  switch back to host with a live link rebooted the unit once before, docs/13 Excursion 6). Which one
  needs `launcher.log` / `shell.log` from the unit. Lines written after 18:33:47 may also have been lost
  unsynced (FAT, hard reset): the engine syncs only at the switch back.
* Nothing in the CarPlay app reacts to reverse gear.

## 2. Drops with no reconnect, phone still charging

Every drop is `link-lost` (ncm0 carrier gone: `carrier_lost` 16-337 s into a session). Two outcomes:

| drop | teardown (`before the switch back` -> `session over`) | then |
|---|---|---|
| 19:11:17, 19:25:15 | 5-6 s | owner tapped Start, new session at once (`settle 0.0`) |
| 18:40:26, 2026-12-07 23:54:32 | **20-21 s** | `state idle` ~20 s later, no session until the app closed |

* `roleswitch.py session` waits **15 s** after `to_host()` for the phone to come back as a USB device
  (`phone_back_as_device`). 20 s = that timeout: in the bad cases **the iPhone never re-enumerated**.
  The engine then sees no Apple device on the bus (`EngineCore` ended -> idle after GRACE 15 s + GONE 3 s)
  and shows "Plug in your iPhone" with no button, although the phone is plugged in and charging.
* **[I]** the iPhone stays in its USB-host role after the lost link (in CarPlay it is the host), so both
  ends are hosts and nothing enumerates; only VBUS (charging) remains. A re-plug resets it.
* Ways back without a re-plug (none measured): power-cycle the console port through the UCS8100x switch
  (the factory `DHAVN_UcsDaemon` does "front port off for 100 ms", docs/13 section 8); or stay in device
  mode after a carrier drop and let the phone re-enumerate the gadget (seen once, docs/13 `dmesg_new`
  148.18 `high speed config #1` again).

## 3. Short BACK, Apps, "CarPlay is on" without a picture for a while

Not in the log (fg/bg and the viewer's timings are not logged in normal use). "CarPlay is on" is the
app's own screen: the viewer's window (which now shows "Starting the picture") was not up, so the
viewer was late to resume, not just waiting for a key frame. Candidates **[I]**: the viewer's
`DecoderManager.stop()` blocks its GTK loop up to 3 s on suspend; a drop + reconnect while parked starts
the new viewer suspended without a pre-warm (docs/38 section 4) and `want-fg` jumps to it (that would
explain "it jumped right back").

## 4. What was built (2026-12-09)

**Reboot workaround (all builds).** `roleswitch.py session --quiet MIN,MAX --busy-leave` (engine:
`PORT_QUIET_MIN=8`, `PORT_QUIET_MAX=25`): before the netlink "host" message it waits at least MIN s
(the clean v4 run had ~8 s; the 2026-12-09 reboot ~1.5 s) and until one 2 s window sees <= 20 `pch_udc`
interrupts (`/proc/interrupts`; without that line: MIN only). Still busy at MAX: **no switch back**
(`RESULT left_device=True`); the engine shows "Plug in the iPhone again", starts no session, and hands
the port back with `roleswitch.py host --quiet 2,20 --busy-leave` 20 s later (then every 60 s) and at the
next engine start if `otg_mode` reads `device`. carplay.log gets one `switch back: quiet ... phone back ...`
line per session. **[I]** the interrupt line's name and the iAP2 background rate are not measured yet
(the emulator has no device controller); the gate logs both.

**Drops.** `AUTO_RECONNECT=1` (`AUTO_MAX=3` in 10 min): after `link-lost`, `phone-silent`,
`roleswitch-ended`, `receiver-died`, `phone-lost-in-prewarm` a new session starts by itself once the
phone has been on the bus `PLUG_SETTLE` s. Phone never back: `replug` screen ("Plug in the iPhone again /
If it is plugged in, unplug it and plug it back in."). Owner's end (`app-closed`, `phone-teardown`,
`exit`) never restarts.

**Port power cycle (`PORT_CYCLE=1`, Excursion 19 only).** `roleswitch.py cycle --off-ms 1000`
(`carplay/hu/ucs.py`): only with `otg_mode` = host and no `ncm*`; reads UCS 0x17, refuses anything but a
known powered mode, writes it ^ 0x02 (the factory `ucs_pin_toggle`, 1 s instead of 100 ms), writes it
back, reads it again; logs registers 0x00/0x10/0x14/0x17 before and after and whether / when an Apple
device came back. At most 3 per 10 min. Python 2.6 path checked in the emulator (no `/dev/i2c-1` there).

**Temporary diagnostics.** Always: `ui fg/bg` lines and the viewer's own timeline (`viewer: resume asked`,
`window mapped: decoder start`, `picture up ... s after the decoder start`) in carplay.log.
`UNIT_LOGS=1`: at each engine start `Documents/carplay/unit/u_<time>/` gets the tails of
`/usr_data/g80/log/{shell,launcher}.log(.1)`, `launcher.err`, `/log_data/log/{messages,messages.old,log.log}`,
the kernel's USB/panic lines (`00_kernel_lines.txt`) and `dmesg` (last 6 kept); after each session the
new kernel USB lines go into carplay.log (`kernel: ...`).

**Excursion 19 (`tools/excursion19/make_x19.sh` -> `build/images/excursion19_card`).** The cartridge
with `TRIAL=1 PORT_CYCLE=1 UNIT_LOGS=1` in the CarPlay app's shipped config. Once per card, 15 s after
the first picture in front: step 1 says what happens (8 s); step 2 ends the live session the way a quit
does (the reboot path, now gated) and waits for the auto reconnect's picture (120 s); step 3 ends it again,
power-cycles the port, waits for the picture (120 s); step 4 (added 2026-12-10, section 5) "Test 3:
press HOME, then press Apps" (35 s; once HOME was seen, 20 s more for Apps), the last step, with no
closing note so nothing covers the returning picture. Texts in
`cp_proto.TRIAL_STEPS` (tested against the length rules), Step n of N and a countdown on the app screen
and over the picture (`<tmp>/note`). Steps 1-3 need nothing from the owner; without a phone it never starts.
Report `Documents/carplay/trial/x19_<time>.txt` + `DONE`; a reboot during it leaves `STARTED`, reported
as "interrupted (unit restart)" at the next start and not repeated.

## 5. Drive 2026-12-10: HOME, Apps, "CarPlay is on" and no picture; the parked picture

Owner photo 16:55 + map-card carplay.log. 16:54:24 `ui bg` (HOME): viewer suspended (decoder stopped,
window destroyed). 16:54:29 `ui fg` (Apps): new window, decoder start; 16:54:31 "picture up 1.6 s after the
decoder start". That line is only `PIC_GRACE` running out, not a measured picture: the photo shows the app's
own "CarPlay is on" screen. 16:55:17 the ncm carrier dropped (`link-lost` at 186 s); the auto reconnect
gave a picture at 16:55:55 (38 s, no unplugging). 16:59:57 `quit (asked)`, log ends in the teardown (ACC off
at the shop, most likely).

Explanation **[I]**: a fresh decoder shows nothing until an IDR. The iPhone sends one at the session start
and then on request only (docs/13: one IDR in 125 s); the resumed decoder asks (`K` -> `forceKeyFrame`),
and no car run has shown the phone answering. 2026-12-09's "sat there, then live" fits an IDR that came
late; 2026-12-10's never came before the drop.

**Fix tried on Excursion 19: park, do not stop** (owner's idea, 2026-12-10). The X screen is 1280x1440,
the lower half is the rear display (Korean cars only; the factory DVD app puts its video at y = 720 for
it, docs/30 section 3.1). `PARK=1`: a `suspend` (BACK, HOME, another app) reparents the viewer's window to
the root at y + 720 and leaves the decoder running on every frame; `resume` reparents it back into the
launcher's window, same decoder, no key frame needed. Guards (`cp_view.park_choice`):
* parks only with a running decoder that has had phone frames, and only when AppCamera's top-level window
  is not viewable (the car-proven R signal, Excursion 17); an X error counts as "camera up";
* while parked, every 0.5 s: AppCamera viewable -> the normal suspend (decoder stopped, window destroyed),
  so in R the video plane is as free as before. Also after `PARK_MAX` (600 s) parked;
* `PARK=0` (default) is the old behaviour unchanged.
Lines in carplay.log: `parked: window 0,93 -> 0,813`, `unparked after N s`, `park ended (camera window up)`,
`not parked (...)`. Host-tested with a GTK stand-in (park, unpark, camera ends it, PARK_MAX ends it,
camera up at HOME: no park); not in the emulator (no MIX there, xv sinks are their own toplevels).
Car questions: does the picture leave the front with the window (and before the next phone frame); does it
come back at once; does R still show the camera.

## 6. Drive 2026-12-11 (4 GB card, Excursion 19 with `PARK=1`)

Logs copied from the card: `Documents/carplay/carplay.log` (768 lines), `trial/x19_20261211_182300.txt`,
`unit/u_*` (snapshots at app start only: they end at 18:25, before most of the drive). The receiver's own
log (forceKeyFrame, `KF probe`) is not on the card.

**The parked picture works (car-proven, owner 2026-12-11: "the invisible half is a great place to hide
it, no issue whatsoever").** 53 parks, 51 unparks, hold 0.2-4.3 s (median 0.6 s). The picture left the
front with the window and came back at once with the same decoder; the owner saw no problem with any of
them.

**After reverse the picture waits for a touch.** 14 times HOME/bg came with AppCamera viewable
(`not parked (..., camera True): normal suspend`), fg followed 2-3 s later (once 14 s): these are the
reverse-gear spells (owner: "reverse, CarPlay shows text, HOME, Apps, touch screen, instant CarPlay").
That path still stops the decoder; the new decoder sends `K` (resync + `forceKeyFrame`), and the picture
comes only when the owner touches the screen. *Inference* (the receiver log is missing): the iPhone
answers `forceKeyFrame` with the next frame it encodes, and a static CarPlay screen encodes nothing until
something on it changes (a touch, the minute in the status bar). The viewer's `picture up 1.6 s` line is
the PIC_GRACE timer, not a measured picture. A park/unpark after such a resume keeps the same waiting
decoder, so it does not help either.

**Reverse while parked: once.** 18:30:55 bg parked the picture (camera not yet viewable); the camera
window came 2 s later and ended the park (`park ended (camera window up) after 2 s`). This is likely the
one "fight" the owner saw: the camera and the parked sink shared the video plane for up to 2 s.

**Start-up shimmer.** During the test steps (18:21:12-18:23:00) the viewer showed its `picture not up`
message over the colour key while the picture was live (`picture up ... 40.2 s after the decoder start`
at the end of the test): the step strip and the message over live video are the likely shimmer. Test
runs only.

**The guided test.** Tests 1 and 2 passed (picture back 30 s and 34 s after the step start; quiet gate
0 irqs; UCS port cycle OK, phone back 2.9 s). Test 3 timed out (HOME not pressed in 35 s): the owner did
not see what to do and drove normally, which gave a better test. The first 3 minutes (18:16-18:20) were
cable trouble (link-lost, phone-lost-in-prewarm, receiver-died), then fine.

Next: (1) `PARK=1` as the default; (2) a picture after reverse without a touch (the phone must redraw
something harmless, or the decoder must survive reverse); (3) the receiver log on the card, so a
`forceKeyFrame` answer is measured, not inferred.

## 7. The picture after reverse: the last picture stays in the parser (2026-12-11)

**Cause, measured with the car's own binaries.** The decoder pipeline is `fdsrc ! h264parse !
video/x-h264,stream-format=byte-stream,alignment=au ! MixVideoDecoderH264 ! ...`. The unit's `h264parse`
is the baseparse one from gst-plugins-bad 0.10.23 (`libgstvideoparsersbad.so`, "terminating au"): on a
byte stream it ends an access unit only when it sees the start of the next one. The phone's stream has
no access unit delimiters (the v2 capture: one SPS, one PPS, one IDR, then a single slice per picture).
So the newest picture always waits in the parser for the next one. While the phone's screen moves, that
is one frame of delay. On a still screen it is indefinite: after reverse the new decoder's key frame
(or its first picture) sits in the parser until something on the phone changes, which is what the
owner's touch did.

Emulator, instance 1, the firmware's `gst-launch-0.10` + `h264parse` (+ `ffdec_h264`), stream bytes from
the v2 capture, the pipe held open (no EOF), buffers counted with `identity silent=false`:

| input | after h264parse | after ffdec_h264 |
|---|---|---|
| SPS PPS IDR | 0 | - |
| SPS PPS IDR + AUD | 1 | - |
| IDR + 20 P, no AUD | 20 of 21 | 19 |
| IDR + 20 P, AUD after each | 21 of 21 | 20 |

The delimiter frees the parser. ffdec_h264 holds one more picture either way (its own delay); MIX on the
car is the open question: if MIX also holds one, a further step is needed (not yet).

**Change (off by default, `NATIVE_AUD=1` on the test card):** `cpstream --aud 1` appends
`00 00 00 01 09 F0` to every picture (host test: the output minus the delimiters equals the reference,
one per picture, `test_cpstream`). cpstream now logs `IDR at frame N` (rare: stream start and answered
`forceKeyFrame`), so the receiver log times the phone's answer. The viewer's `PIC_COUNT=1` runs each
resumed decoder with its picture counter (the pre-warm's, car-proven) and logs `resume: first decoded
picture N s after the resume (... after the decoder start), touches before it K`, or `no decoded picture
20 s after the resume`, or `suspended again ... with no decoded picture`.

**`PARK=1` is the default now** (section 6).

**Excursion 21** (`tools/excursion21/make_x21.sh`, the 4 GB card): `NATIVE_AUD=1`, `PIC_COUNT=1`,
`REPORT=1` with `LOG_SECS=1800` (the receiver log: `forceKeyFrame sent`, `cpstream: IDR at frame N`),
`PORT_CYCLE=1`. No guided steps: the owner drives and reverses as usual. Success: after reverse,
`first decoded picture` within about 1 s with `touches before it 0`. Risk: MIX refusing delimiters would
show no picture at all from the first session; the owner would see it at once (map card back, or
`NATIVE_AUD=0` in `Documents/carplay/config.txt`).

## 8. Drive 2026-12-12 (Excursion 21): the delimiter works; a second, separate cause after reverse

Owner: "a couple of cases where the video would not show, possibly related to the reverse, although I suspect
a bad link"; "on the drive home, the video recovered quickly and reliably when going back and forth". Logs:
`Documents/carplay/carplay.log`, `reports/cp_20261212_135214/` and `cp_20261212_135948/`.

| Session | What happened |
|---|---|
| 13:51:34 | picture 11 s after the plug-in; link lost after 22 s (`carrier_lost 19.1`); reconnected by itself |
| 13:52:19, 1st reverse (13:52:41) | **`first decoded picture 0.5 s after the resume ..., touches before it 0`**: the delimiter (section 7) works on MIX |
| 13:52:19, 2nd reverse (13:57:09) | no picture for 89 s, 27 touches; ended only by the next reverse |
| 13:52:19, 3rd reverse (13:58:39) | the same; the link dropped at 13:59:28 (`carrier_lost 422.4`) and the new session had a picture |
| 13:59:55 (22 min) and 16:34 (14 min) | 15 parks/unparks, all instant; no reverse |
| 16:24:46 | the role switch ran, but no phone frame ever arrived (no `first picture`); the unit lost power ~10 min later, before the session's report was written. A link or handshake problem; no data beyond that |

MIX decoded every session with the delimiters, so `NATIVE_AUD=1` is the default now.

**Why reverses 2 and 3 failed** (`view.txt`, `x8_receiver.txt`, `gst_2_mix.txt`, receiver seconds):

| s | event |
|---|---|
| 289.62 | resume: FIFO drained, new decoder 2, "K" sent |
| 289.94 | the receiver's `forceKeyFrame` (300 ms later: a busy Python loop; route guidance was on) |
| 290.07 | `cpstream: IDR at frame 6855` |
| 290.10 | decoder 2: `ERROR ... Failed to init mixvideo`; its caps had no width/height: it had seen no SPS, only P-frames |
| 290.10 | decoder 3 started, FIFO drained: **118 KB, the fresh IDR with them**; "K" sent |
| 290.41 | `video: resync (viewer restarted the decoder)`, but no `forceKeyFrame`: `request_keyframe` dropped requests within 1 s of the last |

cpstream did not know about either restart (the viewer holds the FIFO open, so the reopen check never fires) and
kept writing P-frames; touches only made more P-frames. The first reverse worked because the phone's screen was
still (the IDR came before any P-frame); with navigation running, P-frames reached MIX first.

**Fix (host-tested):**

* The viewer signals cpstream (SIGUSR1, pid from `<tmp>/cpstream.pid`, written by the receiver) before it
  drains the FIFO, then waits 50 ms (`x15_view.DecoderManager`, `kick_cpstream`).
* cpstream drops its queue and writes nothing until the next IDR, which goes out behind the last SPS/PPS
  (`KF viewer restarts the decoder`; `test_cpstream` 3e: SPS, PPS, IDR next, the P-frames before it dropped).
  After any resync, SPS/PPS now go with the IDR instead of right away, so a drain cannot separate them.
* `request_keyframe` sends a request inside the one-a-second limit when the second ends, instead of dropping it.

Open: the 300 ms from "K" to `forceKeyFrame` (the Python receiver under route-guidance load); harmless now that
nothing is written before the IDR. The 16:24 session's cause is unknown; a report written only at session
end is lost when the power goes first.

## 9. Drives 2026-12-16 (card G80X24): a bad cable, and riding it out (`RIDE_OUT`)

**What happened [car].** The first session lost the USB link 18 s in (the owner: a bad cable; the phone
asked nothing). Kernel times on the card: carrier lost at about 106 s; the receiver ended after
`LINK_GRACE` (6 s); the switch back waited 10 s for a quiet line; meanwhile, at 118.9 s, **the iPhone
configured the gadget again by itself** (`g_iap2_driver gadget: high speed config #1`), 13 s after the
drop. By then the session was being torn down: host mode at 123.9 s, the phone found as a device at
124.9 s, a new session, a new pre-warm, and the picture at 17:59:17, about 30 s after the drop. The second
session lost the link again 9 s after its picture (`USB disconnect`). Copy of the card:
`~/Downloads/NaU/x25_results_20261216/`.

**What was built (owner, 2026-12-16: "ride out bad cable", one option for "keep the chip warm" and "do not
go back to iPod mode").** `RIDE_OUT=1` (default on) and `RIDE_OUT_SECS=20` (5-60):
* the receiver (`x15_live.py`, `X15_RIDE_OUT=1`) does not ask for an exit when the link is lost: it leaves
  `<tmp>/link_lost`, writes status `link-down` (never `ended`, so the viewer and its running decoder stay;
  the screen says "Cable connection lost - reconnecting...") and ends;
* the engine (`Session.ride`) keeps the role switch (the port stays in CarPlay/device mode), starts a fresh
  receiver at once and waits for its chip certificate, then for a picture. Picture back: logged `ride out
  n: picture back x s after the link was lost`, the session goes on. Not back in `RIDE_OUT_SECS`, or no
  certificate, or a sixth drop in one session: the session ends exactly as before (switch back, iPod mode,
  `AUTO_RECONNECT`);
* the cost: during those seconds a USB stick in the console port is not seen. Stop CarPlay hands the port
  back at once, as before.

Host tests: `test_carplay.py` `test_engine_ride_out` (back in time: one role switch, no switch back, the
viewer kept; gone: ends after 5 s and switches back; `RIDE_OUT=0`: the old way), `test_x15.py` B2 (the
receiver: `link_lost`, no exit request, status `link-down`, the text). Not in the emulator (its phone is
simulated, no gadget link). **Car check:** the next drive with the bad cable: `carplay.log` `ride out`.

## 10. 2026-12-20 22:50 (CarPlay 1.2.0): after reverse, CarPlay's own page instead of the picture

Owner: reverse, the camera worked; back in P/D the screen showed CarPlay's own page ("Apple CarPlay / CarPlay
is on / BACK hides CarPlay. MENU to stop it.", photo) with no picture; HOME, then Apps brought it back.
`Documents/carplay/carplay.log` (the card's `cp_view.py` is the current one):

| time | line |
|---|---|
| 22:50:29 | `ui bg` / `not parked (decoder running, picture seen, camera True): normal suspend` (reverse) |
| 22:50:30 | `ui fg` / `resume asked: new window, decoder restarting` / `window mapped` / `picture up` (PIC_GRACE timer only) |
| 22:50:37 | `ui bg` / `parked: window 0,0 -> 0,720 (rear half), decoder kept` (HOME) |
| 22:50:38 | `ui fg` / `unparked after 0.8 s: window back, same decoder` (Apps: picture back) |

The footer is the app page's (`cp_app.Screen`), not the viewer's cover ("Hold BACK to end it"), so the
viewer's window was not what the screen showed although it was mapped and its decoder ran. The decoder was
never restarted: moving the same window out of the app window and back is all that fixed it. fg came 1 s
after bg here (2-3 s in section 6), so the new decoder probably started while AppCamera still held the
video plane. Which of the two it was, a window stacked under the app's page or the overlay not shown
after the camera let go of the plane, the log cannot say (no view.txt: REPORT=0).

**Fix (host-tested, 1.3.2):** the viewer remembers that the camera ended a suspend or a park (or was seen
while CarPlay was in front, logged as `camera window up while CarPlay is in front (no bg)`). Once it is in
front, the picture counts as up, the decoder runs and AppCamera's window is not viewable (checked every
0.5 s), it moves the window to the rear half and back after 0.3 s, the HOME + Apps move, decoder kept
(`cp_view.camera_refresh_due`; lines `camera gone: picture window refresh N`, `... back on top`).
Car check: after a reverse the picture returns by itself within about 2 s, with those two lines in carplay.log.

## 11. Drives 2026-12-23 (CarPlay 1.7.1 and 1.8.0): lost links, MUTE, a source by voice

**The first 20 s of a ride-out have never helped [car].** The USB link was lost 9 times that day (6 at midday, 3 in the evening), 12 times since
`RIDE_OUT` exists. In the 11 that ran their time the iPhone did not come back once while the port stayed in CarPlay mode (`RIDE_OUT_SECS`, 20).
In host mode it was on the bus 3.0 s later, all 7 times the log goes that far:

| Step | s |
|---|---|
| waiting in CarPlay mode | 20 |
| switch back, 10 s of them the quiet gate | 15 to 30 |
| iPhone on the bus | 3 |
| picture | 10 to 14 |
| **together** | **49 to 52** (six drops with a picture at the end) |

So a shorter `RIDE_OUT_SECS` costs nothing that was seen to work and saves as much. Not changed yet. The losses are not Surround's doing: the
midday card did not have it.

**The iPhone in host mode is an iPod for the car [car, once].** After the first drop of the evening the car's source went to `0x41` (iPod), 5 s later
to `0x00`, then to `0x10` (FM). After the second it did not. An app that plays through `0x61` reads `0x41` as the driver's choice and stops.

**MUTE held** (1.8.0: CarPlay's directions off): 0.6 s after it the car opened mixed channel `0x08`, its Bluetooth Siri, for 5.3 s. The owner heard
"the old Siri". MUTE belongs to the car alone since 1.9.0.

**"SiriusXM" by voice over the iPhone's music**, with SiriusXM as the car's source before: `the car is done talking: source taken back` 2.6 s after
the voice channel closed; the driver then chose by hand. 6 minutes later the same with FM before it worked, because the source was another one.
That is the case of docs/54 §10, fixed in 1.9.0.
