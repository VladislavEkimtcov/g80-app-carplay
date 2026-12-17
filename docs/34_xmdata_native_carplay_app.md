# 34. Permanent CarPlay app in the SiriusXM Data slot (investigation, 2026-11-30)

Goal (owner, 2026-11-30): "time to go pro". CarPlay is no longer an SD card that you start with Update. It
replaces `/app/bin/AppXMData` for good. You open it from the root-menu tile, and no card is needed. The
owner expects the SiriusXM data service to shut down soon, so losing Travel Link costs nothing.

Builds on docs/29 (slot choice, UISM gates, relabel, installer) and docs/33 (persistence and keys). Tags
as in docs/29: **[source]**, **[disasm]**, **[strings]** (`strings -a` of the shipped binary), **[car]**,
**[emulator]**, **[inferred]**. Firmware root `$R` = `~/Downloads/NaU/2017_G80_9_2_in_touch_USA_unpacked/rootfs`.
No part of this pass has run in the emulator or on the car.

## 0. Last card's exit problem (owner report, 2026-11-30)

Card `feecfdc` in normal use: **HOME, BACK and unplugging the iPhone did not take the picture away.** Pulling
the SD card did, about 30 s later. Normal use keeps no logs, so the cause is not measured. Candidates **[inferred]**:

* **One failure behind all three ends.** Minimize (key watcher → `ui_mode`) and the link-lost exit (receiver →
  `status`) both work through state files in the 20 MB `/tmp` tmpfs. If any writer fills it again, both fail
  silently (docs/33 §6.2 found the same trap in E10).
* **A decoder that cannot be killed.** `DecoderManager.stop()` sends SIGINT and then SIGKILL, but never checks
  that the process died. A `gst-launch` stuck in the MSVDX driver (D state) keeps the overlay plane, even
  after our window is destroyed.
* Pulling the card removes the files behind the running card binaries (`cpstream` and the scripts' later
  imports). They crash, and the process tree falls apart with them. That fits "half a minute later".

The permanent app does not try to fix this inside the Python card. It removes the cause by design (§4.3):
the decoder runs in a child process that the app can abandon, and the app never waits for it. The exit
state is held in memory, not in tmpfs files. A bounded log on `/usr_data` means the next failure of this
kind leaves evidence.

## 1. What replacing AppXMData takes away (from the firmware files)

* `AppXMData` is the Travel Link UI only: weather, AGW weather maps, sports, stocks, fuel prices and movie
  times. It keeps its own data under `/app/data/AppXMData/data/` (`xmdata.bin`, favourites, preloaders) **[strings]**.
* The data broker `dhxm` is a separate process, launched at boot outside the app table (`ps` on the car,
  `docs/probe_runs/20261115_191900/01_system.txt`) **[car]**. It stays.
* `CXMSharedMemory` (open question 3 of docs/29 §8): the class exists only in `AppXMData` (and its `.map`).
  No other binary in `/app`, `/usr/lib`, `/lib` or `/navi` names it. `AppXMAudio` has its own
  `XMVRSharedMemIf` (voice recognition) **[strings]**. So the shared memory is internal to the app, and
  replacing the app has no consumer to break. **[inferred: no consumer found; a numeric SysV key is not
  searchable]**
* Coupling with satellite radio: `XMAudioEngine::HandleSXMDataKey` (the "SXM Data" key inside the radio
  screen opens our app) and `OnSXMDataRequestToGameZone` / `OnSXMDataRequestToChannelTune` (Sports in
  Travel Link asks the radio to tune a game channel). Both are requests that **XM Data sends to the radio**.
  Without the factory app nobody sends them **[strings, inferred]**. Satellite radio itself does not depend on app 25.
* Navigation (`/navi`) has no reference to `AppXMData`, `app25` or `SXMDATA` **[strings]**.
* UISM has the usual per-app lifecycle for it: `TimeoutStartAppXMData()` (delayed start at boot),
  `OnXMDataAppFinished(int, QProcess::ExitStatus)` (UISM watches the process) and `killall -9 AppXMData`
  **[strings]**. Every app in the table has the same trio. That makes XM Data an ordinary app, not a
  special case.

