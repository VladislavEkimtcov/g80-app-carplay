# 56. CarPlay Siri, calls and voice apps in the car

Status (1.12.1): on by default. **On the car, 1.7.1 to 1.10.0:** holding the button opened Siri, and talking to it worked; calls worked. **1.11.0, 2026-12-28:** the hold
brought up the car's own Siri, because CarPlay and the launcher both wanted the button device (§3.1); fixed in 1.12.0 and right in the car since (2026-12-29, launcher 1.21.0). How it is built:
`specs/80_carplay.md` section 12. **[M]** measured on a car or read in the factory's own code, **[R]** from another receiver's
source (facts only, our own code), **[I]** inferred.

## 1. What the phone wants

* **Opening Siri [R]:** a command on the event channel, `{type: requestSiri, params: {siriAction: N}}`; N 1 = get ready,
  2 = button down, 3 = button up. Without `params` iOS answers 400.
* **What comes back [M]** (Siri opened on the phone): `modesChanged` with `speechMode: 1`, then SETUP of a type 100 stream:
  `audioType: speechRecognition`, `audioFormat: 16` (16 kHz mono PCM), `input: True`, `dataPort` = the phone's port for our
  microphone. It ends with TEARDOWN of type 100 and `speechMode: -1`. Our `/info` needs no change for it.
* **Phone to car [M]:** RTP payload type 100, 276-byte packets = 120 samples, big-endian.
* **Car to phone [R]:** the same packet form with the stream's *input* key (`DataStream-Input-Encryption-Key`): RTP header
  (`80 64`, sequence, timestamp in samples, SSRC), S16 big-endian, ChaCha20-Poly1305 with header bytes 4 to 11 as associated
  data, then the tag and the 8-byte little-endian counter. Test vectors: steelbrain-carplay (MIT),
  `carplay-airplay/src/rtp.rs`.
* The phone closes its music stream while Siri is open [R].

## 2. What the car does for its own voice recognition

Read in the factory's `AppVR` and in logs [M]:

* **Microphone:** `hw:1,0,3`, S16_LE, 16000 Hz, **stereo**, period 1024 frames. The first 3 reads are thrown away, then the
  **left** channel is used as plain 16-bit samples.
* **Prompts:** `plughw:0,0`, open at the same time.
* **Mixed channel:** `0x0112 01 01` on, `01 00` off; MICOM answers in about 160 ms. Without any channel the microphone was flat
  ([54](54_carplay_audio_mic_probe_card.md) §4). `08` is Bluetooth Siri; its microphone probably goes to the Bluetooth module
  [I]. **We use 01.**
* **Clock:** before it opens the microphone it sets the 12.288 MHz audio clock, `_IO('t', 27)` on `/dev/gpio_ctl`. The other
  numbers on that device reset and power hardware: **only ever send 27**.
* No echo cancelling in hardware; `AppVR` does it in software.

## 3. The button

The wheel's keys, from the factory's own table of keysyms (F1 to F7) [S]: 59 voice, 60 MODE, 61 CALL, 62 END, 63 MUTE,
64 SEEK next, 65 SEEK previous; in the emulator the real UISM takes 63 and 64 as such. The voice button: KEY 59, with a KEY 76
pulse about 0.95 s into a hold. The factory acts on 59 **down**, so a press has to be held back until it is known to be short ([54](54_carplay_audio_mic_probe_card.md) §5).

### 3.1 Who holds it (1.12.0)

One process can hold the button device (`EVIOCGRAB`); the second one gets "device busy". Since launcher 1.13.0 the launcher's helper may hold it, and CarPlay is meant to ask the launcher.
`G80_KEYS=1` tells CarPlay so, but the engine is started with the factory's `sudo`, whose `/etc/sudoers` has `env_reset` [S]: the word was lost. CarPlay started its own `cpkeys`,
which the launcher's helper had locked out, and a held button was the car's: Bluetooth Siri. The same loss took away `G80_AUDIO`, so SEEK did not know of CarPlay's sound. Now
the words go through `sudo` as an argument (spec 80 §4.1), and there is no second taker beside the launcher.

## 4. As built

MENU > `Siri on voice button`. Hold (0.5 s) = CarPlay's Siri; press = the car's own voice command. The launcher's `keydev.c` decides
(`lib/cpkeys.c` where the launcher has none), `lib/cpsiri.c` carries the sound, `cp_siri.py` runs both, `cp_snd.py` opens the channel.

| Checked in the emulator (real Xorg, UISM, AppVR, MICOM manager; 14 of 14) | Result |
|---|---|
| Short press, without us and with us | the same factory voice recognition start |
| Held 1.6 s, with MICOM's pulse at 0.95 s | the factory sees nothing; ready, down, up go to the phone; only our channel, on and off |
| A stand-in iPhone, encrypted both ways | 116 microphone packets, 0 bad; its 66 packets played, 0 lost |
| CarPlay killed in the middle of a hold | channel closed after 0.4 s, stand-in gone, the button works |
| The car's own voice command is open | the button is left to the car until it closes |
| A call (`telephony`), 1.7.0 | only channel `0x01`, open and closed; 178 packets back, 0 bad |
| Taking the button | 0.6 to 1.5 s after the start; other keys reach the factory |

The iPhone, the microphone and `/dev/gpio_ctl` were stand-ins or left out.

## 5. What a car has to show

After one try `Documents/carplay/service.log` says who had the button: `wheel: ready`, `voice button held: ours`, then `press: hold` for each hold. No `wheel: on` at all: CarPlay did not
know of the launcher (`engine start` in `carplay.log` says what it shares out). `siri_last.txt` holds the rest (events, times, levels, no sound), in this order:

1. `button: ready`: the grab works with the car's own buttons.
2. After a hold: `ask -> open`. `the phone opened no Siri stream` means `requestSiri` is not taken in this form.
3. `mic ok 16bit left`, or `14bit`. `left=` well over 5 while someone speaks: the channel brings the microphone.
4. Siri understands: `out_rms` about 1000 to 3000 during speech.
5. Siri is heard, and does not answer itself.
6. `echo cancelled delay N gone N` within a few seconds of Siri's or a caller's speech: N ms and dB. `lost` again and again: the
   canceller does not get along with this car, and the microphone stays closed while the other side speaks.

## 6. Calls and voice apps

* A call is expected as a type 100 stream, `audioType: telephony`, `input: True`, 16 kHz mono like Siri's [I]; what else asks for the
  microphone is taken the same way. A form we cannot serve is named in `siri_last.txt`.
* The echo canceller is ours, from the measured delay to the filter (spec §12.2). In simulated cabins it takes 18 to 40 dB out
  after 3 to 6 s of speech and leaves the near side in when both talk.
* **Answering from the wheel is an experiment** (`CALL_KEYS`, spec §12.4). iAP2 `0x4154` asks for call states, `0x4155` brings them (name,
  number, status, direction, id), `0x415B` accepts, `0x415C` ends [R]. Declaring the last two is what no phone was seen
  accepting; `carplayd`'s notes tell of a declaration that ended every session until the phone was plugged in again.
