# 43. CarPlay turn arrows on the HUD / cluster — relay design and facts (2026-12-06)

Goal: while CarPlay guides (Apple Maps, Google Maps; Waze since an update of December 2026, not up to 5.24, §8), the head-up display and the cluster show the
turn arrow and the distance, as they do for the built-in maps. Builds on `docs/39` (the HU→HUD path) and
`docs/41` (the cluster path, emulator `can0`). Status per part in §6.

## 1. The path

```
iPhone ──iAP2 (USB gadget tty)── x6_carplay.iap2_session ── ROUTE_GUIDANCE hook
   0x5200 StartRouteGuidanceUpdates  (we send, after IdentificationAccepted)
   0x5201 RouteGuidanceUpdate        (phone: state, distance to next maneuver, current maneuver index)
   0x5202 RouteGuidanceManeuverInformation (phone: per maneuver index: type, road, distance)
        │
        ▼  apps/carplay/cp_hud.py, inside the receiver process (x15_live.py, root)
   RouteModel → Guidance (one maneuver: arrow kind + displayed distance)
        → HudEncoder (hud_profile.txt) → CAN 0x115 (HU_CLU_PE_02), DLC 8, sent on change
        → CanSocket: PF_CAN raw socket on can0 via ctypes (Python 2.6 has no AF_CAN)
        → micomspi → MICOM → MM-CAN → cluster (B2955) / HUD (B2956)
```

Same route as AppNavi's own guidance (doc 39 §1): no iBox, no MOST, no change to any OEM file.

## 2. iAP2 side (facts and sources)

* Identification already declares it (car-accepted, every excursion 15 log: `identification=ACCEPTED
  (full)`): messages sent `0x5200`, `0x5203`; received `0x5201`, `0x5202`; parameter 30
  RouteGuidanceDisplayComponent `{0: id 42, 1: "RouteGuidance"}` (`tools/excursion6/x6_carplay.py`
  `identification()`). Until 2026-12-06 nothing ever sent `0x5200`, so no phone ever sent guidance
  (car logs: `phone_messages=0xaa00,0xaa02,0xaa05,0x1d00,0x1d02,0x4e0e,0x4e0a,0x4e0b`).
* `0x5200` body: `00 06 00 00 00 2a | 00 04 00 01 | 00 04 00 02` = uint16 component id 42 (param 0),
  presence-only params 1 (SourceName) and 2 (SourceSupportsRouteGuidance). Byte-identical in two
  independent implementations: lvalen91/carplayd `crates/metadata/src/subscribe.rs` and youcci/playport
  `iap2/message/Iap2Messages.kt`.
* `0x5201` / `0x5202` parameter ids: carplayd `crates/iap2-core/src/spec.rs` (said to be generated from
  Apple's CarPlay simulator spec; not independently checked). Used: 0x5201 — 1 state, 2 maneuver state,
  3 current road, 10 distance to next maneuver (uint32 m), 11 its display string, 12 its display units,
  13 current maneuver index list (uint16[]); 0x5202 — 1 index, 3 maneuver type, 4 road after, 5 distance
  between maneuvers, 8 driving side, 9 junction type, 11 exit angle.
* **Not confirmed**: the enum numbers. `cp_hud.py` uses Apple's `CPManeuverType` order (0 no turn,
  1 left, 2 right, 3 straight, 4 U-turn, … 28-46 roundabout exits 1-19, 47 sharp left … 53 change highway
  right), route state 0 none / 1 set / 2 arrived / 3 loading / 4 locating / 5 rerouting / 6 proceed to
  route, units 0 km / 1 mi / 2 m / 3 yd / 4 ft. No open-source implementation lists them. The relay
  logs every raw maneuver type with its name, so the first real session settles it.
* Hook contract (`x6_carplay.ROUTE_GUIDANCE`): default `None` = the cards' behaviour unchanged.
  Set: `0x5200` goes out right after `0x1D02` (full identification only), each `0x5201`/`0x5202` is
  handed over as `(msgid, [(param, [bytes])])`, and `('end', [])` when the session loop ends. Hook
  exceptions are logged and swallowed. Self-test: `x6_carplay.py selftest` (mock phone answers
  `0x5200` with a maneuver and an update).

## 3. What the relay shows

* One maneuver: the first index of the current list (0x5201 param 13) for which a 0x5202 arrived.
  Distance: the phone's metres (0x5201 param 10), rounded **as the car rounds them** (`car_distance`,
  §4.1g), so the HUD shows only values the car itself shows (900 ft, then 0.2 mi; 50 ft steps). The
  phone's display text is used only when it sent no metres. (Until 2026-12-09 the phone's text came
  first.)
* Frame: the kind table of §4.1f/§4.1g (`FRAMES_CAR`, or `FRAMES_ENGINE` with `engine_kinds=1`). Near
  (within `near_m` = 488 m) `0D` + angle with the bar counting down; far `43`/`46` with bar `A`;
  destination `70` (right) / `72` (left); arrived `03…30A0`.
* States: route set / proceed to route → arrow; rerouting → last arrow kept; arrived → `03`;
  no route / loading / locating → HUD cleared (idle frame).
* Sending: only when the frame changes (AppNavi does the same), at most one frame per `min_gap_ms`
  (200; the newest held frame wins); optional `repeat_s`. Session end (`'end'`) or receiver stop →
  idle frame once — but only if we showed something, so AppNavi's own frames are never disturbed by a
  CarPlay session without guidance.
* Never breaks CarPlay: a missing `can0` is logged and retried every 10 s, send errors are counted.
* **The built-in navigation wins (§4.1h):** while AppNavi's own `0x115`/`0x506` say it has a route,
  the relay sends nothing; it resumes 5 s after AppNavi is idle again (car-checked, §4.1i).
* **Shares 0x115 with AppNavi.** AppNavi sends 0x115 only when its own frame changes, and with no route
  its byte 3 is the compass sector, so turning the car makes it send. The relay's socket listens for
  0x115 from other senders (CAN_RAW filter; the CAN core loops every local socket's frames to the
  others, `CAN_RAW_LOOPBACK`, which QCANController leaves on; our own are not echoed back): while an
  arrow is shown, a foreign 0x115 is answered by re-sending ours (subject to `min_gap_ms`); on clear,
  the relay sends **AppNavi's own last frame** if it saw one (so AppNavi's "send on change" cache and
  the HUD agree again), else the profile's `idle_frame`. Every distinct foreign frame is logged once
  (`hud: other sender 115 …`, ≤ 200 per session): a free record of AppNavi's frames whenever CarPlay
  and the built-in maps run together.
* Config: `HUD=1` (shipped **on** since 2026-12-11, after the car's HUD drew the relay's frames, §4.1i),
  `HUD_METRIC`; `engine_kinds`, `near_m`, `far_b3`, `exit_angle_sign`, per-kind overrides
  (`kind.<kind>=b0 b3 far`) and unit bytes in `data/hud_profile.txt`, overridable by
  `Documents/carplay/hud_profile.txt` (old `code.*` / `status_guiding` keys are reported as unknown).

## 4. The HUD frame (CAN side)

### 4.1 Facts from the AppNavi binary (disassembly, `navi_apps/Bin/AppNavi`, stripped, i386)

* One function (`0x81048a0`) builds all of AppNavi's binary cluster frames from its guidance state and
  hands each to the UI thread as message `0x41E` (`id`, 8 bytes): `0x115` from encoder `0x82168b0`,
  `0x1E5` (`0x8215590`), `0x506` (`0x8215950`), `0x123` (`0x8216290`); and one CAN-TP message `0x197`
  (encoder `0x8216720`) as message `0x423`. **Each frame is sent only when its 8 bytes differ from the
  last ones sent** (cached copies compared with `rep cmpsb`). Text `0xF1`/`0xF4` goes out through a
  separate vtable call (`*0xa4`), not these frames.
* Message `0x41E` → `0x809f610`: `SQCanFrame{id, dlc = 8, data}` → signal `Can_data_send` →
  `CQCANController_ApplnTxRx::Send_data_to_can_raw` (QCANController shipped source). **DLC is always 8.**
* `0x115` layout (encoder `0x82168b0`, input = AppNavi's 28-byte guidance record at `this+0x4540`):

  | Byte | Content |
  | :--- | :--- |
  | 0 | status: record byte 0; `8` = no guidance (record reset value, `0x810672d`); with no guidance the encoder may also emit `0xA`, `9` or `3` depending on navigation mode flags |
  | 1-2 | turn code, big-endian (record u16 at +1) |
  | 3 | record byte 3 while guiding; with status 8: compass sector (heading × scale mod 48, `0x8216830`) |
  | 4-5 | distance to the maneuver, big-endian, whole part (from `0x80d7b40`: km / 10 m / mi / tenth-mi steps) |
  | 6 | record byte 6 (nibbles kept) |
  | 7 | high nibble from record byte 7 (`0xF` kept, else `0xA - n`), low nibble = tenth digit when the distance has a decimal |

* ~~The record lives in a 0x53C-byte block AppNavi also saves and restores~~ **Wrong (§4.1d):** the
  saved 0x53C block (`0x80e4521`, `0x80e95b5`) is the waypoint list at the *same offset* of a different
  object (`g_pMainFrm->0x64`, 5 slots × 0x10C); the guidance record is not persisted.

### 4.1a Measured in the emulator (2026-12-06, docs/41 §9 `can0`, real AppNavi + OEM map card)

AppNavi with no route, heading 0, sends each frame once at start-up (then only on change):

```
115#08000000000A00F0   status 8 (no guidance), code 0, compass 0, "distance" 10, b7 F0
123#000000C0FFFF0F64
1E5#FFFC1F0FF30FFFFF
506#FFFFFF00FFFF0F00
197#FFFF08FFFFFFFFFF   (the CAN-TP-id frame of 4.1 is a plain frame on can0)
```

AppNavi's text messages (doc 39 §2) were seen too, on the micom CAN-TP route (micom_sim M10, ~75 per
boot): TP id **0x49B**, first payload byte the opcode `F0` (crossing name), `F1`, `F4` (destination), text
empty with no route. A later relay version could send the phone's road name (0x5202 param 4) the same way.

Other apps' frames seen on the same boot: `11F` every 2 s (byte 1 counts up), `12F`, `034`.
The idle 0x115 is now the profile's `idle_frame`.

**Why no guiding capture yet:** the map never comes to the front in the emulator. UISM sends
`EVT_MMC_REMOVED` with command 2 at boot (AppHomeScreen logs "This is not a DH SD Card",
`DHAVN_AppHomeScreen_AppEngine.cpp:521-526`), so MAP raises "Navigation is currently unavailable.
Please check the SD Card." while AppNavi itself runs and sends frames. UISM's `IsMMCValid`
(`0x80782e0`) needs flags `+0x154c` (set at `0x817b922` after a mount check) and `+0x1730`,
`/navi/Bin/AppNavi`, and a further vtable check; it then launches AppNavi with `-mmcvalid`
(`0x80a2c6c`). Which property of the emulated card fails (QEMU CID "QEMU!", or the card's version vs
the installed software) is not established. Closing it (an emulator shim or a matching card) is what
the guiding capture of 4.3 step 1 needs.

Further narrowed (2026-12-06, instance 9): command 2 is sent by `SendMMCStatusNotification`
(`0x80942b8`) when `/dev/mmcblk0` exists but `IsMMCValid` is false. A card **hot-inserted** after UISM is up
*is* accepted ("SD Card has been inserted. Preparing Navigation... System will re-start", the udev mount
event sets `+0x154c` at `0x817b922`), and UISM then asks the MICOM for `0164` HW Peripheral Reset, which
`micom_sim` performs as a VM reset; the next boot rejects the card again. With the reset suppressed
(`g80emu micom --mon-port 0`) UISM instead reports "Map data was not detected" and does not relaunch
AppNavi: it relies on the reboot. So the failing piece is the **boot-time** path: `IsSDCardMounted`
(`0x808170e`, reads `/etc/mtab` for `mmcblk`) and whatever else `IsMMCValid` needs at start-up
(`+0x1730`, the vtable check with argument `0xe`). `/etc/mtab` → `/proc/self/mounts` does list
`/dev/mmcblk0p1 /navi`; the mount is done by udev rule `20-sdcard.rules` on the coldplug `add`, so a
mount that lands after UISM's check was the next suspect.

**Solved (2026-12-30): it was the emulator, not the card.** The flag `+0x1730` is "navigation fitted", bit `0x1` of the system
variant in the MICOM's `0204` answer, and `micom_sim`'s default answer leaves it out. With a variant that has this
bit (among others; `g80emu run ... --micom "--sysopt <hex>"`, bytes 2 to 5) UISM shows the Navigation tile and MAP opens the map. The map window then stayed empty
because of two faults in the emulator's graphics stand-in (g80-platform `emulator/SHIMS.md`, R7), corrected the same day. With both
the emulator draws the real map, and AppNavi sends the speed limits, also with CarPlay in front.

### 4.1b Measured in the car (Excursion 18, 2026-12-07: two city drives, docs/44)

Two guided drives with the factory map (11 and 3 minutes, a dense street grid, several turns passed on
purpose so AppNavi recalculated). Reports in `excursion18/` (not in git: they hold places). The owner's
answers after both: HUD arrows yes, cluster arrows yes, HUD distance yes, HUD matches the map yes; the
HUD showed only left, right and "arriving" left/right.

* **The `T` direction works on the car**: `micomspi` loops AppNavi's own frames back like the emulator
  (`0x115`, `0x123`, `0x506`, `0x1E5`, `0x11F`, `0x12F` all `T`). From the bus (`R`): `0x5D7` (1 s),
  `0x56E` (0.4 s, byte 0 rises from 0 while driving and falls to 0 at stops: looks like vehicle speed),
  `0x136`, `0x531`.
* **No priming.** Around route start and arrival nothing changed on the bus except AppNavi's own nav
  frames: `0x115` first, `0x506` (from the start) and `0x123` (from the first maneuver).
