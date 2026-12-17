# 31. CarPlay card v2 (Excursion 15): exit, input takeover, link-loss handling. Build specification

> **Status: 2026-11-26, built, tests: `test_x15.py` PASS, `py26_lint.py` PASS, existing suites (x14, cpchacha,
> x8/x6 selftests on py3 and 2.7) PASS, emulator `emulator_e2e.sh` E1–E7 PASS on instance 6 (E5 included); not run on
> the car. Deviations from this text: §11 at the end.** Originally written for the
> agent that implements it. Evidence tags: **[V]** verified (read from firmware source or binaries, or
> measured in a result folder, with the reference), **[C]** car-proven, **[I]** inferred / not checked.
> Where this spec says "must", a test or the car checklist (§9) checks it.
>
> Basis: excursion 14 on the car (docs/13 §19.4) and its re-reading (docs/13 §19.5: the "freeze" was a
> **USB link drop 4.7 s after the MSVDX hardware decoder started**). Input facts: docs/30. Owner
> priorities (2026-11-26): **interactivity first (exit, input takeover, freeze), sound is out of scope.**

---

## 0. Ground rules for the implementer

1. **Do not commit, do not push, do not touch a physical SD card or USB stick.** Leave all changes in the working tree for review. (AGENTS.md: commit only when asked; never push.)
2. **Instance 3 of the emulator belongs to another agent: never stop, `rm` or reuse it.** Use instance 6 (or another free number, check `g80emu status`/`list`) via `G80_INSTANCE=6`. `g80emu stop` only touches your own instance.
3. The git tree already has uncommitted edits by others (`SHIMS.md`, `TODO.md`, `docs/13…`, `docs/30…`, `human_excursion.md`, `emulator/g80emu`, `tools/gpscard/*`, `build/images/gpscard_sd/*`, …). **Re-read a shared file immediately before editing it, make minimal in-place additions, never reformat or revert it.** Do not touch `tools/gpscard/*`, `build/images/gpscard_sd/*`, `build/q20/`, `menu_mismatch.png`.
4. **The head unit runs Python 2.6.4**; host tests run Python 3.11 (and the Mac also has Python 2.7 as `python2.7`). Every on-car module must run on both 2.6 and 3. Forbidden (not in 2.6): set/dict comprehensions, `{1, 2}` set literals, `with a, b:`, auto-numbered `'{}'.format()` (use `%` or `{0}`), `argparse`, `collections.OrderedDict`, `subprocess.check_output`, `Popen(..., timeout=)`, `memoryview` (use the `buffer`/`bytes` pattern of `x14_live.VideoOut._writer`), `str.hex()`, `int.bit_length()`, `f"..."`, `nonlocal`, `print` statement vs function (use `sys.stdout.write`), `except X as e` is fine, `bytearray.fromhex` (use `binascii.unhexlify`), `unittest` features newer than 2.6. Write `tools/excursion15/py26_lint.py` (§5.8) and keep it green. Log output must be unicode-safe (phone names contain U+2019): log only through `iap2auth.log` (`A.log`) which already handles it, never `print` raw phone strings.
5. **Nothing may write to the head unit's flash**: only `/tmp` (tmpfs, 20 MB), the SD card (`$OUT`, `$STATE`) and, if the card is read-only, `/log_data/g80probe` (the existing fallback). No firmware, no `/app` changes. The only system-level actions are the ones excursion 14 already did (USB role switch, `ifconfig ncm0`, input device reads) plus the new `EVIOCGRAB` (§5.2), which the kernel releases when the process ends.
6. Reuse proven code; **do not rewrite** `x8_receiver.py`, `x6_carplay.py`, `cp_crypto.py`, `bplist.py`, `dcard.py`, `cpchacha.c`, `roleswitch.py`. Only the three small, default-off hooks of §5.5 are allowed in them, and every existing test must still pass.
7. Every emulator-vs-OEM deviation you introduce gets a row in `SHIMS.md` in the same change (§7).
8. **The owner does not read documents and writes no notes: the card commands them (§5.9).** Every human action is shown on the front display as one large-text instruction with a step counter and a countdown, never waits forever, and everything the owner would otherwise have noted is either measured by the card or asked as a touch question after the session. `human_excursion.md` gets a three-line pointer only (§7). A run in which the owner does nothing at all must still end by itself, safely, with a complete report.

---

## 1. Goal, scope, non-goals

**Goal.** A new SD-card update script ("Excursion 15", CarPlay card v2) that runs the car-proven CarPlay chain of excursion 14 (iAP2 → role switch → AirPlay receiver → native decrypt → MIX hardware decode into a window at +0+0, touch back to the phone) and adds, in this priority order:

| # | Capability | One-line meaning |
|---|---|---|
| G1 | **Exit** | The owner can always leave in under 3 s without instructions: a hard key (Back/Home, read from evdev, independent of X and of the receiver) **and** an on-screen EXIT button that is **not under the video overlay**, plus a fixed run time, plus automatic exits when the link or the phone is gone. Leaving ends with the proven quiesce → host-mode sequence. |
| G2 | **Input takeover** | While the session runs, the car's hard keys and jog do not leak into the car's HMI (the card holds exclusive grabs on the input devices, with key-up discipline), media keys go to the phone as media buttons, one class of keys exits. |
| G3 | **Link-loss handling and forensics** | The card knows when the USB link or the phone is dead (carrier + `/feedback`), says so on the screen, leaves on its own, and records enough (per-second CSV, stall monitor, `dmesg` at the moment the carrier falls) to find the cause next time. |
| G5 | **Guided run** | The card tells the owner what to do, one action at a time, with a countdown and an automatic check that it happened; asks the few things only a human can see as touch questions afterwards; needs no notes and no documents (§5.9) |
| G4 | **Decoder pre-warm experiment** | Hypothesis H1 (docs/13 §19.5): starting the MSVDX decoder with the gadget link up drops the link. The card starts the decoder **before** the role switch (black clip through the same FIFO), and falls back to the software decoder on the next run if the link still drops under MIX. |

**Non-goals (do not build):** audio of any kind (the old tone test and live `aplay` are gone; audio packets, if a phone ever sets up a stream, are still saved), a knob/d-pad HID declaration or any change of `/info` (docs/30 §6.4: never ship a new HID declaration without an isolated test), multi-touch, the home-menu tile / app slot (docs/29), anything touching the iBox, any firmware write, recovery of a dead session (exit cleanly instead).

---

## 2. What the design stands on

### 2.1 Pieces to reuse, with exact locations (verified 2026-11-26)

| Piece | Where | What to reuse |
|---|---|---|
| AirPlay receiver | `tools/excursion8/x8_receiver.py` | `Receiver` (l.302: `start`, `stop` = RST-close of every socket, `note`, `bump`, `add_list`, `spawn`, `send_event` l.616, `send_hid` l.639), `Conn.handle` (l.704, logs every request), `run(outdir, seconds, ready_file, state_dir, factory)` l.986, `_finish`, `_Phone` (test client), `stream_keys`, `event_keys`, `Store`. `A = X8.A` is `tools/excursion2/iap2auth.py` (`A.log`, `A.result`, `A.LOGF`, `A.FSYNC`, `A.Chip`) |
| Live chain | `tools/excursion14/x14_live.py` | `Live(X8.Receiver)` l.354 (native decrypt, `on_frame`, `VideoOut` l.119 with resync/`forceKeyFrame`, UDP touch loop on 127.0.0.1:47014, `touch()`, `stop()`, `set_status`), `SimPhone` l.551, `sim()` l.680, `live_factory` l.546, `nal_types`, `is_idr`, `touch_report` |
| Viewer ideas | `tools/excursion14/x14_view.py` | `gst_cmd` l.45 (the rung ladder), `Touch` l.60, `run_view` l.116 (popup + pointer grab + 250 ms raise + decoder watchdog + `xraise` sink-window handling). Re-implemented, not imported, in v2 |
| Decode helpers | `tools/decodecard/dcard.py`, `xraise.py`, `cpchacha.c` | `Native`, `avcc_to_annexb`, `avcc_config_to_annexb`, `frames`, `decrypt_to_annexb`; `xraise.X` (children/attrs/raise_/describe) |
| Role switch | `carplay/hu/roleswitch.py` | `run_session(opts)` l.240 (hold loop; `finally:` does `ifconfig ncm0 down`, `to_host()`), `start_guardian(hold+60)` l.190, `main` CLI l.418 |
| iAP2 + net phase | `tools/excursion6/x6_carplay.py` | `iap2_session` l.218 (loop l.279), `_net_phase` l.521 (loop l.575), module hooks l.46-49 |
| Launcher pattern | `tools/excursion14/AppUpgrade`, `make_sd.sh`, `tools/excursion2/osd.py` (message window), `tools/bump_upgrade_version.py`, `tools/update_checksum.py` | copy the structure, the `$OUT/$STATE/$T` setup, the OSD helpers, the §16.7 quiesce rule |
| Emulator e2e pattern | `tools/gpscard/emulator_e2e.sh` (read only; do not edit it) | PASS/FAIL helpers, `gx` = `g80emu exec`, SD/USB handling |
| evdev reading precedent | `games/durak/durak.py` `DialReader`; `emulator/shim/g80-jogd` (`uinput`, `emit`, `dev_name`, ioctl numbers) | `struct.calcsize('llHHi')` for the event size (24 bytes on the 64-bit Mac, 16 on the 32-bit head unit: never hard-code 16) |

### 2.2 Car facts the design relies on

| Fact | Value | Evidence |
|---|---|---|
| Launch | the card's `AppUpgrade` runs as **root** from Settings → System Info → Update; `$DISPLAY=:0`; no window manager (`dhavn_wm` is not one); `/tmp` is a 20 MB tmpfs | docs/13 §6.1, §18.1, docs/30 §2.1 **[C/V]** |
| Display | X root **1280×1440**, front display = the top half (y 0–719). MIX sink given `WID=` of our window draws on the overlay plane inside it (colour key `0x00990099`, `OverlayNoClip`); xwd cannot see it. The factory player puts MIX video into arbitrary window sizes (`(160,0,960,720)`, `(94,210,780,435)`), so the sink **scales to the window** `[I]` | docs/13 §18.6, docs/30 §3.1, `xorg.conf:33-41` **[V]** |
| OSD | `dhavn_wm` raises a 1280×93 OSD at y=0 while volume/media OSDs show; taps in those rows go to it | docs/30 §2.1 **[V]** |
| Touch | X pointer on the topmost window under an active `gtk.gdk.pointer_grab`; `(0,0)` is the touch-cleanup sentinel and must be dropped | docs/30 §1.2, §7.1 **[C/V]** |
| Hard keys | evdev `/dev/input/micom/buttons` (**not** `micom_buttons`: that is the udev *tag*; link made by `rootfs/lib/udev/rules.d/10-micom.rules:4`), vendor `016e` product `0002`, `EV_KEY`; Xorg `evdev` driver reads it as CoreKeyboard (`90-micom.conf`, `GrabDevice` not set so **not** grabbed by Xorg) `[V]`; UISM holds passive `XGrabKey` on 79 keysyms and an active `XGrabKeyboard` (car: `GDK_GRAB_ALREADY_GRABBED`), so every hard key reaches UISM and changes the car's screens behind our window | docs/13 §19.4 **[C]**, games/gtkgamecontrols.md §2 **[C]** |
| Jog rotation | evdev `/dev/input/micom/rotary_encoders` (`016e:0003`), `EV_REL`, `code` 0 = HU tune, 1 = CCP jog, 2 = RRC, `value` = signed detents; Xorg ignores it; UISM `JogDialListener` reads it with no grab | docs/30 §4.1 **[V]**, Durak **[C]** |
| **The evdev `EV_KEY` codes of the buttons are NOT measured.** Inference `[I]`: the kernel emits codes whose X keysyms are the ones in `emulator/carpanel.py` `KEYS` (letters, digits, keypad, F-keys), i.e. the stock evdev codes: CCP Back `j` = `KEY_J` 36, Home `k` = 37, Menu `l` = 38, HU Back `BackSpace` = 14, jog push `KP_0` = 82 | — | so the design **must work when the guess is wrong** (§5.2 policy: unknown keys exit) and the card **measures** the codes (§5.6 preflight) |
| Link drop | the gadget link to the phone fell about 13 s into the excursion 14 session and did not return (docs/13 §19.5). The session cannot be recovered: leave | **[V]** |
| Early exit of the role switch does not exist today: `run_session`'s hold loop only ends at `hold`; killing it skips its `finally:` and leaves the guardian to switch back at `hold+60` | `roleswitch.py:334` loop, `:190` guardian | **[V]** |
| Quiesce rule (§16.7): RST-close every socket on `ncm0`, `ifconfig ncm0 down`, wait ≥1 s, only then switch the port back to host mode; v3 of excursion 6 hard-hung the unit without it | docs/13 §16.7 **[C]** |
| CarPlay HID, already declared in `/info` and car-accepted: touch uuid `1` report `[down u8][x LE16][y LE16]`, x ≤ 1280, y ≤ 720; media buttons uuid `2` report `[index u8]` (0 release, 3 play/pause, 4 next, 5 previous `[I]`; `send_hid(2,[4])` is what excursion 14 tried, never delivered because the link was already down) | docs/30 §6.2, §6.4 |

### 2.3 Hypotheses the card tests (record, do not assume)

