# 54. Sound and microphone of the head unit: what a car measured

Status: measured on a car in December 2026 with a guided card, run twice. The relay built on it is in
[55](55_carplay_jukebox_relay.md), Siri in [56](56_carplay_siri.md).
**[M]** measured on a car, **[O]** heard by the person in the car, **[S]** read in factory source, debug symbols or code,
**[I]** inferred. Unit: DH, USA, software `10.031`, kernel 2.6.37.

## 1. Why not a pretend iPod

The factory plays an iPod only after four checks: an Apple USB device in the right configuration on the port, its `hidraw`
node plus Apple's authentication, a sound device whose parent is that USB device, and a chain of events between three
factory programs. During CarPlay the port is in device mode, and the kernel has neither `uhid` nor `dummy_hcd`. The factory's
own audio router only copies one ALSA device to another. So we write to the sound device ourselves and tell MICOM which
source plays.

## 2. The devices

| ALSA device | What it is |
| :-- | :-- |
| `hw:0,1` | main sound, digital, 48 kHz stereo, one user at a time. Never busy in our runs [M] |
| `plughw:0,0` | prompts, mixed over the main sound; the factory voice recognition opens it per prompt (period 2048, buffer 8192) [M] |
| `hw:1,0,3` | the cabin microphone, used by the factory voice recognition (`AppVR`) [S][M] |
| `plughw:1,0`, `hw:1,0,0` | **never open**: hung a process for good, not killable |
| `hw:0,0` capture | refuses (`Invalid argument`), no substitute for the microphone [M] |

The unit has `aplay`, `arecord`, `amixer`, `fuser` and `setsid`, but **no `timeout`**: a helper needs its own deadline, its own
process group, and must give up on a process that hangs in the kernel.

## 3. Telling MICOM

D-Bus service `com.lge.car.micom`, object `/`, interface `com.lge.car.micom.audioif`, call `ProcessAudioControlMessage`: the
first argument is the command, the others are bytes. There is no check of who calls [S]. Every frame shows up in
`/log_data/log/log.log`.

| Command | Bytes | Measured |
| :-- | :-- | :-- |
| `0x0110` main source | `[source, mute]` | acknowledged in 107 to 119 ms; the factory did not take `0x61` back during a 92 s hold |
| `0x0112` mixed channel | `[channel, on/off]` | acknowledged in 154 to 165 ms (`0x01`, `0x2A`), 511 to 524 ms (`0x08`) |

| Main source | | Mixed channel | |
| :-- | :-- | :-- | :-- |
| `0x10`, `0x11` | FM | `0x01` | the car's voice recognition [M] |
| `0x12` | AM | `0x02` | Bluetooth phone [M] |
| `0x31` | USB music: heard [O] | `0x06` | iBox bell [M] |
| `0x41` | iPod: acknowledged, **not heard** [O] | `0x08` | Bluetooth Siri [M] |
| `0x61` | Jukebox: heard [O] | `0x2A` | Bluetooth text-to-speech [M]; the header's `9` is out of date |
| `0x20` to `0x23` | CD/DVD: never switch away without clearing the S/PDIF loop-through first [S] | `0x00` | the factory map's voice [M] |

Rules that follow:

* **No known source, no switch.** Read the car's own source from the log first, or there is nothing to go back to.
* **The factory repeats its source.** When its voice recognition or Bluetooth Siri closes, UISM sends `0x0110` with the car's
  current source [M]. Whoever plays has to notice and take the sound back, or let go.
* **The volume knob follows the open channel.** With `0x2A` open it changes that channel only, and the level stays for next
  time [M].
* **Prompts over FM:** heard [O]. The radio went silent under our own beeps, but kept playing under the car's guidance
  voice (§8). Why is open.
* **The current source without a `0x0110` line** [I]: the reply to `0x0212` (`82 12`) looks like a list of recent sources,
  latest first (`b0 31 10 ...` with XM on; `10 61 b0 31 ...` after XM, FM, Jukebox, FM). If that holds, it gives a source to
  go back to when the log no longer has a `0x0110` line.

## 4. The microphone

* `hw:1,0,3` works beside `plughw:0,0`. Read it the factory way ([56](56_carplay_siri.md) §2): **stereo**, left channel,
  plain 16 bits [M]. (Recorded as mono the samples had looked like 14-bit numbers; that reading is not needed.)
* **It needs an open mixed channel** [M]: with none open the left channel stays flat (RMS 14); with `0x01` open spoken words came through at RMS 1400 to 1900, peaks past ±29000 with nearly 1600 samples beyond the 14-bit range, none clipped. The
  right channel stays silent.
* **No echo cancelling in hardware** [M]: the car's own tone is in the recording.