* **`0x115` as the car sends it** (the disassembly's byte names in brackets):

  | Byte | Measured |
  | :--- | :--- |
  | 0 | **maneuver kind** [status]: `08` no route, `09` route just set, `02` off the route / not on it yet (byte 3 then sweeps through all directions as the car turns; seen at the start and after every passed turn), `0A` for about a second before each recalculation, `0D` turn at a junction, `43`/`46` the next maneuver is miles away (seen 0.6-0.3 mi; byte 3 sweeps 90-180°), `70`/`72` destination ahead, `03` arrived |
  | 1-2 | **always 0** [turn code] |
  | 3 | **direction in 48 sectors of 7.5°**: `0C` = 90° = the right turn the map drew, `24` = 270° = left; with `72` `0C`, with `70` `00`/`2A` |
  | 4-5 | distance, whole part (feet, or miles with a tenth digit) |
  | 6 | unit: `0x30` feet, `0x20` miles, `0x00` no distance (`02` at the start carries `0x20` with 0.0) |
  | 7 | high nibble a bar (`F` none; with `0D` it steps 9 → 1 as the turn nears, `A - n`), low nibble the tenth digit (`43…A6` = 0.6 mi as the map showed) |

  For one frame at a unit change the unit lags (`0D00000C03842060`: 900 with the miles unit, then
  `…3060` feet). Turns seen: `0D`/`0C` (right) and `0D`/`24` (left) only; no U-turn, slight turn,
  exit or keep was asked for in a grid (AppNavi recalculates around the block instead).
* `0x123` byte 7 counts down while a `0D` turn nears (`0x20` at 500 ft → `0x01`) and returns to `0x64`
  with no maneuver (`FF` while the next turn is still far, §4.1n). `0x506` changes about once a second while guiding (contents not decoded).
* AppNavi's CAN-TP text (TP `0x49B`): `F0` = the next street name (UTF-16LE right after the opcode),
  `F4` = the destination, with **one byte (`00`) between the opcode and the text**; both sent once per
  change, empty when cleared.

**Consequence for the relay:** `cp_hud.py`'s profile writes a turn code into bytes 1-2 and a status into
byte 0; the car reads the maneuver from byte 0 and the arrow from byte 3. The relay has to be
rewritten to send kind `0D` + the turn angle in byte 3, the unit in byte 6 and the bar in byte 7
before `HUD=1` can mean anything. Which kind/angle the HUD draws as a U-turn, slight turn, exit or keep
is still unmeasured. **Done 2026-12-09 (§4.1g)**; the engine's kinds are in §4.1f.

### 4.1c The pipeline behind the frames, read from the code (2026-12-08)

> **Fact-checked 2026-12-09 (§4.1d): several statements below are wrong** — the 0x115 status branches,
> the 2999-ms rule, the compass result, the distance/tenth rule, the 0x123 byte positions, the 0x506
> meaning, the F0/F1 roles, the no-guidance trigger, the persisted block, the simulation caller and the
> icon-code guess. Use §4.1d where they disagree.

Second disassembly pass over `Bin/AppNavi` (i386, stripped, .dynsym kept; full objdump dump grepped for
cross-references). Everything below is **[code]** = read from the disassembly, **[measured]** = seen on a
real bus (§4.1a/§4.1b), **[guess]** = hypothesis. Addresses are virtual addresses (`vaddr − 0x08048000` =
file offset).

#### The objects and the dispatch (who builds the frames)

* Global app object **G** = `*(holder at 0x84A573C)` (read as `mov reg,[ebx-0x494]` after the PIC prologue;
  `ebx = 0x84A5BD0`). Two different members were confused in §4.1's notes — they are **not** the same object
  **[code]**:
  * `G->0x64` = **M**: waypoint manager. Its `M+0x4540` is a 5-slot waypoint list (stride 0x10C: byte 0 =
    liveness, +4 name 0x80 bytes, +0x104/+0x108 timestamps; set `0x812e300`, cleared `0x812e130`/`0x812e0d8`;
    slot 0/1 = home/office — the log string at `0x83B07A4` reads them as `home=%d, office=%d`). The units byte
    `M+0x1914` used by every encoder lives here too.
  * `G->0x74` = **R**: route-guidance model. Ring of 0x49B0-byte `RGData` snapshots at `R+0x100..0x124`
    (`CallbackRgUpdate 0x81070c0` → `0x8106e90` → ring push `0x8108540`/`0x8108ae0`, `rep movsd 0x126C`);
    guidance state **GS** at `R+0x128` (initialiser `0x8107100`); and the **28-byte cluster record at
    `R+0x4540`** (= `GS+0x4418`) that the 0x115 encoder reads. The RGData consumer that resets guidance is
    `0x8105b20` (resets the record, see below).
* The builder `0x81048a0` is called from CMainFrm handler `0x80b1cd0` (posted from `0x80c38a2` and timer
  `0x8069330`, arg = G). It always runs the triple `0x8105520` (guidance tick) → `0x81048a0` (frames) →
  `0x81043a0` (CAN-TP text) **[code]**. The event dispatcher `0x80b1a00(G, kind)` re-entry-guards on `G+0x474`
  and special-cases kinds 3/4/6; its jump table at `0x839D10C` (index 0..12 from `0x8105a30`, which classifies
  the RGData ring) sends kinds 0-2, 5, 7-12 straight to the rebuild **[code]**.
* On guidance end / view changes, `0x80b8020` sends a no-guidance triple 0x115/0x123/0x1E5 built by
  `0x8216100`/`0x82161f0`/`0x82164e0` (b0 = 1, b3 = 0xFF, …) — called from CMainFrm UI handlers `0x8074f0c`
  and `0x8076ecb` **[code]**.

#### The record and its kind byte (0x115 byte 0)

* Record layout at `R+0x4540` (28 bytes used by the 0x115 encoder; part of a 0x53C-byte block that AppNavi
  persists to its settings file: write `0x80e4521`/`0x80e49a0`, read back `0x80e95b5` after 0x44/0x20 marker
  checks — so the last guidance state survives a restart) **[code]**: byte 0 = kind/status, u16 at +1 = turn
  code, byte 3 = direction, byte 6 = unit, byte 7 = bar/tenth (matches §4.1's table).
* **Who writes the kind:** inside AppNavi the only stores to `R+0x4540` are the resets — `0x810672d`
  (`movb $8`, inside the RGData consumer `0x8105b20`) and `0x8107ed2` (GS re-init) — plus the file restore.
  No store of `0x0D/0x43/0x46/0x70/0x72` exists anywhere in the binary **[code, exhaustive grep]**. While
  guiding those values therefore arrive through the RGData/GS path: the navigation engine writes them into GS
  (the record at `GS+0x4418`) over the interface whose query side AppNavi calls (e.g. `*0x84` vtable call at
  `0x8216d59`, `*0xa4`/`*0xac`/`*0xd4` engine calls in `0x81043a0`/`0x812e1d0`). The kind values are the
  engine's maneuver codes, not an AppNavi enum **[code + guess]**.
* Kind structure seen in the car **[measured + guess]**: `0x02` off-route (byte 3 sweeps all directions),
  `0x03` arrived, `0x08` no route, `0x09` route just set, `0x0A` recalc pending (~1 s), `0x0D` turn at a
  junction (bar counts down), `0x43`/`0x46` next maneuver far (0.3-0.6 mi), `0x70`/`0x72` destination ahead.
  Nibble pattern guess: high nibble = category (0 = immediate/status, 4 = far maneuver, 7 = destination),
  low nibble = sub-kind — supported by the independent region-code composer at `0x825e330`-family which
  builds codes as `(nibble)|0x40/0x50/0x60/0x70/0x80` **[guess]**.
* Cross-evidence from the 0x123 encoder: it compares the kind byte with `0x41` (`0x821638e`:
  `cmpb $0x41, 0x4418(%edi)`) — every kind seen in the car except `0x03/0x08/0x09/0x0A/0x0D/0x02` is above
  it, and "kind > 0x41 while in one mode" invalidates the 0x123 ETA bytes **[code]**.

#### 0x115 encoder `0x82168b0` — full branch semantics [code]

Guards: out pointer, record pointer, and the length word must be `0x1C` (28) or it returns without writing.
Scratch args and out buffer are separate (out = arg5). Then:

* `kind = record[0]`. `kind == 0` or `kind == 8` → status path; anything else → guidance path. Navigation
  mode = `R+0x130 & 0x3F`; mode 5 forces the guidance path even for kind 0/8.
* Status path: default status `0xA`; mode 7 → `8`; then `0x8216be0`: if `0x80c1970(G)` → status `3`
  (arrived). Otherwise `0x82169d0`: if `0x81014a0(G->0x70)` returns 1 → status 9/10 depending on
  `[G->0x70 + 0x260]`. So 8/9/0xA/3 all come from this cluster — matches the car's 08/09/02?/0A/03
  (the car's 02 is a *kind* the engine wrote, not this path).
* Guidance path, mode 6 or 8 (`0x8216c38`): `R+0x5258 = now`; if the previous timestamp is non-zero and
  more than `0xBB7` ms (2999) elapsed → status 3. Mode not 6/8: same 2999-ms rule applied the other way
  (`0x82169a2`), else `R+0x5258 = 0`.
* Bytes: b0 = kind (or the status above). b1-2 = big-endian u16 from record+1 (turn code; always 0 in the
  car **[measured]**). b3 = record[3] verbatim while guiding; with status 8: if `G+0x141` bit 0 set → still
  record[3]; else if `G+0xe7 == 0` → an engine bearing query (vtable `*0x84`, result × 7.5) → compass byte;
  else compass byte from heading: `compass(word[R+0xc8] × 0.1)` (float 0.1 at `0x83B1338`).
* Compass helper `0x8216830` **[code]**: `q = deg / 7.5` (double 7.5 at `0x83B46D8`), rounded by the
  mod-6 dance at `0x8216858..0x8216877`; result byte = `48 − (q mod 48)`, 0 → 48 (0x30). 48 sectors of
  7.5°, direction convention still open (car: 0x0C at a right turn, 0x24 at a left **[measured]**).
* Distance b4-5: `0x80d7b40` formats `R->0x74+0xbec` (u32 distance) with step `1609` when `M+0x1914 == 0`
  (imperial) else `1000` (metric) (`0x82162f4`); whole part → b4-5 big-endian; if the whole part is 1 the
  remainder (dist mod step) is kept for b7's low nibble; status 3 → the distance fields are zeroed
  (car's arrival frame `0300000C000030A0` **[measured]**).
* b6 = record[6] with the low nibble kept (unit: 0x20 miles, 0x30 feet, 0x00 none **[measured]**).
* b7 = merge (0x8216e60) of: high nibble = record[7] high nibble (`0xF` kept as-is, else `0xA − n` —
  the approach bar), low nibble = the tenth digit from the formatter.

#### 0x123 encoder `0x8216290` — ETA / turn proximity [code, partial]

Inputs from the builder: `(scratch, GS, dist = [R+0x19fc], 2, 1, out, 8)` (`0x8104af2..0x8104b26`).

* Valid-data gate `0x82163c8`: `GS+0xabc` must be 0x58 or 0x32, `GS+0xac4 >= step` (1000/1609 from
  `M+0x1914`), `GS+0x441f & 0xF0 != 0xF0` (record[7] high nibble ≠ "no bar") and dist ≠ 0 — else the
  no-data frame (b0 = 3, b1-2 = 0xFFFF, …).
* b1-2 = big-endian `dist / 10` (`0x821643d`: ×0xCCCCCCCD ≫ 3); `0xFFFF` if dist == 0xFFFF.
* b7 = `100 − GS+0xab5`, kept as 0xFF if already 0xFF — matches the car: b7 counts 0x64 → 0x01 as the turn
  nears and returns to 0x64 with no maneuver **[code + measured]**, i.e. `GS+0xab5` is a 0-100 progress
  counter (0 = at the maneuver).
* If `record[0] > 0x41` and the mode byte equals 3 (`0x821638e`/`0x8216397`) → b4-7 = FF FF FF FF
  (invalid) — the far-maneuver/destination kinds blank the ETA tail.
* Remaining bytes (b0/b3/b6 in the valid path) come from bit-merge lookups (`0x8217b60` with the value
  tables at `0x83b1e6c`/`0x83b1e54`/`0x83b1e70`); idle frame measured `00 00 00 C0 FF FF 0F 64`
  **[measured, emulator]**.

#### 0x506 encoder `0x8215950` — remaining time [code, partial]

* Gated by `0x8101580(G->0x70)` and `0x80c1970(G)` (`0x8215c08`); failure → all-F default
  (`FF FF FF 00 FF FF 0F 00`-shaped, measured idle `FFFFFF00FFFF0F00` **[measured]**).
* Value: if the incoming u16 arg is 0 → `int(word[R+8] × 0.1 / 7.5) + 1` capped at 50
  (`0x8215a30`, consts 0.1 float `0x83B1338`, 7.5 double `0x83B46D8`); else the same formula on the arg.
  A 0-50 counter that changes ~once a second while guiding **[measured]** — reads as remaining minutes.
* Speed-ish byte: `arg × 0.625` (double `0x83B07D8`) capped 0xFE/0xFF (`0x8215650`) — the 0x1E5/0x506
  speed conversion factor (5/8, not the exact km/h→mph 0.6214 — protocol units, not physics).
* Other bytes: bit-merges of the args and `M+0x1914` over the same tables as 0x123.

#### 0x1E5 encoder `0x8215590` — current road [code, partial; corrected in §4.1o: it is the speed limit sign]

* Kind byte arg: `0xFF` → whole frame invalid (b1-2 = 0xFFFF path); special kinds `0x90`, `0xE1`, `0x7F`,
  `0xE2` set distinct defaults and log (road-class codes; log strings at `0x83B07B8`-family).
* `M+0x1914`: 0 → 2, 1 → 1 (unit nibble). Speed byte = `arg × 0.625` capped 0xFF (same 5/8 factor).
* Idle frame `FF FC 1F 0F F3 0F FF FF` **[measured]**; the rest is bit-merges over the same tables.

#### 0x197 encoder `0x8216720` — the CAN-TP announce [code, partial]

* Two bits of `M+0x1914` (0 → 2, 1 → 1, else 2) merge into b2 together with a fixed pattern; b0-1 = 0xFFFF;
  the measured idle frame is `FF FF 08 FF FF FF FF FF` **[measured]**. Sent as UI message `0x423`
  (the CAN-TP channel, §4.1), cached like the others.

#### Send path, caching, when frames go out [code]

* Every encoder result lands in its own 8-byte stack buffer: 0x115 `[ebp-0x30]`, 0x1E5 `[ebp-0x38]`,
  0x506 `[ebp-0x40]`, 0x123 `[ebp-0x48]`, 0x197 `[ebp-0x50]`. The builder then compares each with its
  cached copy — 0x123 @ `EBX+0xEA99`, 0x1E5 @ `+0xEAA1`, 0x506 @ `+0xEAA9`, 0x115 @ `+0xEAB1`,
  0x197 @ `+0xEA91` — with `repe cmpsb` (8 bytes) and sends only on difference, in that compare order
  (123, 115, 1E5, 506, 197).
* After each compare the last-sent frame is also mirrored into R for the UI: `R+0x5308` (123),
  `R+0x52f0` (115), `R+0x52f8` (1E5), `R+0x5300` (506).
* Sender: `0x8102570(msg, id, len, data)` → vtable `*0x34` on G's `+4` object → `0x809f610`
  (`SQCanFrame{id, dlc=8, data}`) → `Can_data_send` → `Send_data_to_can_raw` (QCANController). No rate
  limit anywhere in this chain — change-driven only, exactly like the relay's design.
* Guidance end: the flag cluster `0x80e5e80` (bits 0x20/0x40/0x80/0x100/0x4/0x8/0x200) drives the
  clean-ups; e.g. flag 0x200 with the record already clear (`record[0] == 0` and `R+0x464c == 0`) re-arms
  guidance start (`0x80e6508` → `0x8130620`, the add/remove-waypoint state machine).

#### Incoming CAN [code]

* AppNavi *subscribes* to exactly two ids: **0x5D7** and **0x1DF** (`0x809fa41..0x809fa87`: registers both
  via `0x80af4f0` with the recv signals `0x80a0060`/`0x80a0170`). The dispatch loop `0x809f660` walks the
  received-frame list: 0x5D7 → `0x809f7a8` (bits of data byte 0/1 → flags at obj+0x14, words
  `&0xFFF0`/`&0xFFC0` → obj+0x10/+0x18 — cluster/switch state); 0x1DF → `0x809f6f2` (data byte & 0x18 ≫ 3).
* The 0x136/0x531 hits in the binary are false friends (a unicode case-fold table, `mSTRLWR` at `0x830ceac`).
  The 0x5D7/0x56E/0x136/0x531 traffic the car sees on the bus is other modules' **[measured bus + code]**.

#### CAN-TP text, opcodes F0/F1/F4 [code]

The text sender is `0x81043a0`, called right after the frame builder in the same tick:

* `0x8103b90` builds a 0x180-byte packet from R (traffic info via `0x80d9910`, strings at `R+0x5312`),
  `0x8103ff0`/`0x8103ed0`/`0x8103f40`/`0x8103fa0` wrap the next-street and destination strings
  (`0x8214c90`/`0x8215030`/`0x82153a0` string packers).
* Sends go through the engine interface vtable slot `*0xa4` with opcode **0xF0** (the packet; call at
  `0x8104516`, flag 1, length 0xF0), **0xF1** (street/turn name, `0x8104766`) and **0xF4** (destination,
  `0x81047dc`). Each text is cached and compared first (`0x8062fd4` strcmp): F0 cache `EBX+0xEBD0`,
  F1 `EBX+0xEB9A`, F4 `EBX+0xEAD0` — sent once per change, matching the car **[measured]**. On the wire
  this is the micom CAN-TP id 0x49B of doc 39 §2.

#### Route simulation [code]

* The simulation UI exists as the view `eXLID::VMapView::GSimul` (UI tree strings at `0x83c1dc8`-`0x83c7ae1`:
  GCommandBar with OBtnHide/OBtnExit/OBtnSpeed/OIconAuto/OBtnPlay, GProgress with OBar/OCurPos,
  GControl with OBtnRew/OBtnFF, GControlCluster, GHide; the id→name registry table at `0x84A6410`,
  ids 0x100…). A second instance `eXLID::VMapView::GHippoSimul` (with OList/OCount) at `0x83c1eb5`+.
* `common_rpfinish_startSimulClusteri` (`0x80cb8b0`, exported) is **not** called from inside AppNavi — its
  only address reference is the static table at `0x8051648` — so it is invoked from another module (the
  engineering/diagnosis path, `Engineer_reqDiagnosis()` strings at `0x8385AA0`/`0x839A005`, class
  `GVwEngineer` with vtable `0x805E53A`). What it does: hide the current view, show the map view
  (`0x8151650`), reset guidance (`0x8100e90`, `0x810bc40`), set `[G->0x78 + 0x34] = 1`, then
  `0x80b10d0(G)` — which drives the normal guidance pipeline, i.e. the same CAN frames. The classes
  `GVwClusterLogSimul` (vtable `0x849CFE0`) and `GVwEngineerCluster` (vtable `0x849D200`) and the
  `SIMUL_REPEAT` / `eXTID_SIMUL_SPEED_SLOW/NORMAL/FAST` settings (strings `0x83a607f`, `0x83aea35+`)
  belong to it. Practical consequence: a route simulated from the engineering menu produces genuine
  0x115/0x123/0x506/0x1E5 traffic — the emulator capture of §4.3 step 1 does not need a moving car.

#### Icon names [code]

* The cluster/HUD gets only the numeric kind — there is no icon-name table on the CAN path.
* The **turn-list widget** uses `tbt_ico_arrow_left` (`0x83B575C`), `tbt_ico_arrow_straight` (`0x83B576F`),
  `tbt_ico_arrow_right` (`0x83B5786`) — three-way branch in `0x8231c60` on a mode byte at obj+0x204
  (0/1 → straight, 2 → right, else left; default background `bg_exit.9` at `0x83B579A`).
* The **map maneuver arrow** is `icon_arw_%02d` (`0x83AD1B6`) with regional variants `icon_arw_17` (US),
  `_17_kr`, `_17_fr`, `_17_sp`, `icon_arw_18`, `icon_arw_13_%d` (strings `0x83B60AA`-`0x83B60E3`).
  The index (0-9) comes from `0x8141d90` mapping the engine's *maneuver code word*:
  ≤0x16 or ≥0x152 → 9 (straight), 0x17-0x43 → 8, 0x44-0x70 → 7, 0x71-0x9D → 6, 0x9E-0xCA → 5,
  0xCB-0xF7 → 4, 0xF8-0x124 → 3, 0x125-0x151 → 2; the code itself is the bearing from the car position
  (`R+0x40/+0x44` point, `R+0x48` heading) to the maneuver point, quantised by `0x82fc7b0` (angle
  quantiser with the 13-entry table at `0x8407E04`). Note the boundary 0x44/0x70/0x71 sits right where the
  HUD kinds 0x43/0x46/0x70/0x72 fall **[guess: the HUD kind byte and this code share the engine's
  maneuver-code space]** — a simulator session can confirm by logging both.

#### What this changes for the relay rewrite (owner's `cp_hud.py` table)

* Byte 0 must be the **kind** (0x0D + bar for a normal turn, 0x43/0x46 far, 0x70/0x72 destination, 0x03
  arrived, 0x08 idle), bytes 1-2 stay 0, byte 3 the **turn direction in 48×7.5° sectors** (compass formula
  `48 − (deg/7.5 mod 48)`, 0 → 0x30 — the exact direction convention still needs one simulator session),
  byte 6 the unit (0x30 ft / 0x20 mi), byte 7 the bar (`0xA − n` high nibble) — as §4.1b concluded.
* 0x123's b7 = `100 − progress` and the "kind > 0x41 blanks the ETA tail" rule mean the relay can send a
  plausible 0x123 without the ETA: kind 0x0D ≤ 0x41 keeps the tail valid, so fill b7 = 100 − (dist scale).
* The HUD needs no priming (§4.1b) and AppNavi sends each frame only on change — the relay's
  listen-and-answer design matches the OEM behaviour exactly.

### 4.1d Fact-check of §4.1c (2026-12-09)

**Which binary.** The car runs AppNavi from its map SD card: 4 623 736 bytes, md5 `00dcaf13…`, version `PRM2.NAM.GNS.240118`. All addresses in §4.1–4.1d are from the firmware-unpacked build, 4 624 568 bytes, md5 `cabe0cf7…`. In the car's build, these functions are **instruction-for-instruction identical** once addresses are masked:
* the 0x115 and 0x123 encoders, the compass, the merge and byte helpers;
* the distance formatter, the frame builder and the CAN-TP text sender;
* the no-guidance sender, the receive handler, the subscription and the send helper.

Only the addresses shift (e.g. 0x115 encoder `0x8216840`, builder `0x8104810`, formatter `0x80d7b20`, `g_pMainFrm` `0x84b2220`, `g_bRunningRP` `0x84b331c`). So everything below holds for the car. The car's `libiEngine2.so` (md5 `54d49b04…`) also differs from the unpacked one; use the car's for any engine work.

Every claim the relay depends on was re-read instruction by instruction (`objdump -d` of `Bin/AppNavi`),
GOT slots named through `objdump -R`, and checked against the car capture of §4.1b (`excursion18/`, both
runs). ✅ = holds, ❌ = wrong, ⚠️ = partly right or unproven.

**0x115 encoder `0x82168b0` (what the relay imitates)**

| Claim in §4.1c | Verdict | What the code does |
| :--- | :--- | :--- |
| Guards: length word 0x1C, out = arg 5 | ✅ | also needs out length > 7 |
| Kind 0/8: status `0xA` by default, mode 7 → 8, mode 5 → "guidance path" | ❌ | kind 0/8 → b0 = **8**, or **0xA** when mode (`R+0x130 & 0x3F`) is 5 or 7. All kinds then take the same path |
| Mode 6/8: status 3 if > 2999 ms since the timestamp | ❌ | mode 6/8 → b0 = **3** at once and the time is stamped. Leaving mode 6/8, **3 is held for up to 2999 ms**, then cleared (`0x82169a2`, `0x8216c4a`) |
| `0x81014a0` → 9/10 | ✅, named | `0x81014a0` returns global **`g_bRunningRP`** (route search running; its argument is ignored). When set, b0 = **9** (`[G->0x70+0x260] == 0`) or **0xA**. This **overrides every kind**, including 3 |
| `0x80c1970` → 3 | ✅ | byte `vc->0x9e8->0x5d7c` (GOT name `vc`). Checked only when no search is running |
| Car's 03/08/09/0A come from AppNavi; 02/0D/4x/7x from the engine | ✅ | 03, 08, 09, 0A are made in this function. Any other b0 is record byte 0 as-is |
| b1-2 = big-endian u16 from record+1 | ✅ | helpers `0x82171c0` (high byte) / `0x82171b0` (low byte) |
| b3 = record[3] while guiding | ✅ | as-is for every b0 except 8. Car: every b3 seen is a multiple of 3 (16 directions, 22.5°), with kinds 02, 0D, 43/46, 70/72 and 09/0A |
| b3 with status 8 | ⚠️ | `G+0x141` bit 0 → record[3] mod 48. Else `G+0xe7 ≠ 0` → compass of the **word at `G+0xc8`** × 0.1 (not `R+0xc8`). Else an engine query (`*0x84`); its result is also × **0.1**, not × 7.5. Then mod 48 |
| Compass `0x8216830`: `48 − (q mod 48)`, 0 → 48 | ❌ | q = trunc(deg / 7.5), **snapped to a multiple of 3** (the "mod-6 dance" is mod 3); result = (48 − q) mod 48, **0 stays 0**. So idle b3 is a 16-point, counter-clockwise heading |
| Distance: "step 1609 if `M+0x1914 == 0` else 1000" | ❌ for 0x115 | that rule is the **0x123** gate (`0x82162f4`). 0x115 uses the formatter `0x80d7b40` on `R+0xbec` (metres), with units from `M+0x1914` (1 = metric) |
| "If the whole part is 1 the remainder goes to b7" | ❌ | the formatter's third output is a **decimal flag**. When set, value v is in tenths: b4-5 = v / 10, b7 low = v % 10. Otherwise b7 low = 0 |
| b6 = record[6] | ✅ | both nibbles kept. The unit comes from the **engine record**, the number from AppNavi's formatter: that is why the unit lags one frame (`0D00000C03842060`) |
| b7 = bar `0xA − n` / `F` kept | ✅ | n = record[7] high nibble; record[7]'s low nibble is dropped |
| — (not in §4.1c) | new | no unit (b6 high nibble 0) → b4-5 = **max(whole, 10)**. That is the `…000A00F0` of every 02/08/09/0A frame in the car |

Imperial formatter rules (`0x80d7b40`, units ≠ 1; constants 0.000621, 3.28084, 0.05, 0.5, 10):

* 0 m → 0;
* 1–3 m → 10 ft;
* 4–15 m → feet rounded down to 10;
* 16–289 m → feet rounded down to **50**;
* 290–160 949 m → tenths of a mile, trunc((m × 0.000621 + 0.05) × 10);
* above that → whole miles, rounded.

The formatter returns unit 3 for feet and 2 for miles. The car matches: feet top out at 900, then 0.2 mi; 50-ft steps; 40/30/20/10 ft near the turn.

The metric branch: up to 10 m → 5 or 10 m; up to 299 m → rounded down to 10 m; up to 949 m → 100 m; up to 99 949 m → tenths of a km; beyond → whole km.

Bar vs distance in the car: about ceil(feet / 150), capped at `A` (900 ft → 6, 500 ft → 4, 150 ft → 1/2, 0.3 mi → A). The engine computes it; this is a fit, not code.

**Frames and sending**

| Claim | Verdict | Evidence |
| :--- | :--- | :--- |
| Builder `0x81048a0` called only from `0x80b1cd0`, after `0x8105520`, before `0x81043a0` | ✅ | `0x80b1e03/0e/19`. `0x80b1cd0` is called from `0x806933b` and `0x80c38a2` |
| Record = builder's `this+0x4540` = `GS+0x4418`, GS = `R+0x128`, filled from the engine | ✅ | `0x8105a99`: `rep movsl` of 0x126C dwords (0x49B0 bytes) from the RGData ring into `R+0x128`. The only direct stores are the resets `0x810672d` / `0x8107ed2` (b0 = 8, b1-2 = 0) |
| Send on change, compare order 123, 115, 1E5, 506, 197; mirrors into R | ✅ | but the caches are 0x1E5 @ `+0xEAA9` and 0x506 @ `+0xEAA1` (§4.1c has them swapped) |
| 0x41E → `0x809f610` → SQCanFrame{id, 8, data} | ✅ | message switch `0x806f53a` → `0x806f69e`, on NaviCanClusterComm (`*0x84b1cc0 + 0x64`), Qt signal 0 (`0x80af470`) |
| No-guidance triple `0x80b8020` "on guidance end / view changes" | ❌ | sent **only on `recv EVT_MMC_REMOVED`** (map SD removed, both callers log that string just before). Sent without the cache, every time. **Emulator, SD ejected (§4.1e):** `115#01FFFFFFFFFFFFFF`, `123#000000C0FFFF0FFF`, `1E5#FFFC1F0FF30FFFFF` within 1.2 s, then AppNavi exits |
| AppNavi subscribes to 0x5D7 and 0x1DF only | ✅ | Qt signal 2 (`0x80af4f0`) emitted with the list {0x5D7, 0x1DF}; no other caller. **0x1DF** byte 5 bits 3-4 = **low-fuel warning** (log `m_LowFuelWarning true/false`). **0x5D7**: byte 1 → flags, words of bytes 0-1 / 2-3 → `+0x10` / `+0x18`; the handler returns after a 0x5D7, skipping the rest of that batch. **AppNavi never reads 0x115/0x123 back** |
| 0x123: b1-2 = dist / 10, no-data frame b0 = 3 / b1-2 = FFFF, kind > 0x41 → b4-7 = FF | ❌ | b0-2 always 0. **b3 = mode << 6** (0x40 valid, 0xC0 no data). **b4-5** = dist / 10 or FFFF. b6 = 2 (valid) or F. **b7** = 100 − `GS+0xab5` (FF kept, 0 → 1). Kind > 0x41 with no data → **b7 only** = FF. Valid needs `0x8103280(R)`, `GS+0xabc` ∈ {0x58, 0x32}, `GS+0xac4` < 1609/1000, record[7] bar ≠ F, dist ≠ 0. **Car: never valid** (bytes 0-6 always `000000C0FFFF0F`, 453 frames) |
| 0x506 "remaining minutes 0-50" | ❌ (meaning) | **b1:b2 = arrival time hh:mm, local** (emulator §4.1e: guest clock 12:21, 1 km route → `0C 17`, a minute later `0C 18` while parked). The formula int(x × 0.1 / 7.5) + 1 is a 48-sector heading. In the car b3 swings 01…0D/30 as the car turns (heading-like [guess]). b0 is unknown (falls 0x28 → 0x22 in 3 min). Near arrival b0 = 0x30 and b4-5 = feet to go (900 → 300) |
| 0x1E5 "speed byte = arg × 0.625" | ✅ + new | car b7 = 0x19 / 0x1E = 25 / 30: fits a **US speed limit in mph** (km/h × 0.625) [guess] |
| 0x197 via message 0x423 | ✅ code / ⚠️ car | never seen on the car's `can0` (0 frames in both runs), unlike the emulator (§4.1a) |
| CAN-TP: F0 = 0x180-byte traffic packet, F1 = street, F4 = destination; compared with strcmp | ❌ | opcodes F0/F1/F4 are right (5 send sites: F0 `0x8104516`; F1 `0x81045a1`, `0x8104766`; F4 `0x8104653`, `0x81047dc`). But the **car shows F0 = next street name** (UTF-16). 0x180 is only the buffer size. F1 (a small buffer from `0x8103ed0`) **never appeared in the city drives**; road or exit number is a guess worth testing on the interstate. `0x8062fd4` is **memcpy** (the cache copy); the compares are length + `rep cmpsb`. **Car: empty F4 repeats every ~1 s** (24 times in a row), so not strictly once per change |

**Other claims**

| Claim | Verdict | Evidence |
| :--- | :--- | :--- |
| Record persisted in a 0x53C block, survives restart | ❌ | `0x80e44f0` / `0x80e9440` run on `G->0x64` (restore called with `0x64(%esi)` at `0x80b26c6`); 0x53C = 5 × 0x10C = the waypoint list at `M+0x4540`. The same offset on two objects; `0x80e606c` / `0x80fa5b0` read M, not the record |
| `common_rpfinish_startSimulClusteri` "invoked from the engineering path in another module" | ❌ | its only reference (`0x8051648`) is AppNavi's own `.dynsym`; no library in `navi_apps/Lib` imports it; no call or pointer anywhere. The same holds for `…startLogSimulCluster` (`0x804f228`). The simulation screens exist, and the engine has `CSimul` (`libiEngine2.so`), but **no way to start a simulation is known** |
| Map-arrow index `0x8141d90` maps "maneuver code words"; shares space with HUD kinds | ❌ | the input is an **angle in degrees**: 8 sectors of 45° (23–67 → 8 … 293–337 → 2, 338–22 → straight). The 0x43/0x70 overlap is a coincidence |
| `g_pMainFrm` holder `0x84A573C` | ✅ | GOT name |
| Dispatcher jump table `0x839D10C`, waypoint slots, timer `0x8069330` | not re-checked | not used by the relay |

**What this means for the relay (`cp_hud.py`)**

1. **Send only shapes the car has sent** until more is measured:
   * kind `0D` with b3 `0C` (right) or `24` (left), or another multiple of 3 as the angle;
   * kinds `70`/`72` destination and `03` arrived;
   * idle `08000000000A00F0`;
   * b1-2 = 0;
   * b6 `30` feet or `20` miles, b4-5/b7 rounded exactly as the formatter above;
   * the bar fitted as ceil(ft / 150), max `A`; `F` with no distance.

   Everything else is engine-only and unmeasured. **Implemented 2026-12-09** (`engine_kinds=0`, §4.1g).
2. **Possible fight with AppNavi when no route is set** [code, unmeasured]: with b0 = 8, b3 follows the car's heading in 22.5° steps (unless `G+0x141` bit 0). If so, AppNavi emits a fresh `08…` frame each time the heading crosses a sector, and the HUD would drop the relay's arrow until the relay answers. The car capture had only one idle frame (parked), so this is open.

   The emulator could not settle this (§4.1e): there, `G+0xe7` and `G+0x141` are both 0, so idle b3 comes from the engine's heading query. That query stayed 0 because AppNavi does not take the simulated GPS. A circle drive gave **no** idle 0x115 frames in 200 s, which says nothing about the car. In the car, the one idle frame (parked) had b3 = 0. **Check it on the next car visit** (no route, drive a block, count `08` frames); the relay already re-sends when overwritten (`overwritten` counter).
3. AppNavi does not read 0x115/0x123 back and has no rate or resend logic, so the relay cannot make AppNavi misbehave through those ids. Its frames go out through the same `can0` path AppNavi uses.

   These are display frames, not diagnostic or programming messages. A wrong one shows a wrong or blank arrow; whether the HUD stores a fault code for an implausible value is unknown, which is one more reason for item 1.
4. The car never produced a **valid 0x123** (b3 = 0x40). The relay should copy the car's invalid form `000000C0FFFF0F` + b7 = 100 − progress, not the "valid" layout.
5. ~~Still unknown, and only measurable on the car or found in `libiEngine2.so`: the U-turn, exit, keep and merge kinds and angles.~~ Found in `libiEngine2.so`: §4.1f lists every kind and angle the engine can send. Which icon the HUD draws for the kinds the car has not shown yet is still unmeasured.

### 4.1e Emulator results (2026-12-09, instance 9, overlay `navi_probe`, `emulator/navi_probe/`)

Real AppNavi from the car's map SD card, with the R7/R13/R14 shims; tools in SHIMS 5.11.

* **AppNavi guides in the emulator.** The map screen was still blocked then (§4.1a, solved 2026-12-30), but a destination can be given the way the iBox does (Bluelink "send to car"): MOSTManager's `/navigation` emits `onSearchRoute(QDBusVariant (yqyiis))` with optype 6 (`METHOD_STARTRESULTACK`), sender handle, target 1-3, lat/lon in degrees × 10⁷ and a name. AppNavi's slot (`0x8092ca0` in the unpacked build) checks optype 6 and plans the route: TTS "The route guidance will start now", `SetSearchRoute` back with optype 13. The stand-in `fake_most.py` takes over the bus name from the real MOSTManager. Frames:
  `115#09000000000A00F0` (search running, from `g_bRunningRP`), then `115#02000006000020F0` / `02000000000020F0` (not on the route; b3 = 0 when the route lies straight ahead of the car's heading), and `0x506` comes alive (`270C170000000500`).
* **Driving the route was blocked then: AppNavi ignored `gps_sim`'s position (SHIMS H14).** Solved on 2026-12-30, see below.
  * Position stays at its start value. That value is read from `UserData/NA/ConfigMap.dat` (offset 20, 1/360000°, CRC-16/XMODEM), or is AppNavi's default (42.274686, −83.625311) when the file is missing.
  * Every start logs a map-matching `TIMEOUT` (`MMTImeoutLog.txt`).
  * Not fixed by `io_board_version = 2` (GPS module 2, as presumably in the car; the emulator's `micom.ko` has no such parameter, and every `/sys/module/micom/parameters` file **blocks on read** — reading one hung the serial shell), nor by starting on a road (a Main Street start position via `setpos.py`).

  **Since 2026-12-30** the simulated GPS sends what AppNavi reads (g80-platform `emulator/SHIMS.md` 5.7), and a driven route gives the frames of the car: `09`, `02` until the car is on the route, `0D` with the distance counting down, `0A` when planning again, `72` before the destination, `03`, `08`. Exits and U-turns have not been driven yet.
* **0x506 b1:b2 = arrival time (hh:mm)** — see §4.1d.
* **SD removed → `01FFFFFFFFFFFFFF`** (and 0x123/0x1E5 clears), then AppNavi exits — see §4.1d. A `51A#FF40FFFFFFFFFFFF` from another sender came in the same second.
* **Idle heading (relay item 2):** not settled (§4.1d).
* AppNavi publishes its position to MOSTManager every second as `SetGPSRawData(variant(struct x, y (×10⁷), …))` and calls `SetETAInfo(u, u, u, u)` (`3, 2, 2011, 3` on a ~2 km route; third value plausibly metres left).
* After a restart AppNavi re-sends all five frames (its cache starts empty), with b3 of the idle 0x115 = 0.

### 4.1f Every kind the engine can send (2026-12-09, `libiEngine2.so` from the car's map card, run under emulation)

The kind byte and the angle are written by one engine function, **`CRGMan::MakeRFClusterInfo(RGData&)`** (SD build `0x3760c0`, exported). It fills the 8-byte record at `RGData+0x4418`, which AppNavi copies and sends as 0x115 (§4.1c/§4.1d). `tools/hudcodes/engine_kinds.py` loads the car's `libiEngine2.so` into Unicorn and stubs the route objects (current and next maneuver, distances, road category, turn icon). It then runs that function for every engine maneuver code, with the engine options **as dumped live from AppNavi on the US map** in the emulator (`g_rg_option`, `tools/hudcodes/rg_option_us.bin`, read by `emulator/navi_probe/rgopt.py`). `engine_kinds.py selftest` reproduces every frame shape the car sent: right `0D/0C`, left `0D/24`, far `43`/`46`, destination `70`/`72`, bytes 1-2 = 0, off route `02`, no route `08`.

**How the record is built** [code, run]:

* No route (`CRGSubRoute::GetStatus` = 0) or route mode 8 → **`08`**, b3 = compass heading (`GetClusterDirectionForCompass`). Route mode `0x0B` (off the route) → **`02`**, b3 = **direction to the destination** (`ClusterGetDirectionOfDirToDest`). That is why the car's `02` frames swept through all directions as it turned.
* The maneuver code is the engine's `TwoByteRGCode_HAF`, a bitfield: **A** = bits 0-4 (turn / sub-type), **B** = bits 5-9 (family; 8 = roundabout, and with C = 4 the side: 8 straight, 16 left, 24 right), **C** = bits 10-14 (class; 4 = highway / facility, 8 = waypoint or fork), bit 15 = destination or waypoint. The engine's own helpers give the side: `RGUGetDirByRgCode` (L/R in the table), `RGUGetFacilCode` (A = 6/8/7/9 with C = 4 → lane facility 1-4), and `RGCodeHafToGen4SCC` (the grouping sent to cruise control).
* **Near** (the engine's guidance distance ≥ the distance left to the maneuver): a junction-style kind with b3 = the **turn angle** in 7.5° steps (`00` straight, `06` slight right, `0C` right, `12` sharp right, `18` back, `1E` sharp left, `24` left, `2A` slight left).
* **Far**: because `g_rg_option+0x178` = 1 (live value), b0 = **`RGCodeHafToGen4Cluster(code, turn icon RG+0xabc, drive side)`**, b1-2 = 0, and b3 stays the compass heading. That is why the car's `43`/`46` came with a sweeping b3. With `+0x178` = 0 the engine would put the code into b0 = `2F` and a Gen3 code into b1-2; the car never did.
* "And then" (the next maneuver follows straight after; `CRGMan::IsRgContinue`): for the highway families and `1D/1E`, `13` (right-side maneuver) or `14` (left-side maneuver); b3 then gives the direction of the *following* maneuver (`13`: `0C` next right, `00` next left; `14`: `24` next left, `00` next right).
* Drive side (`tag_RGSubLink+0x119`; 0 on US roads): U-turn `1F/24` and far `48` for right-hand traffic, `1F/0C` and `49` for left-hand traffic; roundabouts `60+h` or `C0+h`.

**Summary by meaning.** The names for codes 1-13 follow the engine's turn angles, which match the English phrase list on the map card (`GD.vb` 101-112: left, right, slight left, slight right, U-turn, P-turn, then the six clock directions). Family names marked *guess* come only from the code structure.

| Maneuver | Engine code(s) | Near b0/b3 | Far b0 |
| :-- | :-- | :-- | :-- |
| Straight | `0001`, `003C` | `0D/00` | `41` |
| Slight right / right / sharp right | `0005`,`0008` / `0003`,`0009` / `000A` | `0D/06` / `0D/0C` ✔car / `0D/12` | `42` / `43` ✔car / `44` |
| Sharp left / left / slight left | `000B` / `0002`,`000C` / `0004`,`000D` | `0D/1E` / `0D/24` ✔car / `0D/2A` | `45` / `46` ✔car / `47` |
| **U-turn** (right-hand traffic) | `0006` | **`1F/24`** | **`48`** |
| P-turn (Korean "turn right three times") | `0007` | `10/0C` | `4A` |
| **Roundabout**, exit at clock direction h | `01xx` (A = 1..13) | **`20`** / exit angle (`00` 12 o'clock, `06`, `0C` 3 o'clock, `12`, `18` 6 o'clock, `1E`, `24` 9 o'clock, `2A`) | **`60 + h`** (`60` 12, `62`, `63` 3, `64`, `66` 6, `68`, `69` 9, `6B` 11 o'clock) |
| Highway family 1, straight / left / right (A = 1, 3; *guess: keep at a fork or junction*) | `1101`/`1201`/`1301` (+`x03`) | `0D/00` / `0D/2A` / `0D/06` (drawn as a slight turn) | `A0` / `A2` / `A1` |
| Highway family 2, straight / left / right (A = 2, 4, `x23`, `x25`; *guess: exit ramp*) | `1102`/`1202`/`1302` (+`x04`, `x23`, `x25`) | `0D/00` / **`12/24`** / **`11/0C`** | `A3` / `A5` / `A4` |
| Fork left / right by turn icon (*guess: keep left/right*) | `001D`, `2027`, `2029` / `001E`, `2026`, `2028` | `11` or `12`, b3 `00`/`0C`/`24` by icon; `08` for some icons | `90`-`95` by icon |
| Lane facilities 1-4, left / right (A = 6, 7, 8, 9; *guess: overpass / underpass entries and side roads*, Korea) | `1206`-`1209` / `1306`-`1309` | `2C 2B 2E 2D` / `2B 2C 2D 2E` with `24` / `0C` | `58 52 5B 55` / `57 51 5A 54` |
| Other C = 4 specials (unknown) | `100B`,`100C`,`1016`; `100F`,`1010`; `1011` | `0D/00`; `17/24`,`17/0C`; `B2` | `B1`,`B0`; —,`B7`; `B2` |
| Destination: right / unknown / left (§4.1g) | `8004`, `802D`, `802E` | `70`, `71`, `72` (b3 = heading) | same ✔car `70`/`72` |
| Waypoint n (1-4), three variants | `A00n`/`A00(n+5)`, `A00(n+A)`, `A00(n+F)` | `73+3(n−1)` + 0 / 1 / 2 | same |

Arrived (`03`), route search (`09`/`0A`), no route (`08`) and off route (`02`) are covered in §4.1b/§4.1d.

**What is still open:**

* **What the HUD draws** for the kinds the car has not shown: `1F`, `20`, `11`-`14`, `10`, `17`, `2B`-`2E`, `41`/`42`/`44`/`45`/`47`/`48`, `60`-`6B`, `71`, `73`-`7E`, `90`-`95`, `A0`-`A5`, `B0`-`B7`. The engine sends them, so they are in the cluster's code space, but the icon can only be seen in the car.
* Which highway family is "exit" and which is "keep". On the interstate, an exit should show near `11/0C` or `12/24` if family 2 is the exit.
* ~~Bar and distance bytes (b4-b7)~~: read from the engine and fitted to the car in §4.1g.

Full table (`engine_kinds.py table`; `hdg` = b3 follows the heading, `none` = the function writes nothing new; near lists every variant seen over the turn-icon values and "and then" inputs):

| HAF code | A/B/C | side | near (b0/b3) | far (b0/b3) | Gen4 | SCC |
| :-- | :-- | :-: | :-- | :-- | :-: | :-: |
| `0001` | 1/0/0 | - | 0D/00 | 41/hdg | 41 | 1 |
| `0002` | 2/0/0 | L | 0D/24 | 46/hdg | 46 | 3 |
| `0003` | 3/0/0 | R | 0D/0C | 43/hdg | 43 | 2 |
| `0004` | 4/0/0 | L | 0D/2A | 47/hdg | 47 | 3 |
| `0005` | 5/0/0 | R | 0D/06 | 42/hdg | 42 | 2 |
| `0006` | 6/0/0 | L | 1F/24 | 48/hdg | 48 | 6 |
| `0007` | 7/0/0 | - | 10/0C | 4A/hdg | 4A | 2 |
| `0008` | 8/0/0 | R | 0D/06 | 42/hdg | 42 | 2 |
| `0009` | 9/0/0 | R | 0D/0C | 43/hdg | 43 | 2 |
| `000A` | 10/0/0 | R | 0D/12 | 44/hdg | 44 | 2 |
| `000B` | 11/0/0 | L | 0D/1E | 45/hdg | 45 | 3 |
| `000C` | 12/0/0 | L | 0D/24 | 46/hdg | 46 | 3 |
| `000D` | 13/0/0 | L | 0D/2A | 47/hdg | 47 | 3 |
| `001D` | 29/0/0 | L | 08/hdg (icon 00,46,4E,A0,A1) · 12/00 (icon 43,47) · 11/00 (icon 45,51) · 12/24 (icon 4A,4B) · 11/0C (icon 52,55) · 14/00 (icon 4A,4B; "and then" right) · 13/0C (icon 52,55; "and then" right) | 91/hdg · 92/hdg · 95/hdg | 91 | 5 |
| `001E` | 30/0/0 | R | 08/hdg (icon 00,46,4E,A0,A1) · 12/00 (icon 43,47) · 11/00 (icon 45,51) · 12/24 (icon 4A,4B) · 11/0C (icon 52,55) · 14/00 (icon 4A,4B; "and then" right) · 13/0C (icon 52,55; "and then" right) | 90/hdg · 93/hdg · 94/hdg | 90 | 4 |
| `002C` | 12/1/0 | - | 20/0C | 40/hdg | 40 | 1F |
| `003C` | 28/1/0 | - | 0D/00 | 41/hdg | 41 | 1 |
| `0101` | 1/8/0 | - | 20/00 | 60/hdg | 60 | B |
| `0102` | 2/8/0 | - | 20/24 | 69/hdg | 69 | B |
| `0103` | 3/8/0 | - | 20/0C | 63/hdg | 63 | B |
| `0104` | 4/8/0 | - | 20/hdg | 40/hdg | 40 | B |
| `0105` | 5/8/0 | - | 20/hdg | 40/hdg | 40 | B |
| `0106` | 6/8/0 | - | 20/18 | 66/hdg | 66 | B |
| `0107` | 7/8/0 | - | 20/hdg | 40/hdg | 40 | B |
| `0108` | 8/8/0 | - | 20/06 | 62/hdg | 62 | B |
| `0109` | 9/8/0 | - | 20/0C | 63/hdg | 63 | B |
| `010A` | 10/8/0 | - | 20/12 | 64/hdg | 64 | B |
| `010B` | 11/8/0 | - | 20/1E | 68/hdg | 68 | B |
| `010C` | 12/8/0 | - | 20/2A | 69/hdg | 69 | B |
| `010D` | 13/8/0 | - | 20/2A | 6B/hdg | 6B | B |
| `1006` | 6/0/4 | L | 2C/24 | 40/hdg | 40 | 7 |
| `1007` | 7/0/4 | - | 2C/0C | 40/hdg | 40 | 8 |
| `1008` | 8/0/4 | L | 2E/24 | 40/hdg | 40 | 9 |
| `1009` | 9/0/4 | - | 2E/0C | 40/hdg | 40 | A |
| `100B` | 11/0/4 | - | 0D/00 | B1/hdg | B1 | 1F |
| `100C` | 12/0/4 | - | 0D/00 | B1/hdg | B1 | 1F |
| `100F` | 15/0/4 | - | 17/24 | 40/hdg | 40 | 1 |
| `1010` | 16/0/4 | - | 17/0C | B7/hdg | B7 | C |
| `1011` | 17/0/4 | - | B2/00 | B2/hdg | B2 | 16 |
| `1016` | 22/0/4 | - | 0D/00 | B0/hdg | B0 | 14 |
| `1101` | 1/8/4 | - | 0D/00 | A0/hdg | A0 | 11 |
| `1102` | 2/8/4 | - | 0D/00 | A3/hdg | A3 | E |
| `1103` | 3/8/4 | - | 0D/00 | A0/hdg | A0 | 11 |
| `1104` | 4/8/4 | - | 0D/00 | A3/hdg | A3 | E |
| `1105` | 5/8/4 | - | 08/hdg | 40/hdg | 40 | 1F |
| `1106` | 6/8/4 | L | 08/hdg | 56/hdg | 56 | 1F |
| `1107` | 7/8/4 | - | 08/hdg | 40/hdg | 40 | 1F |
| `1108` | 8/8/4 | L | 08/hdg | 59/hdg | 59 | 1F |
| `1109` | 9/8/4 | - | 08/hdg | 40/hdg | 40 | 1F |
| `110B` | 11/8/4 | - | 08/hdg | 40/hdg | 40 | 1F |
| `110C` | 12/8/4 | - | 08/hdg | 40/hdg | 40 | 1F |
| `1123` | 3/9/4 | - | 0D/00 | A3/hdg | A3 | E |
| `1125` | 5/9/4 | - | 0D/00 | A3/hdg | A3 | E |
| `1201` | 1/16/4 | L | 0D/2A | A2/hdg | A2 | 10 |
| `1202` | 2/16/4 | L | 12/24 (other) · 14/00 ("and then" right) | A5/hdg | A5 | D |
| `1203` | 3/16/4 | L | 0D/2A | A2/hdg | A2 | 10 |
| `1204` | 4/16/4 | L | 12/24 (other) · 14/00 ("and then" right) | A5/hdg | A5 | D |
| `1205` | 5/16/4 | L | 08/hdg | 40/hdg | 40 | 1F |
| `1206` | 6/16/4 | L | 2C/24 | 58/hdg | 58 | 7 |
| `1207` | 7/16/4 | L | 2B/24 | 52/hdg | 52 | 8 |
| `1208` | 8/16/4 | L | 2E/24 | 5B/hdg | 5B | 9 |
| `1209` | 9/16/4 | L | 2D/24 | 55/hdg | 55 | A |
| `120B` | 11/16/4 | - | 08/hdg | 46/hdg | 46 | 1F |
| `120C` | 12/16/4 | - | 08/hdg | 46/hdg | 46 | 1F |
| `1223` | 3/17/4 | L | 12/24 (other) · 14/00 ("and then" right) | A5/hdg | A5 | D |
| `1225` | 5/17/4 | L | 12/24 (other) · 14/00 ("and then" right) | A5/hdg | A5 | D |
| `1301` | 1/24/4 | R | 0D/06 | A1/hdg | A1 | F |
| `1302` | 2/24/4 | R | 11/0C (other) · 13/0C ("and then" right) | A4/hdg | A4 | C |
| `1303` | 3/24/4 | R | 0D/06 | A1/hdg | A1 | F |
| `1304` | 4/24/4 | R | 11/0C (other) · 13/0C ("and then" right) | A4/hdg | A4 | C |
| `1305` | 5/24/4 | R | 0D/06 | A4/hdg | A4 | 1F |
| `1306` | 6/24/4 | R | 2B/0C | 57/hdg | 57 | 7 |
| `1307` | 7/24/4 | R | 2C/0C | 51/hdg | 51 | 8 |
| `1308` | 8/24/4 | R | 2D/0C | 5A/hdg | 5A | 9 |
| `1309` | 9/24/4 | R | 2E/0C | 54/hdg | 54 | A |
| `130B` | 11/24/4 | - | 08/hdg | 43/hdg | 43 | 1F |
| `130C` | 12/24/4 | - | 08/hdg | 43/hdg | 43 | 1F |
| `1323` | 3/25/4 | R | 11/0C (other) · 13/0C ("and then" right) | A4/hdg | A4 | C |
| `1325` | 5/25/4 | R | 11/0C (other) · 13/0C ("and then" right) | A4/hdg | A4 | C |
| `2026` | 6/1/8 | - | 08/hdg (icon 00,46,4E,A0,A1) · 12/00 (icon 43,47) · 11/00 (icon 45,51) · 12/24 (icon 4A,4B) · 11/0C (icon 52,55) · 14/00 (icon 4A,4B; "and then" right) · 13/0C (icon 52,55; "and then" right) | 90/hdg · 93/hdg · 94/hdg | 90 | 1F |
| `2027` | 7/1/8 | - | 08/hdg (icon 00,46,4E,A0,A1) · 12/00 (icon 43,47) · 11/00 (icon 45,51) · 12/24 (icon 4A,4B) · 11/0C (icon 52,55) · 14/00 (icon 4A,4B; "and then" right) · 13/0C (icon 52,55; "and then" right) | 91/hdg · 92/hdg · 95/hdg | 91 | 1F |
| `2028` | 8/1/8 | - | 08/hdg (icon 00,46,4E,A0,A1) · 12/00 (icon 43,47) · 11/00 (icon 45,51) · 12/24 (icon 4A,4B) · 11/0C (icon 52,55) · 14/00 (icon 4A,4B; "and then" right) · 13/0C (icon 52,55; "and then" right) | 90/hdg · 93/hdg · 94/hdg | 90 | 1F |
| `2029` | 9/1/8 | - | 08/hdg (icon 00,46,4E,A0,A1) · 12/00 (icon 43,47) · 11/00 (icon 45,51) · 12/24 (icon 4A,4B) · 11/0C (icon 52,55) · 14/00 (icon 4A,4B; "and then" right) · 13/0C (icon 52,55; "and then" right) | 91/hdg · 92/hdg · 95/hdg | 91 | 1F |
| `8004` | 4/0/0 | R | 70/hdg | 70/hdg | 70 | 12 |
| `8005` | 5/0/0 | - | 08/hdg | 70/hdg | 70 | 1F |
| `8007` | 7/0/0 | - | 08/hdg | 73/hdg | 73 | 1F |
| `802D` | 13/1/0 | L | 71/hdg | 71/hdg | 71 | 12 |
| `802E` | 14/1/0 | L | 72/hdg | 72/hdg | 72 | 12 |
| `A001` | 1/0/8 | - | 73/hdg | 73/hdg | 73 | 1F |
| `A002` | 2/0/8 | - | 76/hdg | 76/hdg | 76 | 1F |
| `A003` | 3/0/8 | - | 79/hdg | 79/hdg | 79 | 1F |
| `A004` | 4/0/8 | - | 7C/hdg | 7C/hdg | 7C | 1F |
| `A006` | 6/0/8 | R | 73/hdg | 73/hdg | 73 | 13 |
| `A007` | 7/0/8 | R | 76/hdg | 76/hdg | 76 | 13 |
| `A008` | 8/0/8 | R | 79/hdg | 79/hdg | 79 | 13 |
| `A009` | 9/0/8 | R | 7C/hdg | 7C/hdg | 7C | 13 |
| `A00B` | 11/0/8 | R | 74/hdg | 74/hdg | 74 | 13 |
| `A00C` | 12/0/8 | R | 77/hdg | 77/hdg | 77 | 13 |
| `A00D` | 13/0/8 | R | 7A/hdg | 7A/hdg | 7A | 13 |
| `A00E` | 14/0/8 | R | 7D/hdg | 7D/hdg | 7D | 13 |
| `A010` | 16/0/8 | L | 75/hdg | 75/hdg | 75 | 13 |
| `A011` | 17/0/8 | L | 78/hdg | 78/hdg | 78 | 13 |
| `A012` | 18/0/8 | L | 7B/hdg | 7B/hdg | 7B | 13 |
| `A013` | 19/0/8 | L | 7E/hdg | 7E/hdg | 7E | 13 |

### 4.1g Distance, unit, bar and destination side (2026-12-09)

**Unit byte and steps [code]:** `CRGMan::ClusterSetRemainDistNA(RGData&, dist)` (SD `libiEngine2.so` `0x355490`) writes record b4-5, b6 and b7's low nibble. The option at `g_option+0x128` picks imperial (≠ 0) or metric. The constants it reads are 0.000621, 3.28084, 0.05, 0.5 and 10.

* **Imperial**, b6 = `30` feet: 0 m → 0; 1-3 m → 10 ft; 4-15 m → feet rounded down to 10; 16-288 m → feet rounded down to 50.
* **Imperial**, b6 = `20` miles: tenths, trunc((m × 0.000621 + 0.05) × 10), b4-5 = tenths / 10, low nibble = tenths % 10; above 160 949 m → whole miles, rounded.
* **Metric**, b6 = `00` metres: 1-7 m → 5; 8-9 m → 10; 10-299 m → rounded down to 10; 300-949 m → nearest 100.
* **Metric**, b6 = `10` km: tenths of a km up to 99 949 m, then whole km.

AppNavi's own formatter (§4.1d) gives the same numbers for b4-5 and the tenth digit; only the feet/miles boundary differs by one metre (289 m). Metric `00` is the "no unit" nibble, so AppNavi sends at least 10 there. That makes the unit values the car's: `30` ft and `20` mi were measured; `00` m and `10` km are from the code only.

**Bar [code + car fit]:** `MakeRFClusterInfo` sets record b7's high nibble = `GS+0xab5 × 205 >> 11`, which is progress / 10 for 0-100. `GS+0xab5` is the percentage of the approach driven, the same number 0x123's b7 = 100 − progress uses. AppNavi sends `0xA − n`, so **bar = 10 − progress / 10**: A where the approach starts, 0 at the junction.

The approach length is the engine's. Fitting it to every `0D` frame of both drives (274 distinct frames), a length of **485-494 m** reproduces 273. The one miss is a 10 ft frame with bar 0, sent at the junction. **1600 ft = 488 m** is in that range, and it also matches the far → near switch the car showed at 0.3 mi (`46…20A3` then `0D…20A3`). City streets only; the highway approach is longer (§4.1n). Far frames (`43`/`46`) and destination frames (`70`/`72`) carry bar `A`. With no distance, b4-5 = `000A`, b6 = 0 and b7 = `F0`.

**Destination side [measured]:** `70` = destination on the right, `72` = on the left. In both drives AppNavi's guidance panel showed the flag on that side of the road when the frame was sent. The engine's own side for the codes agrees: `RGUGetDirByRgCode(8004)` = right → `70`, `802E` = left → `72`. `71` (`802D`) has not been seen.

**The relay now sends exactly this** (`cp_hud.py`, 2026-12-09):
* b0 = kind and b3 = angle from the kind table;
* b1-2 = 0;
* far b3 = `far_b3` (0; the car puts its heading there; since 2026-12-11 the heading itself, §4.1i);
* distance, unit and bar as above, computed from the phone's metres.

Its demo turn at 160 m comes out as `0D00000C01F43040`, the same bytes as the car's own frame at 500 ft, and the destination at 50 m as `70000000009630A0`, also a car frame. Profile `engine_kinds=0` (shipped) uses only the car's shapes:
* `0D` + an engine angle for every turn kind (U-turn → left, exits and keeps → slight);
* far `43`/`46`;
* `70`/`72`, then `03`.

`engine_kinds=1` adds the engine's own `1F`, `11`/`12`, `20`/`60+h`, `41`-`48` and `A1`-`A5`.

### 4.1h The relay yields to the built-in navigation (2026-12-09)

When AppNavi guides, the HUD is AppNavi's. The relay reads AppNavi's own frames from `can0` (CAN_RAW loopback, as the Excursion 18 card did in the car) and stays off the bus while AppNavi guides.

**AppNavi's state, from its frames [car, both drives]:**
* `0x115` b0 `08` = no route, `01` = map SD removed (AppNavi exits). Every other b0 means AppNavi has a route: `09`/`0A` route search, `02` not on the route, `0D`/`4x`/`7x` guiding, `03` arrived.
* `0x506` b0 `FF` (`FFFFFFxxFFFF0F00`) = no route; `28`/`30`… (with the arrival time) = route set.
* Route start in the car: `09` → `08` for about 1 s → `02` → …; end: `03…30A0` → `03…0A00F0` → `08`, with `0x506` going to `FF` at the `03`.
* Both frames are sent **only on change**. While guiding, the longest silence was 21 s (`0x115`) and 20 s (`0x506`), at stops. So the relay keeps the last state it saw and never reads silence as idle.

**What the relay does** (`cp_hud.py`, `yield_to_navi=1`, shipped):
* AppNavi guiding (last `0x115` b0 not `08`/`01`, **or** last `0x506` b0 not `FF`): **yield at once**. The relay sends nothing, and it no longer re-sends its arrow when it is overwritten. If `0x506` showed the route first and our arrow is still the last `0x115` on the bus, it puts AppNavi's last `0x115` back once. Logged `hud: yield to the built-in navigation (0x115 kind 09)`.
* Both idle for `resume_s` (5 s since 2026-12-11; it was 3 s, against the car's `08` between `09` and `02`, which lasted 1.0 s in Excursion 18 and 2.0 s in Excursion 20, §4.1i): **resume**, sending the current CarPlay frame at once. Logged `hud: built-in navigation idle, relay resumes`.
* A session end or receiver stop while yielded sends nothing (AppNavi's frame stays).
* Stats count the yields. `yield_to_navi=0` restores the old behaviour (fight by re-sending).

**Limit:** a CarPlay session that starts while AppNavi is already guiding with the car parked is detected only at AppNavi's next frame, up to about 20 s in the car data. Until then the relay may show its arrow.

**Tests:** host `t_relay_yield` covers:
* the car's start and arrival sequences, replayed;
* 20 s of silence;
* yielding on `0x506` first;
* SD removed (`01`);
* end and stop while yielded;
* AppNavi guiding before CarPlay;
* the switch.

Emulator `hud_yield_e2e.sh` runs it against the real AppNavi (§5).

**Emulator run** (2026-12-09, instance 9, overlay `navi_probe`, real AppNavi from the OEM map card,
relay on the guest's Python 2.6, simulated phone looping the demo drive): **14/14**. Host bus, from the
destination request:
* 0 s: AppNavi `09`. The relay logged the yield 33 ms after receiving it.
* 7.6 s: `02` and `0x506` `22003500…`.
* No relay frame for the next 69 s, while the phone kept updating (165 updates).
* 76.6 s: AppNavi restarted without the route (`08`, `0x506` `FF`).
* 79.6 s: the relay resumed (3.0 s later) and its demo arrows continued: `0D…2092`, `0D00000C01F43040`, `46…`, `70…`, `03…`.
* Stats: `sent 48, errors 0, yielded to navi 1`.

### 4.1i The car's HUD draws the relay's frames (Excursion 20, 2026-12-11)

Card `tools/excursion20` (docs/48), car run 2026-12-11, report on the `G80X18` stick (`g80x20/reports/x20_20261211_183418`). Parked, engine running, the map card in the dash, no phone.

**Phase A, the relay's own frames on the HUD [car, owner's answers]:** each frame from the shipped encoder (or the engine's kind for the last three), held on the bus while the owner said what the HUD showed:

| Frame | Meant | The HUD drew |
| :-- | :-- | :-- |
| `0D00000C01F43040` | right, 500 ft (the car's own frame) | right arrow, 500 ft |
| `0D00000601F43040` | slight right (engine angle `06`) | slight right arrow |
| `1F00002401F43040` | U-turn (engine kind `1F`) | U-turn arrow |
| `2000000C01F43040` | roundabout, exit at 3 o'clock (engine kind `20`) | roundabout |
| `1100000C01F43040` | highway family 2, right (engine kind `11`) | exit ramp |

So the HUD draws a `0x115` frame sent by another process on the head unit, with no `0x123`/`0x506` from AppNavi (the core assumption of §4.2). Distance and unit come out as encoded. The engine's U-turn, roundabout and exit kinds have their own HUD icons, and family 2 is the **exit** (§4.1f's guess is right).

**Phase B, yield with a real route [car]:** the shipped relay with a simulated phone. The owner set a destination on the map; AppNavi sent `09000018000A00F0`, `08000018000A00F0` 2.0 s later, then `0200002D000020F0` 2.0 s after that. The relay yielded on the `09` and sent **0 frames while the map guided** (19 relay frames before, none during). The owner cancelled the route (AppNavi `08`); the relay was back **3.0 s** later (`resume_s` was 3). The `08` between `09` and `02` lasted 2.0 s here (1.0 s in Excursion 18): `resume_s` 3 left 1 s of margin, so it is now 5.

**Phase C, idle frames while driving [car]:** a 36 s drive around the block with no route. AppNavi sent 6 `0x115` frames, all `08`, with 5 heading changes: b3 `18 → 1B → 1E → 21 → 24` during one 90° turn, one frame a second. So AppNavi's idle frames do follow the heading (§4.1d item 2 settled), and while a CarPlay arrow is shown AppNavi will overwrite it at each 22.5° sector during a turn. The relay re-sends its own frame at the next tick (≤ 0.1 s, or `min_gap_ms` after its last send).

**Safety [car]:** 27 frames sent, 0 refused, 0 CAN error frames, all `can0` error counters 0 at start and end. Ids first heard after the first send: `134 56E 5D7` (all known car traffic: `0x56E` the speed sent on change, `0x5D7` the trip computer). The owner answered "not sure" to "did any new warning light or message appear?"; the bus showed nothing.

**What changed in the relay (2026-12-11):**
* `FRAMES_CAR` (the shipped `engine_kinds=0`) now uses the kinds the HUD drew: U-turn `1F`/`24`, roundabout `20` + exit angle (no angle from the phone: `20`/`00`), right exit `11`/`0C`. Far away they keep AppNavi's `46`/`43`, because the engine's far forms (`48`, `60+h`, `A4`) have not been drawn yet. The left exit (`12`), keeps (`A1`/`A2`) and the left-hand-traffic U-turn (`1F`/`0C`) stay on the `0D` stand-ins until the HUD has shown them.
* b3 of far, destination and arrived frames is the car's compass heading, as the engine writes it (`GetClusterDirectionForCompass`, §4.1f), taken from AppNavi's latest idle `08` frame (`far_b3=-1`, shipped). When AppNavi's frame overwrites ours, the relay encodes its frame again, so a far frame follows the heading as the car's own did. With no AppNavi frame seen yet, b3 = 0 as before.
* `resume_s` 3 → 5.
* `HUD=1` in the shipped `config.txt`.

**Tests after the change (2026-12-11):** `test_cp_hud.py` 221 checks (Python 3.11 and 2.7), with the five Excursion 20 frames byte for byte and the car's far frame `43000012000020A6` from heading `12`. `test_x20.py` 130 checks. Emulator, instance 9: `hud_emulator_e2e.sh --boot hud_e2e` **11/11** (the guest's Python 2.6 sent `0D00000C01F43040`, re-sent it after another sender's frame, and the clear restored that frame), and `hud_yield_e2e.sh --boot` **14/14** with the real AppNavi: yield on its `09`, no relay frame while it guided, and back **5.06 s** after its `08` (`resume_s` 5).

**Still open:** the iAP2 enum numbers (settled for the common ones in 4.1m) and the HUD icons of the kinds only `engine_kinds=1` sends.

### 4.1j The cluster, the trip frame `0x506` and the arrival (2026-12-12)

**The cluster draws no turn arrows [car, Excursion 22, docs/50 §8].** Three runs, parked, no route. The relay's
`0x115` alone, then with AppNavi's `0x123` and `0x506`, then with the HUD switched off: no arrow on the
cluster in any run (the first run's "right arrow, 500 ft" was the HUD; the owner checked again in the next two).
On a short guided drive with the built-in map the cluster showed **the trip as a whole** (distance and
time to the destination), not arrows (owner, 2026-12-12). Excursion 18's "cluster arrows yes" was the HUD.
The next street (CAN-TP `F0`) **shows on the HUD** (run 1, HUD on); runs 2 and 3 sent it while the HUD was
still off, so their "nowhere" says nothing.

**`0x506` decoded from the Excursion 18 drives [car frames; fit, not code]:** the trip to the destination,
in the same digit layout as `0x115`.

| Byte | Meaning | Car |
| :-- | :-- | :-- |
| 0 | high nibble the unit (`2` miles, `3` feet, as `0x115` b6), low nibble the tenth digit; `FF` no route | `28` → `22` over 3 min (0.8 → 0.2 mi), then `30` |
| 1-2 | hours, minutes: **time left** in the car (it falls 4 → 1 over a 184 s drive, rounded up); the emulator's guest showed an arrival clock time (§4.1d), so a map setting may pick one or the other [guess] | `00 04` … `00 01` |
| 3 | a direction in 48 steps relative to the car, `00`/`30` = ahead (likely toward the destination); **not** the compass heading (it matched the far `0x115` b3 in 15 of 124 frames) and not seconds (it wanders both ways, 0 ↔ 48 jitter). The relay sends `00` (Excursion 23 did, and the cluster drew the trip) | `30` `00` `01` … `0D`, back and forth |
| 4-5 | whole part of the distance (feet below 0.2 mi: `0384` = 900 → `0032` = 50) | `0000` while under 1 mi |
| 6-7 | `0A 00` (constant) | |

So the cluster's trip view is `0x506` (plus CAN-TP `F4`, the destination name, empty in every car capture).
CarPlay sends the same numbers (§7): the relay can fill `0x506` from the phone.

**`0x123` b7 is the approach bar [car frames; fit].** While a `0D` turn nears, b7 ≈ metres to the turn ×
100 / 488 (900 ft → 56-59, 500 ft → 30-33, 50 ft → 2-5, at the junction 1), `64` with no route, `FF` during
the destination (`70`/`72`) approach **and during every far turn (`43`/`46`)**: no bar (§4.1n; until 2026-12-28 this
paragraph missed the far turns). 488 m is the relay's `near_m`, so b7 = 100 − progress, the
engine's own count (§4.1d). Bytes 0-6 never change (`000000C0FFFF0F`). The relay does not send `0x123`
yet; the HUD's "approaching turn" bar, missing in the owner's CarPlay drives, is the likely reader [guess:
the relay's `0x115` bar nibble is already there].

**Arrival [car]:** AppNavi shows `03…30A0` (0 ft) for 1 s, `03…0A00F0` (no distance) for 2 s, then idle `08`
(both Excursion 18 drives). The relay kept `03` up for as long as the phone said "arrived", and Google Maps
stays on its arrived screen, so the HUD kept the finished trip (owner, 2026-12-12). **Fixed 2026-12-12:**
the relay now shows the same three steps and then clears (`arrived_s`=3); a destination maneuver at 0 m
counts as arrived. While nothing of the relay's is shown, AppNavi's frames are recorded as the bus state,
so its compass frames are never echoed.

**Speed limit:** `0x1E5` b7 = the posted limit in mph [guess, strong]: `1E` (30) and `19` (25) in Excursion 18
**and in Excursion 20 with no route**, so AppNavi sends it from map matching whether it guides or not.
CarPlay has no speed-limit field (§7). Which display draws it, the HUD, the cluster or both, has not been
asked yet.

**Excursion 23 answers [car, 2026-12-13, docs/51 §8]** (parked, HUD on, no route, 83 frames, 0 errors):

* **Approach bar needs `0x123`.** A recorded right-turn approach (900 ft → at the junction), 24 `0x115` frames
  alone: no bar on the HUD. The same with AppNavi's `0x123` (b7 61 → 02) next to each: the bar showed.
  The relay must send `0x123`.
* **`0x506` layout confirmed, b1-2 binary.** `23 01 25 00 00 0C 0A 00` showed on the cluster as **12.3 mi and
  1:37** (`01`:`0x25`=37; BCD would read 1:25). Unit nibble, tenth digit and the whole part read as in the
  table above.
* **The street (`F0`) shows on the HUD only**, not on the cluster (HUD on this time).
* **`0x1E5` b7 = the limit in mph, drawn on both the HUD and the cluster** (`FFF01F0F030F9941` showed 65 on
  both). The relay leaves `0x1E5` to AppNavi.

### 4.1l The approach bar, the trip and the street from CarPlay (2026-12-13)

After Excursion 23 (docs/51 §8) the relay writes three more things, all switchable in `hud_profile.txt`:

* **`0x123`** (`approach_id`): `000000C0FFFF0F` + b7. b7 = 100 − progress (`approach_b7`, at least 1),
  `FF` on the destination approach (`70`/`72`), `64` when arrived. Beyond `near_m` and with no distance it was `64`, a
  full bar; since 1.11.1 `FF`, no bar (§4.1n). Car check: every `0x123` AppNavi sent next to a `0D` frame in both Excursion 18 drives fits within
  the display rounding (`test_cp_hud.t_extras_encoder`).
* **`0x506`** (`trip`): from `0x5201` 7 DistanceRemaining and 6 TimeRemainingToDestination. b0 = unit
  nibble | tenth digit (the `car_distance` steps), b1-2 = hours and minutes left (binary, rounded up,
  99:59 at most), b3 = `00`, b4-5 = the whole part, b6-7 = `0A00`. With no time or distance from the phone
  the relay leaves `0x506` to AppNavi; at the arrival it goes back to the no-route frame, as AppNavi's does.
* **The next street** (`street`): `0x5202` 4 AfterManeuverRoadName of the current maneuver as CAN-TP
  `0x49B` `F0` (UTF-16LE, at most 32 units), on change; the clear `049B03F00000` when guidance ends, at the
  arrival, on a yield, at the driver's clear, at the session end. The engine runs as root and root cannot use
  meego's session bus (findings F8), so `cp_tp.py serve` runs as meego (`su meego -c`, the bus address
  read from UISM's environment) and makes the one call `LgeDBus_CANTPSendMsg`, only with next-street payloads,
  one per 0.5 s (the newest wins). If the helper cannot start, the arrows go on without it (3 tries, 30 s apart).
* **Every id the relay writes is put back:** on the session end, on stop, on the driver's clear and when it
  yields to the built-in navigation, each of `0x115`/`0x123`/`0x506` goes back to AppNavi's last frame (or
  its measured idle frame where none was seen). AppNavi sends on change only, so its own `0x123`/`0x506`
  might otherwise never replace ours. An id the relay has never written is never written with a guessed
  idle frame. `0x1E5` (the speed limit) is never written.
* **Whether the phone sends road names** is still open: the identification declares no
  `MaxAfterManeuverRoadNameLength`, and neither does carplayd's device-verified one. No name, no street call.
* **Description fallback (2026-12-13):** a Hyundai/Genesis head-unit project found that Google Maps on CarPlay
  sends the street only inside ManeuverDescription (`0x5202` 2, e.g. "Merge onto 485 North") and leaves
  AfterManeuverRoadName empty (github.com/xwtk/hmg_nemesis issue 135). With no road name the relay takes the
  text after the last " onto " of the description, cut at " toward " (`road_from_description`; English only, no
  " onto " = no street). Apple Maps fills AfterManeuverRoadName, which always wins. A "Clear navi arrow" dump
  during a drive shows both fields per maneuver (`description=`, `road=`), which settles what each app sends.
* **No street at all (owner, 2026-12-20):** a turn with an empty road name and no " onto " in the description
  left the HUD street line blank, which looked broken. Like Google Maps, the relay now puts the maneuver's name
  there instead (`maneuver_phrase`: "Turn right", "Keep left", "Take the 2nd exit", "Destination on the
  right"; an unknown type says "Continue"). Order: AfterManeuverRoadName, then the description's " onto "
  street, then the maneuver name. Every phrase fits the 32-unit F0 limit (`t_maneuver_phrase`).
* **Tests (2026-12-13):** `test_cp_hud.py` 334 checks on Python 2.7 and 3.11 (`t_extras_encoder`,
  `t_relay_extras`, `t_road_fallback`, `t_cp_tp`). `hud_emulator_e2e.sh --navi` **21/21** on instance 9, overlay `navi_probe`, with
  the OEM map card: guest Python 2.6, real UISM, AppNavi and micom manager. 0x123 `…0F21` at 500 ft and `FF` on
  the destination approach, 0x506 `24000D0000050A00` (5.4 mi, 0:13), both put back at the end, the helper
  started with `su meego`, and the MICOM got `CAN-TP tp=0x49B len=15 opcode=0xF0 text="Main St"`, with the
  clear last. No 0x1E5 written.

### 4.1k "Clear navi arrow": the driver decides (2026-12-12)

**What happened [owner, 2026-12-12]:** the HUD showed "right in 3.8 mi" and never changed, while the CarPlay
video played normally. An AppNavi route replaced it. When that route was cancelled, the arrow came back,
still at 3.8 mi. The card's `carplay.log` does not say why: the relay logs only to the receiver's output,
and `REPORT=0` (normal use) throws that output away.

**Reading of the code:** the phone stopped sending route guidance while the relay held a turn. The relay
has no timeout, so the arrow stays. After the built-in navigation, the relay resumes (§4.1h) and sends the
same stale turn again. Why the phone fell silent is not known. It could be Google Maps ending its route
without saying so, or a route-state number we map wrongly (still unconfirmed, §2).

**Decision [owner]:** no automatic timeout; the driver decides. CarPlay's MENU menu has a fourth item,
**Clear navi arrow** (launcher 1.5.0, `app.json` `menu_item`, spec 30 §5.2):

* The path: launcher `menu hud-clear` → `cp_app` → engine `hud-clear` → the receiver's key socket line
  `H clear` (`x15_live.hud_clear`) → `Relay.user_clear`. The engine sends it only while a session runs.
* **The clear:** AppNavi's last frame (else the idle frame) is sent once, whatever the relay thinks the bus
  shows. The relay then keeps the HUD clear for as long as the phone's picture (kind, distance, unit)
  stays the one that was cleared, and after the built-in navigation it does not bring that picture back.
  When the phone sends a different picture, it shows again. While AppNavi guides, the bus is left alone
  and only the hold is set.
* **The dump:** `Documents/carplay/hud_dump_<time>.txt`, the newest 10 kept, written by the receiver
  (root). It holds:
  * the phone's guidance as the relay understands it;
  * the seconds since the phone's last `0x5201` and `0x5202`;
  * the merged last RouteGuidanceUpdate and every maneuver held, with their raw enum numbers and road
    names;
  * what the relay last sent and what the bus shows (AppNavi's frames);
  * the yield state, the stats and the profile;
  * two in-memory histories of 600 entries each, oldest first: every phone message (parsed), and the
    relay's lines plus every frame sent or seen from AppNavi.

  At several updates a second while driving, 600 phone messages cover the last few minutes. So a press
  right after a stuck arrow shows whether the phone went silent, what it sent last, and which state
  numbers it used. Road names stay on the card.

### 4.1m The phone's maneuver numbers, and the ramps (owner's drives, 2026-12-16)

Card G80X24 (Excursion 25 build, docs/53), three CarPlay sessions with Apple Maps routes, the longest 15 min
on I-57. Results `~/Downloads/NaU/x25_results_20261216/` (`reports/cp_*/x8_receiver.txt`, `hud: maneuver`).

**iAP2 maneuver types are Apple's order [car, iPhone]:** seen 1 left, 2 right, 11 start-route, 14 keep-right
(onto I-57), 23 off-ramp-right (onto Market St), 24 arrive-left, 25 arrive-right, 49 slight-left. Every one
matched the road taken, so `MANEUVER_TYPES` stands (other numbers stay unconfirmed).

**Ramps showed as a hard right [car, owner].** keep-right came at 643 m and off-ramp-right at 15,932 m (9.9
mi), both beyond `near_m` (488 m), so the relay sent the far form `43`, AppNavi's far *turn*, the whole way.
Fix: slight turns, keeps and exits have no far form in `FRAMES_CAR`; they keep their near arrow at every
distance (`0D`/`06` slight right, `11`/`0C` exit ramp, the left ones `0D`/`2A`), with the bar off (`A`)
beyond `near_m`, as `straight` already did. Real turns keep `43`/`46`. The HUD has drawn these near frames
(4.1i) but not yet with a distance over 488 m: confirm on the next drive.

**The approach bar fell in thirds [car, owner]: counted down by the car's speed now.** The phone sends a
new distance only when its own figure changes: 0.1 mi (161 m) steps above 0.1 mi, 50 ft below. Over the
bar's 488 m that is 482 / 321 / 160 m, so the bar went full → 2/3 → 1/3 (the owner: "full to 2/3 to
near-empty, less precise than the built-in navi"). The relay now also listens to `0x56E` (vehicle speed,
km/h, on change; docs/49 2.2; profile `speed_id`, 0 = off) and counts the phone's distance down between
its updates (`Relay._reckon`): the count starts at the phone's figure, restarts at the boundary between two
figures when the figure steps down by one step (the midpoint, where the car is at that moment if the phone
rounds), stays within the phone's figure ± half a step, and never goes back up for the same maneuver (a
higher figure = a new route: starts again). Only the bar (`0x123` b7 and the `0x115` bar nibble) and the
near / far choice use the count; the distance digits stay the phone's, as its screen shows them. Host test
(`t_relay_speed_bar`, 100 km/h through the I-57 figures): steps of at most 6 of 100, 91 at 441 m, 1 at the
junction; without speed frames the old 100 → 83 → 50 jumps. Car check: the next drive with a turn.

### 4.1n When the bar appears (2026-12-28)

**The owner, after CarPlay drives:** the bar runs out well, but after a turn it fills up again and sits there full until the
next turn is close. The built-in navigation has no bar until then.

**AppNavi [car, the first Excursion 18 drive; the second had no far turn]:** `0x123` b7 = `FF` during both far stretches
(`43` for 27 s, `46` for 33 s), and a real count from the
same moment the arrow becomes the near `0D`: `46…20A3` with `FF`, then `0D…20A3` with `62`. `64` comes only with `02`, `0A`,
`03` and `08`, when there is no maneuver to show. The relay sent `64` for a far maneuver, which the HUD draws as a full bar.

**Where the approach starts [code, `libiEngine2.so` of the unpacked 2017 G80 USA map package; a neighbour of the car's build]:**
`CRGMan::MakeRFTurnDistBar` (`0x37a600`) writes `GS+0xab5` only while `GetRemainDist() <= GetGuideDist(1)`, as
100 − remain × 100 / guide distance. `CRGEvent::GetGuideDist(1)` (`0x39fea0`) = the event's distance 1 + a margin, set in
`CRGEvent::SetRGEvent` (`0x3a2480`) by the road the maneuver is on; the distances come from
`CRG::SetParamValueByNation` (`0x33ad90`), here with the options of the US map and miles:

| Road at the maneuver (engine) | Distance + margin | Bar from |
| :-- | :-- | :-- |
| category 0 with link category ≤ 3 (highway [guess: by its distances]) | 1600 + 160 m | **1760 m, 1.1 mi** |
| category 2 | 400 + 120 m | 520 m |
| all others | 400 + 80 m | 480 m, 0.3 mi (the car's frames fit 485-494, §4.1g) |

So §4.1g's open question is answered: the highway does use a longer approach. No car capture of it yet.

**The relay (1.11.1):** b7 = `FF` beyond the approach and with no distance, then 100 − progress. The approach is `near_m` (488 m),
or `near_highway_m` (1760 m) on a highway. The phone does not say which road it is, so this is a rule of ours, not AppNavi's:
exits (`off-ramp*`) and highway changes (`change-highway*`) always count as highway, a keep left / right counts from
`highway_kmh` (88 km/h, 55 mph) up, and turns never do. The choice is made when the maneuver's bar starts and holds until the next
maneuver, so slowing down in a queue does not make the bar jump. Tests: `t_relay_bar_appears`, and `t_extras_encoder` checks
the `FF` rule against the car's own log.

**Car check, next drive:** no bar after a turn when the next one is far. That the HUD hides the bar on `FF` follows from the owner's
view of the built-in navigation, which sends it with `43`/`46` and `70`/`72`; the relay's exits, keeps and slight turns send `FF` with a near arrow (`0D`/`11`).

### 4.1o The speed limit: whose it is, when it comes, and why a CarPlay card shows none (2026-12-30)

**The limit needs the map card in the slot.** `0x1E5` is written by AppNavi and by nobody else we know, and AppNavi is a program *on the
map card* (`/navi/Bin/AppNavi`). A card that holds only the Apps takes the map card's place: no AppNavi, no `0x1E5`, no limit on the HUD or
the cluster, whatever the relay does.

* [car] Three phone-guided drives with an Apps card in the slot, together about 18 minutes with turns: the relay heard **not one** `0x115` /
  `0x506` of AppNavi (`other senders 0 distinct`). With the map card in the slot AppNavi's idle `08` came about once a second while turning (§4.1i).
* [car] With the map card: `0x1E5` came in every drive captured, with a route (three changes in 10 minutes, one in 3 minutes) and without one.
* [code] The relay writes no `0x1E5` and nothing AppNavi reads back, so it cannot suppress it. Excursion 23 showed the limit with `0x115`,
  `0x123` and `0x506` frames on the bus beside it.

**Where it comes from [code, the car's own build]:** at every position update `CRGMan::GetSpeedLimit` (`libiEngine2.so` `0x369190`) reads the limit
of the road the position is matched to (km/h, one byte of the link; 0 = none), whether there is a route or not, also while a route is being
computed. It becomes the sign record (`RGData+0x5bc` sign, `+0x5bd` limit, `+0x5d6` over the limit), which `InitRgData` empties before every
update, so AppNavi never keeps an old limit: on a road without one it sends "no limit" by itself. The builder `0x8104810` runs on new engine data; no check for
"the map is on the screen" was found on that way [code]. **Seen in the car 2026-12-30 [car]: with the map program and maps on
the card in the slot, the limit stays on the HUD while CarPlay is on the screen**, with an Apple Maps route running (1.12.1; 351 s, two different limits).

**The whole frame** (encoder `0x8215520`, run under emulation; it gives the car's frames byte for byte):

| Case | Frame |
| :-- | :-- |
| no limit | `FFFC1F0FF30FFFFF` |
| US limit, 30 mph | `FFF01F0F030F991E` (b7 = km/h x 0.625, mph) |
| the same, **driving faster than the limit** | `FFF41F0F030F991E` |
| US school zone, 20 mph | `FFF01F0F030FA914` |
| Canada, 80 km/h (metric) | `FFF01F0F030FB650` |

So b1 bits 2-3 = over the limit (0 no, 1 yes, 3 no data), b6 = high nibble the kind of sign (`9` US, `A` US school zone, `B` Canada,
`C` Canada school zone), low nibble country and unit (US mph `9`), b7 = the number.
(§4.1c took the sign codes `0x90` / `0xE1` / `0x7F` / `0xE2` for road classes: they are US, Canada, US school zone, Canada school zone.)

**Over the limit:** the engine sets the bit when the car's speed in km/h is above the limit (strictly, no tolerance). **Seen on the bus in the car 2026-12-30 [car]** (`FFF41F0F030F99` + mph), with the map and with CarPlay in front. No earlier capture has it: in those the
car stayed at or under the limit. What the HUD or the cluster does with it (blink, colour, nothing) is not known. A spoken "Speed limit is 30 miles per
hour" and "Be careful of speeding" are in the map card's English phrase file, which is shared with other countries (speed cameras, "safe-driving
zones"); that the US build ever says them for an ordinary limit is not shown, and no capture or log of ours has it.

**The relay (1.12.1)** listens to `0x1E5` (`limit_id`, 0 = not) and never writes it. `guidance_last.txt` says whether the map card was in the slot and
whether a limit came (`speed limit from the built-in maps: yes`); the "Clear navi arrow" dump has the last one. No repeat of AppNavi's limit: nothing hides
it as far as we know, and a repeated one could be a stale one. Test: `t_map_limit`.

### 4.2 Not known yet

* The HUD icon for the engine kinds not yet drawn (left exit `12`, keeps `A1`/`A2`, the far forms
  `41`-`48`, `60+h`, `A4`/`A5`); the relay sends them only with `engine_kinds=1`. Drawn in the car
  (§4.1i): `1F`, `20`, `11`.
* The keep family (family 1). The approach length on a highway is read from the code (§4.1n), not yet seen. Family 2 = exit is settled (§4.1i).
* The iAP2 enum numbers (maneuver type, units, driving side, exit-angle sign): logged by the relay on the
  first phone session (`hud: maneuver … type n`).
* ~~Whether the **cluster** draws the relay's `0x115`~~: no arrows at all; it shows the trip (`0x506`),
  §4.1j. The next street `F0` shows on the HUD.
* What the HUD and the cluster do with "over the limit" in `0x1E5` (§4.1o), and whether the limit goes on coming while CarPlay is on the screen.
* ~~Which display draws the speed limit (`0x1E5` b7)~~: both (§4.1j). ~~Whether the HUD reads `0x123` b7 as its approach
  bar, and whether the cluster's trip view takes a `0x506` sent by the relay~~: yes to both (Excursion 23, §4.1j).
* ~~Whether the HUD needs `0x123`/`0x1E5`/`0x506` too~~: no, it draws `0x115` alone (§4.1i).
* ~~Idle heading frames from AppNavi while the relay shows an arrow~~: they come, one a second while
  turning (§4.1i); the relay re-sends its arrow. How long the HUD shows AppNavi's `08` in between is
  for the first phone drive to tell.

### 4.3 How the codes are measured (emulator, then car)

1. Emulator (`docs/41` §9 `can0` shim, `docs/40` Phase A): AppNavi with the OEM map card, a route,
   route simulation; `can_sim.py --decoder apps/carplay/cp_hud.py --log …` records `0x115` & co. while
   screenshots record AppNavi's own arrow → table turn code ↔ arrow kind, status while guiding, units.
2. Car (`docs/40` Phase B = Excursion 18, `docs/44`: a USB capture card built 2026-12-06): confirms the HUD draws what the emulator capture predicts, and settles the
   iAP2 enum numbers from the first real session (receiver log `hud: maneuver … type n`).

## 5. Tests

* `python3 apps/carplay/test_cp_hud.py` (`CP_TEST_PY=<python2.7>` also under 2.7): parsing through the
  real wire encoding and x6's parser, kinds, distances, model states, encoder layout, profile loading,
  relay change detection / rate limit / clear / missing can0 / send errors, the demo drive, the x6
  hook body, x15_live's `hud_relay`/`hud_sim` with a fake CAN.
* `tools/excursion6/x6_carplay.py selftest`: `0x5200` only after a full identification, hook calls.
* Emulator (`SIMULATE=1` cartridge, `HUD=1`): the receiver's simulated phone has no iAP2, so
  `x15_live.hud_sim` feeds `cp_hud.DEMO_DRIVE` (looped) through the same encoding/parser into the
  relay, which writes the real `can0`; `can_sim.py` on the host sees the frames. Also stand-alone in the
  guest: `python cp_hud.py demo can0 hud_profile.txt`.

### Emulator run (2026-12-06, instance 9, overlay `hud_e2e`)

`G80_INSTANCE=9 apps/carplay/hud_emulator_e2e.sh` — 11/11: `can0` up; build; the built `lib/` on the
guest's Python 2.6; `x15_live.hud_relay()` + `hud_sim()` → 7 arrow frames + the measured idle frame on
the host (e.g. `0100000001F40030` = 500 ft); a `cansend_g80` 0x115 standing in for AppNavi is received by
the relay, the arrow re-sent, and the clear restores that sender's frame.

After the 2026-12-09 rewrite the script expects at least 7 guidance frames (kind not `08`) and the car's
own `0D00000C01F43040` for the 500 ft right turn. Run 2026-12-09 (instance 9, fresh overlay `hud_e2e`):
**11/11**, the guest's Python 2.6 sent `0D00000C01F43040` and re-sent it after the other sender's frame.

### Yield run (2026-12-09, instance 9, overlay `navi_probe`)

`G80_INSTANCE=9 apps/carplay/hud_yield_e2e.sh --boot` — 14/14, see §4.1h. It needs the OEM map card image
(`G80_NAVI_SD`) and the `navi_probe` overlay (SHIMS 5.11).

## 6. Status (2026-12-12)

| Part | State |
| :--- | :--- |
| iAP2 subscribe + hook (`x6_carplay.py`) | done, self-test; not yet on a phone |
| Relay, model, encoder, ctypes CAN socket (`cp_hud.py`) | done, host tests (Py 3 + 2.7); encoder rewritten 2026-12-09 to the car's layout (§4.1g); yields to AppNavi (§4.1h, emulator 14/14 with the real AppNavi) |
| Receiver wiring (`x15_live.py`), config (`HUD`, `HUD_METRIC`), build | done; `HUD=1` by default since 2026-12-11 (§4.1i) |
| Emulator `can0` | `docs/41` §9 shim (SHIMS R14/H15/5.8); relay E2E 11/11 (`hud_emulator_e2e.sh`) |
| AppNavi idle frame | measured (emulator) |
| HUD codes while guiding (profile) | car frames (Excursion 18, §4.1b) + engine table (§4.1f/§4.1g); the HUD drew the relay's right, slight right, U-turn `1F`, roundabout `20`, exit `11` (Excursion 20, §4.1i); other engine kinds unseen |
| Car | AppNavi's frames captured (Excursion 18); the relay's frames on the HUD and the yield to a real map route (Excursion 20, §4.1i); relay with a phone not run |
| Cluster | Excursion 22 run 2026-12-12 (docs/50 §8): no arrows on the cluster from any frame set; it shows the trip (`0x506`, §4.1j) |
| Arrival | the HUD kept a finished Google Maps trip; fixed 2026-12-12 (§4.1j), host tests only |
| Stuck arrow | MENU > Clear navi arrow + history dump (§4.1k, launcher 1.5.0); host tests only, not yet on a card |

## 7. Beyond the arrow: what CarPlay sends and where it could go (2026-12-12)

What AppNavi gives the HUD and the cluster, against what the phone sends over iAP2. Parameter names:
Apple's, from carplayd `rust/carplayd/crates/iap2-core/src/spec.rs` (read 2026-12-12). `0x5201`
RouteGuidanceUpdate has 27 parameters, `0x5202` RouteGuidanceManeuverInformation 14, and `0x5204`
LaneGuidanceInformation 4.

| AppNavi shows | Car frame | CarPlay source | Can the relay pass it on? |
| :-- | :-- | :-- | :-- |
| turn arrow, distance, 0x115 bar | `0x115` | `0x5202` 3 type, `0x5201` 10 distance | **done** (§3) |
| "approaching turn" bar | `0x123` b7 (§4.1j) | the same distance | **done 2026-12-13** (§4.1l): the HUD draws the bar only with `0x123` (Excursion 23) |
| next street name (HUD) | CAN-TP `0x49B` `F0` (UTF-16LE) | `0x5202` 4 AfterManeuverRoadName (`0x5201` 3 CurrentRoadName is the road you are on) | **done 2026-12-13** (§4.1l, `cp_tp.py`): D-Bus `LgeDBus_CANTPSendMsg`, as Excursions 22/23 did; the HUD shows it, the cluster does not. The identification's route-guidance component declares no `MaxAfterManeuverRoadNameLength` (param 30 sub-ids 2-8), so whether the phone sends names at all is for the first logged drive to show |
| trip: distance and time to the destination (cluster) | `0x506` (§4.1j) | `0x5201` 7 DistanceRemaining (m), 6 TimeRemainingToDestination (s), 5 EstimatedTimeOfArrival | **done 2026-12-13** (§4.1l): the cluster drew the Excursion 23 frame as 12.3 mi, 1:37 |
| destination name | CAN-TP `F4` (a `00` after the opcode) | `0x5201` 4 DestinationName | yes, but AppNavi sends an empty `F4` every second (all captures), which would overwrite it; not useful yet |
| speed limit | `0x1E5` b7 (mph) | **none**: no iAP2 parameter carries a speed limit | no; AppNavi sends it, with or without a route, and it shows on the HUD and the cluster (Excursion 23), **but only with the map card in the slot** (§4.1o). The relay leaves `0x1E5` alone |
| lane guidance | none known (no lane frame in any capture) | `0x5204` + `0x5201` 16-18 | no car frame to send it in |
| arrived | `0x115` `03` | `0x5201` 1 state 2, or `arrive` type at 0 m | **done**, with AppNavi's 3 s timing (§4.1j) |

Next: a phone drive with the CarPlay card's log (`hud: maneuver … type n`), to settle the enums and
whether road names come; then the relay sends `0x123` and `0x506`, plus `F0` through the MICOM. Each new
frame goes to a parked check card first, as Excursion 20 did for `0x115`. That card is Excursion 23 (docs/51).

## 8. Waze: no guidance for the car up to 5.24; arrows with a newer one (2026-12-30)

**Seen on our car (owner, 2026-12-30): with a current App Store version of Waze its turn arrows show through this relay**, with nothing made for Waze. The version number was
not noted, and whether distance and street name come as well has not been reported. The rest of this section is about versions up to 5.24.

**Waze up to 5.24 gives a CarPlay car no turn-by-turn data at all:** no street names, no arrows, no distances. The relay has
nothing to pass on, and nothing on our side can change that. Found by other projects; not yet measured in our car.

| Source | What it says |
| :-- | :-- |
| [luka-dev/mib2q-carplay-rgi](https://github.com/luka-dev/mib2q-carplay-rgi/blob/main/docs/cluster-and-rgi/THIRD_PARTY_NAV_APPS.md) | Waze 5.23 / 5.24, decompiled: it never tells iOS that it provides navigation metadata, so iOS reports SourceSupportsRouteGuidance (`0x5201` parameter 0x14) = 0 |
| [edzenis/mib2high-carplay-altscreen-rgi](https://github.com/edzenis/mib2high-carplay-altscreen-rgi) | a Waze session in a car: the same parameter was 0, and no normal `0x5202` messages came |
| [chefranov/mhi2-au37x-carplay](https://github.com/chefranov/mhi2-au37x-carplay) | "Waze sends no turn-by-turn data over CarPlay" |
| [chrzanowy/mhi2-aid-carplay](https://github.com/chrzanowy/mhi2-aid-carplay) | the released Waze: nothing (November 2026). **The Waze beta (TestFlight, December 2026) does send it**, road name included: one short test in one car |

One report goes the other way: in [issue 8](https://github.com/luka-dev/mib2q-carplay-rgi/issues/8) of the first project a user
on an iOS 27 beta saw Waze guidance once while standing still, and not while driving.

**How to tell:** `0x5201` parameter 0x13 (SourceName) names the app that guides, 0x14 is 1 when it gives guidance and 0 when it does not.
Since 1.12.0 `Documents/carplay/guidance_last.txt` has both for each app that guides, and whether maneuvers (`0x5202`) came: `guidance from "Waze", supports route
guidance: 1, route: route-set, maneuvers: yes`. We ask for both parameters in `0x5200` (§2).

**The relay needs nothing made for Waze.** It takes `0x5201` and `0x5202` from whichever app sends them and does not look at the name or at 0x14.

**The way round it** is to read the turn card off the picture, as
[ftojke/BMW-iDrive6-CarPlay-HUD](https://github.com/ftojke/BMW-iDrive6-CarPlay-HUD/pull/5) does while parameter 0x14 is 0. We have not built that.