**Owner loses:** the Travel Link screens, their weather-alert popups and the Sports→radio tuning shortcut.
Nothing else was found.

## 2. Lifecycle facts that decide the safety design

1. UISM starts every app at boot as `meego`, with `bg -vext_display :0.2 …` (docs/13 §10.5) **[emulator]**.
   Our app therefore runs from power-on, before anybody taps the tile.
2. An app that crashes is **relaunched in a loop** with no reboot. AppAhaRadio did this in the emulator before
   the GL stand-in (docs/13 §10.5) **[emulator]**.
3. **The same crash loop blocked the load sequence** at the Settings stage in the emulator **[emulator]**. So an
   app 25 that crashes or never calls `Registered(1, 25)` may be able to stop the HMI from finishing boot.
   This is the main risk of the whole project (**the "can it hang the head unit at boot" question**), and the
   first emulator test (§6, M0).
4. Recovery if that happens: the factory restore card (`carplay/install` `restore`) runs from Update, which
   lives in Settings. **If the load sequence stalls before Settings, the restore card cannot be started.**
   Ways out that do not need the HMI have to exist before the car install (§5).
5. `/` (which holds `/app`) is ext4, mounted `ro`, `data=journal` **[car]**. The installer's temp file + rename
   is atomic there. A power cut leaves either the old file or the new one.
6. Persistent space: `/usr_data` ext4, 27 GB free; `/rw_data` 438 MB free; `/rw_data/tmp` = the 20 MB `/tmp`
   **[car]**. Pairing state and a bounded log go to `/usr_data/g80cp/`. They no longer live on the SD card.

## 3. Build toolchain (what the firmware gives us)

* Libraries on the unit **[files]**: glibc 2.15, libstdc++ 6.0.17, `libdbus-1.so.3.5.9`, glib 2.28,
  `libgstreamer-0.10`, `libgstapp-0.10`, gst plugins `h264parse`, `mixvideoplugin`, `xvimagesink`, `app`;
  `libmixvideo`, `libva` 1.32, `libX11`, `libXext`; **OpenSSL 1.0.0c** (`libcrypto.so.10`); Qt 4.8.3.
* Headers in the rootfs: glibc and C++ only. **None for dbus, gstreamer, glib, X11 or Qt.** Use upstream headers
  of the same versions on the Mac (pin the versions in the build script). The C APIs of those libraries are
  ABI-stable.
* OpenSSL 1.0.0 has **no ChaCha20-Poly1305, X25519 or Ed25519**. Vendor **Monocypher** (single C file, CC0/BSD)
  for those. Take SHA-512, BIGNUM (SRP-6a pair-setup) and AES from `libcrypto.so.10`. `cpchacha.c` and
  `cpstream.c` already do the stream decrypt in C.
* **Plain C, no Qt.** A C++/Qt 4 app would need the gcc 4.7 C++ ABI and the Qt headers, for no gain: the
  factory protocol is plain D-Bus (docs/13 §10.3, proven by the Python placeholder), and the window is one Xlib
  window.
* Build: `clang -target i686-linux-gnu --sysroot=$R`. Known good: compile on the Mac, link on the unit's gcc
  (docs/13 §18, memory "native helpers"). To try: link on the Mac with `ld.lld` against the rootfs `.so`, so no
  on-car build step is left. Watch for `clock_gettime` (in librt on glibc 2.15) and check undefined symbols
  against the firmware libraries at build time.

## 4. Architecture

### 4.1 Processes

