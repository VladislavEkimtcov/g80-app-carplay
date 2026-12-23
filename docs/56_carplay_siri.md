# 56. CarPlay Siri from the steering-wheel voice button

Status (built in CarPlay 1.5.0): **off by default, proven in the emulator, not yet on a car**. How it is built:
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

KEY 59, with a KEY 76 pulse about 0.95 s into a hold. The factory acts on 59 **down**, so a press has to be held back until it
is known to be short ([54](54_carplay_audio_mic_probe_card.md) §5).

## 4. As built

MENU > `Siri on voice button`. Hold (0.5 s) = CarPlay's Siri; press = the car's own voice command. `lib/cpkeys.c` decides,
`lib/cpsiri.c` carries the sound, `cp_siri.py` runs both, `cp_snd.py` opens the channel.

| Checked in the emulator (real Xorg, UISM, AppVR, MICOM manager; 14 of 14) | Result |
|---|---|
| Short press, without us and with us | the same factory voice recognition start |
| Held 1.6 s, with MICOM's pulse at 0.95 s | the factory sees nothing; ready, down, up go to the phone; only our channel, on and off |
| A stand-in iPhone, encrypted both ways | 116 microphone packets, 0 bad; its 66 packets played, 0 lost |
| CarPlay killed in the middle of a hold | channel closed after 0.4 s, stand-in gone, the button works |
| The car's own voice command is open | the button is left to the car until it closes |
| Taking the button | 0.6 to 1.5 s after the start; other keys reach the factory |

The iPhone, the microphone and `/dev/gpio_ctl` were stand-ins or left out.

## 5. What a car has to show

After one try `Documents/carplay/siri_last.txt` holds the answers (events, times, levels, no sound), in this order:

1. `button: ready`: the grab works with the car's own buttons.
2. After a hold: `ask -> open`. `the phone opened no Siri stream` means `requestSiri` is not taken in this form.
3. `mic ok 16bit left`, or `14bit`. `left=` well over 5 while someone speaks: the channel brings the microphone.
4. Siri understands: `out_rms` about 1000 to 3000 during speech.
5. Siri is heard, and does not answer itself.

**Not built:** phone calls over CarPlay. The same two-way path would carry them, but there is no echo canceller for it, so the
other side would hear itself.