## 5. The voice button

KEY 59 on `/dev/input/micom/buttons`, down and up. During a hold a KEY 76 pulse comes after 0.91 to 1.01 s. The factory starts
its voice recognition on 59 **down**, and Bluetooth Siri on 76 [M]. So a program that wants the hold has to keep the press
back until it knows. That works without patching: `EVIOCGRAB` on the buttons plus a `uinput` device in front of Xorg, which
opened such a device in 111 to 221 ms and let go of it again [M]. The kernel drops the grab when the program dies.

## 6. The factory map's voice

Its mute is separate from its volume, and easy to miss [S]:

* The speaker icon on the map looks normal while only the **voice** is muted; it shows "muted" only when voice and sound
  effects both are.
* The `+`, `-` and the slider change the volume and leave the mute on. So does `Mute Navigation Guidance` in the sound
  settings, which is about the steering wheel's MUTE key.
* It is cleared by the voice row of the pop-up behind the `NAVI` speaker icon, by the voice command `Turn Guidance On`, or
  by resetting the navigation settings.
* **The button is a silver head in profile, looking right**: with sound waves = the voice speaks, crossed out in red = muted.
  The bell beside it is the sound effects' own [S]. The pictures are `icon_volume_n` / `_s` and `icon_mute_n` / `_s` (bell:
  `icon_volume02_*`, `icon_mute02_*`) in `eXUI8.exats` inside the map card's `DH_20NA.expkg`: a list of names with x, y,
  width, height, then one zlib-packed 2048 x 2048 RGBA sheet.
* **AppNavi logs the state** at its start and at every press [S]: `Profiles SetAppliance No TemporyMutestate
  m_Config.Navi.mute_guidance [1] [0] !!`. First number the voice, second the sound effects, 1 = muted. CarPlay's
  directions do not depend on it (spec 80 §11.6).
* **It is saved** in `/navi_data/UserData/NA/ConfigSetting.dat` (1497 bytes; right after a start only
  `ConfigSetting_CRC.dat` is there): byte `0x79` the voice, `0x8d` the sound effects, a checksum in the last two
  (emulator, the car's own AppNavi).
* **By D-Bus:** AppVR's `Turn Guidance On` / `Off` is the signal `com.MnSOFT.NaviVRComm.FROM_VR_TO_NAVI` with the bytes
  `03 01` / `03 00` on the session bus. AppNavi changes both mutes, logs and saves at once (emulator). CarPlay does not
  send it.
* The map screen itself did not open in the emulator then ([43](43_carplay_hud_relay.md) §4.1a, solved 2026-12-30), so the button was not pressed
  there: its code runs the same routine that logs [S].
* **`Mute Navigation Guidance`** is a fixed 10 s: UISM starts a single timer (`TimerManager::TimeoutNaviTTSMute`, 10 000 ms, in the
  code, no setting for it) when MUTE is pressed while guidance speaks, and the setting's own text says "will mute guidance for
  10 seconds". CarPlay's own switch on the same button: spec 80 §11.6.
* A prompt on demand, with a route set: press `MAP` while the map is showing, or tap the `NAVI` speaker icon.
* The voice is the factory voice recognition's text-to-speech [M]: AppNavi logs `TTS data : <the sentence>`, AppVR plays it
  on `plughw:0,0`, and the map opens mix byte **`0x00`** (`0x0112 00 01`, then `00 00` after `NAVI_TTS_PLAY_END_NOTI`).
  Every spoken sentence is therefore in the system log as text. AppVR ends each with `AUDIO OUT END [ERROR]`, also those that
  were heard in full [M]: not a failure.
* The voice button (`OnHandlePTTKey`) opens `0x01`, not `0x00`; do not take it for the map.

## 7. Emulator limits

QEMU's sound card has no `hw:0,1`, and opening card 1 hangs the program (g80-platform `emulator/SHIMS.md`). Everything about
levels, `hw:0,1` and the microphone can only be learned in a car.

## 8. Measured over FM and with long playback

* **Our beeps silenced FM** [O]: with `0x2A`, `0x01` and `0x00` the radio was gone during the beep and came back after.
  This is not a rule for every open mix channel: see the car's own voice below. The map's voice mute (§6) made no
  difference: heard, and FM silent, in one run with it on and in one with it off (Excursion 28).
* **`0x0110 0x61` held 92 s** without the car taking the source back; the source returned to FM after [M].
* With FM on, MICOM sends the RDS station name in `0x8323`.

* **The car's `Navigation Volume Priority` was most likely unticked**, so the cuts do not show that the radio can only be
  cut. The box is in Settings > Sound > Guidance: "Lowers all other audio volumes when Navigation prompts are playing" [S].
  AppSettings calls it `volumeRatioNavi`, 0 = ticked, 2 = unticked [S]. It is MICOM's audio setup value 9 (`eVolumeRatio`
  in `DHAVN_QRPMClient.h`): set with `0x0114 09 <value>`, read with `0x0210`, tenth byte of the `0x8210` reply [S]. Every
  reply in the car logs up to 2026-12-03 has 2 [M]. It was not read on the day of the measurements above.