| Process | Language | Job | Failure behaviour |
|---|---|---|---|
| **`AppXMData`** (shell) | C, small, no CarPlay code | Owns `com.lge.car.afw.app25`, calls `Registered(1, 25)` **first, within milliseconds of start**, answers `EVT_REQUEST_FG`/`BG`, owns the one X window, pointer grab, evdev key watch (docs/33 rules), UI state in memory, supervises the children below | Must never crash or block. Every call that can block (children, files) is non-blocking or has a timeout. If a child is missing or crash-looping, shows "CarPlay unavailable" and still answers UISM |
| **`cpengine`** | Python 2.6 first (today's `x8_receiver` + `x15_live`, moved to `/app/g80cp/`), C later | iAP2 on the gadget tty, role switch, mDNS, pairing, RTSP/control, encrypted channel, touch HID out, stream decrypt (`cpstream`) | Restarted by the shell with back-off (2 s, 5 s, 30 s, then only on the next plug). It never touches X or the overlay |
| **`cpdecode`** | C (libgstreamer: `appsrc ! h264parse ! mixvideo sink`, xoverlay = the shell's window id) | Takes Annex-B frames on a pipe from `cpengine`, decodes, draws | The shell stops it by closing its pipe and sending SIGKILL, and **never waits for it** (`waitpid(WNOHANG)` only). A process stuck in D state is left behind, logged, and the next decode starts as a new process. This fixes §0 by design |

Why split: point 3 of §2. The thing UISM watches (`AppXMData`) must stay trivially correct. All the
risky code (USB role switch, decoder driver, crypto) runs in children that cannot take the slot down
with them.

**Why not port all of it to C at once:** the car runs measured that the hot path is the only slow part
(docs/13 §20.5: the Python frame queue to the decoder, 60 fps from the phone). Pairing and RTSP happen
once per session. M2 replaces exactly the hot path (Python router + `gst-launch` + FIFO → `cpdecode`
fed straight from `cpstream`). Porting the control plane to C (M4) is optional. Do it only if start-up
time or the Python footprint turns out to matter.

### 4.2 UI flow

* Tap **SiriusXM Data** (relabelled "Apple CarPlay", docs/29 §4) → UISM `EVT_REQUEST_FG` → the shell shows its
  window: the picture if a session is live, otherwise a big-text status ("Plug in the iPhone", "Connecting…").
* HOME / BACK / app keys → minimize = what docs/33 does today, but the state is held in memory: decoder child
  killed, window unmapped, grabs released, `EVT_RESPONSE_BG`. The session stays up.
* Video arrives while we are in the background → **owner decision** (§7): either stay in the background (the
  tile brings the picture back) or bring ourselves to the front with `EVT_KEY_SOFT_XM_DATA` = 136 from app 25
  (docs/29 §7 item 2; that UISM accepts it is not yet proven).
* Unplug → session ends, the shell stays registered (it is the app, it does not exit).

### 4.3 Exit guarantees (lessons from §0 and docs/33)

* There are no tmpfs state files on the control path. Shell ↔ engine use one socketpair. Shell ↔ decoder use a
  pipe plus the pid.
* Minimize finishes in under 300 ms, whatever the children do: unmap the window first (the overlay is released
  when the sink loses its drawable, see docs/33 §6.1), then kill the child. The unmap does not wait for the kill.
* The log ring is bounded: `/usr_data/g80cp/log/`, 2 × 1 MB, always on. Unlike the old card it is not RAM-only,
  so a road-trip failure can be read at the next car visit.

## 5. Install, rollback and the "cannot boot to Settings" case

* Installer: the existing checked `carplay/install/AppUpgrade` (docs/13 §10.5: version + hash checks, verified
  backup, atomic replace, `restore`). New manifest lines: `FACTORY /app/bin/AppXMData 6fd88ebd…` (hash from
  docs/29 §4, to be confirmed by a car `check`), our payload under `/app/g80cp/`, and later, as a separate step,
  the `en.qm` label and the three icons.
* Back to factory with no HMI. **This must exist before the first car install.**
  1. **Kill switch on the shell, checked before anything else:** if `/navi/g80cp_off` exists, or an SD/USB
     volume with `g80cp_off` at its root is mounted, it `exec`s the backed-up factory binary
     (`/app/g80cp/backup/AppXMData`). The car then behaves as stock from that boot on. Needs no Settings.
  2. Factory software update from USB (the dealer path) rewrites `/app` as a whole **[inferred from
     DHAVN_Upgrade; not checked for the single file]**.
  3. The emulator must show that a crash-looping app 25 does or does not stall the load sequence (M0). If it
     does, 1. becomes mandatory and is tested in the emulator by an unattended boot.
* After a factory software update our file is gone and the stock app is back. Reinstall with the same card;
  the version check makes sure the new version is known first.

## 6. Plan (each step emulator first, then a guided car card per AGENTS.md)

| Step | What | Done when |
|---|---|---|
| **M0** | Emulator facts, no CarPlay code: stub app 25 that (a) registers, (b) never registers, (c) crashes at once, (d) registers after 20 s. Does the load sequence finish? Does UISM accept event 136 from app 25? Does the `en.qm` in-place relabel render? | `docs/34` §8 answered; kill switch proven on an unattended emulator boot |
| **M1** | C shell `AppXMData` (register, FG/BG, window, keys, kill switch, log ring, supervisor) + today's Python engine and `gst-launch` decoder moved from the card to `/app/g80cp/`. Install/restore cards | Card-free CarPlay from the tile; restore proven in the emulator and on the car |
| **M2** | `cpdecode` in C, fed straight from `cpstream`; Python router and FIFO removed | No queue build-up at 60 fps; minimize < 300 ms with a hung decoder (emulator: SIGSTOP the decoder) |
| **M3** | Relabel + icon, optional self-foreground, jog forwarded to CarPlay (docs/31) | Owner sign-off |
| **M4** (optional) | Control plane in C (Monocypher + libcrypto SRP) | Only if start-up time or RAM calls for it |

Tests on the way: `tests/test_x15*`-style host tests for the shell's state machine (fake D-Bus, fake
children), the existing `tools/excursion15/emulator_e2e.sh` scenarios ported to the installed layout, and an
unattended emulator boot with no human (AGENTS.md).

## 7. Decisions for the owner

1. **When does CarPlay start?** (a) Whenever a CarPlay-capable iPhone is plugged into the console port (the
   phone then drops out of the factory iPod/USB-music source for the whole session), or (b) only after the tile
   was tapped once this drive. Recommendation: (a). It matches what a factory CarPlay unit does, and the
   app is already running from boot.
2. **Jump to the front by itself when the picture arrives**, or wait for the tile? Recommendation: jump on the
   first picture after a plug-in only, never after a minimize.
3. Label: "Apple CarPlay" (same length as "SiriusXM Data", in-place `.qm` patch) or keep "SiriusXM Data".
   Language in use (`en` only is the cheap case).
4. Keep the SD card (excursion 15) as the fallback during M1-M2? Recommendation: yes, unchanged.

## 8. Open questions (emulator unless marked)

1. Does a crash-looping or non-registering app 25 stall the load sequence (§2.3)? **Blocks M1.**
2. Does UISM accept `EVT_KEY_SOFT_XM_DATA` (136) from app 25 itself (docs/29 §8.1)?
3. Does `OnXMDataAppFinished` relaunch at once, with back-off, or give up after n tries (disassembly or emulator)?
4. Does `AppXMAudio` wait for an answer from app 25 anywhere (Game Zone), for example on its start-up?
5. Car: `check` report for the `AppXMData`, `.qm` and PNG hashes on `DH.USA.SOP.10.031`.
6. Car: does a full factory update restore `/app/bin/AppXMData` (it should; it matters only for support).

## 9. Launcher paradigm: a C multi-launcher in the slot (owner idea, 2026-11-30)

Owner idea: don't fill the slot with CarPlay only. Put a fast C **launcher** there that hosts CarPlay, the
existing cards' apps (games, durak, q20, broadsheet, road-warrior tools) and a shortcut to the real
weather app. Detect the iPhone automatically. "We are growing the DIS system."

### 9.1 What the slot gives a launcher that a card never had (from the framework source)

* **Keys arrive as events from UISM, not from evdev.** The app framework delivers hard keys to the app in
  front as ordinary events: `EVT_KEY_CCP_*`, `EVT_KEY_RRC_*`, `EVT_KEY_HU_*` (`BACK`, `MENU`, `SEEK_*`,
  `JOG_DIAL_CENTER`, `JOG_DIAL_LEFT/RIGHT/UP/DOWN` and the diagonals, `JOG_DIAL_ENCODER`, `TUNE_PRESSED`).
  The payload is `KEY_EVENT_DATA_T` = header + `keyStatus` (pressed / released / long / critical / cancel)
  (`DHAVN_AppFramework_Def.h:1394-1450`, `AppEngineBase::IsJogEvent`, `:850`) **[source]**. That UISM
  routes them to app 25 while it is in front is **[inferred]** (it is the framework's contract; M0
  checks it). If it holds, **all of docs/33's evdev work goes away**: no `EVIOCGRAB`, no listen/grab split.
  The steering-wheel keys stay with the car, because UISM decides. BACK becomes ours (back to the grid,
  and on the grid it goes to UISM), and the jog dial works in every hosted app.
* **Foreground and background are real events.** HOME, MAP, a call and so on arrive as `EVT_REQUEST_BG`.
  The minimize logic of the card (key tables, the `ui_mode` file) is no longer needed.
* **No pointer grab is needed** **[inferred]**. The cards grabbed the pointer because UISM's update dialog
  takes the touches (docs/32 finding 1). An app in front through its own tile gets touches the normal way.
  Check in M0, because every touch problem in docs/32 came from that grab.
* **Runs from boot.** UISM starts the slot app at power-on (§2), so iPhone detection, a GPS logger or
  anything else can run in the background with no Update press.
* **Persistent, writable, executable storage:** `/usr_data` (ext4, rw, no `noexec`, 27 GB free) **[car]**.
  This allows a layout that **writes the rootfs once**:

  | Where | What | Changed by |
  |---|---|---|
  | `/app/bin/AppXMData` (rootfs, ro) | the shell only: register, window, events, kill switch, `exec` the launcher | the checked installer, rarely |
  | `/usr_data/g80/launcher/` | the launcher binary + assets | an "app store" card: no rootfs remount, no hashes of factory files |
  | `/usr_data/g80/apps/<id>/` | one folder per app: `app.json` (as `card.json`, docs/32) + payload + its saves | the same card; add or remove apps freely |

  The shell's kill switch (§5) and an "if the launcher fails to start 3 times, run the factory app" rule mean
  that a bad app-store write can never cost more than the slot.

### 9.2 Graphics stack available to C (rootfs, measured)

cairo 1.10, Xft 2.1 + freetype + fontconfig, libpng 1.2, libjpeg 62, **EGL + GLESv2** (EMGD), Xrender, Xi,
**Xtst**, xcb, and the **Hyundai HMI fonts** (`/usr/share/fonts/HDR.ttf`, `HDB.ttf`, `NewHDB_AVN.TTF`, so text can match
the factory look). Recommendation: cairo on an Xlib surface for the launcher and light apps (no toolkit,
start-up in milliseconds). Use GLES2 only where an app needs it (games). Video stays on the MIX overlay
(CarPlay).

### 9.3 Hosting model

* **One toplevel, owned by the launcher.** Every hosted app draws into a child window of it. The launcher
  passes the window id as `G80_WID` (PyGTK: `gtk.gdk.window_foreign_new` / `gtk.Plug`; cairo/GL: draw on it;
  gst: `xoverlay`, exactly the MIX `WID=` path that works on the car). That removes the whole class of
  "window comes back under AppRadio, needs a raiser process" traps (docs/32 findings 3-4), because there is no
  second toplevel to stack.
* **App protocol** on fd 3 (socketpair, one text line per message; no tmpfs files, §4.3):
  launcher → app `fg`, `bg`, `key <name> <status>` (forwarded UISM key events, jog included), `quit`;
  app → launcher `ready`, `home` (back to the grid), `want-fg` (CarPlay: picture arrived), `title <text>`.
* **Apps that don't speak it** (today's Python cards, run unchanged with their `card.json`): `bg` = unmap the
  child window + `SIGSTOP` the process group, `fg` = `SIGCONT` + map. `quit` = TERM, then KILL, never waited on.
