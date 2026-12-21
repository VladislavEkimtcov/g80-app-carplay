# Spec 80: CarPlay as a cartridge app (`apps/carplay/`)

Status: **built 2026-12-01, host-tested only** (83 checks, Python 3 and 2.7). Not yet run in g80emu or on the
car. Implements gopro.md D3/§9 and spec 70 D3: CarPlay is a cartridge app like the games, in
`<card>/g80apps/carplay/`, opened from the Apps tile. Replaces, for daily use, the excursion 15 card
(`tools/excursion15/`, docs/31, docs/33), which stays unchanged as the fallback (gopro.md D5). The
"permanent CarPlay app in the XM Data slot" of docs/34 §4-6 (M1) was never built: the launcher paradigm
(docs/34 §9) replaced it, and this app is its CarPlay part.

## 1. What carries over and what changes

| Card (excursion 15) | Cartridge app |
|---|---|
| started with Update; `AppUpgrade` (bash, root) supervises everything | opened from the Apps tile; `cp_app.py` (meego) speaks `g80app/1`, `cp_engine.py` (root) supervises |
| own 1280x720 popup, pointer grab, raise loop | `cp_view.py` draws inside the launcher's app window (fullscreen 1280x720 from launcher 1.4.0; 1280x627 below the header before); no grab, no raise |
| keys from evdev (`x15_keys.py`, `EVIOCGRAB`, listen/grab split, key tables) | keys arrive from UISM through the shell and launcher (gopro.md §2, M0 item b); no evdev at all |
| minimize = `ui_mode` file in tmpfs; resume = press Update again | minimize = launcher `bg` / `park` → engine → viewer over pipes (in memory); resume = the tile |
| red EXIT button (strip) = the one real exit | MENU → **Stop CarPlay** (the launcher's app menu, spec 30 §5.2) = the one real exit (the app ends, the iPhone is let go); unplugging ends the session, the app stays |
| files copied to `/tmp/g80x15`, cpchacha/cpstream linked on the car with its gcc | `cp_root.sh` copies the app to `/tmp/g80carplay/run.<pid>`; cpchacha/cpstream linked on the Mac (objects shipped as `*.obj` for the gcc fallback) |
| pairing in `<card>/g80x15/state` | pairing in `<card>/Documents/carplay/state` (seeded from `data/state_seed` once) |
| one session per Update press | resident: waits for a plug-in, runs a session, waits again |

Unchanged and reused as they are: the receiver `x15_live.py` (+ x14/x8/x6/x2 chain, `cpstream`, health, link
and phone-silence exits), `roleswitch.py`, the viewer classes of `x15_view.py` (`DecoderManager`,
`PointerRouter`, `Prewarm`, `DecoderStall`, `gst_cmd`), `x15_common` (exit file, status file, `Layout`).

## 2. Files

```
apps/carplay/app.json       id carplay, "CarPlay", resident, min_free_mb 30, order 5
apps/carplay/carplay.sh     -> bin/carplay: exec python lib/cp_app.py
apps/carplay/cp_app.py      g80app/1 adapter (meego): screen, keys, park, auto-jump, starts the engine
apps/carplay/cp_engine.py   engine (root): phone detection, session step machine, teardown
apps/carplay/cp_view.py     hosted viewer: picture + touch inside the app window
apps/carplay/cp_proto.py    pure parts (lines, key policy, texts, config, EngineCore), host-tested
apps/carplay/cp_hud.py      CarPlay turn arrows -> HUD/cluster frames on can0 (docs/43), host-tested: 0x115 arrow,
                            0x123 approach bar, 0x506 trip on the cluster (Excursion 23, docs/51)
apps/carplay/cp_service.py  the service (§10): started by the launcher at boot, opens CarPlay on plug-in & warms chip
apps/carplay/cp_warm.py     out-of-sight MSVDX prewarmer (§10): hidden window at y=720 until CarPlay starts
apps/carplay/carplay_service.sh -> bin/carplay-service
apps/carplay/cp_tp.py       the next street on the HUD: CAN-TP F0 via the micom manager's D-Bus call, run as meego
apps/carplay/hud_profile.txt HUD frame profile (kinds, approach, units) -> data/hud_profile.txt
apps/carplay/cp_root.sh     root helper run through the sudoers route (§4.1)
apps/carplay/config.txt     defaults -> data/config.txt
apps/carplay/make_icon.py   140x140 tile icon
apps/carplay/build.sh       -> apps/build/carplay/ (picked up by make_cartridge.sh like every app)
apps/carplay/test_carplay.py host tests (§8); test_cp_hud.py the relay; test_cp_service.py the service
```

Card layout: `g80apps/carplay/{app.json, bin/carplay, bin/cp_root.sh, lib/*.py, lib/cpstream,
lib/libcpchacha.so, lib/*.obj, data/{config.txt, icon.png, prewarm.h264, state_seed/}}` (564 KB);
`Documents/carplay/{state/, carplay.log, config.txt (optional), reports/ (REPORT=1)}`.

## 3. Processes

```
g80launcher ── fd 3 g80app/1 ──► cp_app.py (meego; draws its screen into G80_WID)
                                   │ stdin/stdout lines
                                   ▼
                       sudo -n /tmp/AppUpgrade (= cp_root.sh) ─exec─► cp_engine.py (root, RAM copy)
                                   ├─ cp_view.py        (stdin: suspend / resume / quit; MIX sink WID = its window)
                                   ├─ x15_live.py run   (receiver; status + exit files in the RAM dir)
                                   └─ roleswitch.py session --stop-file …
```

App ↔ engine lines (`cp_proto`): app → engine `fg`, `bg`, `start`, `quit`, `jog <n>`, `media <next|prev|playpause>
<1|0>`; engine → app `state <idle|connecting|live|ended|error|closing> [text]`, `video`, `log <text>`, `bye`.
stdin EOF = quit. The engine survives the app (the launcher's SIGKILL cannot reach a root process) only to
finish the teardown; a new engine waits for an old one (pid file `/tmp/g80carplay/engine.pid`, ≤ 90 s).

## 4. Engine

### 4.1 Privilege: the sudoers route (spec 70 §10 item 7)

The session needs root (otg_mode sysfs writes, `/dev/i2c-0` MFi chip, `ifconfig ncm0`). The factory sudoers
lets meego run `/bin/cp` and `/tmp/AppUpgrade` without a password, so `cp_app.py` does
`sudo -n /bin/cp bin/cp_root.sh /tmp/AppUpgrade` then `sudo -n /tmp/AppUpgrade g80carplay <app> <data> <wid> <w> <h>`.
Never while a card update runs (a process whose argv ends in `AppUpgrade`). `cp_root.sh` removes
`/tmp/AppUpgrade` at once, validates its arguments, copies `lib/` and `data/` (not `data/sim`) to
`/tmp/g80carplay/run.<pid>/` and execs the engine there. If the sudo step fails the screen says "This car
does not let CarPlay start here." (D4 worst case: use the excursion 15 card). **The D4 excursion (spec 70
§10) has not measured this route on the car yet**; that is the first car check (§9).

### 4.2 Session (non-blocking step machine, 5 ticks/s; the card's `AppUpgrade` order)

`EngineCore` (host-tested): idle → iPhone (`05ac`) on the bus → `PLUG_SETTLE` s (the car's iPod check
finishes first) → session. After a session the bus is ignored for 15 s (the switch back re-enumerates the
phone), then the phone must be gone 3 s before a new plug-in counts; a session that ended with the phone still
attached restarts only on the Start button. No restart loop.

Session: clean RAM dir + FIFO → viewer (in front: with the pre-warm clip, then `PREWARM_SETTLE`, then the
"iPhone left the bus" check of H1; out of sight: no window, FIFO drained) → receiver → `ready` (≤ 20 s;
`nocert` = error "The car did not answer the iPhone check.") → role switch → supervise (exit file, receiver
or role switch gone, `ifconfig ncm0 up` when ncm0 appears, viewer restarted ≤ 3 times while in front, first
`state=video` → `video` + `live`). Teardown, **in the card's order** (the reverse rebooted the unit once):
receiver gone (≤ 10 s, then kill -9) → `ifconfig ncm0 down` + `sync` → `switch_back` (≤ 60 s, then kill -9 +
`roleswitch.py host`) → viewer `quit` (≤ 5 s, then kill -9) + `killall gst-launch-0.10`.

**Faster start (docs/38 §2.1-2.3, 2026-12-05; host-tested only).** With the pre-warm (in front) and
`OVERLAP=1` the receiver starts together with the viewer: its Python start and chip-certificate read happen
during the pre-warm, then it only waits for the gadget tty. The role switch fires once the pre-warm is done,
`PREWARM_SETTLE` (now 1 s, was 8) has passed with the phone still on the bus, and the receiver is ready, so it
still never comes before the decoder start (H1). Fall-backs to the card's serial order: an early receiver
that read no certificate (it may have met the car's own iPod check on the chip) is stopped and started once
more 2 s later; one started more than 15 s before the switch (its gadget-tty wait is 30 s) is replaced by a
fresh one. `OVERLAP=0` = the old order.

### 4.3 Viewer

One GTK popup reparented into `CP_WID` at 0,0 (`gtk.gdk.window_foreign_new`), the size the launcher gave:
**1280x720** (CarPlay is `"fullscreen"` in `app.json`, launcher 1.4.0, owner 2026-12-12: "it really could use
the WHOLE screen"), 1280x627 under an older launcher. The phone is asked for a picture of the window's shape
(squashing 720 into 627 made square icons flat, car 2026-12-03): `PHONE_H` (default 0 = the window height in
whole 16-px H.264 blocks, `cp_proto.phone_height`: 720 fullscreen, shown 1:1 with no scaling; 624 under the
header, stretched 0.5 %) goes to the receiver's `/info` (`displays` `heightPixels`, `heightPhysical` kept at
6.25 px/mm) and the touch HID range. At 720 the pre-warm clip has the stream's size, so no decoder restart
after it. The pre-warm clip is 1280x720 (the phone's own capture), so when
`PHONE_H` differs the viewer restarts the decoder once after the clip (FIFO drained) and only then reports
`prewarm=done`: the real stream starts in a fresh decoder, before the role switch. The pre-warm ends on
`PREWARM_PICS` (5) decoded pictures, `PREWARM_SECS` (4 s) being its ceiling: only the pre-warm decoder runs
its `identity name=cnt` element non-silent with its stdout on a pty, read by `cp_view.PicCounter` (gst-launch
-v prints one `last-message` line per buffer); the clip feeder is then stopped and the decoder always replaced
by a silent one (also at `PHONE_H=720`). No lines (format not as expected) = the 4 s timer, as before. Touch: the card's
`PointerRouter` with `Layout(window w, window h, strip 0, phone 1280xPHONE_H)`. **Not yet car-proven** that the iPhone
accepts 1280x624 (the receiver logs `x15_phone_size`; if the phone ignores it, set `PHONE_H=720`). `suspend` = decoder
stopped, then the window destroyed (an only-unmapped window keeps the overlay, docs/30 §3.1); `resume` = new
window, its map starts the decoder (FIFO drained, key frame asked). Stage texts in the middle until the
picture covers them. **No pink screen** (car photo 2026-12-05): a starting MixVideoSink fills the window with
the overlay colour key `0x990099`, which shows as bright pink until a picture is on the plane. So until the
picture is up (`cp_view.cover_text`) the viewer repaints its message over the key every `COVER_EVERY`
(0.4 s): `Decoder chip warming up` while the pre-warm runs, then the stage text, `Starting the picture` for
`PIC_GRACE` (1.5 s) after the first phone frame and after any decoder start during video (resume, stall
restart); then the window is left to the sink as before. **Not yet car-proven** (no MIX in the emulator):
if the sink repaints its key per frame, the message may flicker with pink while the pre-warm runs. Emulator only: xv/x sink toplevels are moved over the window.

### 4.4 Logs and writes

Normal use writes `Documents/carplay/carplay.log` (lifecycle lines only, 256 KB x 2) and the pairing state.
Each session adds a `startup:` line (`cp_proto.StartupTimes`) at its first picture and again at its end:
seconds after the plug-in for `settle viewer decoder prewarm rx_start rx_ready switch ncm carrier st_waiting
st_session picture`, then `front 0|1`, `carrier_drops n` (+ `carrier_lost` time: the H1 check of docs/38 §4)
and `end <reason>`.
Children's stdout go to `/dev/null` (nothing may fill the 20 MB `/tmp`, docs/34 §0). `REPORT=1`: the first
`LOG_SECS` of each session are logged in RAM and copied to `Documents/carplay/reports/cp_<stamp>/` (last 3).
Nothing is written to the unit's flash.

## 5. Keys and screen (owner's key rules of 2026-11-28, translated)

| Key | Card | App |
|---|---|---|
| HOME, MAP, climate / app keys, volume, mode, steering wheel | evdev listen / pass-through tricks | UISM's own: Apps goes to the background, the app gets `bg`, the picture stops, the phone stays connected |
| BACK (press) | minimize | `back-handled` and **`park`** at once: CarPlay hides behind the grid, phone stays connected; the tile (state line "Live - tap to show") brings it back. A held BACK does nothing more (the `long` status never came from UISM on the car; removed 2026-12-12) |
| MENU | swallowed | the launcher's app menu (spec 30 §5.2, launcher 1.7.0 `menu_items`; CarPlay never sees the key): **Back to CarPlay** / **Minimize** (= park) / **Clear navi arrow** (`menu hud-clear` → engine `hud-clear` → receiver key line `H clear`, docs/43 §4.1k; then back to CarPlay) / **Bad cable guard: On/Off** (`menu ride-out`, toggles `RIDE_OUT`, stays in menu) / **Auto-start on plug: On/Off** (`menu on-plug`, toggles `CARPLAY_ON_PLUG`, stays in menu) / **Prewarm at boot: On/Off** (`menu warm-boot`, toggles `WARM_AT_BOOT`, stays in menu) / **Stop CarPlay** (the launcher's `quit`: session torn down, app exits). Toggles write `Documents/carplay/config.txt` atomically and push live `menu-label` updates plus `set <KEY> <0|1>` to the engine; `"menu_item"` stays in `app.json` for older launchers |
| jog spin | grabbed while the picture shows | to the phone (`J n`; a swipe with `JOG=swipe`, else counted; no CarPlay knob yet) |
| SEEK +/- | media keys | `K next/prev` (UISM did not deliver them to app 25 in M0; kept for when it does) |
| push, tilts | swallowed | swallowed (only app 25 gets them while in front) |

Fullscreen: no launcher header while CarPlay shows (an older launcher's header BACK = a BACK press + release).
Screen (`cp_proto.SCREEN`, ≤ 8 words a line): Plug in your iPhone / Connecting / CarPlay is on / CarPlay ended
(+ **Start CarPlay** button) / CarPlay is not available (+ reason) / Closing CarPlay; footer "BACK hides
CarPlay. MENU to stop it." Tile state lines: Plug in iPhone, Connecting, Live, Live - tap to show, Ended,
Not available.

**Auto-jump (gopro.md D-open default):** a session that starts while CarPlay is out of sight sends `want-fg`
on its first picture (launcher: unpark + shell event 136), unless the owner hid CarPlay after that session
started. `AUTO_FG=0` turns it off.

**Parked picture (`PARK=1`, the default since 2026-12-11; docs/47 sections 5-6).** `suspend` moves the viewer's window to
the rear-display half of the X screen (y + 720) and keeps the decoder, so `resume` needs no key frame. Not
while AppCamera's window is viewable (R); a camera seen while parked, or `PARK_MAX` s parked, turns it
into the normal suspend. Car-proven 2026-12-11 (53 parks, instant return; the owner: "no issue whatsoever").

**Delimiter after each picture (`NATIVE_AUD=1`, the default since 2026-12-12; docs/47 sections 7-8).** cpstream `--aud 1`
appends an access unit delimiter to every picture. The unit's h264parse ends a picture only when the next
one starts, so on a still phone screen the last picture (after reverse: the fresh key frame) stays in the
parser until something on the phone changes. Parser behaviour measured with the car's gst-launch in the
emulator; car 2026-12-12: MIX decoded three sessions with them, a reverse with no touch came back in 0.5 s.

**New decoder on the same FIFO (docs/47 section 8, 2026-12-12).** The viewer keeps the FIFO open across decoder
restarts, so cpstream never saw them: after reverse it kept feeding P-frames, MIX failed to init on them, the
replacement decoder lost the fresh key frame to the drain, and the receiver's one-a-second limit dropped the
next request: no picture until the next reverse. Now the viewer sends cpstream SIGUSR1 first (pid in
`<tmp>/cpstream.pid`), waits 50 ms, then drains: cpstream drops its queue and writes nothing until the next
IDR, which goes out behind SPS/PPS; a key-frame request inside the limit is sent when the second ends.

**Lost links and the switch back (docs/47, 2026-12-09).** The switch back to host waits for a quiet
link (`PORT_QUIET_MIN`/`MAX`, `roleswitch.py --quiet --busy-leave`); a link still busy is left in device
mode and handed back later. After a lost link a new session starts by itself (`AUTO_RECONNECT`,
`AUTO_MAX` in 10 min); a phone that never comes back gets the `replug` screen, and with `PORT_CYCLE=1` a
port power cycle first. `TRIAL=1` runs the Excursion 19 test once; `UNIT_LOGS=1` copies the unit's logs
to `Documents/carplay/unit/` (temporary diagnostics).

## 6. Configuration

`data/config.txt`, overridden by `Documents/carplay/config.txt` (whitelist, `cp_proto.CONFIG`; never
executed): PREWARM, PREWARM_SECS, PREWARM_PICS, PREWARM_SETTLE, OVERLAP, PLUG_SETTLE, DECODER, VIDEO_MAP, PHONE_H, JOG, JOG_AXIS, LINK_GRACE,
PHONE_SILENT_WARN, PHONE_SILENT_EXIT, NATIVE, NATIVE_QUEUE, NATIVE_AUD, MAX_FPS, AUTO_FG, REPORT, LOG_SECS, SIMULATE, HUD,
RIDE_OUT, RIDE_OUT_SECS (ride out a bad cable: after a lost link the port, the receiver's place and the warm
decoder are kept for RIDE_OUT_SECS while a fresh receiver waits for the iPhone; default on, 20 s; docs/47 §9),
CARPLAY_ON_PLUG, WARM_AT_BOOT (read by the service, §10),
HUD_METRIC (HUD=1: the receiver subscribes to the phone's route guidance and relays the turn arrow to the
HUD/cluster over can0, docs/43; default 1 since 2026-12-11, the car's HUD drew the relay's frames, docs/43 §4.1i; `data/hud_profile.txt`, a
`Documents/carplay/hud_profile.txt` copy wins).

## 7. Build

`apps/carplay/build.sh` (run by `make_cartridge.sh`): copies the chain, py26-lints our four files, runs the
x8 selftest, compiles cpchacha/cpstream for i686, links `libcpchacha.so` (ld.lld `-shared`) and `cpstream`
(`xlink`, NEEDED libc + libpthread, symcheck), ships the objects as `*.obj`, makes the pre-warm clip from
nothing (`make_prewarm.py synth`, docs/53), ships only `setup_codes.txt` as the state seed (each car makes
its own identity and device id at its first session, docs/53) and the icon. `G80_CARPLAY_SIM=1` adds
`data/sim` + `SIMULATE=1` (emulator only; only this build needs the Excursion 8 capture). `X25=1` turns on
the Excursion 25 check (docs/53; lab card only).

## 8. Tests

`python3 apps/carplay/test_carplay.py` (`CP_TEST_PY=<full path of python2.7>` runs the engine and adapter under Python 2; a full path, as `cp_root.sh` resets `PATH`):
pure parts; the real engine through `cp_root.sh` with fake receiver / role switch / viewer / ifconfig / USB
bus (plug-in → live → bg/fg reach the viewer → jog and seek reach the receiver → unplug → teardown order →
ended → idle; stdin EOF mid-session; the excursion 15 card running = refused, then Start); the real adapter on
an fd-3 socketpair driving the real engine (hello 1280x720, ready, titles, BACK → back-handled + park, want-fg
after a hidden plug-in, `quit` (Stop CarPlay) → teardown → exit 0). Launcher: `apps/launcher/test.sh fullscreen`. Launcher: `apps/launcher/test.sh park` (6 cases, spec 30 §5.1).

## 9. Open (before the car)

1. **Emulator E2E** (AGENTS.md mandate; not run, the emulator is another agent's): `G80_CARPLAY_SIM=1`
   cartridge, instance 1: tile → sudo route works as meego → simulated session → picture path (xv rung) inside
   the app window under the header → BACK parks, tile resumes, HOME/FG, BACK held ends → card pulled mid-session
   (engine from RAM tears down) → unattended run ends by itself.
   **Run 2026-12-06 (instance 1, by hand after `apps/tools/emulator_e2e.sh --keep E3`, 26/26 PASS):** tile →
   engine via sudo → simulated session → picture inside the app window under the header; startup line
   `settle 4.1 viewer 5.1 rx_start 4.5 rx_ready 4.7 st_waiting 6.8 picture 8.0` (receiver started with the
   viewer, OVERLAP=1), the same line with `end app-closed` at close; BACK parks, the tile resumes; card pulled
   mid-session → app killed, no engine/receiver/decoder left; app closed → exit 0, /navi ro again. **Not
   covered:** the pre-warm and its picture counting (off with SIMULATE=1, no MIX decoder in the emulator: car
   only); BACK held only parked (no `long` from the emulator's UISM, open as before); HOME/FG and the
   unattended end were not run.
2. **Car, D4**: the sudo route as meego (spec 70 §10 item 7), the MIX sink drawing into a reparented child
   window (the card's sink window was a child of its own popup), UISM's BACK statuses for app 25 (does a
   release / long arrive?), touch mapping at 1280x627.
3. Owner (2026-12-12): BACK held never worked; the end-for-good key is MENU → Stop CarPlay; opening another app while
   CarPlay is parked ends CarPlay (launcher rule: one app at a time); since launcher 1.6.0 the
   CarPlay service opens CarPlay on a plug-in when `CARPLAY_ON_PLUG=1` (§10).

## 10. The CarPlay service: CARPLAY_ON_PLUG, WARM_AT_BOOT (launcher 1.6.0, 2026-12-16)

`app.json` declares `"service": {"exec": "bin/carplay-service"}` (spec 30 §10). The launcher starts it about
1 s after its own `ready` at boot (and when the card is put in), as meego, cwd `/`, fd 3 = `g80svc/1`, no
window. Files: `apps/carplay/carplay_service.sh` → `bin/carplay-service` (`exec python -B lib/cp_service.py`),
`apps/carplay/cp_service.py`, tests `apps/carplay/test_cp_service.py` (`CP_TEST_PY=<path of python2.7>` runs
the service under Python 2) and `apps/launcher/test.sh svc` (`svc_carplay` hosts the built folder).

It reads the same options as the app (`data/config.txt`, the `Documents/carplay/config.txt` copy wins):

* **Both 0 (the default):** it does nothing at all (no line to the launcher, no write) and exits 0, which the
  launcher takes as "done": no restart.
* **`CARPLAY_ON_PLUG=1`:** once a second it looks at the console port (`/sys/bus/usb/devices/1-1`, or a
  device behind a hub on it, `1-1.<n>`; docs/47) for vendor `05ac`. A plug-in sends `open`; the launcher opens
  CarPlay (and asks the shell for the front when Apps is in the background), and the app does the rest as
  after a tap (its own plug detection, `PLUG_SETTLE`, pre-warm, role switch, `AUTO_FG`). An iPhone already
  plugged in at boot counts as a plug-in. **Not** a plug-in: the iPhone coming back while the engine runs or
  within 10 s after it ended (`/tmp/g80carplay/engine.pid`; that is the engine's own switch back to host mode,
  for example after Stop CarPlay, so Stop is not undone), and an iPhone already there when a crashed service is
  restarted (`G80_SERVICE_RUN` > 1). The launcher never interrupts the owner: another app open (also parked),
  CarPlay under its menu, or Settings / a dialog in front = `busy …`, logged and dropped (a later unplug +
  plug-in asks again); `busy too-soon` / `busy starting` are asked again twice, 3 s apart. CarPlay parked =
  unparked. **Trade-off:** with this on, a plugged-in iPhone always becomes CarPlay, so it is never the car's
  iPod / USB music source (the role switch takes the port); set 0 to use the iPhone as an iPod.
* **`WARM_AT_BOOT=1`:** the service runs `cp_warm.py` (as `meego`; `/dev/dri/card0` is `root:video 0660` and
  `meego` is in `video`, `AppMediaPlayer` uses MIX without root). It copies `data/prewarm.h264` and
  `/app/bin/gst-registry` into `/tmp/g80carplay_warm/` (no open fd on the card), creates its popup window
  already reparented to the root window at `(0, 720)` (the unused rear-display half of the 1280×1440 X
  screen, car-proven by `PARK=1` in Excursion 19, docs/47 §§5-6), feeds `prewarm.h264` to
  `MixVideoDecoderH264 ! MixVideoSink`, replaces the counting decoder with a silent idle one once warm, and
  keeps it parked there (`O_RDWR` FIFO open, CPU ≈ 0%) with status in `/tmp/g80carplay_warm/status`.
  * **Reverse-camera guard:** checks `AppCamera` before starting and every 0.5 s; if viewable (or X fails),
    it yields immediately (`state=camera-yield`). Camera up when the warmer starts (backing out at boot;
    nothing was started) is looked at again every 5 s for up to 5 min; a yield after the decoder started is
    retried at most 3 times per boot.
  * **No stray processes:** the status file is meego-writable and may be stale, so the engine (root) signals
    its `pid` only if `/proc/<pid>/cmdline` is `cp_warm`, and its `decoder_pid` only if it is `gst-launch`.
    A warmer that dies or is killed without its own shutdown has its decoder killed by the service
    (`kill_orphan_decoder`): a MIX sink whose window is gone must not keep the video plane.
  * **Handoff:** when a CarPlay session starts, `cp_engine.py` calls `cp_warm.release_boot_warm()` to stop
    the parked warmer (≤ 1.5 s); if `state=warm`, the engine skips its in-session pre-warm clip and goes
    straight to receiver + role switch (if still `warming`, it falls back to the normal pre-warm).
    **Unproven assumption:** skipping the in-session pre-warm relies on H1 (the link drop when MSVDX starts
    with the gadget link up) being about the first decoder start after boot only (docs/38 §2.6, §4: never
    measured). The first car sessions with `WARM_AT_BOOT=1` answer it: `chip already warmed at boot` in
    `carplay.log`, then `carrier_drops` in the timing line must be 0. If not, turn `WARM_AT_BOOT` off.
  * **Live config reload:** while running, the service reloads `Documents/carplay/config.txt` when its mtime
    changes, so MENU toggles for `CARPLAY_ON_PLUG` and `WARM_AT_BOOT` take effect without rebooting (if both
    were 0 at boot, the service exited 0 and picks up the new setting at the next boot).
  * **Car check needed:** confirm nothing appears on the front display at boot, `service.log` shows
    `boot warm ready`, and `carplay.log` shows `chip already warmed at boot` with no link drop on switch.

Log: `Documents/carplay/service.log` (64 KB, then `service.log.1`; ≤ 128 KB). Lines are kept in memory (≤ 200)
and written in batches at most every 5 s, each inside an `rw` … `ro` window from the launcher (the card stays
read-only otherwise); a refused `rw` keeps them for the next try (60 s later). The launcher's own record
(starts, exits, the stderr tail of a crash, the service's open requests) is in `launcher.log`.
