# 55. CarPlay sound as the car's Jukebox source, and the CarPlay tile

Status (CarPlay 1.7.0): the relay, directions over the radio and the tile are built, off by default. **First drive
2026-12-23 (1.7.1):** the tile shows and opens CarPlay; SiriusXM stays silent after a direction, a news readout or Siri
([54](54_carplay_audio_mic_probe_card.md) §10; not fixed yet).
Measurements behind it: [54](54_carplay_audio_mic_probe_card.md). How it is built: `specs/80_carplay.md` sections 11 (relay)
and 13 (tile). **[M]** measured, **[S]** read in factory source or symbols, **[R]** from a working open receiver (`carplayd`),
**[I]** inferred.

## 1. The steps

1. **Music as the Jukebox source, with the Maps voice mixed in** (built). Source `0x61`, `hw:0,1`, 48 kHz stereo. While the
   phone's music plays, its Maps voice is mixed into the same stream in software and the music is lowered under it. No
   mixed channel is opened, so nothing is cut. With it goes the `Title · Artist` line on the cluster.
2. **Maps voice over the radio** (built, 1.7.0): channel `0x00`, the car map's own (`0x2A` up to 1.7.1), and `plughw:0,0`, with its own switch, `Directions over radio`.
   The radio was silent, not lowered, while a direction is spoken; not yet tried with the car's `Navigation Volume
   Priority` ticked ([54](54_carplay_audio_mic_probe_card.md) §8, §9).
3. The factory map's own channel, `0x00`: **the next step** for 2. MICOM lowers the source and brings it back by itself
   there, and only there ([54](54_carplay_audio_mic_probe_card.md) §10). To be proven with our own sound.

MUTE on the wheel is the car's own (CarPlay used it from 1.7.0 to 1.8.0). Each voice has its own switch: `CarPlay
directions` in CarPlay's menu, and the voice button in the car map's volume pop-up (spec §11.6).

Calls: [56](56_carplay_siri.md) §6.

## 2. What the phone sends

| Fact | Source |
| :-- | :-- |
| Spoken directions: stream type 101, `audioType default`, PCM 48 kHz stereo, 1452-byte packets | [M] |
| Siri: stream type 100, `speechRecognition`, 16 kHz mono, `input: True` (it wants a microphone) | [M] |
| `duckAudio` `{durationMs: 500, volume: -13.98}` before a prompt, `unduckAudio` after: when and by how many dB to lower the music | [M] |
| Music: stream type 100, `audioType media`, PCM 48 kHz stereo over a cable; closed while Siri or a call uses type 100 | [R]; not seen by us yet |
| Samples are big-endian over a cable | [R]; the receiver also checks it itself |
| Song: `0x5000` with a list of wanted fields (an empty request is ignored); reply `0x5001`: group 0 = item (1 title, 4 duration ms, 6 album, 7 track number, 12 artist), group 1 = playback (0 status, 1 elapsed ms, 7 app) | [R] |

## 3. Rules for the source switch

* The car's own source is read from the MICOM lines of `/log_data/log/log.log`. **No known source, no switch.** Gap: once the
  log has rotated past the last `0x0110` line the source is unknown, even with the radio playing. The `0x0212` reply may
  close it ([54](54_carplay_audio_mic_probe_card.md) §3, [I]).
* A disc (`0x20` to `0x23`) is never switched away from.
* The factory repeats its own source when its voice recognition or Siri closes. That is not the driver choosing: take the sound
  back. A **different** source is the driver choosing: let go, and pause the phone.
* The program that switched also switches back, also when CarPlay crashes (its input closes).
* Nothing on the car is written; everything ends with the session.

In the emulator, with the real UISM and MICOM manager and a pretend phone sending encrypted sound:

| Checked | Result |
| :-- | :-- |
| Music starts | source `0x61`, then sound |
| Silence | back to the car's source |
| RADIO pressed while CarPlay plays | let go within 0.1 s, Pause sent to the phone, nothing given back |
| Receiver killed | text cleared, source given back by the helper, no process left |
| Directions with the car's source playing | only `0x00` (1.7.0: `0x2A`) opens and closes; no `0x0110` |
| MUTE pressed or held, also during a direction | the factory's own F5 |
| SEEK with our source, and without | the phone's; the factory's F6 |
| A 43-character song | one window a second to the cluster's text line, cleared at the end |

**Trap:** the unit's ALSA library writes debug lines to `aplay`'s stderr, 24 KB a second. In a file in `/tmp` that filled the
20 MB RAM disk in about 14 minutes (1.4.x; fixed in 1.5.0). Send it to `/dev/null`.

`0x61` held 92 s on a car without being taken back [M].

**The cluster's Jukebox frame** `0x114`, from the factory's `SendClusterData_Progress` [S]: 64 bits, most significant first:
operation (7, `7B`), area (4, 7), preset (5, `1F`), track (16, `FFFF` = none), second (6), minute (7), hour (6), frequency (9,
`1FF`), disc (4, `F`). The unit sends it once a second while a song plays.

**The text alone is not shown** [M: owner, drives up to 2026-12-27; `music_last.txt`]: 204 texts on `0x4E2` without the state, and the
cluster kept the old input. The state has to name the Jukebox first (spec §11.8).

**Drawing the car's own source again** [S, M]: UISM's event 6025 `EVT_UPDATE_CLUSTER` (command 5, display 5) makes the app that gets it send
its state and text. In the car logs UISM sends it to `XMAUDIO`, `AVP`, or with no source on to `APP_NONE`.

**Only a car can show:** whether the iPhone opens a `media` stream, how the cluster shows the line and the time, how loud a
direction is on `0x00`, and how much of the car map's voice slips out before it is closed.

## 4. The tile in Home > Media

The factory menu has a Jukebox tile, hidden while no music is stored on the unit. Read at run time by `AppHomeMenu` [S]:

| Part | Where |
| :-- | :-- |
| Label | `STR_HOME_AUDIO_JUKEBOX` in `DHAVN_AppHomeScreen_{en,es-na,fr-na}.qm` |
| Icon | `/app/share/images/AppHome/2dep/icon_2dep_juke_audio_{n,p}.png` (109x109), `_f.png` (158x158) |
| Shown or not | event `EVT_MEDIA_ENABLED` (900); the Jukebox flag is byte 28. The handler does not look at who sent it |
| Tap | `EVT_KEY_SOFT_AVP` (190), source 3, command 70, to UISM |

Found in the emulator [M]:

* **It comes and goes at our command, also while the menu is open**, with one D-Bus call: `ReceiveEvent((900, 1, 3, -1,
  payload), 5)` to `com.lge.car.afw.app3`, path `/event`. The last number must be **5**; 0 and 1 are taken without an error and
  ignored.
* **Copy the car's own last message and change only byte 28.** The payload is 60 bytes, not the 56 of the debug source; a
  message of zeros removes the "Sounds of Nature" tile. UISM sends its own from time to time, which hides ours: send it again.
  The menu also logs every field, enough to rebuild the message.
* **A tap is ours to use.** With no stored music UISM does nothing with it, so a listener can open CarPlay.
* **Trap:** when the tile appears while the menu is on screen, the menu sends the same 190 by itself within 0.6 s (the
  factory's autoplay). Ignore it for a second after showing.
* Event 8 (`EVT_LANGUAGE_CHANGED`) with the current language makes the menu read its label file again. Icons are read each time
  the tile is drawn.
* A passive listener that sees calls meant for others must return HANDLED, or libdbus answers them with an error.

**No factory file is changed.** RAM copies are laid over the icons and, for about a second, over the label file
(`mount --bind`), and are gone after a restart. An overlaid file cannot be replaced or removed ("Device or resource busy"),
which would make a factory update fail; so the overlays go as soon as an updater runs, and are never made during one. 23 of
23 emulator checks passed.

The cluster draws its own Jukebox icon, so that one cannot become a CarPlay icon [I].

## 5. Surround and Atmos: the buffered stream (not built)

Read 2026-12-23 in the public notes and source of `luka-dev/mib2q-carplay-rgi` (Audi units, 5.1 and 5.1.2 working in a
car; deeper notes in [59](59_mib2q_surround_carplay_notes.md)) and `shihabal3amri/DiPlay` (AAC stereo working in a car). **[P]** = theirs, not checked by us. Both are GPL-3.0: read, do not copy.

* The normal music stream (type 100) is stereo PCM whatever the receiver offers: PCM 5.1 and AAC-ELD 5.1.2 were offered on it and the phone
  chose stereo [P]. Surround travels only in **type 103**, "main buffered audio": TCP, sent well ahead of time, the car keeps the clock.
* **Three things switch it on, all or none** [P]: `mainBuffered` in the session SETUP answer under the key **`enabledFeatures`**;
  `mainBufferedInfo` in `/info` (may be empty; `DCXEnabled: true` unlocks the Dolby Atmos badge / certification flag); an `audioFormats` entry `{type 103, audioType media, audioOutputFormats 0x400000,
  audioOutputFormatsExtended [65, 23]}`. The feature without the `/info` key, or the reverse, makes the phone drop the session.
* **Trap in our receiver:** it answers `mainBuffered` under `features`, a key the phone does not read [P]. That is why nothing
  happens and why our sessions live. Do not correct the key alone: without `mainBufferedInfo` CarPlay would stop connecting.
* Formats [P]: 23 = AAC-LC stereo, 39 = AAC-LC 5.1, 65 = APAC 5.1 (Apple Positional Audio Codec), 66 = APAC 5.1.2. Atmos songs came as 65 on 6ch amps and 66 when offered as `[66, 65, 23]` on upgraded 8ch amps.
  40 (AAC-LC 5.1.2) alone was declined; nobody has reported offering 39. Without 23 in the list, stereo songs are skipped.
* Per packet: ChaCha20-Poly1305 with the key `shk` from SETUP. Requests to answer: `SETRATE`, `GETANCHOR`,
  `SETRATEANCHORTIME`, `FLUSHBUFFERED`, `SETMAGICCOOKIE`. We answer 501 to unknown ones.
* Apple Music uses it. Spotify does not [P]; it stays on type 100.
* An open APAC decoder exists since November 2026: https://github.com/SakuzyPeng/MacinDecode-APAC-Core (Rust, MIT, 5.1), not tried by us yet.
  ffmpeg's `apac` is another codec; the Audi project's comes from a licensed Pioneer library
  and is, in its own words, not publishable.

**The car's side of it works** (measured on the car, 2026-12-23, from files, without a phone): the amplifier decodes AC-3 5.1 and DTS 5.1,
packed as IEC 61937 at 48 kHz, from `hw:0,1` on source `0x61`, with or without the S/PDIF "not audio" flag. The unit's own GStreamer
turns AAC 5.1 into AC-3 (`faad`, `ffenc_ac3`; name every channel's position in the caps, or the speakers are mixed up) for about 24 %
of one Atom core, and that plays right too. So format 39 would need no new decoder; 65 would.

**What the iPhone picks** [M] (car, 2026-12-23, iOS 26.5, a 5.1 AAC file in the Files app): offered `[39, 23]` it sent AAC stereo (23), offered `[65, 23]`
it sent APAC 5.1 (65). So a decoder is needed. The open work is in [TODO.md](../TODO.md).
