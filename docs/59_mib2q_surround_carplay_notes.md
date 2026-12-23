# 59. How `luka-dev/mib2q-carplay-rgi` implements surround and Atmos CarPlay

Preliminary investigation (2026-12-23) of the public Audi MIB2Q project
`luka-dev/mib2q-carplay-rgi` at commit `ac6817a38d68e34a8e8d38f08e84f2a08644af89` (2026-12-20).
Read-only shallow clone; nothing built or run. **[P]** = reported in that repo's docs or source,
not checked by us. Companion summary of what matters for our G80 relay: [55](55_carplay_jukebox_relay.md) §5.

> **Licence note:** `mib2q-carplay-rgi` is **GPL-3.0**. Reading it for protocol design is fine;
> do not copy code into this repository. Its `apac_decoder/` port is additionally derived from a
> licensed Pioneer library and its own `docs/audio/APAC_CODEC.md` notes that it is not publishable.

## 1. Why stock CarPlay stays stereo

* **Realtime stream (type `100`) is stereo-only on the phone side.** Advertising multichannel bits
  such as `44` (PCM 5.1) or `42` (AAC-ELD 5.1.2) on type `100` was offered live and refused; the phone
  kept selecting `0x8000` (stereo) **[P]**. The repo attributes this to a phone-side feature gate
  (`ScreenSpatialAudioReceiver` / `APAudioFormatIsScreenSpatialAudioReceiver`) that no accessory
  `/info` key can flip **[P]**.
* **"Dolby Atmos on CarPlay" is a content tier, not EC3/DD+ on the wire.** The phone selects the
  Atmos rendition, renders it on-device, and sends it over the **buffered stream (type `103`)**
  using **Apple Positional Audio Codec (APAC)**: index `65` (5.1) or `66` (5.1.2) **[P]**.
* Audi's stock `libairplay.so` (210.81) does not implement stream type `103` at all, so the project
  supplies its own receiver, decoder, upmixer, driver patches, and (for 5.1.2) amplifier firmware.

## 2. The five-layer stack

### Layer 1: Custom type-103 buffered receiver (`hook/audio/audio_hook.c`)

Interposes `AirTunesServer_EnsureCreated` to swap the private HTTP request callback *before the
first accept* (`docs/audio/BUFFERED_AUDIO_PATH.md`) **[P]**:

* **Three negotiation gates** (all required; `mainBuffered` without `mainBufferedInfo` or vice versa
  makes the phone reject the session with `-16720` **[P]**):
  1. Echo `mainBuffered` in `enabledFeatures` of the control `SETUP` answer (only if the phone proposed it).
  2. Include `mainBufferedInfo` in `/info`. Setting `DCXEnabled: true` inside `mainBufferedInfo`
     marks `IsDolbyCertified`; without it, iOS downgrades the badge to generic Apple Spatial Audio
     even while streaming discrete APAC 5.1 / 5.1.2 **[P]**.
  3. Append a type-`103` entry to `/info` `audioFormats` with `audioType: "media"`, legacy
     `audioOutputFormats: 0x400000` (single AAC family), and
     `audioOutputFormatsExtended: [65, 23]` (stock 6ch external amp) or `[66, 65, 23]` (upgraded 8ch amp).
* **Type-103 `SETUP` validation & response:** checks `index ∈ {23, 64, 65, 66}`, 32-byte `shk`,
  `packetFormatAPAP = true`, `spf = 1024`, `audioType = media`. Responds with `dataPort` (`6032`),
  `audioBufferSize` (5,000,000 for AAC family, 21,168,000 for APAC; returns the max across the
  offer so codec switches fit without a new `SETUP`), `arrivalToRenderLatencyMs`, and `streamID`.
* **RTSP methods added** (absent from stock AirPlay 210.81):
  `GETANCHOR`, `SETRATE`, `SETRATEANCHORTIME`, `FLUSHBUFFERED`, and `SETMAGICCOOKIE`
  (≤16 cookies stored by ID). On pause (`FLUSHBUFFERED` + `SETRATEANCHORTIME rate=0`) they keep
  the renderer warm so resume continues cleanly into re-sent packets.