- H1: starting MSVDX with the gadget link up drops the link (G4 pre-warm tests it).
- H2: the key codes are the stock evdev codes (the preflight measures them).
- H3: `EVIOCGRAB` on `buttons` is allowed (not already grabbed) and really hides the keys from UISM (E5 in the emulator, then the car).
- H4: `MixVideoSink` scales into a 1280×672 window and the touch mapping `y·720/672` is right (the strip shows the last mapped touch so the owner can check; `VIDEO_MAP=crop` flips the mapping).

---

## 3. Architecture

### 3.1 Processes (all on the head unit, one card run)

```
AppUpgrade (bash, supervisor, owns every lifecycle and the quiesce)
 ├─ x15_view.py     GTK popup 1280x720 @+0+0: video area (1280 x VH) + exit strip (1280 x SH); decoder (gst-launch); pointer grab; touch mapping; polls exit_request
 ├─ x15_keys.py run evdev watcher/takeover: buttons + encoders; exit keys; media keys -> receiver; independent of X and of the receiver
 ├─ x15_live.py run  = x8 run() with Live15: receiver, native decrypt, FIFO, health/link/stall threads, status writer, exit handling
 ├─ roleswitch.py session --hold HOLD --no-tty --ncm-down --stop-file $T/switch_back
 └─ tcpdump -i ncm0 (as in excursion 14)
```

### 3.2 Files and sockets (`$T` = `/tmp/g80x15`, created and wiped by the launcher; `$OUT` = result folder on the card)