* **Resident vs. on-demand.** CarPlay is resident (started at boot, owns the iPhone session). Everything else
  starts on tap and is stopped (or kept stopped with `SIGSTOP`) when another app opens. RAM is the limit:
  check free memory with the factory apps all running (docs/09: ~42 MB RSS for the factory `AppXMData`
  alone, which we free).

### 9.4 Shortcut to the real weather app ("lend the slot")

The factory `AppXMData` always claims `com.lge.car.afw.app25`. `RegisterService` fails if the name is taken,
logs, and returns false (`DHAVN_AppFramework_IPC.cpp:45-62`) **[source]**, so it cannot run next to us.
Lending the slot:

1. The user taps "SiriusXM Data" in the launcher. The launcher releases `app25` on D-Bus and runs the factory
   binary from `/app/g80cp/backup/AppXMData` with UISM's own arguments. The factory app registers as app 25 and
   UISM sends it its start-up events. It is the slot owner now. It may need a tile tap or our event 136 to come to the front.
2. The launcher watches the session bus (an eavesdrop match rule on `ReceiveEvent` to `app25`, as the GPS card
   does on MOSTManager traffic). The first `EVT_REQUEST_BG` to the factory app ends the loan: TERM/KILL the
   factory app, take `app25` back, `Registered(1, 25)` again.
