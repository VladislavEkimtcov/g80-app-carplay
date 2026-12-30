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
                            0x123 approach bar (only near the turn), 0x506 trip on the cluster (Excursion 23, docs/51)
apps/carplay/cp_service.py  the service (§10): started by the launcher at boot, opens CarPlay on plug-in & warms chip
apps/carplay/cp_warm.py     out-of-sight MSVDX prewarmer (§10): hidden window at y=720 until CarPlay starts
apps/carplay/carplay_service.sh -> bin/carplay-service
apps/carplay/cp_tp.py       the next street on the HUD: CAN-TP F0 via the micom manager's D-Bus call, run as meego
apps/carplay/cp_music.py    music on the car's speakers (§11): source, song line, helpers; host-tested
apps/carplay/cp_siri.py     Siri on the voice button (§12): when, and what goes back to the car; host-tested
apps/carplay/lib/cpkeys.c   the voice button: grab, uinput stand-in, held or pressed (§12)
apps/carplay/lib/cpsiri.c   Siri's sound: speakers and microphone, encrypted RTP both ways (§12)
apps/carplay/cp_share.py    both ask the launcher before they take the car's sound (§11.7); host-tested
apps/carplay/cp_snd.py      its hand on the session bus, run as meego: main source, Jukebox text
apps/carplay/lib/cpaudio.c  its mixer: decrypts the phone's audio, mixes directions over music, feeds aplay
apps/carplay/hud_profile.txt HUD frame profile (kinds, approach, units) -> data/hud_profile.txt
apps/carplay/cp_root.sh     root helper run through the sudoers route (§4.1)
apps/carplay/config.txt     defaults -> data/config.txt
apps/carplay/make_icon.py   140x140 tile icon; the Home > Media tile's three pictures (§13)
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
`sudo -n /bin/cp bin/cp_root.sh /tmp/AppUpgrade` then `sudo -n /tmp/AppUpgrade g80carplay <app> <data> <wid> <w> <h> <audio,keys>`. The last argument is what the launcher shares out
(`G80_AUDIO`, `G80_KEYS`; `-` = nothing); `cp_root.sh` sets both again. **`sudo` drops the environment** (the factory's `/etc/sudoers`:
`Defaults env_reset`, neither name in `env_keep`). Up to 1.11.1 nothing carried them over, so in a car §11.7 and the launcher's buttons (§12)
never ran, while every test that starts the receiver's parts by itself passed (found 2026-12-29). `share_emulator_e2e.sh tile` goes the whole way,
from the tile through `sudo` to the receiver, with a simulated phone: the held voice button on the car's home screen comes to CarPlay (emulator, 2026-12-29).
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
**What survives the end** (1.12.0). `siri_last.txt`, `music_last.txt` and `guidance_last.txt` (which app guides, whether it gives a car its
guidance, whether maneuvers came; no names of places) are written every minute when there is something new, and at once when the session is
to end, before anything is closed. Before, they were written last, after the helpers had ended; the launcher leaves an app 2 s, so a session that ended with CarPlay
closed or the car switched off mostly left nothing. `carplay.log`: `engine start …, the launcher shares out: sound buttons`. `service.log`: `wheel: on | ready | lost
| no … | off`, `voice button held: ours | the car's`, `music: want … | yes … | no … | done …`, `press: hold | tap | SEEK next | SEEK prev` (400 lines a receiver).
Children's stdout go to `/dev/null` (nothing may fill the 20 MB `/tmp`, docs/34 §0). `REPORT=1`: the first
`LOG_SECS` of each session are logged in RAM and copied to `Documents/carplay/reports/cp_<stamp>/` (last 3).
Nothing is written to the unit's flash.

### 4.5 The bad cable guard (`RIDE_OUT=1`; 1.3.0, owner 2026-12-21: "WAY more persistent, do not give up the port at all, focus on re-establishing the connection")

A link failure after the first role switch of a session never ends the session. The failures:
`link-lost`, `phone-silent`, `receiver-died`, `roleswitch-ended`, `no-certificate`. `Session.ride_takeover`
removes the exit request, and `Session.ride` reconnects. The viewer and its warm decoder are kept
throughout, so the picture comes back with no pre-warm.

1. **CarPlay mode** (`RIDE_OUT_SECS`, 20 s): the role switch keeps the port in device mode. A fresh receiver
   waits for the iPhone's next connection. It is restarted (3 s apart: the chip fails a quick second
   certificate read) whenever it ends. The number of drops per session has no limit (the old cap was 5).
   Car 2026-12-16: after a short drop the phone set up the gadget again by itself 13 s later.
2. **Re-acquire**: if the picture is not back by then, the receiver is stopped and `ncm0` taken down.
   The switch back to host mode follows, with the usual quiet gate. This switch is only there to find the
   iPhone again. When the phone is on the bus for `PLUG_SETTLE` s (the car's own iPod check first), the
   receiver and the role switch start again at once (`receiver` step, `ride_phase` `ra_go`).
   If the quiet gate leaves the port in device mode (a busy line), the phone is probably still talking
   to the gadget. The engine then gives it another CarPlay-mode window first. Re-acquires that bring no
   picture are spaced out: the first look comes after 3 + 5 × failures s, at most 30 s.
3. **The iPhone stays away in host mode**: it can stay a USB host after a lost link (docs/47 §2). The
   engine then power-cycles the port (`roleswitch.py cycle`, the UCS switch; car-proven in Excursion 19:
   phone back 2.9 s). It does so 10, 30, 60 and 120 s after host mode, then every 5 min. From the second
   cycle the screen says "Plug in the iPhone again". **Never** while another USB device that is not a hub
   is on the console port: a stick is never power-cycled.

It ends only the owner's way: Stop CarPlay, the app closed, ACC off (the launcher's power-off close), or
the iPhone's own CarPlay stop (`phone-teardown`). A teardown with no role switch running and the port in
device mode hands the port back after the session (`port_device_t`, as docs/47). The cost: while it
waits in CarPlay mode (step 1), a USB stick on the console port is not seen. Stop CarPlay frees the port
at once. `RIDE_OUT=0`: the old way, where a drop ends the session (and `AUTO_RECONNECT` applies).
carplay.log lines: `ride out n (<why>)`, `re-acquire n: ...`, `picture back x s after the link was lost`.

