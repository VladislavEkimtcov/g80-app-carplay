# 46. CarPlay reference repos: can any of them give a live iPhone?

Question (owner, 2026-12-06): the repos in `directions.md` include one with an iPhone simulator. Could it give a genuine CarPlay session instead of a pre-recorded video?

Short answer: **no simulator here makes the CarPlay picture.** The picture is drawn by the iPhone's own CarPlay software, and only a real iPhone with a CarPlay-capable pairing can produce it. The `carplay-sim` crate replays video bytes the caller supplies. It is a protocol peer for testing a receiver, not a source of genuine CarPlay UI. Two repos are still useful as references.

Checked 2026-12-06 by shallow clone (read only, nothing built or run):

| Repo | Commit / pushed | License | What it is | Use for us |
| --- | --- | --- | --- | --- |
| `steelbrain/carplay` (`ebcf664`, 2026-11-28) | Rust, MIT | Wireless receiver for Linux/Android. Its `crates/carplay-sim` is a simulated iPhone for integration tests. | Receiver-side test peer and protocol reference. Not a picture source. |
| `f-io/LIVI` (`2e17ec1`, 2026-12-06) | Rust, GPL-3.0 | Head unit with CarPlay wired (USB) and wireless. | Closest reference for our **wired** path. Not a phone simulator. |

## 1. steelbrain `carplay-sim`: what it actually does

- `crates/carplay-sim/src/lib.rs` (927 lines): `ControlClient` (pairing, `/auth-setup`, SETUP, RECORD, commands), `EventClient`, `ScreenSender`, `AudioSender`, `TunnelClient`. The phone side of the **AirPlay/HAP** session.
- `ScreenSender::send_frame(data, timestamp)` takes **H.264 bytes from the caller**. The simulator generates no picture. Feeding it a recording gives the same result as our current replay of a recorded stream, just with a live protocol session.
- It is **wireless** (Bluetooth RFCOMM plus Wi-Fi). Its MFi step uses a **software dev identity** (`carplay-mfi`, "Software MFi coprocessor"). Real iPhones refuse that identity in the iAP2 step, so it cannot stand in for a real phone on any path.
- Value to us: a second, independent implementation of the receiver-side message flow (`phone.rs` walks pair-setup, pair-verify, the MFi signature check, SETUP, RECORD, `requestUI`/`forceKeyFrame`, and the iAP2 tunnel). Its test suite could check our receiver's message order. Our Python receiver (`tools/excursion8/x8_receiver.py`) and the on-car x8 and x14 runs already reach the same steps with a real phone.
- Not a fit for the emulator without work: it expects a TCP peer over Wi-Fi, and our car path is USB NCM with the MFi chip. It could run over the emulated `ncm0` link, but that is untested.

## 2. f-io LIVI: the wired reference

- Head unit (receiver) in Rust. Its README states: wired CarPlay works on any USB port, and the MFi coprocessor is required. Our 2.0B chip is already accepted by the iPhone (excursion 6, `docs/13`).
- Relevant files: `native/crates/iap2-wired/src/` (`carkit.rs`, `usbmuxd.rs`, `remote.rs`, `mac_network.rs`), `native/crates/iap2-usbmux/src/ncm/` (`tunnel.rs`, `linux.rs`), `native/crates/iap2-mfi/src/ncm.rs` (coprocessor over a TCP helper with `OP_GET_CERT` and `OP_SIGN`), `native/crates/iap2-csm/tests/oracle.rs` with `vectors.txt` (message-codec test vectors), `native/crates/livi-cp/src/iap_tunnel.rs`.
- It has **no iPhone simulator**. A grep for "simulat", "mock" and "fake iphone" found only unrelated hits (UI strings, GNSS, vendored fonts).
- Licence is GPL-3.0. Reading it for design is fine. **Copying its code into this repo would make the repo GPL-3.0**, so do not copy code without an owner decision.

## 3. Not checked here

`lvalen91/carplayd`, `youcci/playport`, `usenocturne/iap2-rs`, `HaToan/carplay-wifi-extractor`, `aur3l14no/accessory-location` and the Wireshark gist were not cloned. Their descriptions are from `directions.md` and GitHub metadata. `carplayd`'s `docs/02_USB_FLIP_SOLVED.md` (wired USB role flip) and `accessory-location` (MFi-v3 ECDSA challenge) are the two to read first if the wired path needs more detail.

## 4. Real options for a "genuine" test picture

1. **Live real phone** (the only source of genuine CarPlay UI): the car run already does this. For bench work, a real iPhone can plug into a USB port on the car or a bench head unit.
2. **Recorded real session as a fixture**: excursion 8 already captured a real iPhone CarPlay session (125 s, 13.6 MB H.264 High 1280x720, decoded to the real home screen). That is genuine iPhone output, reusable to test the decode and show chain offline. It is still a recording.
3. **Protocol simulator + recording** (`carplay-sim` or our own `tools/excursion8` replay): tests the session logic, not the picture.

Not verified here: whether Xcode's Simulator CarPlay window could supply a genuine CarPlay screen to a Mac capture. That needs the CarPlay app entitlement, so it would not show the home screen. Treat it as unconfirmed.

## 5. Recommendation

- Do not add `carplay-sim` to the emulator path for picture testing. It adds no genuine UI.
- If we want protocol-level regression tests for the receiver, read `steelbrain/crates/carplay-sim/tests/session.rs` (1340 lines) as a checklist against `tools/excursion8/x8_receiver.py`, and port the checks in Python. Do not vendor the Rust code.
- For the wired path, LIVI's `iap2-wired` and `iap2-csm` oracle vectors are the best reference for the USB handshake. Use them as a reference only, because of the GPL.