3. Fallback if the factory app's re-registration mid-session does not work in M0: the shortcut drops out (the
   service is closing anyway), or the kill switch shows it as the whole slot.

Open: whether UISM accepts a second `Registered(1, 25)` from a new owner while it already has state for
app 25 (it did accept our placeholder's registration at boot, docs/13 §10.5). **[M0]**

### 9.5 Automatic iPhone detection

* The shell is running from boot, so the CarPlay service watches kernel uevents (`NETLINK_KOBJECT_UEVENT`, no
  udev needed) for a USB `add` on the console port **1-1** (car facts) with vendor `05ac`. It then asks the
  phone for its CarPlay capability (`0x53`, `carplay/hu/g80usb.py`, answered `01 00 00 00` in the emulator)
  and starts the session (role switch + engine, as the card does today).
* Let the factory iPod stack finish its iAP1 authentication first (the cards switch after that today, and that
  is car-proven). Then switch.
* The launcher's CarPlay tile shows the state (`Plug in` / `Connecting` / `Live`). With "jump to front on first
  picture" (§7.2) it sends event 136 itself.
* Opt-out: a launcher setting "Start CarPlay when the iPhone is plugged in" (on by default). There is also a
  per-drive "not now": unplug within 10 s of the switch, or BACK on the connecting screen, and the phone stays
  an iPod source until the next ignition cycle.

### 9.6 How this changes the plan (§6)

| Step | Now |
|---|---|
| M0 | as before, plus: key events reach app 25 in front (jog included); touches arrive without a grab; a second `Registered(1, 25)` from a new owner (lend); `G80_WID` embedding of a PyGTK card and of the MIX sink |
| M1 | shell + **C launcher** (cairo grid, app protocol, `/usr_data` app folders, app-store card) hosting the existing Python apps unchanged; CarPlay = today's engine as the resident app |
| M2 | native CarPlay decoder (as before) + automatic detection |
| M3 | weather shortcut (lend), relabel/icon ("Apps"? "Apple CarPlay"? owner), self-foreground |
| M4+ | port hot apps to C where speed shows (one at a time, each behind the same protocol) |

## 10. M0 results in the emulator (2026-11-30, overlay `gopro`, stub `apps/m0/AppXMData_m0.py`)

Answers §8 questions 1-3 and the M0 list of §9.6 **[emulator]**. Full table and log evidence:
`apps/STATUS.md`; product consequences: `gopro.md` §14.

1. **A crashing app 25 at boot stalls the load sequence before SETTING** (§8 q1: yes). UISM logs
   `OnXMDataAppFinished(exitCode=1)`, then PANDORA and AHA register, and SETTING / E-MANUAL are never launched:
   the Settings entries do nothing, so Update and every card are out of reach for that boot. A registration
   20 s late is accepted and the sequence continues at once (it waits for "Register XMDATA" without a timeout).
2. **UISM relaunches app 25 only when the app asks** (§8 q3): the factory AppXMData answers SIGTERM by sending
   `EVT_REQUEST_ABNORMAL_TERMINATION` (3225), and UISM re-executes `/app/bin/AppXMData` at once
   (`OnHandleAbnormalTermination`, "Launch XMDATA"). An exit at boot or a `kill -9` mid-session: no relaunch. A dead
   app 25 mid-session is harmless: a tile tap sends FG into the void and the HMI keeps working.
3. **Event 136 from app 25 itself is accepted** (§8 q2, docs/29 §8 q1): `OnHandleXMDataKey`, FG 40 ms later.
4. Keys to app 25 in front: CCP tilts x8 and CENTER (press/release, `keyStatus` @20), CCP BACK, CCP MENU, CCP jog
   encoder 104 (one event per detent, command ±1, no payload). Not delivered: HU/SWRC SEEK, HU TUNE knob/push.
   Touch: ordinary X button events, no grab. BACK the factory way: `EVT_KEY_SOFT_BACK` (60) to `APP_NONE` → BG.
5. A second `Registered(1, 25)` after releasing and re-taking the bus name is accepted (the lend of §9.4 is
   possible). **Lend tried with the real factory binary (2026-11-30):** stub releases the name, the factory
   AppXMData started by hand registers and the tile shows the real Travel Link screen; after BACK, SIGKILL
   (not SIGTERM, which triggers UISM's relaunch) and the stub takes the slot back and gets FG again.
6. No status bar is drawn over app 25 (FG screenshot): the app owns all 1280x720.
7. Emulator: `base.img` predates SHIMS D1a/D4 and `g80-jogd`; `g80emu fixup` brings an overlay up to date
   (TODO.md, fresh-overlay item).

## 11. The "Apps" launcher and its install card (built 2026-11-30, emulator-proven; not yet on the car)

Spec: `gopro.md`; component specs `apps/specs/00-60`; status and evidence `apps/STATUS.md`. What is built:

| Piece | Where | Proven |
|---|---|---|
| C shell = `/app/bin/AppXMData` (registers in 38 ms; NEEDs libc, libdbus, libdl only; kill switch; supervises the launcher; SIGTERM → 3225 relaunch) | `apps/shell/` | host tests; emulator: boot, live swap, FG/BG/BACK, kill switch, 3-deaths rule |
| SDK `libg80app` (cairo on Xlib, fd-3 protocol `g80app/1`, headless golden tests, CPython-exact RNG) | `apps/sdk/` | host tests; emulator: demo app hosted |
| Launcher `g80launcher` (header, 4x2 grid, settings, hosting with SIGSTOP/SIGCONT, BACK protocol) | `apps/launcher/` | host tests; emulator: real X server, touch + jog |
| Durak in C (0 mismatches vs Python in 10,000 games / 533,980 moves) | `apps/durak/` | host tests; emulator: hosted, touch + keys |
| Checked installer + guided screens + cards (install / restore / stock / apps), label/icon tools | `apps/install/`, `apps/tools/` | host tests; emulator E2E `apps/tools/emulator_e2e.sh` |

**The owner's install path (proven in the emulator):** insert the card → UISM itself shows "If you press
'OK', the update will start" (a card whose manifest version is newer) → OK → the card's guided screens run the
checked installer (version + hash gate, verified factory backups, the shell's `--selftest` on the unit before
the swap, atomic replace) → SIGTERM to the running SiriusXM Data app → UISM relaunches `/app/bin/AppXMData`,
now our shell, which registers at once → "Apps" works without a restart (~60 s from OK). The tile label
"Apps" takes effect at the next start (the home menu loads its `.qm` once); the icon changes at once.
