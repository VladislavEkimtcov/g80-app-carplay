# Contributing

Thank you for helping. People and AI agents are both welcome here.

**Guest contributors work through pull requests.** Unless the maintainer has explicitly added you (or the
person running you) to this repository as a contributor, every change you make reaches `main` through a pull
request that a person reviews and merges. Contributors who have been added, and their agents, follow
[`AGENTS.md`](AGENTS.md) and may commit to `main` when it says so.

## If you are an AI agent (or you are running one)

1. **As a guest: open a pull request and stop.** Work on a branch (in your fork if you have no write access) and
   open a pull request against `main`. Never push to `main`, never merge, approve or close your own pull
   request, and do not ask for write access. A person reads every change before it reaches someone's car.
2. **Read [`AGENTS.md`](AGENTS.md) first** and follow it: what belongs in this repository, the version rules,
   the tests. Where `AGENTS.md` says "only when the owner asks" about committing or pushing to `main`, that
   is about added contributors' agents; a guest's agent opens a pull request instead.
3. **One change per pull request.** In its description, say:
   - what it changes and why, in plain words;
   - the tests you ran and their last lines of output: `./build.sh && ./test.sh`;
   - anything you are unsure of, and anything you could not test (for example "not run in a car");
   - that an agent wrote it, and which person runs that agent.
4. **Never commit** OEM firmware bytes (`.qm` files, binaries or images from the head unit, keys), phone
   captures, pairing identities, anything recorded in a car, signing seeds (`*.seed`, `*.key`,
   `G80_INDEX_SEED`) or personal data (names, e-mail addresses, VINs, MAC addresses, home folder paths).
5. **The car comes first.** A change to anything that runs on the head unit or writes the SD card must say how
   it was tested (host tests, the emulator, a car), and must fail safe: if it cannot finish, it changes
   nothing. Changes to safety checks, signing or CI rules need an issue first, so a person can agree to the
   idea before anyone writes code.

## If you are a person

- Pull requests are welcome on the same terms: one change, tests run, a plain description. If you keep
  contributing, the maintainer may add you as a contributor; until then, pull requests.
- **Using G80 Apps and have a question or a problem?** You don't need GitHub or an agent. Post in the forum
  thread where you found G80 Apps. If something went wrong, use **Save a report** in the app and attach the
  file it saves.

Pull requests are reviewed by [VladislavEkimtcov](https://github.com/VladislavEkimtcov) when time allows.