* **APAP framing and crypto (TCP `6032`, `hook/audio/apap_crypto.{h,c}`):**
  * Outer frame: BE32 inclusive length (includes its own 4 bytes).
  * Fixed 15-byte header: signed BE64 media time, signed BE32 timescale, BE24 sequence.
  * Body: `ciphertext ‖ Poly1305 tag[16] ‖ nonce[8]`, original **ChaCha20-Poly1305 (64×64, 8-byte nonce)**.
    Key is `SETUP` `shk` verbatim (no HKDF). AAD is `header[4:12]` (8 B) or `header[0:12]` (12 B);
    the receiver tries both.
  * Extension prefix: ULEB128 `(id, len, payload)` TLVs terminated by id `0`. Notable IDs:
    `2` (transport format index hint), `4`/`5` (start/end trim), `8` (`spf`), `10` (`TransitionID`),
    `11`/`12` (SoundCheck `MainLoudnessParameters` + media kind), `17`/`18` (cookie ID / inline
    magic cookie), `20` (content format index).
  * **The inline cookie (TLV `18`) is the decoder authority**, allowing per-track codec switches
    between stereo and surround without a new `SETUP`.

### Layer 2: Ported Apple APAC decoder (`apac_decoder/` → `libcarplay_apac.so`)

Documented in `docs/audio/APAC_CODEC.md` and `apac_decoder/README.md` **[P]**:

* Stock MHI2Q only has a licensed Cinemo DD+/EC3 decoder (`libNmeAudioDolby.so`, 6ch max), which
  does not decode APAC.
* The port recovers Apple's C++ APAC decoder (**396 functions, 179,120 B** plus 234 data tables)
  from a Pioneer SPHERA AArch64 library (`libSPF_CP_PlugInWrapper.so`) and compiles it for
  ARMv7/QNX 6.5 (C++11, float, no RTTI/exceptions/STL/`__thread`).
* Cookie grammar: bare `dapa` atom (or `frma(apac)` → optional `apac` → `dapa`); sync word `0x0800`
  at `dapa+12`, `GlobalConfig` at `dapa+14`. Format `65` is 33 B; `66` is 34 B.
* Differential-tested against macOS AudioToolbox (`AudioConverter` + `kAudioConverterDecompressionMagicCookie`)
  and Pioneer's original binary running natively in a `linux/arm64` container. Reported accuracy:
  1 S16 LSB on 0.005% of 24,434,688 samples (solely from `vDSP_DFT_Execute`).
* Reported cost on ARMv7 (QEMU `-icount`): ~951k mean / ~1.24M worst instructions per 1024-frame packet
  (~2.9–3.7% of one 1.7 GHz core at IPC 1.0).
* Output channel reorder (`hook/audio/spatial_downmix.c`): APAC 5.1 emits `C L R Ls Rs LFE`
  (CoreAudio tag `0x007c0006`), permuted to `L R C LFE Ls Rs`. On `external_512`, APAC 5.1.2 emits
  8ch `L R C LFE Ls Rs TFL TFR` (or folds 8→6 on 6ch amps). Stereo AAC-LC (`23`) uses Cinemo `libNmeSDK.so`.

### Layer 3: Neural stereo-to-surround upmixer (`SCENE` + `models/scene-masknet-v2/`)

Documented in `docs/audio/STEREO_TO_5_1_UPMIX.md` **[P]**:

* iOS `MediaToolbox` explicitly blocks Spotify (`com.spotify.client`) from type-103 buffered
  registration (`airplayRoute_updateAudioSessionPolicyForBuffered`), so Spotify stays on realtime
  type `100` **[P]**.
* `SCENE` uses a 1024-sample STFT (256-sample hop) plus a 348,684 B neural mask/vocal-split net
  (`scene_masknet_v2.bin`, ~3.25M ARMv7 NEON instructions per 512-frame control) running on a worker
  thread. It steers centred vocals to C (with a section gate for distorted guitar walls), protects
  drums/bass, moves eligible off-centre instruments to Ls/Rs with decorrelation, adds LFE assist,
  and applies a modeled cabin limiter/guard.
* On upgraded 5.1.2 amplifiers, it can optionally synthesize front height channels (`Height effect`:
  Off / 0 / +3 / +6 dB).

### Layer 4: Head-unit audio driver, ACDB, and SAD patches (Audi MIB2Q-specific)

Documented in `docs/audio/DISCRETE_5_1_ROUTING.md`, `docs/stock-patches/deva-ctrl-qc.so.md`, and
`deploy/binpatch/binpatch.py` **[P]**:

