# Open

## Far out: Dolby Atmos from Apple Music, as 5.1

**Looking for someone with an Apple Music subscription to put this together.** Nobody is working on it. Pull requests are welcome
([CONTRIBUTING.md](CONTRIBUTING.md)).

The iPhone sends real 5.1 over CarPlay, but only in Apple's own format, APAC. The car's amplifier plays 5.1 as AC-3. The piece between them is missing:

`iPhone (stream type 103) -> decrypt -> APAC decoder -> 6 channels -> mix in directions -> AC-3 encoder -> hw:0,1 -> amplifier`

What is known, with sources: [docs/55](docs/55_carplay_jukebox_relay.md) section 5.

- [ ] **Decoder, on a computer first.** Candidate: [MacinDecode-APAC-Core](https://github.com/SakuzyPeng/MacinDecode-APAC-Core) (Rust, MIT, 5.1). We have
      neither built nor run it. It refuses two tools of the format (BWE2, LRVQ); its notes warn about possible patents. Decide about those before anything ships.
- [ ] **Speed on the car's processor** (32-bit Atom, 1.3 GHz). Estimate, not measured: 5-10 % of one core, and about 15 % for the AC-3 encoder. Nothing on the
      unit decodes APAC in hardware.
- [ ] **The buffered stream (type 103) in our receiver.** The app has none of it today. It must also take AAC stereo: apps use the same stream for that.
- [ ] **Sound out:** encode to AC-3, with directions, Siri and calls still working.
- [ ] **In a car, with an Atmos track from Apple Music.** So far only a 5.1 file in the Files app was seen to arrive as APAC 5.1.

Worth it for Apple Music only, as far as we know: iOS keeps Spotify off this stream, and other music apps are unproven.