## 5. Keys and screen (owner's key rules of 2026-11-28, translated)

| Key | Card | App |
|---|---|---|
| HOME, MAP, climate / app keys, volume, mode, steering wheel | evdev listen / pass-through tricks | UISM's own: Apps goes to the background, the app gets `bg` (and `N reset` releases any held knob state), the picture stops, the phone stays connected |
| BACK (press / release) | minimize | with `JOG=knob` (default), while the picture is up (state `live`): `back-handled` and CarPlay **`AC Back`** (`N back 1`/`0` on knob HID uuid `3`); on the plug-in / connecting / ended / error screens BACK parks (the phone has nothing to go back in; the release is still forwarded so no AC Back stays held). With `JOG=none` or `swipe`: `back-handled` and `park` (fallback). A held BACK does nothing more (the `long` status never came from UISM on the car; removed 2026-12-12) |
| MENU | swallowed | the launcher's app menu (spec 30 §5.2, launcher 1.7.0 `menu_items`, a side menu with tick boxes from launcher 1.15.0; CarPlay never sees the key): **Minimize** (= park; BACK or MENU goes back to CarPlay; launchers before 1.12.1 show **Back to CarPlay** above it) / **Clear navi arrow** (`menu hud-clear` → engine `hud-clear` → receiver key line `H clear`, docs/43 §4.1k; then back to CarPlay) / **Bad cable guard: On/Off** (`menu ride-out`, toggles `RIDE_OUT`, stays in menu) / **Auto-start on plug: On/Off** (`menu on-plug`, toggles `CARPLAY_ON_PLUG`, stays in menu) / **Enable audio relay: On/Off** (`menu music`, toggles `MUSIC`: sound, song and the tile in Home > Media, §11, §13, stays in menu) / **Siri on voice button: On/Off** (`menu siri`, `SIRI`, §12) / **CarPlay directions: On/Off** (`menu voice`, `NAVI_VOICE`, §11.6) / **Siri and call volume**, **Directions volume** (`menu siri-level|navi-level <dB>`, the launcher's adjuster, §11.6) / **Prewarm at boot: On/Off** (`menu warm-boot`, toggles `WARM_AT_BOOT`, stays in menu; in `menu_more`: shown by launcher 1.9.0 and later, whose menu scrolls) / **Stop CarPlay** (the launcher's `quit`: session torn down, app exits). Toggles write `Documents/carplay/config.txt` atomically and push live `menu-label` updates plus `set <KEY> <0|1>` to the engine; a change that the running session takes up only in part (`cp_proto.menu_notice`: relay, directions or Siri switched on, the cable guard either way, or the first of the boot service's settings) also sends `notice Restart the car to apply this change fully.` (launcher 1.10.0 shows it as a pop-up); `"menu_item"` stays in `app.json` for older launchers |
| jog / tune spin | grabbed while the picture shows | to the phone (`J n`; `JOG=knob` sends wheel delta + rest on uuid `3`, `JOG=swipe` sends a swipe, `JOG=none` counts only) |
| SEEK +/- | media keys | the launcher's (1.13.0, spec 30 §12): to the phone while our music is the car's source (§11.5), else the car's. As a key of the app in front: `K next/prev` (UISM did not deliver them to app 25 in M0; kept for when it does) |
| push / tunepush, tilts (incl. diagonals) | swallowed | with `JOG=knob` (default): `push`/`tunepush` → knob Select (`N select 1`/`0`), tilts → 4-way nudge (`T x y`, `±127` for 80 ms then rest, matching Durak's diagonal mapping). With `JOG=none`/`swipe`: swallowed |

Fullscreen: no launcher header while CarPlay shows (an older launcher's header BACK = a BACK press + release).
Screen (`cp_proto.SCREEN`, ≤ 8 words a line): Plug in your iPhone / Connecting / CarPlay is on / CarPlay ended
(+ **Start CarPlay** button) / CarPlay is not available (+ reason) / Closing CarPlay; footer "BACK hides CarPlay.
MENU to stop it." (every `JOG` mode: the footer only shows without a picture, where BACK parks). Tile state
lines: Plug in iPhone, Connecting, Live, Live - tap to show, Ended, Not available.

**Auto-jump (gopro.md D-open default):** a session that starts while CarPlay is out of sight sends `want-fg`
on its first picture (launcher: unpark + shell event 136), unless the owner hid CarPlay after that session
started. `AUTO_FG=0` turns it off.

**Parked picture (`PARK=1`, the default since 2026-12-11; docs/47 sections 5-6).** `suspend` moves the viewer's window to
the rear-display half of the X screen (y + 720) and keeps the decoder, so `resume` needs no key frame. Not
while AppCamera's window is viewable (R); a camera seen while parked, or `PARK_MAX` s parked, turns it
into the normal suspend. Car-proven 2026-12-11 (53 parks, instant return; the owner: "no issue whatsoever").

**After reverse (1.3.2; docs/47 section 10).** When the camera ended a suspend or a park, or AppCamera was seen
while CarPlay was in front, the viewer moves its window to the rear half and back (0.3 s, decoder kept) once
it is in front, the picture counts as up and AppCamera is not viewable (checked every 0.5 s while in front).
Car 2026-12-20: after reverse the screen showed CarPlay's own page until HOME + Apps did that move by hand.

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
executed): PREWARM, PREWARM_SECS, PREWARM_PICS, PREWARM_SETTLE, OVERLAP, PLUG_SETTLE, DECODER, VIDEO_MAP, PHONE_H, JOG (`knob` default: 3rd HID device uuid `3` with `primaryInputDevice=1`, Multi-axis Controller descriptor from `steelbrain/carplay` MIT, `BACK` → `AC Back`, spin/push/tilts → knob; `swipe` / `none`: exact 2-device `/info` rollback, `BACK` parks), JOG_AXIS, LINK_GRACE,
PHONE_SILENT_WARN, PHONE_SILENT_EXIT, NATIVE, NATIVE_QUEUE, NATIVE_AUD, MAX_FPS, AUTO_FG, REPORT, LOG_SECS, SIMULATE, HUD,
RIDE_OUT, RIDE_OUT_SECS (the bad cable guard, §4.5; default on, 20 s),
MUSIC, MUSIC_DEV, MUSIC_HOLD (§11; MUSIC default off), NAVI (§11.6; default off), NAVI_VOICE (§11.6; default on),
SIRI, SIRI_HOLD_MS, SIRI_DUPLEX (§12; SIRI default on since 1.12.0), CALL_KEYS (§12.4; default off, not in the menu),
CARPLAY_ON_PLUG, WARM_AT_BOOT (read by the service, §10; both default on since 1.3.0),
(JUKEBOX_TILE is gone: the tile goes with MUSIC, §13; an old card's line is passed over),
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
1.3.0: `test_engine_ride_out` (the bad cable guard: CarPlay-mode window, re-acquire with a second role switch,
port power cycles with backoff and none with a stick on the port, `phone-silent` ridden out, the owner's
TEARDOWN never ridden out), `test_prime` (the boot prime through `cp_root.sh`, the certificate cache, the
engine from the RAM stage, a changed card = from the card), `test_cp_service.py` (power gate, stick, prime
once). Emulator: `service_emulator_e2e.sh` (a running instance with the launcher and this app on the card in
`/navi`): the defaults, MICOM's power state over D-Bus, the prime through the real sudoers route on Python
2.6, the parked decoder, car off → released and no warm-up, car on → warm-up again, a USB stick on 1-1 →
`--no-port` while the car still mounts it (2026-12-21: 18/18). The ride-out needs the car (no gadget link
in QEMU).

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

**1.3.0 (2026-12-21): both are on by default, behind the battery guard (§10.2), and the boot warm-up
includes the boot prime (§10.3).**

`app.json` declares `"service": {"exec": "bin/carplay-service"}` (spec 30 §10). The launcher starts it about
1 s after its own `ready` at boot (and when the card is put in), as meego, cwd `/`, fd 3 = `g80svc/1`, no
window. Files: `apps/carplay/carplay_service.sh` → `bin/carplay-service` (`exec python -B lib/cp_service.py`),
`apps/carplay/cp_service.py`, tests `apps/carplay/test_cp_service.py` (`CP_TEST_PY=<path of python2.7>` runs
the service under Python 2) and `apps/launcher/test.sh svc` (`svc_carplay` hosts the built folder).

It reads the same options as the app (`data/config.txt`, the `Documents/carplay/config.txt` copy wins):

* **Both 0**, `MUSIC` too (and with launcher 1.11.0 `NAVI` and `SIRI`, §11.7): it does nothing at all (no line to the launcher, no
  write) and exits 0, which the launcher takes as "done": no restart.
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
    When it is the service that was killed (a launcher that crashes takes it along), the warmer sees that init is its parent and
    ends by itself (`service-gone`, 1.11.0); before that it stayed, and the next service started a second one.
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

### 10.1a Card updates come first (1.3.1)

While a card update or an install / restore card runs (UISM's `/tmp/AppUpgrade`; `cp_app.update_running`,
CarPlay's own `g80carplay...` uses of the route excluded), the service asks the launcher for no `rw` / `ro`,
starts no boot prime and opens nothing. Its log lines wait in memory. Why: each log flush remounts `/navi`
rw and then ro, and a remount ro under a running installer cut the restore card's writes short (emulator
E9, 2026-12-21). Nothing on the unit changed: the installer's fail-safe held. The launcher itself still
does not know about card updates (a platform gap). The service checks before each flush, so only a flush
in the same moment as the update's start can still meet it.

### 10.2 The battery guard (1.3.0)

The unit also boots on the 12 V battery with the car off, for example when a door opens, and runs for a
while. The owner, 2026-12-21: a car used as a storage shed must not go flat. The service asks MICOM
whether the car is on: `com.lge.car.micom` `/SysInfo` `LgeDBus_AskSysLastStatus` on the session bus, as
AppSettings and the shell do. "On" = byte 2 bit 0 (ACC) or byte 1 bit 1 (IGN); see docs/36 §1.2 (car
reply `03 23 0b`). It asks every 10 s while the car is on and every 5 s while it is off. The address
comes from `DBUS_SESSION_BUS_ADDRESS`, inherited from UISM through the shell and the launcher. Without it
the service never connects, so libdbus never autolaunches a bus of its own.

* **Car off:** no prime, no warm-up, and no auto-start for an iPhone. A warm decoder that is already
  parked is released (`boot warm stopped (disabled)`).
* **Car on again:** the warm-up and the prime run. An iPhone that is already plugged in counts as a
  plug-in.
* **No answer** (`unknown`): treated as on, and logged once. The warm-up is a few seconds of work, and
  power-off is MICOM's own decision (`LgeDBus_EventRequestSleep` / `SetSleepConfirm` are UISM's); nothing
  in the app takes part in it.

The engine itself is closed at ACC off by the launcher (`ev 801/3211`).

### 10.3 The boot prime ("USB possession", 1.3.0)

Once per boot, with the car on and `WARM_AT_BOOT=1`, the service runs
`cp_root.sh g80carplay-prime <app> [--no-port]` through the same sudoers route as the engine (§4.1). It
runs only when no card update is running and no engine is running. While it runs (≤ 20 s, a hard alarm in
`cp_prime.py`), the service asks for no `open`. A CarPlay start in that time waits for the prime to finish
(`cp_app.prime_running`) instead of racing it for `/tmp/AppUpgrade`. The prime has two parts:

* **RAM stage** (always): `lib/` and `data/` are copied to `/tmp/g80carplay/stage` with their mtimes, and
  the Python is compiled there once. Every later engine start copies from the stage, which is faster and
  reads nothing from the card, but only when the card's `ls -ln lib data` still matches `stage/stamp`.
  Otherwise the engine copies from the card as before. carplay.log: `engine start ... from the boot RAM
  stage`. The native helpers are checked there, and linked with the unit's gcc if the Mac link does not
  run.
* **Port** (skipped with `--no-port`: the service saw a USB mass-storage device, class 08, on the console
  port 1-1, or behind a hub on it; the port then stays the car's for music or a recovery stick). The prime
  checks that `/dev/mfd-iap2` exists and that the role-switch netlink socket can be made (made and closed;
  nothing is sent). It reads `otg_mode`, only to report it. It reads the MFi chip's certificate once into
  `stage/chip_cert.der` (root, 0600). The engine passes that file to the receiver as `X15_CHIP_CERT`. The
  receiver checks it again (root's, 0600, one whole DER SEQUENCE) and then reads no certificate on the
  chip at connect time. That is exactly when the car's own iPod check may be using the chip (docs/38 §5
  risk 2). The chip still signs every challenge itself.
  The chip is not read when an Apple device is already on the bus. A bad read is never saved. A second
  prime in the same boot keeps the first read.

The prime never switches the port and never talks to a phone. It writes nothing to the card or the flash.
Its status is in `stage/prime.txt`, and its result line goes to `service.log`
(`boot prime ended (...): state=done port=ready chip_cert=... native_lib=...`).

## 11. Music and directions on the car's speakers (1.4.2, directions 1.7.0; used in the car since 2026-12-23)

**Off by default** (`MUSIC=0`; MENU → `Enable audio relay`: music, the song on the cluster, directions over it, calls and
voice apps, §12) until the car has proven it. `NAVI=0`, MENU → `Directions over radio`, is §11.6. What is known from the
car: a tone on `hw:0,1` with main source `0x61` (Jukebox, S/PDIF) was heard cleanly, 2 of 2 runs (Excursion 27).
What is not: the phone's own `media` stream (no log of ours holds one), playing for longer than 5 s, the text.

```
iPhone ── type 100 media / 101 voice, RTP over UDP ──► lib/cpaudio ──► aplay ──► hw:0,1 ──► amplifier
       ── /command duckAudio, unduckAudio ───────────► (decrypt, mix, duck, S16_LE 48 kHz)
       ── iAP2 0x5001 NowPlayingUpdate ──► cp_music.Relay (in the receiver, root)
                                              │ lines: base, main, away, text, query
                                              ▼
                                           cp_snd.py (meego, session bus) ──► MICOM 0x0110 source, TP 0x4E2 text
```

* **cpaudio** owns the UDP ports (the sound never enters Python). Two lanes, 80 ms of buffer each, lost packets become
  silence, one frame is dropped or doubled when the phone's clock and the car's drift apart. Directions are mixed over
  the music, which goes down as the phone says (-14 dB in 0.5 s) and comes back by itself 10 s after the last word if
  the phone forgets. It reports `audible media`; it never plays unasked.
* **Taking the source.** On `audible media`: the car's own source is read from the MICOM lines of
  `/log_data/log/log.log` (`01 10 <src> <mute>`), else asked with `0x0212`. Not known, or a disc (`0x20`-`0x23`): not
  taken, no sound, the reason logged. Then `0x0110 61 00`, and sound 0.3 s after `cp_snd.py`
  says it was sent (emulator, 2026-12-22: a fixed wait let the first sound out before the switch).
* **Giving it back:** after `MUSIC_HOLD` (15 s) without sound, when switched off, at the session's end, and by
  `cp_snd.py` alone when its input closes (the receiver crashed or was killed).
* **The driver wins.** Another `0x0110` from the car: stop, give nothing back (the new source already plays), press
  Pause on the phone. The phone's music takes the source again only after 3 s of quiet or with a new stream.
* **VR, Siri and traffic are not the driver choosing:** the car re-sends its own source when they close (Excursion 27).
  Within 1.5 s of a closing `0x0112`, or after a mute or a transient source, ours is taken back after 0.5 s; at most
  6 times a minute, then the car keeps it. And nothing counts as the driver's choice before our own `0x61` has been in the
  log (or 2 s after it was sent): until then it is another app that gives the car's source back, and only what we go back to.
* **A source asked for by voice is the driver choosing** (1.9.0). "SiriusXM" said to the car's own voice command while SiriusXM
  lies under ours ends with the very lines of a cancelled command, so ours was taken back (owner, 2026-12-24). UISM's line
  `OnHandleVehicleVRCommand C[n]` before them tells the two apart (docs/54 §10): the car's next source within 10 s is then the driver's.
* **A busy or missing device:** the source is given back, 3 more tries (1, 2, 4 s), then not until the next stream.
* **Directions alone** (radio playing) never take the source; §11.6 plays them. Siri and calls are §12.
* **A ringtone** (`audioType alert`) is played as music is; the car's own source is back 3 s after it, not after 15.
* **The song:** `Title · Artist` as the factory Jukebox sends it (`04 E2 <len> <UTF-16LE>`). Up to 32
  characters stand still; longer lines move 3 characters a second for as long as the
  song is on, the end running into the start, as on a karaoke machine (owner, 2026-12-28). Not while the car talks. Cleared with `04 E2 02 00 00`. With it goes the cluster's Jukebox state, §11.8.
* **Time and track** (same frame, built as `SendClusterData_Progress` does): operation `7B`, area 7, preset `1F`, track number
  or `FFFF`, seconds, minutes, hours, frequency `1FF`, disc `F`; once a second while it changes. The phone tells the time at a
  change only; in between it is counted. A song without an artist shows its album (a podcast's show), one without a title
  its app.
* **Somebody calls:** with `CALL_KEYS` (§12.4) the caller's name takes the song's place while it rings.
* **SEEK, wheel and panel,** is next and previous on the phone while our source is on (held: the phone winds), else the car's. The launcher
  decides it (1.13.0): `app.json` says `"keys": ["seek"]`, and `audio key next|prev 1|0` comes with the lines of §11.7. With an older
  launcher `lib/cpkeys` does it (§12).
* `Documents/carplay/music_last.txt`: the events of the last sessions, newest first, 64 KB at most (sources, streams, counts; no song names).

### 11.6 Directions over the car's own source

`NAVI=1`: a spoken direction (type 101) while the radio, USB or a disc plays. Its source stays; the channel
of the car's own map voice is opened for it, `0x0112 00` (up to 1.7.1 `2A`), and the words go to `plughw:0,0`, where the factory's prompts play.

* **Order:** the first loud sample → `00 01` → 0.2 s → the words from their beginning (nothing is lost: cpaudio keeps 3 s) →
  0.7 s of quiet → the player plays out → `00 00`. Renewed every 5 s, closed by `cp_snd.py` alone after 15 s.
* **What one should hear:** the source goes down for the sentence and up again after it. MICOM does that for the map's voice on
  this channel (car, docs/54 §8, §10); with our own sound it is not proven. On `2A` the source stops, and SiriusXM did not come
  back by itself (owner, 2026-12-23).
* **The channel is shared with the car's map.** Our own lines are told from the map's by what we sent. If the map starts during
  our sentence, ours ends without closing the channel (`say away`), or the map would lose its sentence; if the car closes the
  channel during ours, it is opened again.
* **One voice at a time.** While the car's own map, voice command, phone or Siri is open, ours waits (its newest 3 s are kept);
  if one of them starts during ours, ours ends: it needs the same device. During CarPlay's own calls and Siri a direction is not heard.
* **Over CarPlay's own music** no channel is needed: mixed in software as before. Music that starts in the middle of a
  sentence waits for its end.
* `plughw:0,0` is exclusive: busy → that one direction is given up, logged.

**MUTE on the wheel is the car's own.** 1.7.0 to 1.8.0 took it when it was held, or pressed during a direction. In the car a long
press opened the car's Bluetooth Siri, and the owner wanted the binding gone (2026-12-24). The factory's own setting `Mute
Navigation Guidance` silences the car map's voice for 10 s: a fixed timer in UISM (docs/54 §6).

**How loud** (1.9.0; owner, 2026-12-24): MENU → `Directions volume` (`NAVI_LEVEL`) and `Siri and call volume` (`SIRI_LEVEL`), in dB
against what the iPhone sends, -12 to 12, 0 = Normal; live, saved, kept for the next session. Since 1.10.0 picking one opens the
launcher's adjuster (spec 30 §5.2 `range`, launcher 1.12.0): knob, `-` / `+` or a finger on the bar, 2 dB a click, each click
heard at once; `config.txt` is written when it has been still for 1 s, and at the end. On an older launcher a tap is the next of
-6, 0, 6, 10. (1.9.0, never released, took a saved volume below 0 for invalid at the next start and used 0.) `level DB` to
cpaudio (the voice lane only, the music stays) and to cpsiri, there before the echo canceller learns what the speakers
say. Raised, peaks above two thirds bend towards full scale instead of being cut (`lib/cplevel.h`); 0 changes no bit.

**Two voices, two switches** (owner, 2026-12-23; after 1.7.0). Neither changes the other:

| Switch | Silences |
|---|---|
| the talking head in the volume pop-up of the car's map (docs/54 §6) | the car map's voice only |
| MENU → `CarPlay directions` (`NAVI_VOICE`, default on, saved) | CarPlay's directions only, over its music and over the car's source; the music is not lowered for them |

The car map being muted does not matter to CarPlay's directions: the button is AppNavi's own, and in the car our beeps on `2A`
and `00` were heard with the map's voice muted and with it on (docs/54 §8).

Known gaps: with MUSIC switched on during a session, sound starts with the phone's next stream and the song appears
from the next session on (the phone is asked for it when it connects). RADIO
pressed while the car's own source is already FM steps to the next band and is seen as the driver's choice (emulator).

Tests: `test_cp_music.py` (the relay against a scripted car, `cp_snd.py`'s allow-list, `cpaudio` with real encrypted
packets into a real-time stand-in for `aplay`: level, byte order, ducking, losses, a direction by itself, the notes; SETUP
on the real receiver). `audio_emulator_e2e.sh` (directions, SEEK, MUTE as the car's own, the car's map voice, the two voice switches, a call, music, with
the real Xorg, UISM, MICOM manager and ALSA, and with the map card in the slot the real AppNavi). `cp_snd.py` can open and close `0x01` and `0x00`, and nothing else.

### 11.7 Sharing the car's sound with other apps (`cp_share.py`; launcher 1.11.0, `G80_AUDIO=1`)

The launcher decides which app may play, speak or listen (g80-platform `specs/30_launcher.md` §11). Without `G80_AUDIO` nothing
of this section runs and no `audio` line is sent. **In a car this is untested before 1.12.0:** `G80_AUDIO` did not get through `sudo` (§4.1), so CarPlay
took the source unasked, the launcher knew of no music of CarPlay's, and SEEK (its spec 30 §12) stayed the car's: with news playing on the
phone it changed the SiriusXM channel (2026-12-28).

```
Relay ─► SndGate ─► cp_snd.py       Share (one state for both) ─► Link ─► /tmp/g80carplay_audio.sock ─► cp_service.py ─► launcher
Siri  ─► SndGate ─► cp_snd.py         in the receiver, root                 0600; root or our user        AudioBridge
```

| The relay or Siri says | The gate |
|---|---|
| `main 1` | asks `want music driver` or `auto`; `yes` → on to MICOM. `no music voice` → the relay asks again every 0.5 s while the phone plays ("Hey Siri, play ..."). Any other `no` → given up, Pause on the phone (not for a ringtone) |
| `main 0`, `away` | on to MICOM; `done music` when `cp_snd.py` has sent the car's source, or after 1 s |
| `say 1`, `mix 1` | asks `want speech`, `want talk`; on to MICOM at `yes`. `no` → that direction is not spoken, Siri ends |
| `say 0`, `mix 0` | on to MICOM; one `done voice` when both channels are closed and the source, if it was ours to send, is sent |
| `now ...` | as it is after `own`; `now none` after `other`: the app that waits sends its source itself |
| `text ...` | only while the music is ours |

* **`auto`** = a ringtone, or music within 30 s after the phone's session came up without a touch, key, knob, wheel button, Siri
  or tile tap since. All else is `driver`.
* **`stop music`** (another app was chosen): silent, the car's source back, Pause on the phone, `done music`. `hold` is answered
  the same way: no other app speaks today.
* **No answer** in 5.5 s (music) or 2.5 s (a voice), or no service: it goes on as with an older launcher. When the service is
  there again it is told what CarPlay holds (`auto`), and lets go if another app has it by then.
* **The service** decides nothing. It lets go for a receiver that ended (after 1 s, in which `cp_snd.py` cleans up), that has
  said nothing for 15 s, or that does not let go 2.5 s after a `stop`. The lines pass also while the service waits for an
  answer to `rw` or `open`. With `G80_AUDIO=1` it also stays when only `NAVI` or `SIRI` is on, and a tap on the tile (§13)
  asks `open driver`.

Tests: `test_cp_share.py` (the real relay, Siri and `cp_snd.py`'s gate against a scripted launcher; the service's side);
`share_emulator_e2e.sh` (the real launcher, service, Surround, UISM and MICOM manager).

### 11.8 The input on the cluster (`cp_music.Cluster`, also in Surround; 1.11.0, 2026-12-28)

The cluster draws the input that `0x114` names, and only that input's text. Up to 1.10.0 the Jukebox state went out only when
a frame of the car's had been heard in the same session, "to have something to put back". The car sends one only when something
changes, so in a drive of 35 minutes with music (2026-12-26) it never went out: 204 texts, and the cluster stayed on the old input.
Surround sent the text alone, always.

* **As soon as the source is ours:** `07 FF FF FF FF FF E0 0F`, with the time and track when they are known, also without a song. Then the text.
* **Another state on the bus** is the car's: its radio goes on underneath and writes at a preset or a lost signal. It is kept, and
  0.5 s later the state and the line are ours again. States `07` and `0F` come from another app of ours: ignored.
* **A call** (`71`, `72`, `74`, from the phone app): nothing of ours until `73`, its end. If that was missed: after 60 s, if we play.
* **Giving it back:** the car's last state, if one was heard; then `cp_snd.py` asks the app of the car's source to draw itself:
  `EVT_UPDATE_CLUSTER` (6025) to the radio (`10`, `11`, `12`), SiriusXM (`B0`) or the media player (`31`, `41`, `70`), the event UISM sends
  after a call. So also after a crash. With source `00`, nothing, no app draws; UISM asks none then either.
* **The driver chooses the source that lay under ours** ("SiriusXM" over SiriusXM): its app was never off and draws nothing by
  itself, so it is asked (`paint SRC`). Any other source draws itself.

Tests: `t_cluster`, `t_paint`; `cluster_emulator_e2e.sh` (the real radio app, UISM, MICOM manager and can0; 2026-12-28, all passed: FM draws itself again when it is asked, also when only `cp_snd.py` is left).

1.5.0: the unit's ALSA library writes 24 KB of debug lines a second to `aplay`'s stderr, which went into a file in
`/tmp` (20 MB of RAM): full after about 14 minutes. `lib/cperr.h` now passes on only the real messages, 40 at most.

## 12. Siri, calls and voice apps (1.5.0; calls and the echo canceller 1.7.0, 2026-12-23; the hold, Siri and calls worked in the car with `lib/cpkeys`; through the launcher: emulator only)

**On by default since 1.12.0** (`SIRI=1`; MENU → `Siri on voice button`; owner, 2026-12-29). The sound path without the button
(Siri opened on the phone, calls, voice apps) is there with `MUSIC=1`, too. While CarPlay runs, with `SIRI=1`:

| The driver | Gets |
|---|---|
| holds the voice button (0.5 s) | CarPlay's Siri. Keep holding while you speak, or let go: both work |
| presses it | the car's own voice command, as ever (it starts when the button is let go) |
| presses or holds it while Siri is open | Siri again: it stops talking and listens |
| uses it during a call or the car's own voice command | what the car does without us |
| says "Hey Siri", or opens Siri on the iPhone | the same sound path, without the button |

Siri is sound only when CarPlay is out of sight: the car's screen stays as it is.

```
voice button ──► lib/cpkeys ──pre, hold, up──► cp_siri.Siri ──requestSiri 1, 2, 3 (event channel)──► iPhone
  (every other key goes through)                    │ mix 1 / mix 0            SETUP type 100 speechRecognition
                                                    ▼                                       │
                               cp_snd.py (meego) ──► MICOM 0x0112 01: voice channel         ▼
car speakers ◄── aplay plughw:0,0 ◄── lib/cpsiri ◄── RTP, 16 kHz mono ───────────────── iPhone
car microphone ─► arecord hw:1,0,3 ──► lib/cpsiri ──► RTP, 20 ms packets ──► the iPhone's dataPort
```

* **Who holds the buttons.** The launcher (`G80_KEYS=1`; its spec 30 §12), all the time since its 1.19.0: `cp_share.Wheel` stands in the place of
  cpkeys and sends the same words as `keys …` lines on the way of §11.7. The wish stands as long as the session: `keys on` is said again every 5 s until
  `keys ready`, and at once when the service is there (again), so the order in which launcher, helper, service and session start does not matter. After `keys
  lost` the launcher says `ready` by itself. Our own `lib/cpkeys` is not tried beside it: one process can hold the device. It runs only when
  `G80_KEYS` is not set. CarPlay 1.12.0 needs system 1.21.0 (`requires_core`).
* **Why the hold was the car's on 2026-12-28:** `G80_KEYS` was lost in `sudo` (§4.1), so CarPlay started `lib/cpkeys`, while the launcher's helper held the
  device (either of its settings was on). `cpkeys` was refused, and nobody of ours asked for the voice button.
* **The button (cpkeys, and the launcher's own copy of it).** UISM starts the car's voice command on the button's *down* edge and Bluetooth Siri on the
  MICOM's long-press pulse (0.95 s), so the press has to be held back. cpkeys grabs the button device and puts a uinput
  stand-in in front of Xorg. The grab is taken only when Xorg reads the stand-in and no button is held, and given back
  the same way. If its loop hangs, `alarm()` ends it; if CarPlay dies, its input closes; if the receiver hangs, every key
  goes to the car after 6 s. In all cases the kernel frees the button.
* **The order.** 0.25 s: "get ready" to the phone. 0.5 s: voice channel, then microphone and speakers open, "button down". So
  they are open when the phone's SETUP comes. Let go: "button up". No SETUP within 5 s: everything goes back.
* **The car's voice channel** is the one its own voice command uses (`0x0112 01`). It takes the music down. It closes at the end of Siri, at the end of `cp_snd.py`'s input, and by itself
  when it was not renewed for 15 s. The music relay (§11) keeps its source while Siri is open.
* **After it the source is sent again** (`0x0110 <what is on> 00`), as UISM does after its own channels (docs/54 §10): MICOM does not
  bring it back, and SiriusXM stayed silent after Siri, news and directions up to 1.7.1 (owner, 2026-12-23). What is on comes from
  the car's log, or from `0x0212`; it can be `0x61`. `cp_snd.py` is told beforehand (`now SRC MUTE`), so it also does it when
  CarPlay crashed or hangs; if our relay's `0x61` ends with us, the car's source instead. Not while the car is muted or speaks
  itself; if one of the car's channels is still open, after that one. Half a second later MICOM is asked what is on, for the
  record only (`back 0xb0` in `siri_last.txt`).
* **`cp_snd.py` killed** in the middle: a new one opens the channel again, once.
* **The microphone** is opened as the factory's AppVR opens it: `hw:1,0,3`, S16_LE, 16 kHz, stereo, 1024 frames at a time,
  the first 3 reads thrown away, left channel. The form Excursion 27 recorded in mono (14 bits, bit 14 noise) is
  recognised by its sign bit and decoded. Then: high-pass at 110 Hz against road rumble, and a slow gain for quiet
  speech (18 dB at most, on speech only). Before it, the codec clock is set as AppVR does (`/dev/gpio_ctl`, ioctl
  `0x741b`; no other number is ever sent to that device).
* **The speakers** get 48 kHz stereo; cpsiri's own filter makes it from the phone's 16 kHz.
* **Packets:** a counter is never used twice with one key, also when the stream is opened again; lost time stays lost in
  the time stamps. The format is checked against a published test vector (steelbrain-carplay, MIT).
* **When something is missing** (no helper, no microphone, no channel) the button stays the car's, or the phone gets
  silence; the microphone is tried 3 times more. Nothing here can end the CarPlay session.
* **A channel is closed when it is closed**, whoever opened it. Our own `mix 0` line in the car's log also ends what was taken for the car's (1.12.0); else
  one missed line left every button with the car until the session's end.
* `Documents/carplay/siri_last.txt`: the last sessions' events, times and sound levels, newest first. No sound, no words, no keys.

**What only the car can show:** that the voice channel brings the microphone to `hw:1,0,3` for us as it does for AppVR
(strongly suggested, not measured with speech); the microphone's real level; that the phone answers `requestSiri`
in this form; how loud Siri is; how much road noise is left.

### 12.2 The echo canceller (`lib/cpdsp.c`)

The microphone hears the car's loudspeakers and the car takes nothing out (docs/54 §4). A caller would hear himself.

* **Where the echo is** is measured from the sound, not assumed: pipe, player, amplifier, air and recorder add up to something
  nobody tells. Both signals at 2 kHz, correlated by phase and averaged over looks 0.5 s apart, up to 1 s; then to one sample.
  Counted in samples, because reads and writes come in lumps while the two counts run evenly.
* **Taking it out:** SpeexDSP 1.2.1 (BSD, `third_party/speexdsp`, licence shipped): 160 ms filter, then its preprocessor for the
  rest of the echo and the road (15 dB in calls, 8 dB for Siri, whose recogniser takes noise better than bent speech).
* **Until it has learned the car** (some 3 to 6 s of the other side's speech) the phone gets silence while the other side
  speaks: from 0.06 s in a call, from 0.9 s with Siri, so that chimes do not close the microphone. After that both may talk
  at once. What was learned is kept for the next stream of the session and dropped if it does not fit.
* **It judges itself** twice a second (is the echo still in what goes out?) and goes back to the silence if it lost it.
* `SIRI_DUPLEX=1` never closes the microphone. `siri_last.txt` tells `echo found | cancelled | lost`, delay, dB taken out.

In simulated cabins (delays 120 to 340 ms, reflections, a loudspeaker that bends, clocks 60 ppm apart, both talking; 8 voices):
18 dB or more gone, near speech kept. Its own test: `lib/test_cpdsp.c`; the whole loop in real time: `test_cp_siri.py` `t_echo`.

### 12.3 Calls and voice apps

A type 100 stream with a microphone that is not Siri's (`telephony`, or what a voice app asks for) takes the same path; the
packets are the same. **[I]**: no log of ours holds one. Meant for phone calls, Zoom and voice chats: whatever the iPhone sends
to CarPlay. The music relay keeps its source meanwhile. If the iPhone keeps a call on the car's Bluetooth, the factory does it
as ever and our buttons go back to the car.

### 12.4 CALL and END on the wheel (`CALL_KEYS=0`, not in the menu)

Answering and hanging up need iAP2 messages (`0x415B`, `0x415C`, state `0x4155`) declared when the phone connects. No phone was
seen accepting that from a car like ours, and another project lost whole sessions to such a declaration. So it is off, and with
`CALL_KEYS=1` a fuse in `Documents/carplay/call_keys.txt` keeps it to one try: `sent` or `rejected` = never again (delete the
file to try again), `works` = used from then on. Without it a call is answered on the touch screen.

Known gaps: a game that wants the buttons for itself has to wait until the CarPlay session has ended.

Tests: `test_cp_siri.py` (the controller against a scripted car and phone, the buttons' logic with random keys, `cpsiri`
with a phone that decrypts, a simulated cabin, the receiver, the fuse); `siri_emulator_e2e.sh` (the real UISM and Xorg: held,
pressed, killed in the middle of a hold) and `audio_emulator_e2e.sh` (§11).

## 13. The CarPlay tile in Home > Media (1.6.0, 2026-12-22; host-tested and run in the emulator with the real menu, UISM and mount, on the car 2026-12-23: shown, and a tap opened CarPlay)

**Part of the audio relay** (`MUSIC`; MENU → `Enable audio relay`; owner, 2026-12-23). It had its own switch until then. While an iPhone is on
the console port or CarPlay runs, and 15 s longer, the Jukebox's place in the car's Media menu shows a CarPlay tile (drawn
by `make_icon.py`: a solid block with a ring and a play mark, silver, or blue and glowing when focused, turned and lit as
the car's own objects there; ring and play mark are drawn flat and turned with the front, about 0.8 as wide as high,
as the car's own disc). A tap opens CarPlay. `cp_service.py` starts `cp_tile.py` from a copy in RAM and tells it when to show.

* **No file of the car is written.** Copies in RAM are laid over the car's files with `mount --bind`; the factory
  sudoers let `meego` run `/bin/mount` and `/bin/umount`. A restart leaves nothing. Only seven files can ever be
  covered: the three Jukebox pictures and the menu's four language files.
* **The pictures** stay covered while the tile is shown, because the menu reads them each time it draws the tile.
* **The text:** `STR_HOME_AUDIO_JUKEBOX` is changed in a RAM copy of the language file as it is on this unit (so the Apps
  tile's text stays). Event 8 with the car's current language makes the menu read it; when `/proc/<menu>/maps` shows our
  copy the cover comes off again. A RAM copy is never changed after that: the menu has it mapped.
* **Showing and hiding:** event 900 with the car's own last list of sources and one byte changed (28, `bJukeboxAudio`).
  The list comes from the bus, or from the menu's own log lines when the switch is turned on later; if anything
  is missing there, the next one from the car is waited for. The car sends its list again at boot and at each
  plug-in, which hides the tile; ours follows 0.3 s later.
* **A tap opens CarPlay and makes it the car's source** (with the audio relay on): the service tells the receiver
  `M play <tap>` for up to 40 s, until a phone is there; once per tap the receiver takes the source, or presses Play first
  when nothing plays. A source the driver chose before does not stand in the way. Without the relay it only opens CarPlay.
* **A tap** is the menu's event 190, command 70. UISM ignores it while the Jukebox is empty. The menu sends the same by
  itself when a tile appears while Media is open, so nothing is believed for 1.5 s after each show.
* **Music on the Jukebox** (the car's own list has byte 28 set): everything is given back and the car's tile stays.
* **Card updates:** a covered file cannot be replaced ("Device or resource busy"), so a package would fail there. The
  covers are never laid while an updater runs, and come off when one starts (looked at every second; off after 0.7 s
  in the emulator, before the tile and the text are put back).
* **Whoever dies, the car gets its menu back:** the helper has its own session and cleans up when its pipe closes (the
  launcher kills the service's process group when the card is pulled); if the helper dies, the service takes the
  covers off; the service also looks for left ones when it starts. After 3 failed starts, or 2 failed tries to show, it
  gives up until the switch or the unit is turned off and on.

**What only the car can show:** that the car's menu behaves as the emulator's (same program, its own list of sources);
how the tile looks on the real screen. `Documents/carplay/service.log` has a `tile:` line for each step.

Tests: `test_cp_tile.py` (decisions, the list from the log, the supervisor with stand-ins, each kind of death);
`tile_emulator_e2e.sh` (23 checks: shown, tapped, the car's list again, language change, update, music on the Jukebox,
helper killed, service killed, switched off, and the car's seven files unchanged).

## 14. A whole drive in one session (1.6.1, 2026-12-22; host-tested, run on the unit's software in the emulator, not yet on the car)

Since the bad cable guard (1.3.0) one engine, one viewer and often one receiver live as long as the drive, on a unit
whose `/tmp` is a 20 MB RAM disk everybody shares. Rules, each from a fault found in this code:

* **Time is never the wall clock.** The unit sets its clock from MICOM while we run: on 2026-12-09 by 16 years in one
  step, 64 s after the boot. Every program imports `lib/cp_clock.py` before any other module of ours: `time.time()`
  is then the kernel's monotonic clock from a fixed base, the same in every process and in `cpstream.c`; Python 2.6's
  `threading` and `Queue` timeouts follow. Dates: `time.strftime()` without a time, `cp_clock.wall()`, `to_wall(t)`.
  `test_cp_clock.py` checks the import in every module that ships.
* **What the phone closes ends here.** Every spoken direction is a stream of its own (type 101, one SETUP and TEARDOWN
  each). `Receiver.open_stream` / `end_streams`: its reader ends and its socket closes with the TEARDOWN. Before, each
  one left a thread and a socket.
* **No sound in the RAM report.** With `NATIVE_SAVE_KB=0` (normal use) sound that nobody plays is not decrypted and
  not stored. Before, with the audio relay off, every spoken direction stayed in `/tmp` (up to 8 MB each).
* **The RAM guard** (`Engine.ram_guard`, every 30 s): a file of the session over 256 KB (4 MB with `REPORT=1`) is
  emptied; under 3 MB free in `/tmp`, `carplay.log` gets one line with the five biggest files, whoever owns them.
* **A child gets only its own descriptors.** `cpstream` was started with all of the receiver's sockets and outlived a
  killed receiver, so the next ones could not bind the touch, key and RTSP ports. Now `keep_only`, and `cpstream` ends
  when its parent is gone. The role switch's watchdog also ends with a killed role switch.
* **A pid file is a hint.** `cp_proto.engine_running` also looks at the command line before anything is signalled or
  CarPlay is taken for running.
* **The reverse camera is looked for by asking X each time** (`cp_view.camera_viewable`): names kept per window id
  could miss a camera window that was named after it appeared.
* **UISM's staged update is taken whole**: `cp_app.take_route` waits until the file has been still for 1 s.
* **A kernel setting may never answer.** `g80usb` read `dh_car_model` at import; all module parameters wait behind one
  kernel lock, and a waiting reader cannot be killed (seen in the emulator; the car has always answered at once). A
  child reads it now, 2 s at most, else the known port 1-1.
* The viewer may be restarted three times in a row, not three times in a drive (counted afresh after 60 s).

Tests: `lib/test_leaks.py`, `test_cp_clock.py`, `test_carplay.py` (`test_guards`), `test_cp_service.py` (`test_route`).
In the emulator (Python 2.6.4, 2026-12-22): `test_leaks.py` with the linked `cpstream` (`CPSTREAM=<file>`), waits of 6 s
over clock steps of +10 and -26 years, `service_emulator_e2e.sh` 18/18, `tile_emulator_e2e.sh` 23/23,
`siri_emulator_e2e.sh` 14/14.