* **6ch (`deva`):** patches `deva-ctrl-qc.so` (`mpl5_dio_ent`) from 2 to 6 voices (`0x4800` frag,
  `0x2d000` buf) so early CSD attach matches PCM6, and patches `CQNXSoundIF::createMetadata` to
  announce `ASAD = 0xfc` / 24-bit.
* **8ch (`deva_512` + `acdb_512`):** expands `mpl5_dio_ent` to 8 voices (`0x6000` frag, `0x3c000` buf,
  map `{1,2,3,6,8,9,12,14}`) and expands Qualcomm `Speaker_cal.acdb` device 78
  `AFE_PARAM_ID_PORT_SLOT_MAPPING_CONFIG` from 6 to 8 TDM slots (adding slot offsets `20, 23`).
* Internal-amplifier cars are gated back to stereo (`AUDIO_AMP_MODE=internal`) because RCC `MIBRoot`
  routes connection `162` to a 4-byte (2ch) MOST source rather than the 26-byte external-amp sink.

### Layer 5: Patched B&O J525 external amp firmware (Audi-specific, discrete 5.1.2)

Stock J525 firmware exposes 8ch MOST sink `0x32` as rear 7.1 (`0x13/0x14` = Back Left/Right of Center),
not heights. `tools/patch_amp_512_swup.py` builds a flashable SWUP (`amp_upgrade_SWUP/`) for
`AMP16bAPN` / `AMP16qAPN` **[P]**:

* **V850 MCU:** remaps MOST labels `0x13/0x14` → `0x0D/0x0F` (`TFL/TFR`), hooks gain control (true
  `-100 dB` height mute at 3D Off; 0 / +3 / +6 dB in Bank 2), removes matrix crosstalk while keeping
  the stock `Bus_LFE` subwoofer crossover, flattens `C4AB7` loudness, and adds `+1719` samples
  (35.81 ms) delay on `TFL/TFR` to time-align heights to `FL/FR`.
* **SHARC ADSP-214xx SPI DSP stream:** reorders the graph `[deint44, deint45, first_b]`, narrows
  Symphoria `LCNTR` 5→3 so it ignores the discrete height slots, and injects a free-SRAM VISA hook
  that copies post-EQ ports `36/37` → height ports `40/41` and zeroes `36/37`.
* **SWUP signing:** recalculates V850 CRC-16/CCITT-FALSE and signs `metainfo2.txt` with a
  Bleichenbacher '06 (`e = 3`) Hensel cube-root signature forgery against MHI2's 1024-bit RSA key
  (CRLF salt placed before `MetafileChecksum` so both RCC checks pass).

## 3. What applies to our G80

* **Reusable (design only):** Layer 1 (type-`103` receiver: `enabledFeatures`, `mainBufferedInfo`
  with `DCXEnabled`, `audioFormatsExtended`, `audioBufferSize`, RTSP rate/anchor/cookie methods,
  APAP ChaCha20-Poly1305 with `shk` and inline-cookie TLV parsing) and the framing knowledge around
  APAC (`dapa` cookie layout, channel order `C L R Ls Rs LFE`, macOS `afconvert` / AudioToolbox
  oracle for testing a clean-room decoder).
* **Open question for us:** whether our unit's Atom CPU can afford an APAC decoder alongside live
  video and AC-3 encoding (AAC 5.1 decode + `ffenc_ac3` encode together took ~24% of one core alone,
  [55](55_carplay_jukebox_relay.md) §5), or whether format `39` (AAC-LC 5.1) works on our phone.
* **Not applicable:** Layers 3–5 (`deva`, `ACDB`, `MIBRoot`, J525 V850/SHARC, BB'06 SWUP) are
  specific to Audi MIB2Q and Qualcomm/B&O hardware. Our G80 path sends stereo-framed IEC 61937 AC-3
  over `hw:0,1` on source `0x61` ([55](55_carplay_jukebox_relay.md) §5).

## 4. Minor inconsistency noted in the source repo

`docs/audio/APAC_CODEC.md` still has an older note stating that index `66` (5.1.2) is "unmeasured"
and folded to 6ch, whereas `README.md`, `docs/audio/DISCRETE_5_1_ROUTING.md`, and
`docs/audio/DOLBY_ATMOS.md` report discrete 8ch 5.1.2 confirmed in-car with the patched J525 firmware.