| Path / port | Writer → reader | Format |
|---|---|---|
| `$T/status` | receiver (4 Hz, atomic rename) → viewer, supervisor | `key=value` lines: `state` (`waiting` `session` `video` `ending` `ended`), `link` (`up` `down` `unknown`), `link_down_s` (int), `phone` (`ok` `silent` `unknown`), `feedback_age` (s, float, `-1` none yet), `frame_age` (s, `-1` none), `frames`, `kbytes`, `ev_ok`, `ev_fail`, `t_left` (int s to the receiver's end), `exit` (reason or empty), `queue`, `stalls`, `last_touch` (`x,y>px,py` or empty), `guide_state` (`none` `prompt` `ok` `timeout` `done`), `guide_step` (`3/9`), `guide_id` (the step id, e.g. `jog_turn`; the jog-leak probe's viewer grabs key on it), `guide_text` (the instruction or confirmation, one line), `guide_left` (int s) |
| `$T/view_status` | viewer (1 Hz) → supervisor | `rung`, `decoder_pid`, `grab` (`ok`/`fail`), `prewarm` (`off` `running` `done`), `starts`, `win` (hex xid) |
| `$T/keys_status` | keys (1 Hz) → supervisor | `buttons` (path or `none`), `encoders`, `grab_buttons`, `grab_enc` (`ok` `busy` `unsupported` `none` `off` `deferred`), `strict` (0/1), `last_key`, `pressed` |
| `$T/exit_request` | **anyone** → everyone | one line `reason` (first writer wins, §5.1 `request_exit`); `$T/exit_reasons.txt` appends `epoch reason who` for every attempt |
| `$T/switch_back` | supervisor → `roleswitch.py` | existence = leave the hold loop now |
| `$T/video.fifo` | receiver `VideoOut` (and the viewer's pre-warm) → decoder | Annex-B, as excursion 14 |
| `$T/keymap.txt` | supervisor (preflight) → keys | §5.2 `load_keymap` |
| UDP `127.0.0.1:47014` | viewer → receiver | `D x y`, `M x y`, `U x y` (phone coordinates, already mapped by the viewer), `K` (decoder restarted: resync + `forceKeyFrame`). Unchanged from excursion 14 |
| UDP `127.0.0.1:47015` | keys → receiver | `K <next\|prev\|playpause> <1\|0>` (media key down/up), `J <detents>` (jog rotation, signed), and for the guide `E <class> <code> <name>` (every key press; class `exit` `media` `swallow`) and `R <code> <value>` (every rotation event) |
| `$OUT/…` | all → the owner | see §5.6 "report files" |

### 3.3 Exit reasons (closed set; the string after `:` is free)

`key:<name>` (exit key), `button` (strip), `timeout` (receiver's own end at HOLD−20), `link-lost`, `phone-silent`, `phone-teardown` (the phone ended a session that had shown video), `no-decoder`, `receiver-died`, `viewer-died`, `supervisor-deadline`, `guide-end` (the guided script is finished, answered or not).

### 3.4 Receiver state machine (`state=` in `$T/status`)

`waiting` → `session` (first screen-stream SETUP seen, x14 behaviour) → `video` (first frame decrypted) ; any state → `ending` (exit requested) → `ended` (`Live15.stop()` finished). `link` and `phone` are independent flags. **`ending` is final**: nothing returns to `video`.

### 3.5 Timeline of one run (defaults)

| t | Step |
|---|---|
| 0–10 s | snapshot, native library link (as excursion 14), input device probe |
| 8 s | **intro screen** (§5.9): what will happen, how long |
| ≤2 min | **guided preflight** (if `PREFLIGHT=1`, §5.9): learn Back, Home, Seek next/prev, jog push; confirm Back once more; result `keymap.txt` or **safe mode** |
| ≤45 s | guided step 1: plug in and unlock the iPhone (countdown on screen; detected by USB) |
| +4 s +8 s | **pre-warm** (if `PREWARM=1`): viewer starts the decoder and feeds the black clip, then settles; the launcher checks that the phone is still on the bus |
| session | `keys run`, receiver, role switch (hold `HOLD`, default 300 s), supervisor loop; the **guided script** (§5.9) runs on the strip and ends the session itself (`guide-end`) |
| exit | exit request (any source) → viewer vanishes, receiver closes (RST), launcher quiesces, `switch_back`, host mode, phone re-authorises as iPod |
| after | `dmesg` diff, summary, **questionnaire** (≤75 s, §5.9; the phone re-authorises meanwhile), `finish_card` OSD |

---

## 4. Configuration

`g80x15/config.txt` on the card (written by `make_sd.sh` with these defaults and comments; read by the launcher through a **whitelist loop**, never `source`d). Values are validated (numeric ranges); an invalid value falls back to the default and is noted in `run.log`. The launcher exports each as `X15_<NAME>`; Python modules read the environment.

| Key | Default | Range / values | Meaning |
|---|---|---|---|
| `HOLD` | 300 | 60–600 | role-switch hold, s; receiver ends at HOLD−20, quiesce at HOLD−8 (the proven excursion 14 timing) |
| `PREFLIGHT` | 1 | 0/1 | learn keys and confirm the exit key before the session |
| `PREWARM` | 1 | 0/1 | decoder pre-warm before the role switch |
| `PREWARM_SECS` | 4 | 1–10 | black clip feed time |
| `PREWARM_SETTLE` | 8 | 0–20 | quiet wait after it (the v1 symptom came 4.7 s after the decoder start) |
| `DECODER` | auto | auto/mix/xv/x | first rung; `auto` = `mix`. The ladder never falls back on the car (findings.md F18, 2026-11-27) - `xv`/`x` are debug values, a failed MIX exits `no-decoder`; the emulator guest keeps the mix→xv→x ladder (SHIMS.md R1/R6). The old `state/decoder_pref` downgrade is removed |
| `STRIP_H` | 48 | 32–96 | height of the exit strip; video area = 720 − STRIP_H |
| `VIDEO_MAP` | scale | scale/crop | touch mapping y: `scale` = y·720/VH, `crop` = y |
| `JOG` | none | none/swipe | jog rotation → synthetic swipe (§5.3 `swipe_points`) |
| `JOG_AXIS` | v | v/h | swipe direction |
| `KEYS_GRAB` | 1 | 0/1 | takeover; 0 = listen only |
| `LINK_GRACE` | 6 | 2–30 | s of `carrier=0` before `link-lost` |
| `PHONE_SILENT_WARN` / `_EXIT` | 8 / 25 | s | no `/feedback` → status `phone=silent` / exit |
| `GUIDE` | 1 | 0/1 | the guided in-session script (§5.9); 0 = free use until `HOLD` |
| `FREE_USE_SECS` | 20 | 0–120 | "use CarPlay freely" step before the exit test |
| `EXIT_TEST` | rotate | rotate/back/button/timeout | which exit the script asks for; `rotate` cycles per run with a counter in `state/exit_test_n` (run 1 BACK, run 2 EXIT button, run 3 wait for the timeout) |
| `ASK` | 1 | 0/1 | the touch questionnaire after the session |
| `TIME_SCALE` | 1.0 | 0.1–1.0 | test only: multiplies every step/question time (the emulator e2e uses 0.2) |
| `JOG_EXIT` / `JOG_EXIT_DETENTS` | auto / 10 | auto/0/1, 4–40 | **jog-spin exit** (added 2026-11-26, owner request: Durak's jog spin is the only hard input proven on the car). Spinning the CCP jog (`rotary_encoders`, `EV_REL` code 1) `JOG_EXIT_DETENTS` detents the same way within 3 s requests the exit `key:jog-spin`. `auto` = armed whenever the key learning was not confirmed (safe mode or `PREFLIGHT=0`), off after a confirmed learn; `1` always, `0` never; always off with `JOG=swipe`. While armed the guide omits the "Turn the JOG knob" step and the strip hint reads `BACK or spin JOG = exit` |
| `JOG_LEAK` | 1 | 0/1 | **jog-leak probe** (2026-11-27): the `jog_turn` step runs even without an encoders device (its timeout is then itself the measurement - the owner turned the knob, Linux saw nothing), the viewer takes whole-screen grabs while it runs (`jog_turn_NN.xwd.gz`, plus one after the fade), the receiver carves the HMI log window from the step out (`hmi_jog_turn.txt`), and the "did the volume bar show?" question follows. Never in jog-exit mode (spinning would exit) |

Safe mode (§5.6) overrides `HOLD` to `min(HOLD, 60)`.

---

## 5. Module specifications

Conventions: signatures are Python; "pure" = no I/O, unit-testable on the host. All files live in `tools/excursion15/` (copied flat into `g80x15/` on the card; imports must work in both layouts: add the repo-relative paths like `x14_live.py` lines 45-49 do, plus `HERE`).

### 5.1 `x15_common.py` (pure helpers + small I/O helpers)

Constants: `VERSION = 1`, `PHONE_W, PHONE_H = 1280, 720`, `SCREEN_W, SCREEN_H = 1280, 720`, `PORT_TOUCH = 47014`, `PORT_KEYS = 47015`, `MEDIA_INDEX = {'playpause': 3, 'next': 4, 'prev': 5}`, `EXIT_REASONS` (the prefixes of §3.3).

| Function / class | Contract |
|---|---|
| `env_str(name, default)`, `env_int(name, default, lo=None, hi=None)`, `env_float(...)` | `os.environ['X15_' + name]`; bad or out-of-range → default; never raise |
| `parse_kv(text) -> dict` | `key=value` per line; ignores blank lines and lines starting `#`; trims; later keys win; a line without `=` is ignored |
| `format_kv(d, order=None) -> str` | `key=value\n` lines, `order` first then the rest sorted; values via `str()` |
| `read_kv(path) -> dict` | `{}` on any error |
| `write_atomic(path, text) -> bool` | write `path + '.new'` then `os.rename`; `False` (and no exception) on error |
| `kuptime() -> float` | first field of `/proc/uptime`; `0.0` if unreadable (host). Used to align our log with `dmesg` timestamps |
| `run_cmd(cmd, timeout=3.0) -> str` | `subprocess.Popen(cmd, shell=True, stdout=PIPE, stderr=STDOUT)`, poll in 50 ms steps, `kill` at `timeout`; returns decoded text (`errors='replace'`); never raises. (Python 2.6 has no `timeout=`) |
| `request_exit(tmpdir, reason, who) -> bool` | **first writer wins**: write the reason to `exit_request.<pid>` then `os.link()` it to `exit_request`; `EEXIST` → return `False`; always append `"%.3f %s %s\n" % (time.time(), reason, who)` to `exit_reasons.txt`; remove the temp file; never raise |
| `exit_reason(tmpdir) -> str or None` | contents of `exit_request` (stripped) or `None` |
| `class Layout(screen_w=1280, screen_h=720, strip_h=48, phone_w=1280, phone_h=720, map_mode='scale')` | `video_h = screen_h - strip_h`; `video_rect() -> (0, 0, screen_w, video_h)`; `strip_rect() -> (0, video_h, screen_w, strip_h)`; `hit(x, y) -> (kind, a, b)`: `('video', px, py)` for `0 <= x < screen_w and 0 <= y < video_h` with `px = int(round(x * phone_w / float(screen_w)))`, `py = int(round(y * phone_h / float(video_h)))` for `scale` (`py = y` for `crop`), both clamped to `0..phone_w` / `0..phone_h`; `('strip', sx, sy)` with `sy = y - video_h` for the strip rows; `(None, 0, 0)` outside. `is_exit_button(sx, sy) -> bool`: `0 <= sx < 220` (the button is the left 220 px of the strip, full strip height) |
| `describe_status(st) -> dict` | `st` = `parse_kv` of `$T/status` (strings). Returns `{'level': 'ok'\|'warn'\|'bad', 'text': str, 'countdown': 'M:SS' or ''}`. Rules, first match wins: (1) `exit` non-empty or `state` in (`ending`,`ended`) → `warn`, `Leaving CarPlay (<reason>)` / `Session over`; (2) `link == 'down'` → `bad`, `USB link to the phone is DOWN (%ds) - press BACK or tap EXIT` % `link_down_s`; (3) `phone == 'silent'` → `bad`, `Phone is not answering (%ds)`; (3b) `guide_state` in (`prompt`,`ok`,`timeout`) → `ok` for `ok`, else `warn`; text `Step <guide_step>  <guide_text>  <guide_left> s` (`guide_text` already holds the confirmation / no-response wording for `ok` / `timeout`; omit the seconds for those two); (4) `state == 'waiting'` → `warn`, `Waiting for the iPhone - keep it unlocked`; (5) `state == 'session'` → `warn`, `Connected - waiting for the picture`; (6) `state == 'video'` → `ok`, `CarPlay  link OK  last picture %.1f s ago` (omit the age if `frame_age` < 0); (7) else `warn`, the state word. `countdown` from `t_left` (int, ≥0). Missing keys never raise |
| `swipe_points(detents, cx=640, cy=360, axis='v', step=40, n=3) -> list` | for a jog detent count: list of `(down, x, y)` reports for one synthetic swipe: positive detents move the finger **up** (axis `v`) or **left** (axis `h`) so the content scrolls forward; `k = min(abs(detents), 3)` scales the travel (`step * k` total over `n` moves); first `(1, cx, cy)`, then `n` moves with `down=1`, last `(0, x_end, y_end)`. Coordinates clamped to 0..1280 / 0..720. `detents == 0` → `[]` |

Tests: `parse_kv`/`format_kv` round trip; `request_exit` called twice (second returns `False`, file keeps the first reason, `exit_reasons.txt` has two lines); `Layout.hit` at the corners and edges for both map modes (`(0,0)`→`('video',0,0)`, `(1279,671)`→`('video',1279,719)`, `(1280,0)`→`(None,0,0)`, `(10,672)`→`('strip',10,0)`, `(10,720)`→`(None,0,0)`); `describe_status` for each rule including missing keys; `swipe_points` shape, direction, clamping, `0`→`[]`.

### 5.2 `x15_keys.py` (hard keys and jog: exit, takeover, media)

CLI (`python x15_keys.py <cmd> …`, exit code 0 ok):

```
probe  <out-file>                         list /dev/input/event*: name, id, evbits; mark the micom ones; always exit 0
wait   <seconds> <result-file> [buttons|encoders|any]   no grab; first key-down (or rotation); result file kv: result=key|rel|timeout|nodev, dev, code, value, t
run    <tmpdir> <seconds>                 the session watcher (below); exit 0
```

Constants: `EVFMT = 'llHHi'`, `EVSZ = struct.calcsize(EVFMT)`; `EV_SYN, EV_KEY, EV_REL = 0, 1, 2`; `EVIOCGRAB = 0x40044590`; `EVIOCGNAME(n) = 0x80004506 | (n << 16)`; `EVIOCGKEY(n) = 0x80004518 | (n << 16)` with `KEY_BYTES = 96`.

| Function / class | Contract |
|---|---|
| `find_device(role, dev_root='/dev/input', sys_root='/sys/class/input') -> path or None` | `role` in `buttons`, `encoders`, `touch`. First the udev links `micom/buttons`, `micom/rotary_encoders`, `micom/touchscreen`; otherwise scan `sys_root/event*/device/id/{vendor,product}` for `016e` and product `0002`/`0003`/`0001` and return `dev_root/eventN`. Roots are parameters so tests use a temp tree |
| `class InputDev(path=None, fd=None, role='')` | `open()` (O_RDONLY\|O_NONBLOCK; reads the name with `EVIOCGNAME`, ignoring failures); `from_fd`-style construction (`fd=` given) for tests/pipes; `fileno()`; `read_events() -> [(type, code, value)]`: non-blocking, **keeps a partial trailing record in an internal buffer** and parses it with the next read, `[]` on `EAGAIN`, raises `IOError` on `ENODEV`; `pressed() -> set or None`: codes set in the `EVIOCGKEY` bitmap, `None` when the ioctl is unsupported (pipes/FIFOs); `grab() -> str`: `'ok'`, `'busy'` (`EBUSY`), `'unsupported'` (`ENOTTY`/`EINVAL`), `'error:<errno>'`; `ungrab() -> str` same; `close()` ungrabs first |
| `DEFAULT_KEYMAP` | the **inferred** table (`[I]`, section 2.2): dict name → evdev code: `ccp_back` 36, `ccp_home` 37, `ccp_menu` 38, `hu_back` 14, `rrc_back` 51, `rrc_home` 52, `rrc_menu` 53 (exit class); `hu_seek_next` 16, `hu_seek_prev` 17, `swrc_seek_next` 64, `swrc_seek_prev` 65, `rrc_seek_next` 46, `rrc_seek_prev` 47 (media next/prev); `ccp_push` 82 (jog push) and tilts `KP_1..9` = 79, 80, 81, 75, 76, 77, 71, 72, 73. Check the codes against the Linux input headers, not from memory |
| `code_name(code) -> str` | `DEFAULT_KEYMAP` reverse lookup or `code<N>` |
| `class KeyPolicy(exit_codes, media, swallow, strict)` | `exit_codes`: set; `media`: dict code → `next\|prev\|playpause`; `swallow`: set; `strict`: bool. `classify(code) -> 'exit' \| 'media:<name>' \| 'swallow'`: **media first, then exit, then swallow set; any other code → `'swallow'` if `strict` else `'exit'`**. So with no measured map (`strict` False) *every unknown key leaves the session*: the exit cannot be defeated by a wrong guess |
| `default_policy() -> KeyPolicy` | from `DEFAULT_KEYMAP`, `strict=False` |
| `load_keymap(path) -> KeyPolicy` | lines: `exit <code>`, `media next\|prev\|playpause <code>`, `swallow <code>`, `strict <0\|1>`, `#` comments; unknown lines ignored; missing/unreadable file → `default_policy()`; the default exit and media sets are **added** to what the file lists (a learned map never removes a default exit key) |
| `class Watcher(tmpdir, policy, grab=True, send=None, jog='none', log=None, clock=time.time)` | the session watcher. `send(line)` sends one UDP line to `127.0.0.1:PORT_KEYS` (injected; `None` = discard). Methods below |
| `Watcher.engage() -> dict` | for `buttons` and `encoders` (those that exist): if `grab`: **key-up discipline**: poll `pressed()` until it is empty (≤2 s), then `grab()`. Result `{'buttons': state, 'encoders': state}` with state in `ok busy unsupported none off deferred` (`deferred` = a key stayed down for 2 s; `step()` retries every 0.5 s for 10 s). Writes `keys_status`. `busy` or `unsupported` → **listen-only** (keys still reach the car; exit watching is unaffected) |
| `Watcher.release()` | **key-up discipline**: keep reading until `pressed()` is empty (≤1.5 s; the exit key is normally still down), then `ungrab()` and close. Idempotent. After 1.5 s with a key held it ungrabs anyway and logs `RELEASE-WITH-KEY-HELD` |
| `Watcher.handle_key(dev, code, value)` | `value == 2` (repeat) ignored. Press (1): log; `classify`; `exit` → `request_exit(tmpdir, 'key:' + code_name(code), 'keys')`; `media:<n>` → `send('K <n> 1')`; `swallow` → nothing. **Every press also sends `E <class> <code> <name>`** so the receiver's guide sees it. Release (0): for media → `send('K <n> 0')`. Always append `"%.3f %.2f %s code=%d name=%s value=%d class=%s\n"` to `keys.txt` (wall, `kuptime`, device role, …) so the next run learns the real codes from the report |
| `Watcher.handle_rel(dev, code, value)` | encoders: log; `jog == 'swipe'` and `code == 1` (CCP) → `send('J %d' % value)`; otherwise nothing (swallowed by the grab). **Every rotation also sends `R <code> <value>`.** Never exits |
| `Watcher.step(timeout=0.2) -> bool` | one `select` over the open devices, dispatch all events, refresh `keys_status` at 1 Hz, retry deferred grabs, notice `exit_request` (then call `release()` and return `False`), notice device loss (`ENODEV`: log, drop the device; with no device left keep running, exit watching is moot but the other exits work). Returns `False` when finished |
| `Watcher.run(seconds) -> str` | `engage()`, loop `step()` until finished or `seconds` (+ nothing more), `finally: release()`. Returns `'exit-key'`, `'external'`, `'timeout'` or `'no-devices'`. **Any exception ends in `release()`**; the loop is wrapped so a bug in dispatch cannot skip it |

Must hold (tests §6.1): an exit-class press creates `exit_request` with `key:<name>` within one `step`; the loop then waits for the key's release before ungrabbing; unknown code → exit when `strict` is False, swallow when True; media press/release produce `K next 1` / `K next 0`; partial reads reassemble; `engage()` waits for a held key (fake `pressed()` that reports a held key twice, then empty) and does not grab before; `release()` waits likewise; `grab()` on a pipe returns `unsupported` and the watcher carries on listen-only; the watcher releases and returns `external` when someone else writes `exit_request`; a crash inside `handle_key` still runs `release()`.

### 5.3 `x15_live.py` (receiver, health, link policy)

`x15_live.py run <report-dir> <seconds> <ready-file> <state-dir>` (the card) and `x15_live.py sim <report-dir> <seconds> <sim-dir> [--die-after N]` (emulator/host). Reads env: `X15_LIB`, `X15_FIFO`, `X15_STATUS`, `X15_TMP`, `X15_TOUCH_PORT`, `X15_KEYS_PORT`, `X15_END_AT` (epoch of the receiver's end), `X15_LINK_IFACE` (default `ncm0`; `-` disables link watching, used by `sim`), `X15_NET_ROOT` (default `/sys/class/net`, so tests can fake `carrier`), `X15_LINK_GRACE`, `X15_PHONE_SILENT_WARN`, `X15_PHONE_SILENT_EXIT`, `X15_JOG`, `X15_JOG_AXIS`, `X15_STALL_MS` (default 150).

```python
class Live15(x14_live.Live):
    def __init__(self, outdir, store, signer=None, cert=None, port=5000, lib=None, tmpdir=None)
```

**Pitfall:** `x14_live.Live.__init__` calls `self.set_status('waiting')` and starts threads before it returns, so `Live15.__init__` must create every attribute its `set_status`/`on_frame` overrides read **before** it calls `Live.__init__`. It passes `audio_cmd=''` (no live audio) and `button_at=0` (no media-button test), and **resolves the `X15_*` variables itself and hands them to the base as explicit arguments** (`lib`, `fifo`, `status`, `touch_port`), so the base never falls back to its `X14_*` environment defaults.

| Method / class | Contract |
|---|---|
| `set_status(word)` | store `self.state_word`; once `state_word == 'ending'` only `'ended'` is accepted afterwards (final); call `write_status()` |
| `write_status()` | build the §3.2 `status` dict from the counters (`frame_age`/`feedback_age` = seconds since the last frame/`/feedback`, `-1` if none; `t_left = max(0, int(END_AT - now))`; `exit` = `common.exit_reason()` or the in-memory reason) and `write_atomic`; called by the status thread every 250 ms and on every state change |
| `on_frame(label, scid, op, hdr, body)` | update counters first (`frames_total` for op 0, `frame_bytes += len(body) + 128`, `last_frame_t`, `op5`), then `x14_live.Live.on_frame(...)` |
| `send_event(plist, quiet=False)` | call the base; count `ev_ok`/`ev_fail`, remember `last_ev_ok_t`, `ev_fail_run` (consecutive failures; reset on success) |
| `on_request(method, path, plist)` | the new `request_hook` (§5.5): `path` ending `feedback` → `fb_n += 1`, `last_feedback_t = now`, log feedback #1-5 and every 10th with the gap to the previous one; `method == 'TEARDOWN'` and `frames_total > 0` → `request_exit('phone-teardown')` after 2 s (so the last picture shows); a TEARDOWN before any video is only logged (excursion 8 v1: the phone retries on its own) |
| `key_loop()` (thread, UDP `X15_KEYS_PORT`) | `K <name> <1\|0>`: `1` → `send_hid(2, [MEDIA_INDEX[name]])`, `0` → `send_hid(2, [0])`; `J <n>`: if `JOG == 'swipe'` call `jog_swipe(n)`, else count it. Every line is appended to `input.txt` with the result (`sent`/`NOT SENT`). `E`/`R` lines are fed to the guide. Unknown lines ignored |
| `jog_swipe(detents)` | ignore while `self.touch_down` is not `None` (a finger is on the screen) or within 120 ms of the last swipe; else send `swipe_points(...)` through `send_hid(1, touch_report(...))` ~16 ms apart (a thread, so the key loop is not blocked); the final report is always `down=0` |
| `class Health` | owned by `Live15`, thread `run()`; `tick(now)` once per second: sample the link (`link_state()` = `{'present','carrier','operstate','rx','tx'}` read from `X15_NET_ROOT/<iface>/…`; `present False` when the iface is absent), append a row to `health.csv` (`t, kuptime, carrier, rx_bytes, tx_bytes, frames, frame_bytes, frame_age, feedbacks, feedback_age, ev_ok, ev_fail, queue, stall_ms_max, load1`), flush, `os.fsync` every 5 s, and write one line to `health.txt` every 5 s (`frames +d, kbytes +d, feedbacks +d, link, …`). Policies: **link**: a `1`→`0`/absent transition is logged with `kuptime`, sets `link=down` and takes a forensic snapshot (below); `carrier != 1` continuously for `LINK_GRACE` s → `request_exit('link-lost')`; a return to `1` is logged (`link=up`); **phone**: after the first `/feedback`, `feedback_age > PHONE_SILENT_WARN` or `ev_fail_run >= 8` → `phone=silent`; `> PHONE_SILENT_EXIT` → `request_exit('phone-silent')`. With `X15_LINK_IFACE=-` the link policy is off (`link=unknown`) |
| `Health.forensics(why)` | at most 3 per run: write `forensics_<n>_<why>.txt` in the report dir with `run_cmd` outputs (each ≤3 s): `dmesg \| tail -n 120`, `lsusb -t`, `ls -la /sys/bus/usb/devices`, `cat <net>/<iface>/{carrier,operstate,flags}`, `ifconfig -a`, `cat /proc/interrupts`, `cat /proc/loadavg`, `top -b -n 1 \| head -20`, `ps \| head -40`, the current counters and `kuptime`. Runs in its own thread (the tick must not block) |
| `class StallWatch` | thread: `t = time.time(); time.sleep(0.05); late = (time.time() - t - 0.05) * 1000`; `late >= X15_STALL_MS` → append `"%.3f %.2f %.0f\n"` (wall, `kuptime`, ms) to `stalls.txt`, keep `count` and `max_ms`. Stops with the receiver |
| `begin_exit(reason)` | idempotent (first call wins): log, remember the reason, `set_status('ending')`, `request_exit(tmpdir, reason, 'receiver')` (so the viewer and keys see it even when the reason is internal), then a thread waits 0.3 s and calls `self.stop()` |
| `guide` (attribute, §5.9) | `Live15` builds `x15_guide.session_script(...)` from the environment (`X15_GUIDE`, `X15_STRICT`, `X15_GUIDE_CAPS` = comma list of `jogpush,seeknext,rotation` set by the launcher from the preflight result, `X15_EXIT_TEST` = the resolved `back`/`button`/`timeout`, `X15_FREE_USE_SECS`, `X15_TIME_SCALE`). It starts 3 s after the first picture (`state` → `video`), is fed `feed()` events from `touch()` (`kind='touch'`, mapped px/py), from `E`/`R` lines (`kind='key'`/`'rel'`) and from `exit_reason()` (`kind='exit'`, with the reason), is ticked by the 250 ms status thread, and its `view()` goes into the `status` file (`guide_*`). When the script is `done` and no exit is pending → `begin_exit('guide-end')` after 3 s. `GUIDE=0`: no guide, `guide_state=none`. Results are written to `guide.txt` at `stop()` |
| `exit_watch()` (thread) | every 100 ms `common.exit_reason(tmpdir)`; if set and not yet exiting → `begin_exit(reason)` |
| `stop()` | once: stop the Health/Stall threads; write notes `x15_frames`, `x15_bytes`, `x15_feedbacks`, `x15_stalls` (`count/max_ms`), `x15_link` (transition list), `x15_ev` (`ok/fail`), `x15_exit` (reason); `set_status('ended')`; then `x14_live.Live.stop(self)` (which releases a finger still down and RST-closes through `X8.Receiver.stop`) |
| `live15_factory(outdir, store, chip, cert, port)` | for `x8_receiver.run(..., factory=…)` |
| `class SimPhone15(x14_live.SimPhone)` | adds a second plaintext control connection (`X8._Phone(rx.port)`) that sends `POST /feedback` every 2 s (a separate connection: one request at a time per socket, docs/13 §19.3); `die_after=N` stops both frames and feedback after N seconds (simulates a dead phone); `sim()` builds it and `--die-after` sets it |

Must hold (tests §6.2): `status` file content for each state; counters; feedback age; `link-lost` after `LINK_GRACE` of a faked `carrier=0` (and **no** exit if it returns to 1 earlier); `phone-silent` after the exit threshold with a `SimPhone15 --die-after`; `begin_exit` is idempotent and ends the receiver within 3 s; media `K` lines produce the right `hidSendReport` uuid 2 reports on the simulated phone (decrypt the event channel as `test_x14.py` does); `J` with `JOG=swipe` produces a `swipe_points` sequence on uuid 1 and is ignored while a finger is down; `J` with `JOG=none` produces nothing.

### 5.4 `x15_view.py` (window, strip, decoder, touch)

`x15_view.py <out-dir> <seconds>`; env `X15_TMP`, `X15_FIFO`, `X15_STATUS`, `X15_TOUCH_PORT`, `X15_DECODER`, `X15_STRIP_H`, `X15_VIDEO_MAP`, `X15_PREWARM_CLIP`, `X15_PREWARM_SECS`. Pure logic is separated from GTK so the host can test it; GTK/X code runs in `run_view` only (the Mac has no PyGTK; the emulator guest does, on Python 2.6).

Layout (default): the popup is 1280×720 at +0+0; **video area** = a `gtk.DrawingArea` 1280×672 at (0,0) (own X window; its xid is the `WID=` for MIX); **strip** = a `gtk.DrawingArea` 1280×48 at (0,672) (a sibling X window: the two **never overlap**, so the overlay/colour-key question never decides whether the strip is visible). Strip contents: left, the **EXIT** button (220 px, solid red, white text "EXIT"); middle, the one-line text from `describe_status()` (it carries the guide's instruction when a guide step is active and the link is fine; **font ≥ 26 px bold, one line, ≤ 55 characters**; green/amber/red background by `level`); right, `countdown`, and, small, `BACK = exit` and the last mapped touch (`last_touch`).

| Function / class | Contract |
|---|---|
| `gst_cmd(rung, wid, vw, vh) -> list` | as `x14_view.gst_cmd`, with the video area size: `mix`: `fdsrc fd=0 ! h264parse ! video/x-h264,stream-format=byte-stream,alignment=au ! MixVideoDecoderH264 ! identity name=cnt silent=false ! MixVideoSink sync=false WID=<wid>`; `xv`: `… ffdec_h264 ! identity … ! videoscale ! video/x-raw-yuv,width=<vw>,height=<vh> ! xvimagesink sync=false`; `x`: `… ffdec_h264 ! identity … ! videoscale ! video/x-raw-yuv,width=<vw>,height=<vh> ! ffmpegcolorspace ! ximagesink sync=false`. The software rungs create their own top-level window of exactly the video area size, so it does not cover the strip |
| `class PointerRouter(layout, send, on_exit)` | pure. `press(x, y, now)`, `motion(x, y, now)`, `release(x, y, now)` take window coordinates. Raw `(0,0)` presses are dropped (touch-cleanup sentinel). `layout.hit()`: a press in the video area starts a drag and sends `D px py`; motion while down sends `M px py` coalesced to ≥16 ms (the last position is always sent before `U`), **clamped** to the video area when the pointer leaves it; release sends `U px py`. A press in the **strip** never reaches the phone: it arms the EXIT button when `is_exit_button`; the release inside the button calls `on_exit('button')` once; a release elsewhere disarms. `flush(now)` sends a pending coalesced motion. `last_touch` = `'x,y>px,py'` of the last video press. A finger still down at `close()` is lifted (`U`) |
| `class DecoderManager(fifo_fd_open, spawn, rungs, send, log, clock)` | the gst lifecycle, testable with a fake `spawn`: `start()` (picks `rungs[0]`, logs the full command line to `gst_<n>_<rung>.txt`), `watchdog(now)`: a process that exited within 8 s drops its rung (never the last), anything else restarts the same rung; every restart **drains the FIFO and sends `K`**; at most 6 starts, then `state = 'none'`; `stop()`: **SIGINT, wait up to 3 s, SIGKILL only if still alive** (a SIGKILLed MIX sink may leave the overlay plane enabled `[I]`) |
| `split_annexb_units(data) -> [bytes]` | pure: group an Annex-B stream into access units, each ending at a VCL NAL (type 1 or 5) and starting after the previous one's end; SPS/PPS/SEI/AUD stay with the VCL that follows. Test: the pre-warm clip yields exactly its picture count |
| `class Prewarm(fifo_fd, clip_path, secs, log)` | thread: read the clip, `split_annexb_units`, write the units to the FIFO at 30 fps in a loop for `secs`, then stop; `state` `running` → `done`; a write error is logged and ends it (never raises into the GUI) |
| `run_view(outdir, seconds)` | GTK glue: build the window, `set_keep_above`, `pointer_grab(win.window, False, mask)` retried every 250 ms until `ok`; connect press/motion/release on the toplevel **and** both areas (under a grab the events go to the grab window; use `event.x_root/y_root` minus the window origin so one coordinate system serves all three widgets); start the decoder on `map-event` (pre-warm first when configured); tick every 50 ms: flush touch, every 250 ms read `$T/status`, redraw the strip, `keep_on_top()` (raise our window and any sink window; move a sink window that appears elsewhere to +0+0), `watchdog()`, write `view_status` every 1 s; **every 100 ms `os.path.exists($T/exit_request)`**; if the decoder state is `none` for 10 s → `request_exit('no-decoder')`; on `exit_request`, the viewer's own `seconds` budget, or `status state=ended` + 3 s → `close_view()` |
| `close_view()` | **in this order and within ~2 s**: lift a finger still down; stop the decoder (SIGINT → SIGKILL, above); `win.hide()`; `pointer_ungrab`; log `RESULT view …` (decoders tried, touch counts, `last_touch`, video seconds); `gtk.main_quit()`. The window must be gone from the screen before anything slow happens |
| screenshot | as excursion 14: one `xwd -root` 10 s after the first picture, gzipped by Python (no `gzip` binary on the unit); also one when the status turns `bad` for the first time (`screen_bad.xwd.gz`) |

Must hold (tests §6.3): `PointerRouter` mapping/coalescing/clamping/sentinel/strip behaviour (an EXIT press-and-release in the strip calls `on_exit` once and sends nothing to the phone; a press in the video area that drags into the strip is clamped to the last video row and does not exit); `DecoderManager` fast-fail ladder, restart + drain + `K`, SIGINT-then-SIGKILL order, six-start cap (fake `spawn`, fake clock); `gst_cmd` strings for each rung incl. `WID=` and the scale caps; `split_annexb_units` on the pre-warm clip and on the v2 capture's Annex-B (unit count = frame count).

### 5.5 Changes to shared proven files (default-off hooks only)

| File | Change | Tests that must stay green |
|---|---|---|
| `tools/excursion8/x8_receiver.py` | `Receiver.__init__`: `self.request_hook = None`. `Conn.handle`: after `rx.add_list('requests', …)` call `rx.request_hook(m, p, plist)` if set, inside `try/except` that logs and continues. `run(...)`: after the receiver exists, `X6.STOP_REQUESTED = lambda: rx.quit` | `python3 tools/excursion8/x8_receiver.py selftest`, same under `python2.7` |
| `tools/excursion6/x6_carplay.py` | module hook `STOP_REQUESTED = None  # callable() -> bool; excursion 15 ends the session early`. In `iap2_session`'s main loop (`while time.time() < end_all`) and `_net_phase`'s main loop (`while time.time() < end`) add `and not (STOP_REQUESTED and STOP_REQUESTED())` | `python3 tools/excursion6/x6_carplay.py selftest`, `python2.7` likewise |
| `carplay/hu/roleswitch.py` | `stop_requested(opts) -> bool` (`opts.get('stop_file')` set and `os.path.exists`), used in the hold loop: `while time.time() < end and not stop_requested(opts):`, logging `stop file seen: leaving the hold early`; CLI `--stop-file PATH` (takes an argument like `--hold`). Everything after the loop (the `finally:` with `ifconfig <ncm> down`, the 1 s wait, `to_host()`, the guardian cleanup) is unchanged and is what makes the early exit safe | a unit test for `stop_requested`; `python2.7 -m py_compile`; the `--help` text lists the option |

### 5.6 `AppUpgrade` (bash) and the report

Structure (functions, in call order); keep the excursion 14 file as the template and its proven fragments verbatim where noted:

| Function | Contract |
|---|---|
| top of file | `X15_VERSION=1`; `PATH`, `LANG`, `DISPLAY=:0`, `XAUTHORITY`; find `$SRC` by `g80x15/x15_live.py`; remount rw; `$OUT=$SRC/g80probe/x15_<stamp>` with the `/log_data` and `/tmp` fallbacks; `$STATE=$SRC/g80x15/state` (fallback `/log_data/g80x15_state`); `T=/tmp/g80x15` wiped and recreated; copy `g80x15/*.py cpchacha.o prewarm.h264` to `$T` (verbatim from excursion 14) |
| `load_config` | whitelist loop over `$SRC/g80x15/config.txt`; validates ranges; exports `X15_*`; logs every effective value to `run.log`; unknown keys ignored |
| `note`, `msg`, `osd_on`, `osd_off`, `finish_card` | the excursion 14 pattern (message file + a window that re-reads it) but with **`x15_osd.py`** (§5.9) instead of the shared `osd.py` (which stays untouched). The closing screen says "Finished. Remove the card and keep it. Nothing to write down." for 25 s |
| `snapshot` | `01_system.txt` as excursion 14 minus the audio block (no tone test, no `02_audio.txt`); `03_windows_before.txt`; `dmesg_before.txt`; `00_previous_boots.txt` (keep the `MSVDX\|suspend detect\|config #1` patterns in its grep) |
| `link_native_lib` | verbatim from excursion 14 (`gcc -shared` of `cpchacha.o`, `cp_version` check) |
| `keys_preflight` | skipped when `PREFLIGHT=0` or `SIMULATE` (unless `X15_FORCE_PREFLIGHT=1`). `python x15_keys.py probe $OUT/03_input.txt`, then **`python x15_preflight.py $T $OUT $MSGF`** (§5.9): it shows every prompt itself through `x15_osd.py`, learns BACK, HOME, SEEK NEXT, SEEK PREV, JOG PUSH, then asks for BACK once more; writes `$T/keymap.txt` (`exit <c>` for BACK and HOME, `media next/prev <c>`, `swallow <c>` for JOG PUSH, `strict 1` only if BACK was learned), `$T/preflight_result` (`ok` or `safe`) and `$OUT/preflight.txt` / `keymap_learned.txt`. **`safe` (no device, no key, or the confirm differs) → safe mode**: `HOLD=min(HOLD,60)`, `strict` 0, `run.log` says `SAFE MODE`, the screen says so. The launcher derives `X15_GUIDE_CAPS` (`jogpush` if JOG PUSH was learned and the grab is `ok`, `seeknext` if SEEK NEXT was learned, `rotation` if an encoders device exists - or always when `JOG_LEAK=1` (the jog-leak probe, never in jog-exit mode)) and the resolved `X15_EXIT_TEST` (rotate: `state/exit_test_n` mod 3, then increment) |
| `wait_phone` | the excursion 14 loop (45 s now), but with the **guided screen**: step 1 "Plug in your iPhone and unlock it" with a live countdown (the message file is rewritten every second through `x15_osd.py`); the phone already being plugged in skips the wait with "iPhone found" for 1.5 s. No phone after 45 s → the card says "No iPhone found. The card ends." for 10 s and finishes (as excursion 14). `05_phone.txt` as before |
| `prewarm_phase` | if `PREWARM=1`: start the viewer (below) with `X15_PREWARM_CLIP=$T/prewarm.h264`, wait until `view_status` shows `prewarm=done` (≤ `PREWARM_SECS`+15 s), then `sleep PREWARM_SETTLE`; `dmesg > dmesg_prewarm.txt`; **check the phone is still on the bus** (`apple_dev`); if it vanished, say so in `run.log`/the summary (this is evidence for H1 in host mode) and continue only if it came back within 10 s, else finish the card with `RESULT prewarm=phone-lost` |
| `start_session` | `rm -f $T/exit_request $T/switch_back`; `mkfifo $T/video.fifo`; `echo state=waiting > $T/status`; start the viewer (unless already running from pre-warm), then `x15_keys.py run $T $((HOLD+10))` (background, pid in `$T/keys.pid`; `KEYS_GRAB=0` → `--no-grab` via env), then the receiver (`x15_live.py run $OUT $((HOLD-20)) $T/ready $STATE`, pid) with `X15_END_AT=$(( $(date +%s) + HOLD - 20 ))` and the decoder preference (`X15_DECODER`), then `roleswitch.py session --hold $HOLD --no-tty --ncm-down --stop-file $T/switch_back --log …` (pid), `observe` (tcpdump as excursion 14, snaplen 128; **no more 2 s shell sampling**: the receiver's `health.csv` replaces it). `SIMULATE`: `x15_live.py sim` instead of receiver + role switch, `X15_LINK_IFACE=-` unless the e2e fakes a net dir (`X15_NET_ROOT`) |
| `supervise` (1 s loop while the role-switch process lives) | in this order each second: (1) `[ -e $T/exit_request ]` → `do_exit`; (2) receiver pid gone before `exit_request` → `request_exit receiver-died`; viewer pid gone → `viewer-died`; (3) `n >= HOLD-8` and not yet quiet → `quiesce` (the proven excursion 14 block); (4) `n >= HOLD+90` → `supervisor-deadline`: `kill -9` the role switch and run `roleswitch.py host` (verbatim excursion 14 safety net); (5) `sync` every 10 s |
| `do_exit` | note the reason and the time since session start; wait for the receiver to finish by itself (≤10 s, then `kill -9`); `quiesce`; `touch $T/switch_back`; wait for the role-switch process (≤60 s, then the safety net of step 4); never `wait` on anything that can hang |
| `quiesce` | **verbatim from excursion 14's `QUIET` block**: receiver stopped, `kill` tcpdump, `sleep 1`, `ifconfig ncm0 down`, note, `sync` |
| `afterwards` | stop keys (kill, wait ≤3 s; the kernel drops the grab), viewer (wait ≤10 s, SIGINT never SIGKILL for gst), `killall gst-launch-0.10` only after the viewer is gone; `dmesg` after/diff (`dmesg_new.txt`); role-switch status after; the questionnaire (`x15_ask.py`, §5.9; ≤75 s, it replaces the old `sleep 12` while the phone re-authorises; with `ASK=0` keep `sleep 12`); the `hmi_log_tail.txt` grep; a `link-lost` exit is just reported (the `decoder_pref=sw` auto-downgrade was removed 2026-11-27, findings.md F18); `07_windows_after.txt`; `SUMMARY.txt`; `DONE` |
| `SUMMARY.txt` sections | header (version, simulate, **safe mode**, effective config); **Exit** (reason, who, seconds into the session, the `exit_reasons.txt` lines); **Keys** (devices, grab states, learned map, preflight result, key events by code/class from `keys.txt`); **Link** (carrier transitions with `kuptime`, forensics files, `dmesg_new.txt` lines matching `suspend detect\|config #1\|MSVDX\|ncm0\|usb 1-1`); **Health** (frames, kbytes, op5, feedbacks, stalls count/max, ev ok/fail, queue max); **Decoder** (rungs tried, restarts, pre-warm result, phone-still-attached check); **Touch** (counts, last mapped); **Guide** (every step: text, shown at, outcome `detected`/`timeout`/`skipped`, seconds taken, from `guide.txt`); **Answers** (`answers.txt`, one line per question); **Role switch** (the RESULT lines); **HMI after**. Plus the `RESULT` lines of the receiver |

**Report files** (in `$OUT`): `run.log`, `SUMMARY.txt`, `x8_receiver.txt`, `health.csv`, `health.txt`, `stalls.txt`, `forensics_*.txt`, `keys.txt`, `keys_status` copy, `keymap_learned.txt`, `04_preflight.txt`, `03_input.txt`, `touch.txt`, `input.txt`, `guide.txt`, `answers.txt`, `preflight.txt`, `view.txt`, `gst_*.txt`, `exit_reasons.txt`, `ncm0.pcap`, `dmesg_*.txt`, `roleswitch/*`, `screen_*.xwd.gz`, `streams/`, `rtsp/`, `pairing/` (as excursion 14).

Pitfalls to design around (all bit excursion 14 or its predecessors): `aplay`-style hangs (never `wait` on a process that might block in D state: poll with a deadline); FAT-unsafe file names (no `:`); the unit's `sleep` may not take fractions (`sleep 0.2 2>/dev/null || sleep 1`); there is no `gzip`, `xdotool`, `timeout`, or `dmesg -w` (use `dmesg` snapshots); the receiver must be RST-closed and `ncm0` down before the port goes back to host mode (§16.7); the pairing state in `g80x15/state/` must be preserved by `make_sd.sh`.

### 5.7 `make_sd.sh` and the pre-warm clip

`tools/excursion15/make_sd.sh <output-folder> [--simulate] [factory-update-folder]` mirrors `tools/excursion14/make_sd.sh` (same arguments, `G80_UPDATE_DIR`, `G80X8_REPORT`, `G80X15_STATE`; defaults to the excursion 8 v2 capture and its pairing state): runs the host tests first and aborts on failure (`test_cpchacha`, `test_x14`, `test_x15`, `py26_lint`, the x6/x8 selftests), bumps the update version (`bump_upgrade_version.py`), copies the factory `.ver` and manifest, `AppUpgrade` (`bash -n`, checksum entries via `update_checksum.py` for `AppUpgrade` and `.lge.upgrade.xml`), the Python files **flat** into `g80x15/` (`x15_*.py`, `x14_live.py`, `x8_receiver.py`, `x6_carplay.py`, `cp_crypto.py`, `bplist.py`, `x8_offline.py`, `iap2auth.py`, `osd.py`, `dcard.py`, `xraise.py`, `cpchacha.c`, `carplay/hu/*.py`), the i686 `cpchacha.o` (the excursion 14 `clang` line), `config.txt`, the sim data (`sim/`), and the pairing `state/` (kept if the output folder already has it). `--simulate` adds `g80x15/SIMULATE`. Refuse to write `--simulate` into a folder named like the car card (`build/images/excursion15_sd`).

**Pre-warm clip** (`g80x15/prewarm.h264`, built on the Mac): from the v2 capture, decrypt with `dcard.decrypt_to_annexb` and keep the SPS/PPS plus the first picture group that is black (the phone starts a session with black pictures, docs/13 §17.6: the first five). Loop-safe: starts with SPS/PPS + IDR. Build-time checks: `ffprobe` says 1280×720 High level ≤4.1; `ffmpeg` decodes every picture; the mean luma of the decoded pictures is < 24 (black); size < 200 KB.

### 5.8 `py26_lint.py`

`python3 tools/excursion15/py26_lint.py [files…]` (default: every `tools/excursion15/*.py` that runs on the unit, plus the three files of §5.5): an `ast`-based checker that reports file:line for the forbidden constructs of §0.4 (`SetComp`, `DictComp`, `Set` literal, multi-item `With`, `'{}'.format` auto-numbering via a regex on the format string of `str.format` calls, imports of `argparse`/`OrderedDict`/`check_output`, `memoryview`, `nonlocal`, f-strings (`JoinedStr`), `.hex()` calls) and exits non-zero on any finding. It must **fail on a deliberately bad sample** (a test feeds it one). Also `python2.7 -m py_compile` on every file (skipped with a note if `python2.7` is absent).

### 5.9 The card commands the owner: guided run, preflight, questionnaire

**Why:** the owner does not read `human_excursion.md` or any other document, and does not take notes. The card is the checklist. Each phase below is a tiny script of timed steps shown on the front display; the card detects by itself whether the step happened; the only questions put to the owner are those the card cannot measure, answered by touching big buttons.

**Rules for every human action (the tests check the measurable ones):**

| # | Rule |
|---|---|
| R1 | **One instruction at a time**, at most 8 words and 60 characters, plain imperative words, keys named as printed on the car (`BACK`, `HOME`, `SEEK NEXT`, `JOG`), no jargon, no file names. All texts live in one table, `x15_guide.TEXTS`, so a test can check them |
| R2 | Every prompt shows `Step n of N` (pre-session, post-session) or `Step n/N` (strip), the instruction, and a **live countdown** in whole seconds |
| R3 | A detected action is confirmed at once (`OK`, green) for 1.5 s and the card moves on; the owner never has to wait out a timeout after doing the right thing |
| R4 | **Time allowances = 4 s reading + the action time**: first key of a sequence 18 s total, other key presses 16 s, touches 16 s, rotation 14 s, phone plug-in 45 s, "use CarPlay freely" 20 s, exit action 29 s, intro 8 s, each questionnaire question 12 s. Not detected → `No response - moving on` (amber) for 2 s, outcome `timeout`, next step. Nothing waits forever |
| R5 | **A run with no human at all ends by itself**: every step times out, the script ends the session (`guide-end`), the questions time out as `no-answer`, the report is complete |
| R6 | Never ask the owner to write or remember anything, and never ask what the card can measure (touch positions, keys seen, link state, frame counts). Questions are asked only when they apply (below) and never more than 6 |
| R7 | Budgets: pre-session ≤ 2.5 min, guided session ≤ 3.5 min inside `HOLD`, questionnaire ≤ 75 s |
| R8 | Tone: say what to do; results are `OK` or `Not detected`, never blame |

**Modules**

| Module | Contract |
|---|---|
| `x15_osd.py <message-file>` | the big-text message window for the host-mode phases (a new file; do **not** edit the shared `tools/excursion2/osd.py`). Window 1100×320 centred on the front display, re-reads the file every 250 ms, raised each tick, exits when the file is gone or line 1 is `QUIT`. File format: line 1 = small header (`Step 3 of 8`), line 2 = the instruction (**44 pt bold**), line 3 = the countdown or confirmation (**32 pt**), further lines small. Line 3 starting `OK` → green background, starting `No response` → amber, otherwise dark. Pure helper `parse_message(text) -> dict(header, big, sub, extra, tone)` is unit-tested; PyGTK only in `main()` |
| `x15_guide.py` (pure) | `Step(id, text, secs, detect, ok_text='OK', skip_text='No response - moving on')`; `detect` is one of `none` (info only, lasts `secs`), `touch`, `touch_top_left` (mapped px < 320 and py < 200), `touch_bottom_right` (px > 960 and py > 520), `key_exit` (class `exit`), `key_media_next`, `key_swallow` (class `swallow`), `rotation` (any `rel`), `exit_done` (an exit request exists). `class Guide(steps, clock=time.time, log=None)`: `start(now)`; `feed(event, now)` with `event` = `{'kind': 'touch', 'px': , 'py': }`, `{'kind': 'key', 'class': , 'code': , 'name': }`, `{'kind': 'rel', 'code': , 'value': }`, `{'kind': 'exit', 'reason': }`; `tick(now)` (advance on timeout, end the 1.5 s / 2 s confirmation displays); `view(now) -> {'state': 'prompt'\|'ok'\|'timeout'\|'done', 'step': 'n/N', 'id': the step id ('' when idle/done), 'text': str, 'left': int}` (`text` is the instruction in `prompt`, `OK` + ok_text in `ok`, the skip text in `timeout`); `results() -> [dict(id, text, outcome 'detected'\|'timeout'\|'skipped', shown_at, secs)]`; `done` property. Time is multiplied by `TIME_SCALE` at construction. `TEXTS` (dict id → string) |
| `x15_guide.session_script(strict, caps, exit_test, free_use, time_scale=1.0) -> [Step]` | the in-session script, in order (a step whose precondition is false is **omitted and not counted in N**): 1 `tap_any` "Tap anywhere on the picture" (`touch`, 16 s); 2 `tap_tl` "Tap the TOP-LEFT corner" (`touch_top_left`, 16 s); 3 `tap_br` "Tap the BOTTOM-RIGHT corner" (`touch_bottom_right`, 16 s); 4 `jog_push` "Push the JOG knob down" (`key_swallow`, 16 s; only if `strict` and `jogpush` in `caps`); 5 `seek` "Press SEEK NEXT" (`key_media_next`, 16 s; only if `seeknext`); 6 `jog_turn` "Turn the JOG knob" (`rotation`, 14 s; only if `rotation`); 7 `free` "Use CarPlay freely" (`none`, `free_use` s; omitted at 0); 8 the exit test by `exit_test`: `back` "Press BACK to leave CarPlay" (`key_exit`, 29 s), `button` "Tap EXIT to leave CarPlay" (`exit_done`, 29 s), `timeout` "Wait - CarPlay ends by itself" (`none`, until the receiver's end; `Live15` ends it with `timeout`). After the last step `done`; for `back`/`button` a missed exit gets `No response - moving on`, then the receiver exits with `guide-end` 3 s later |
| `x15_guide.pre_script(...)` | the pre-session texts and times: intro (8 s, `none`: "G80 CarPlay test" / "About 6 minutes. I will tell you what to do. Keep your iPhone unlocked."), `phone` "Plug in your iPhone and unlock it" (45 s), `k_back` "Press BACK" (18 s), `k_home` "Press HOME" (16 s), `k_next` "Press SEEK NEXT" (16 s), `k_prev` "Press SEEK PREV" (16 s), `k_push` "Push the JOG knob down" (16 s), `k_confirm` "Press BACK once more to test the exit" (16 s). `N` = 7 (phone + 5 keys + confirm) |
| `x15_preflight.py <tmpdir> <outdir> <msgfile>` | runs the key steps of `pre_script` (not the phone step: the launcher owns that) **in Python**: opens `buttons` with `x15_keys.InputDev` (listen only, **no grab**), writes the message file once per second (header `Step n of 7`, instruction, countdown), reads key-down events (a code already used for another prompt is ignored for the next one, so a held key cannot answer twice), and on detection shows `OK  <NAME> = code <n>` for 1.5 s. Outputs as in §5.6 `keys_preflight`. No device at all → `safe` at once, with the screen saying `No key reader found - safe mode`. Always exits 0. Honours `TIME_SCALE` |
| `x15_ask.py <answers-file> <facts-file>` | the questionnaire. Pure `build_questions(facts) -> [dict(id, text, options)]`; `facts` = `parse_kv` of a file the launcher writes from `guide.txt`, `keys_status` and `$T/status` (`video_shown`, `touch_detected`, `swallow_step`, `seek_step`, `jog_turn_step`, `exit_reason`). Questions, asked only when they apply, at most 6, in this order: `strip` "Did you see the red EXIT bar at the bottom?" [Yes][No] (if video was shown); `picture` "Did the CarPlay picture look right?" [Yes][Squeezed or cut off][Black or frozen] (if video was shown); `touch` "Did CarPlay react where you tapped?" [Yes][Wrong place][No reaction] (if a touch step was detected); `swallow` "When you pushed JOG, did the car's own screen change?" [No][Yes] (if `jog_push` was detected); `seek` "Did SEEK NEXT change the song?" [Yes][No][No music playing] (if `seek` was detected); `volume` "When you turned JOG, did the volume bar show?" [Yes][No][Did not turn it] (if the `jog_turn` step ran - the jog-leak probe, 2026-11-27; when this pushes the list over 6 the `seek` confirmation is dropped, the press itself is already measured in `guide.txt`); `exit` "After leaving, was the normal car screen back at once?" [Yes][After a few seconds][Black or stuck] (always). GTK part `main()`: a full-screen popup at +0+0, one question at a time, the text 40 px, **one big button per option (≥ 300×130 px)**, the countdown, a pointer grab as `x15_view.py`; a tap answers and shows `OK` for 1 s; no tap in 12 s → `no-answer`. Writes `id=answer` lines (atomic) to the answers file after every question |

**What the owner experiences** (the whole run, default config, first run; times are the ceilings above):

1. **Intro** (8 s): "G80 CarPlay test. About 6 minutes. I will tell you what to do. Keep your iPhone unlocked."
2. **Step 1 of 7** "Plug in your iPhone and unlock it" (≤45 s, advances as soon as the phone is on the bus).
3. **Steps 2-7 of 7**: BACK, HOME, SEEK NEXT, SEEK PREV, JOG push, BACK again (each ≤18/16 s, `OK <KEY>` as soon as pressed).
4. A short black pre-warm (~12 s, nothing to do; the screen says "Starting CarPlay - wait").
5. **CarPlay on the screen, strip at the bottom**: the strip instructs: tap anywhere; tap top-left; tap bottom-right; push JOG; press SEEK NEXT; turn JOG; use CarPlay freely (20 s); then leave by the run's exit method (BACK / tap EXIT / wait).
6. The car's own screen returns. **Questions** (≤6, 12 s each, big buttons).
7. "Finished. Remove the card and keep it. Nothing to write down." (25 s). The card is the whole result.

If the strip turns red ("USB link … DOWN") the card says "Leaving by itself" and leaves; nothing is asked of the owner.

---

## 6. Tests

### 6.1 – 6.3 Host unit/integration (`tools/excursion15/test_x15.py`, Python 3, no hardware)

`python3 tools/excursion15/test_x15.py [x8-report-dir]` prints `test_x15 PASS` as its last line (what `make_sd.sh` greps). Build the native library for the host as `test_x14.py` does (`build_lib`). Sections:

1. **common** (§5.1 "Tests").
2. **keys** (§5.2 "Must hold"): use `os.pipe()` as fake devices and a temp `tmpdir`; write packed `EVFMT` events into the pipe; `send` captures lines; no real evdev needed (`pressed()`/`grab()` return unsupported, and a subclass with a scripted `pressed()` covers the key-up discipline). Also `find_device` over a temp tree with fake `sys` ids and links.
3. **live** (§5.3 "Must hold"): reuse `test_x14.py`'s helpers (`make_simdir`, `FifoReader`, event-channel decryption on the phone side); a fake `X15_NET_ROOT` tree whose `ncm0/carrier` the test flips; `SimPhone15`.
4. **view logic** (§5.4 "Must hold"): `PointerRouter`, `DecoderManager` with fake `spawn`/clock, `gst_cmd`, `split_annexb_units`, `Prewarm` into a pipe, `Layout`.
5. **shared-file hooks** (§5.5): `stop_requested`; x6/x8 `STOP_REQUESTED` ends `iap2_session`/`_net_phase` early (the existing selftests' mock phone with the hook set to return True after N s).
6. **make_sd** (`--simulate` into a temp dir): the folder has every expected file, `bash -n AppUpgrade` passes, `prewarm.h264` passes §5.7's checks, `config.txt` parses with the launcher's whitelist rules (extract the loop into a testable `tools/excursion15/config_check.sh` or test the defaults table).
7. **lint** (§5.8).
8. **guide** (§5.9): `Guide` with a fake clock: a detected step shows `OK` for 1.5 s then advances; a missed step shows the skip text for 2 s then advances; omitted steps are not counted in N; the full unattended script reaches `done` in exactly the sum of its step times (+ confirmations) and `Live15` then exits with `guide-end` (feed no events); each `detect` predicate accepts/rejects the right events (e.g. a touch at the centre does not satisfy `touch_top_left`); every text in `TEXTS` is ≤ 8 words and ≤ 60 characters; `TIME_SCALE=0.2` scales all times; **`Live15` feeding**: touch lines on UDP 47014 and `E`/`R` lines on 47015 advance the guide and `guide_*` appear in the `status` file. **Preflight**: with pipes as fake devices, a scripted key sequence produces the right `keymap.txt` and `ok`; no input → `safe`; a confirm code that differs → `safe`; a code reused for the next prompt is ignored; the message file has the step counter and a countdown that falls each second (fake clock). **OSD**: `parse_message` tones. **Questionnaire**: `build_questions` for several `facts` sets (nothing detected → only `strip`/`picture`/`exit` if video was shown, else only `exit`; at most 6; total ≤ 75 s at 12 s each); the answers file is written atomically with `no-answer` for unanswered questions.

Existing suites that must still pass: `python3 tools/excursion14/test_x14.py`, `python3 tools/decodecard/test_cpchacha.py`, `python3 tools/excursion8/x8_receiver.py selftest`, `python3 tools/excursion6/x6_carplay.py selftest` (and the `python2.7` runs of both selftests if they ran before).

### 6.4 Emulator end-to-end (`tools/excursion15/emulator_e2e.sh`, instance from `G80_INSTANCE`, default 6, never 3)

Follow `tools/gpscard/emulator_e2e.sh` (read-only template). Boot an overlay, `micom-rule`, `micom`, `gl-install` as the excursion 14 run did (docs/13 §19.3), build the card with `make_sd.sh --simulate`, run it as `/tmp/AppUpgrade -SD` with `G80X15_HOLD=60` (add that env override to the launcher). The guest has no `micom_buttons` device: write **`tools/excursion15/fake_micom.py`** (guest side, Python 2.6, modelled on `emulator/shim/g80-jogd`'s `uinput()`/`emit()`): creates a uinput device `016e:0002` "LGE IVI MICOM Buttons (emulated)" with `EV_KEY` bits 1–255 (one event per `write`, the 2.6.37 uinput quirk noted in g80-jogd), reads commands `down <code>`, `up <code>`, `tap <code>` from the FIFO `/tmp/g80fake/keys.fifo` (outside `$T`, which the launcher wipes). Scenarios (each asserts and prints PASS/FAIL):

| # | Scenario | Pass when |
|---|---|---|
| E1 | run to the end, no input | `SUMMARY.txt` exit = `timeout`; no `x15_*.py`, `gst-launch-0.10` or `roleswitch.py` left; `DONE` exists |
| E2 | `tap 36` (CCP Back) at t≈20 s | exit = `key:ccp_back`; the viewer window is gone ≤3 s after the injection (`xraise.py list`); keys process gone; `keys.txt` has the press with `class=exit`; the receiver's RESULT lines are present |
| E3 | tap the EXIT button through the web panel's touch path (`emulator/carpanel.py`; find the endpoint) at (100, 700) | exit = `button`; no `D/M/U` line reached `touch.txt` |
| E4 | flip the faked `ncm0/carrier` to 0 at t≈15 s (set `X15_LINK_IFACE=ncm0`, `X15_NET_ROOT=/tmp/g80x15/fakenet`; the harness writes the file) | `link=down` shows in `status` within 2 s, `forensics_1_*` exists, exit = `link-lost` after `LINK_GRACE` (set 4 for the test); a second run flips it back to 1 after 2 s and **does not** exit |
| E5 (stretch, 30 min cap) | takeover swallows keys: `tap 38` (Menu) with `KEYS_GRAB=0` → a UISM key line appears in `/log_data/log/log.log`; with the grab on and an unknown-to-the-map key classified `swallow`/`exit` → no UISM line | report what marker you used; skip and say so if no stable marker is found |
| E6 | **unattended guided run** (`G80X15_HOLD` large enough, `TIME_SCALE=0.2`, no input at all, `PREFLIGHT=1`) | the preflight ends `safe` (no key), SAFE MODE is noted; the session runs the guide; every step is `timeout` in `guide.txt`; exit = `guide-end`; `answers.txt` has `no-answer` for every question; SUMMARY has the **Guide** and **Answers** sections; no leftover processes; total time within the R7 budgets × 0.2 + overhead |
| E7 | **guided preflight with injected keys** (`fake_micom.py`, `TIME_SCALE=0.3`): `tap` the codes 36, 37, 16, 17, 82 on the prompts, then 36 again | `keymap_learned.txt` has those codes, `preflight_result=ok`, no SAFE MODE, and the session starts with `strict 1` |

E1–E4 are required. A scenario that cannot be run is reported as **not run**, never as passed.

---

## 7. Docs and registers to update (same change)

- `SHIMS.md`: a row for `fake_micom.py` (emulator-only `016e:0002` uinput device; the car's kernel `micom` driver creates the real one; the **codes are the inferred ones**, so the emulator cannot validate them), a row for `SIMULATE` mode of excursion 15 (simulated phone, `X15_NET_ROOT` fake carrier), and for the `STOP_REQUESTED`/`request_hook`/`--stop-file` hooks only if they change emulator behaviour (they do not: say so in the report). Use the file's existing row format and numbering; re-read it first.
- `human_excursion.md`: a **three-line** Excursion 15 entry only: where the card is (`build/images/excursion15_sd`), "insert the card, Settings → System Info → Update, do what the screen says, bring the card back", and the one fact that it needs the iPhone in the console port. **Do not write a checklist there**: the owner does not read that file; the card's screen is the checklist (§5.9).
- `TODO.md`: tick/replace the "CarPlay card v2" item with the as-built state and the remaining car questions; do not delete the parked audio items.
- `docs/13_carplay_investigation_log.md`: add **§20 "Excursion 15 card (as built)"** at the end: the file list, the effective defaults, the test results (what ran, what did not), and the open car questions. Do not edit §19.5.
- `docs/30_carplay_touch_input.md`: one line pointing to this spec and to the strip/mapping decisions (§5.4).
- This file: after the build, set the status line at the top to "built, tests: …" and list any place where the code deviates from the spec and why.

---

## 8. Definition of done and the report back

Done = all of: (1) every file in §5 exists and follows its contract; (2) `python3 tools/excursion15/test_x15.py` prints `test_x15 PASS`, and the existing suites of §6 pass; (3) `py26_lint.py` is green and `python2.7 -m py_compile` passes for every on-car file; (4) `tools/excursion15/make_sd.sh build/images/excursion15_sd` builds a **car** card (no `SIMULATE`), and a `--simulate` card builds into a temp folder; (5) E1–E4 ran in the emulator (or are reported "not run" with the reason); (6) the §7 docs are updated; (7) E6 and E7 passed in the emulator (the guided script, preflight and questionnaire run, and an unattended run ends by itself).

**Your final message must contain**, in this order: a one-paragraph summary; a table of every file created/modified; the exact commands you ran for the tests and their last output lines; the emulator scenarios with PASS / FAIL / NOT RUN each; every deviation from this spec and why; anything you were unsure of or that you think the spec got wrong (with evidence); the paths of the cards you built. Do not claim a car behaviour you did not observe: the only car facts are the ones tagged `[V]`/`[C]` above.

---

## 9. What the owner has to do (and what comes back)

**Nothing to read, nothing to write.** Build `build/images/excursion15_sd` (no `SIMULATE`), write it to the SD card the usual way (verify with `diff -rq`, `sync`, eject from outside the volume, confirm "ejected", AGENTS.md), keep the pairing `state/`. At the car (parked, engine on, iPhone with its cable): insert the card, Settings → System Info → Update, then **do what the screen says** (§5.9 lists exactly what it will say and how long it waits). Bring the card back; its `g80probe/x15_<stamp>/` folder is the whole result, answers to the on-screen questions included.

**What the logs will answer** (for the next session): does the link still fall under MIX with the decoder pre-warmed (`health.csv` carrier column, `forensics_*`, `dmesg_new.txt`); the real `EV_KEY` codes (`keys.txt`, `keymap_learned.txt`); whether `EVIOCGRAB` worked on both devices (`keys_status`); whether the strip is visible over the overlay and the picture is right (`answers.txt`: `strip`, `picture`, `touch`); whether the grab really hides keys from the car (`answers.txt`: `swallow`); whether SEEK reaches the phone (`seek`); whether each exit method works and how the car's screen comes back (`exit`, `exit_reasons.txt`); whether a system stall coincides with a link event (`stalls.txt`).

---

## 10. Risks and open questions

| Risk | Why it is acceptable / how it is bounded |
|---|---|
| The key codes are guesses | unknown keys exit (non-strict) until measured; the preflight measures them; the report lists every code seen |
| `EVIOCGRAB` could starve the HMI of keys | only while the card runs; released by the kernel when the process ends; key-up discipline avoids stuck keys; if the grab is refused the card runs listen-only; exits never depend on the grab |
| MIX may not scale into 1280×672 | the strip is outside the video area either way; `VIDEO_MAP=crop` flips the touch mapping; the owner checks (§9 step 2); worst case the bottom 48 px of CarPlay are cut |
| The pre-warm black clip's SPS differs from the phone's | the clip is cut from a real session of the same phone; a mismatch costs a decoder re-init (the watchdog restarts the rung, `K` resyncs); the log shows it |
| The link drops again under MIX | G3 detects it in ≤`LINK_GRACE`+1 s, shows it, leaves cleanly, records `dmesg`, and stores `decoder_pref=sw` so the next run uses the software decoder |
| The early-exit path is new in `roleswitch.py` | the code after the hold loop is the proven path; the guardian (`hold+60`) and the launcher's `hold+90` safety net remain; E2–E4 exercise it |
| `swipe` jog could conflict with real touches | off by default; ignored while a finger is down |
| Unknown: why the link fell | not solved by this card; the card is built to find out (§9 "What the logs will answer") |
| The owner is not looking at the screen, or presses the wrong key | every step times out and the run continues (R4, R5); a wrong key during the key-learning steps is ignored if its code was already used, and the confirm step catches a bad learn (safe mode); the exit still works by the unknown-keys-exit rule |

---

## 11. As built: where the code deviates from this spec, and why (2026-11-26)

**Addendum, owner request (2026-11-26): Durak jog-spin fallback.** Not in the original spec. (1) `x15_keys.find_device` has a third tier copied from `games/durak/durak.py` `DialReader._candidates`: when neither the udev link nor the `016e` sysfs ids find a device, every `/dev/input/event*` is asked for its evdev name (`EVIOCGNAME`) and matched by keyword (`rotary`, `encoder`, `dial`, `jog` for the encoders; `touchscreen`; `button`, `hard key`, `keys` for the buttons, never a rotary or touch device). (2) `JogExit` + `Watcher(jog_exit=…)` + launcher `X15_JOG_EXIT_ON` (config table §4): the exit no longer depends on the guessed key codes when the key learning failed. Tests: `test_x15.py` section `jogfb`. Not exercised in the emulator (the base image has no `g80-jogd`, so no encoders device); the car is the first real run.

Files: `tools/excursion15/` (`x15_common.py`, `x15_keys.py`, `x15_live.py`, `x15_view.py`, `x15_guide.py`, `x15_osd.py`, `x15_preflight.py`, `x15_ask.py`, `py26_lint.py`, `test_x15.py`, `AppUpgrade`, `make_sd.sh`, `config.txt`, `config_check.sh`, `make_prewarm.py`, `fake_micom.py`, `e2e_guest.py`, `emulator_e2e.sh`) plus the three §5.5 hooks.

| Where | Deviation | Why |
|---|---|---|
| §5.2 / §5.6 report files | the key-event log is **`key_events.txt`**, not `keys.txt` | `keys.txt` in the same report folder is the receiver's session-key log (x8, read by `x8_offline.py` and `make_sd.sh`); the first emulator run showed the two writers in one file |
| §5.1 `request_exit` | private file `exit_request.<pid>.<n>` | several threads of one process (health, exit watch) may race; `<pid>` alone would collide |
| §5.2 `load_keymap` | a learned code takes its learned class and is removed from the other default sets; a learned `media` line on a default exit code is ignored | with "media first" classification a wrong learn could otherwise turn an exit key into media (defeat the exit) |
| §5.2 `Watcher.run` | returns `'error'` (after `release()`) when dispatch crashes; extra test-only kwargs `devices`, `keys_path`, `sleep`; key-up discipline falls back to the keys seen in events when `EVIOCGKEY` is unsupported | the spec's return set had no value for the crash case; pipes have no key bitmap |
| §5.2 `wait` | also returns `result=touch` from the touch device | left from the first spec's "touch to skip"; unused by the Python preflight |
| §5.3 `status` `last_touch` | `>px,py` (phone coordinates only) | the receiver never sees window coordinates; the viewer draws its own `x,y>px,py` on the strip and logs it in `view.txt` |
| §5.3 `on_request` | `phone-teardown` only for a **session** TEARDOWN (no `streams` key) | a streams-only TEARDOWN precedes a re-SETUP (excursion 14 saw re-SETUPs); exiting on it would end healthy sessions |
| §5.3 `stop()` | a receiver that ends on its own writes `timeout` (or `link-lost` if the link is down at that moment) to `exit_request` | the spec named `timeout` but no writer for it |
| §5.3 `Live15.__init__` | extra kwargs `fifo`, `status`, `touch_port`, `keys_port` | host tests need port 0 and private paths |
| §5.3 guide | `E media` events take next/prev from the `K` line the watcher sends just before; `key_exit` also matches the exit request `key:*` | the `E` line carries only the class; the exit request may reach the receiver before the `E` line |
| §5.9 `Guide` | information steps (`none`) end without the 2 s "No response" display; phase edges are exact (the next phase starts at the boundary when a tick is ≤0.3 s late) | an info step has nothing to miss; exact edges make "unattended = sum of times" hold regardless of the 250 ms tick |
| §3.5 vs §5.9 | pre-session order is intro → **phone (step 1 of 7)** → keys (steps 2–7) → pre-warm, as §5.9 "What the owner experiences" | §3.5 lists the preflight before the phone; the two sections disagree; §5.9 counts the phone as step 1 |
| §5.6 prewarm | wait for `prewarm=done` up to `PREWARM_SECS + 40` s; the status file says `state=Starting CarPlay - wait` (rule 7 prints it) during the pre-warm; a phone lost during pre-warm writes the exit request `phone-lost-in-prewarm` (not in §3.3's set) so the session is skipped | GTK + decoder start took ~20 s in the emulator; a separate reason keeps the summary honest |
| §5.6 snapshot | the micom module parameters are read in the background with a 4 s deadline | in the emulator `cat /sys/module/micom/parameters/car_type` blocks in D state forever |
| §5.6 receiver not ready (no chip certificate) | no role switch at all (exit `receiver-died`) | excursion 14 ran the role switch alone; without a receiver that only takes the phone off the bus |
| §5.6 safe mode | `strict 0` even when BACK was learned (keymap `strict 1` only for `result=ok`) | §5.6 says safe mode keeps `strict` 0 |
| §5.7 pre-warm clip | the clip keeps the **33** black pictures that start the v2 capture (YAVG 0, 2289 bytes), not five | measured with ffmpeg signalstats; frame 33 is the first non-black one |
| §5.4 `split_annexb_units` | a slice with `first_mb_in_slice == 0` starts a new picture | correct for multi-slice pictures; the v2 capture gives 431 units = 431 frames |
| §5.4 `Prewarm` | writes through its own `O_WRONLY` descriptor of the FIFO | the decoder restart's drain sets `O_NONBLOCK` on the shared `O_RDWR` description |
| §4 / §6.4 | every key can be overridden by `G80X15_<NAME>` (validated like `config.txt`); `make_sd.sh` skips the host tests when `X15_IN_TEST=1` | the e2e needs per-scenario settings on one card; `test_x15.py` builds a card inside its own run (recursion) |
| extra files | `make_prewarm.py` (host clip builder/checker), `config_check.sh` (runs the launcher's own `load_config` block), `e2e_guest.py` (guest-side preflight responder and window timer) | spec allowed/implied helpers; none goes into the card except as noted in `make_sd.sh` |

**Addendum 2 (2026-11-26, after the first car run, docs/13 §20.4-20.5): native data plane, 30 frames/s, visible strip, jog measurement.**

| Where | Change | Why |
|---|---|---|
| new `cpstream.c` | Native screen-stream data plane. When the phone connects, the receiver hands the accepted TCP socket to `cpstream`. From then on every byte of video stays in C: header + body → ChaCha20-Poly1305 (AAD = header) → AVCC to Annex-B (in place) → bounded queue → writer thread → the viewer's FIFO. If the queue passes `NATIVE_QUEUE` frames (default 4 ≈ 130 ms at 30 frames/s), queued P-frames are dropped, SPS/PPS is kept and `KF` asks the receiver for `forceKeyFrame`. The request repeats once a second until an IDR arrives. stdout lines `VIDEO`/`KF`/`BAD`/`EOF`; stats file `$T/cpstream_<label>.txt`; first 3 MB saved to `streams/` | Car run: Python queue reached 21 frames (~0.4 s lag), CPU saturated. Every per-frame step is now out of Python. The picture can skip, but it can no longer lag further and further behind |
| `x8_receiver.py` hook | `stream_takeover(conn, scid, label)`, default `None`; called before `settimeout`; on an exception it falls back to the Python loop. `MAX_FPS` module value (default 60) goes into `/info` | default-off hook rule (§5.5) |
| `x15_live.py` | `CPSTREAM` (path or `-`) arms the takeover; counters (`frames_total`, `frame_bytes`, `last_frame_t`, `op5_total`, `queue`) come from cpstream's stats at 4 Hz; `stop()` SIGTERMs cpstream (2 s, then SIGKILL) before the sockets close; note `x15_native`. `X8.MAX_FPS = MAX_FPS` (default **30**) | the phone sent up to ~60 frames/s; the MIX decoder's live rate was measured at 30 (docs/13 §18.6 T8) |
| `AppUpgrade` / `make_sd.sh` | `cpstream.o` built on the Mac (clang i686, firmware sysroot, `-Werror`), linked on the head unit (`gcc -o cpstream cpstream.o cpchacha.o -lpthread`), checked with `--version`; any failure → `X15_CPSTREAM=-` (Python path) | the factory gcc links but cannot compile (docs/13 §18.3) |
| `x8_receiver.py` `AEAD` + `x15_live.py` | the framed event/control channels (`Channel.seal`/`feed`) use libcpchacha when `Live15` has it (`X8.AEAD`, default `None` = pure Python); note `x15_channel_crypto` | every touch report goes through the event channel; pure Python ChaCha20-Poly1305 runs at 20 KiB/s on the head unit (docs/13 §18.6 T7), about 12 ms of CPU per ~250-byte report, under the channel lock. Native output is byte-identical (`test_x15` `native`) |
| cpstream key-frame probe | the 4-frame cap is armed only after the phone has answered one `forceKeyFrame`: 45 frames into the stream cpstream asks once (`KF probe`) while dropping nothing; an IDR within 2.5 s → `PROBE answered in N ms`, cap armed; none → `PROBE ignored`, the cap stays 300 units (the old Python path's). Stats `kf_probe`, `kf_probe_ms`; in the `x15_native` note. `--kf-probe 0` arms at once (tests) | no car run has shown that the iPhone answers `forceKeyFrame` (excursions 14/15 never needed one). Dropping to an IDR that never comes would freeze the picture for the rest of the session: worse than lag. The next car run measures it |
| trap: glibc 2.15 | the head unit's libc is **glibc 2.15**: `clock_gettime` lives in `librt`, not libc. The first emulator run linked nothing and silently fell back to Python (`native data plane: -`). cpstream now uses `gettimeofday`; `test_cpstream.py` checks every undefined symbol of `cpstream.o` against the firmware's `libc.so.6`/`libpthread.so.0`, and the emulator E2E (E2) fails unless `x8_x15_data_plane=native` and cpstream decrypted frames | a fallback must never hide a broken native build |
| config | `NATIVE` 1, `NATIVE_QUEUE` 4 (1-30), `MAX_FPS` 30 (15-60), `STRIP_ARGB` 0 | each change can be turned off from `config.txt` |
| `x15_view.py` strip | `STRIP_ARGB` (default **0**): optional ARGB visual + opaque paint for the strip | experiment only. The 24-bit strip was readable over MIX on the car (owner, 2026-11-27), so **H4 holds** (the sink stays in its 1280×672 window) |
| `PointerRouter` | strip presses are sent as `S x y` lines, which the receiver logs in `touch.txt` (`-> strip (not sent)`) and never forwards | the owner's 40 bottom-right presses (on the strip's countdown box, not the picture) left no trace |
| guide texts | "Tap the picture's TOP-LEFT/BOTTOM-RIGHT corner"; "Press the JOG knob straight in" (was "Push … down", read as a tilt: code 80); "Turn the JOG knob to the right" (confirms the sign: positive = clockwise, known from Durak); new cap `tilts` (buttons grab ok + strict): four 14 s steps "Tilt the JOG knob UP/DOWN/LEFT/RIGHT" (`key_swallow`; the code is in `key_events.txt`). Session budget with every step: 199 s (R7 ≤ 210 s) | owner: "didn't get to interact with the joystick much"; the tilt codes are needed before a knob HID can be designed |
| tests | `test_cpstream.py` (file mode byte-identical to the Python reference on the v2 and the car x15 captures; live fast decoder; stalled decoder: queue capped, KF, restart at SPS/PPS+IDR, phone never waits; SIGTERM; i686 object); `test_x15.py` section `native` (Live15 + SimPhone15 through cpstream: FIFO bytes == reference, maxFPS 30 in `/info`, stats-fed counters, strip `S` line logged, clean stop) | |

**Addendum 3 (2026-11-27, owner request): start screen with a trial mode and a normal-use (MVP) mode.**

| Where | Change |
|---|---|
| `AppUpgrade` §2 | `MODE=ask` (default) shows **one start screen first**: "Test the card or use CarPlay?" with two big buttons, **[Run the test]** and **[Use CarPlay]** (`x15_ask.py mode`, 16 s = 4 s reading + 12 s touch). No tap → `MODE_DEFAULT` (default `normal`). `MODE=trial` / `MODE=normal` skip the screen. The choice goes to `run.log` (`mode: … (answer …)`), `mode.txt` and the `SUMMARY.txt` header |
| trial | Unchanged: intro, phone, key learning, guided steps, questions. A confirmed key learning (`result=ok`) is also saved to the card's `state/keymap_ok.txt` + `learned_ok.txt` for later normal use |
| normal (MVP) | Title "Apple CarPlay", then the phone step ("Step 1 of 1"), pre-warm, session. **No key learning, no guided steps, no questions.** `HOLD = NORMAL_HOLD` (default 0 = unlimited, see below). Exit test fixed to BACK (no rotation). Keys: `state/keymap_ok.txt` from the last confirmed trial, otherwise the shipped `keymap_car.txt` (car-measured 2026-11-26: exit 36/37, media 16/17, swallow 82, `strict 1`; copied to `keymap_used.txt`). The strip keeps EXIT and "BACK = exit"; link loss, a silent phone and the timeout still end the session; the finish screen is the same |
| unlimited use (owner, 2026-11-27) | `NORMAL_HOLD` default **0 = no limit**: internally a 24 h hold (so every deadline and `roleswitch.py`'s guardian at hold + 60 s still work), `X15_END_AT=0` (no countdown on the strip). The session ends on BACK/HOME (or another exit key), EXIT, a lost link, a silent phone, unplugging or the ignition |
| logging window (owner: "still provide 10 minutes of logging data max") | `LOG_SECS` (default **600**, 0 = all): the launcher exports `X15_LOG_UNTIL` = session start + `LOG_SECS`. After it, nothing more is written to the card's report logs: `x8_receiver.txt`, `keys_log.txt`, `view.txt` (shared logger `iap2auth.log`, one note "logging window over"), `rtsp/`/event message files and `add_list` lists (`x8_receiver.py` `save`/`add_list`), `touch.txt`, `input.txt`, `key_events.txt`, `stalls.txt`, `health.txt`, `health.csv` (`x15_common.append_log`). Always written: `RESULT` lines, everything from the exit on (`A.LOG_FORCE`, set by `begin_exit`/`stop` and the keys watcher), RAM control files (`$T/status`, `exit_request`, `exit_reasons.txt`). The decoder's `identity` is now `silent=true`: its per-frame line went into `gst_*.txt` on the card (~2.7 KB/s) and nothing read it |
| texts | `mode_q`, `mode_test`, `mode_use`, `use_title` in `x15_guide.TEXTS` (length rules tested) |
| tests | `test_x15.py` section `mode` (question from TEXTS, answer → mode, default, 16 s, car keymap parses as strict with 36/37/16/17/82, launcher wiring); config defaults `MODE ask`, `MODE_DEFAULT normal`, `NORMAL_HOLD 600`. Emulator: existing scenarios pin `MODE=trial`; **E8** taps [Use CarPlay] at the centre `x15_ask.py` logs (`button <i> <value> x y w h` in `mode_stdout.txt`) → normal use, video, no key learning, BACK leaves, no `guide.txt`/`answers.txt`; **E9** leaves the start screen untouched → `normal`, ends by itself |

Still **not** done, on purpose: a knob HID declaration (§1 non-goals, docs/30 §6.4: a from-scratch knob descriptor broke both session types in carplayd). That needs its own isolated card.

Repository note: `.gitignore`'s `excursion[0-9]*/` also matches `tools/excursion15/` (and `tools/excursion14/`, which is untracked today); committing needs `git add -f`.

**Addendum 4 (2026-11-27 evening, after the first full car day — 16 runs): the scid sign fix, no software fallback, one run at a time.** Full analysis and proof: docs/13 §20.6, findings.md F18.

| Where | Change | Why |
|---|---|---|
| `x8_receiver.py` `stream_keys` | the scid is masked to unsigned 64-bit (`scid & 0xFFFFFFFFFFFFFFFF`) before the `'DataStream-Salt%d'` string; `keys.txt` logs both the parsed and the salt value | the phone writes the random u64 `streamConnectionID` as an 8-byte two's-complement int, so scids ≥ 2^63 (~50% of sessions) parsed **negative** and the minus sign in the salt derived a wrong key: 0 frames, `cpstream: BAD 1` from the first packet, and the phone later dropping the whole USB link. Proven offline: the failing runs' saved streams decrypt 79/79 with the unsigned salt. Our own `bplist.dumps()` writes big ints as 16-byte (parsed back unsigned), so only the real iPhone met the 8-byte form |
| `test_x15.py` section `sckeys` | decrypts the two real car records (negative scid from 14:58, positive from 14:54, embedded as base64) and asserts the pre-fix signed salt no longer decrypts | regression guard with measured bytes, not a synthetic vector |
| decoder ladder | `DECODER=auto` = `mix`, and **on the car** the viewer never falls back (`decoder_rungs(first, emulated)` → single rung); a MIX that cannot run ends the run with exit `no-decoder` (strip + BACK still work). The emulator guest (marker `/etc/g80emu-shim`, SHIMS.md R6) keeps the full mix→xv→x ladder — it has no MSVDX (R1) and every e2e scenario lands on `x`. `xv`/`x` remain explicit debug values | the 14:58 link-lost (a scid failure, not a decoder failure) auto-wrote `state/decoder_pref=sw`, and every later run used the software decoder: `ffdec_h264` 1280×720 saturates the 2-thread Atom (load1 → 5.3, one FIFO write 522 ms, queue resyncs, ~0.1–13 fps — the "starved picture"), and the xv sink window is created 1280×720, covering the exit strip while the popup re-raises every 250 ms (the "flashing") |
| `decoder_pref` | the link-lost → `sw` auto-downgrade is **removed**; the state file is ignored (logged if present) and `make_sd.sh` clears it. The manual override is `DECODER=xv` in `config.txt` | an unrelated link loss must not change the decoder; one visible knob, no hidden state |
| `AppUpgrade` start | **one run at a time**: `/tmp/g80x15.pid`; a live previous run is waited for (≤40 s, screen "One moment. Waiting for the last run to close."), then the card says "CarPlay is still running. Press BACK to end it. Then Update again." and exits. `$T` is wiped only after the previous run is gone | four of the day's 16 runs overlapped a previous run: two during a live session (CPU melted, the viewer even moved the next run's ask window to +0+0 as a "sink window"), one during the 25 s finish screen whose `rm -rf $T` landed **mid-copy** of the new run (a half-copied toolset ran a garbage session), one during that garbage run's finish |
| `AppUpgrade` copy | the `cp … 2>/dev/null` is gone: errors go to `$OUT/cp_err.txt`, and the copy is verified (the eleven files the run needs); anything missing → screen "Card error. Files did not copy. Tap Update again." + `df /tmp` in `run.log`, and the run ends | the 17:28 garbage session must be impossible: a broken toolset may never run "normally" |
| exits | every exit path (finish, no iPhone, card error, no source) removes the pidfile; `finish_card` removes it as its **last** act, after the 25 s screen | the next run may start the moment the previous one is really done |

Validated 2026-11-27: `test_x15.py` (all sections, incl. `sckeys` and the new `decoder_rungs` checks), `py26_lint.py`, and `emulator_e2e.sh` on instance 6 green (67 PASS / 0 FAIL, E1–E4 + E6–E10) — the emulator guest keeps the mix→xv→x ladder (E2 shows video, cpstream 431 frames / 0 bad), so the car-only no-fallback rule is proven not to break the e2e.

**Addendum 5 (2026-11-27, second build): the jog-leak probe.** The owner's remaining suspicion from the first car day: the jog dial leaks through to the car while CarPlay runs. Bounded so far: every real session held both grabs, so a leak inside a session would have to be the *volume* path — the jog's volume may be MICOM-side, below Linux input entirely (docs/13 §20.6). The second card measures it, in one guided step, without new screens:

| Measurement | How | Where |
|---|---|---|
| did the encoder reach Linux? | the `jog_turn` guide step ("Turn the JOG knob to the right", 14 s, `rotation` detect) — with `JOG_LEAK=1` it runs even with no encoders device, so a `timeout` after the owner turned the knob is itself the answer: MICOM-side | `guide.txt`, `key_events.txt` |
| did an X window appear (volume bar)? | the viewer takes whole-screen `xwd -root` grabs while the step runs (≤10, every 1.5 s, `StepShots`) and one 2 s after (the bar fades) | `jog_turn_NN.xwd.gz`, `jog_turn_after.xwd.gz` |
| what did the HMI log? | the receiver remembers the HMI log offset when the step begins and carves the window out at session end (≤400 KB) | `hmi_jog_turn.txt` |
| what did the owner see? | one question, 12 s, three buttons | `answers.txt` `volume` |

Never in jog-exit mode (safe mode: spinning exits the session). The question list stays ≤ 6 (AGENTS.md): the `seek` confirmation is dropped when the `volume` question makes it overflow — the seek press itself is measured; the song change is the least critical answer.

Validated in the emulator (e2e scenario E11, 13 checks: the step times out with no encoder device, the grabs and the fade grab land, the HMI window is carved, the question asked, the SUMMARY section written). E11 caught two integration bugs the host tests could not see: `guide_step` in the status is `n/N`, not the step id (the viewer now keys on the new `guide_id`), and the viewer must be started with `X15_SHOT_STEPS` already exported — the prewarm phase starts it (§5.6), so the export sits before the first `start_viewer`, and the viewer's start log names its armed shot steps.