* **The car's own guidance voice over FM** (2026-12-22) [M]: right after a route was set it said "The route guidance will
  start now." by itself, and the next sentence after a press of MAP. Each time: `0x0112 00 01`, acknowledged in 235 to
  252 ms, AppVR opens `plughw:0,0`, speaks, closes, `0x0112 00 00`, acknowledged in 109 to 122 ms. FM was the source
  (`0x8212` starts with `10`, RDS names kept coming). **Nothing else goes to MICOM**: no mute, no volume, no `0x0110`.
  **FM kept playing without interruption while it spoke** [O]. Our beep on `0x00` about a minute later, with the same
  `0x0112` frames, silenced FM. So the channel byte alone does not decide it. One difference seen in the log, not tested
  as the cause: between the two the radio screen was opened (`0x0190 03`), the tuner was moved (`0x0120`), and the first
  byte of the `0x8202` reply went from `01` to `03`.
* With the guidance voice muted, MAP reaches AppNavi (`doMapkey`) but no channel opens and no `TTS data` line appears [M].
* `0x8310 <channel> <level>` reports a turn of the volume knob; `0x4e` came while `0x61` was playing [M]. In `0x8211` the
  third byte is the map voice's volume (`nNavi`) [S].

## 9. Still open (car only)

**Does our own sound on `0x00`, from a clean start, lower the source like the map's voice (§10)?** The beep on it in
Excursion 28 came right after beeps on `0x2A` and `0x01` that had been closed without giving the source back.

**What does `Navigation Volume Priority` change?** Try the same with it ticked; it may count for `0x00` only.

The microphone while the USB port is in device mode (same chip).

## 10. Who gives the source back

**MICOM does not bring the source back by itself after most mixed channels; UISM asks for it.** [S]: UISM's
`MixedAudioPathChange` (`UIStateManagerDaemon`, 0x812c564, firmware 9.2 USA) notes on the close of any channel except
`0x00` (map) and `0x70` that the source has to be sent again. [M]: in all 9 closes in the car logs it then sent
`0x0110 <the source that was on> 00`, 1 to 24 ms after `0x0112 <channel> 00`: after `0x01`, `0x02`, `0x06`, `0x08` and
`0x2A`, never after the map's `0x00`.

* For the map's `0x00` MICOM lowers the source and raises it again itself: that is why FM went on under the car's voice (§8).
* **CarPlay up to 1.7.1 closes `0x01` (Siri) and `0x2A` (directions) without that second line.** FM came back anyway [M].
  SiriusXM did not (2026-12-23) [O]: silent after CarPlay's Siri, a news readout and each direction, until the voice button was
  pressed and cancelled. That press makes UISM close `0x01` its own way, second line included.
* So: after closing a mixed channel other than `0x00` or `0x70`, send `0x0110 <what is on now> 00`. "What is on now" can be
  `0x61`, when an app plays through the Jukebox source: resending the car's own source then would end its music.
* A prompt over the car's source belongs on `0x00`. Not yet proven with our own sound (§9).
* **A source chosen by voice** [M: emulator, the real UISM, AppVR's own message, 2026-12-24]. The car's voice command always ends with
  `01 12 01 00`, then `01 10 <source that was on> 00`: cancelled, timed out, or "SiriusXM" while SiriusXM was on already. For an app
  that plays over SiriusXM these look alike, and it must stop for the last one only. The unit's log tells them apart: before the
  channel closes, UISM writes `OnHandleVehicleVRCommand C[n]` when AppVR sent a command. `n`: 100 change the source, 105, 108 to 114,
  117, 118, 122 to 127 a station, channel or song; 101 to 104, 106, 107, 115 and 119 to 121 choose no source (AppVR's `COMMAND_ID_T`).
  Seen in the car on 2026-12-23 with CarPlay 1.8.0: over SiriusXM the sound was taken back, over FM it was let go [M] (docs/47 §11).
* **After 1.7.1 CarPlay does both** (spec 80 §11.6, §12): Siri's and calls' `0x01` is followed by the source, directions use
  `0x00`. **In the car (2026-12-23, CarPlay 1.8.0) SiriusXM comes back after Siri, news and music** [O].
