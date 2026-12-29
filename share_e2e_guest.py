# -*- coding: utf-8 -*-
"""Emulator only (share_emulator_e2e.sh): CarPlay's sound beside Surround's, through the real launcher (1.11.0), the real
CarPlay service from the card, Surround, UISM and MICOM manager. The relay, Siri, cp_share.py, cp_snd.py, cpaudio and cpsiri
are the real ones, the iPhone and the microphone stand-ins. Speech goes to ALSA's null device: the emulated card has one
output, and Surround keeps it open. Guest root, Python 2.6.

    share_e2e_guest.py [live | die | wheel | wheel_off]     live: music until Surround takes the sound; die: music, then killed;
                                                wheel: SEEK and the voice button, with Surround playing and the launcher's
                                                "SEEK controls app music" on; the launcher and its helper killed; wheel_off: it is off"""
import os
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import audio_e2e_guest as A  # noqa: E402
import cp_music as M  # noqa: E402
import cp_share as H  # noqa: E402
import cp_siri as V  # noqa: E402

G, T, S = A.G, A.T, A.S
out, check, until, has = G.out, G.check, G.until, A.has
P = 'MW to Micom(6) : 01 1'
OURS, TALK, TALK_END = P + '0 00 02 61 00', P + '2 00 02 01 01', P + '2 00 02 01 00'
LLOG = '/usr_data/g80/log/launcher.log'


class World(A.World):
    def __init__(self, siri=False):
        self.nat = A.dcard.Native(os.path.join(HERE, 'libcpchacha.so'))
        self.log, self.pressed, self.media, self.playing, self.key, self.who = [], [], None, False, 0, 'auto'
        null = M.PLAYER % 'null'
        self.asked = []
        self.share = H.make(lambda: self.who, self.say)
        self.share.press = lambda name, down: self.pressed.append((name, down))
        self.m = M.make(os.path.join(HERE, 'cpaudio'), dev='plughw:0,0', voice_player=null,
                        pause=lambda: self.pressed.append('pause'), log=self.say, outdir=HERE, on=True, navi=True)
        self.s = V.make(os.path.join(HERE, 'cpsiri'), os.path.join(HERE, 'cpkeys'), lambda a: self.asked.append(a) or True, lambda: True,
                        speech=self.m.speech, log=self.say, outdir=HERE, on=siri, sound=True, mic_status=None, clock_ioctl=0,
                        player=null, recorder='exec %s %s mic' % (sys.executable, os.path.join(HERE, 'siri_e2e_guest.py')),
                        extra=lambda: {'media': int(self.m.holds()), 'call': 0},
                        press=self.share.press,
                        wheel=lambda up: H.Wheel(self.share, up))
        for x in (self.m, self.s):
            H.attach(self.share, x)

    def call(self, secs=3.0):
        ph = T.Phone(self.nat, G.KO, G.KI)
        port = self.s.open_stream({'type': 100, 'audioFormat': 16, 'audioType': 'telephony', 'input': True,
                                   'dataPort': ph.port, 'in_key': G.KI, 'peer': ('::1', 1, 0, 0)}, G.KO)
        if port:
            ph.talk(port, secs)
        self.s.teardown([100])
        until(lambda: self.s.state == 'idle', 6)
        ph.close()
        return port

    def quiet(self):
        self.playing = False
        if self.media is not None:
            self.media.join()
        self.m.teardown([100])


def only(lines):
    return [x for x in lines if ' 01 1' in x]


def main():
    t = G.Tail()
    w = World()
    check(until(lambda: w.share.link.sock is not None, 10), 'the receiver reaches the service, the service the launcher')
    check(until(lambda: w.s.live, 5), 'live')
    time.sleep(2)
    got = only(t.new(0))
    check(got == [], 'nothing is switched by that: %r' % got)
    w.direction(3.0)
    got = only(t.new(2.5))
    check(got == [A.SAY, A.SAY_END, OURS], 'a direction over Surround: the channel, then Surround sends its source: %r' % got)
    w.call()
    got = only(t.new(2.5))
    check(got == [TALK, TALK_END, OURS], 'a call over Surround: %r' % got)
    w.music()
    time.sleep(3)
    got = only(t.new(0))
    check(got == [] and w.pressed == ['pause'], 'a phone that starts by itself does not get the sound, it is paused: %r %r' % (got, w.pressed))
    w.quiet()
    time.sleep(1)
    w.who = 'driver'
    w.music()
    check(until(lambda: w.m.holds(), 10), 'the driver presses play on the phone: its music')
    time.sleep(2.5)
    got = only(t.new(0))
    check(len(got) == 2 and got[1] == OURS and got[0] != OURS and w.m.holds() and w.pressed == ['pause'],
          'Surround gives the source back first, and that is not taken for the driver\'s choice: %r' % got)
    w.direction()
    got = only(t.new(1.5))
    check(got == [], 'a direction over our own music: %r' % got)
    w.call()
    got = only(t.new(2.5))
    check(got == [TALK, TALK_END, OURS] and w.m.holds(), 'a call over our own music: %r' % got)
    w.quiet()
    w.m.set(False)
    got = only(t.new(3))
    check(len(got) == 1 and got[0] != OURS and w.share.music is None, 'the end: the car\'s own source: %r' % got)
    base = got[:1]
    w.direction()
    got = only(t.new(2))
    check(got == [A.SAY, A.SAY_END], 'a direction over the radio: MICOM turns it down and up: %r' % got)
    w.call()
    got = only(t.new(2.5))
    check(got == [TALK, TALK_END] + base, 'a call over the radio: its source is sent again by us: %r' % got)
    w.s.stop()
    w.m.stop()
    out('RESULT %d passed, %d failed' % tuple(G.RES))
    return 1 if G.RES[1] else 0


def wheel(seek):
    """The wheel's buttons, which the launcher holds for CarPlay, with Surround playing: Siri's whatever "SEEK controls app
    music" says, and also after the launcher's helper and the launcher itself were killed."""
    b = G.Buttons()
    time.sleep(4)
    G.WANT = A.re.compile(r' KEY P\[F\d\]')
    t = G.Tail()
    w = World(siri=True)
    k = w.s.keys

    def siri(what):
        del w.asked[:]
        t.new(0)
        b.hold(1.6)
        time.sleep(0.5)
        got = t.new(0.5)
        check(w.asked[:3] == [1, 2, 3] and got == [], '%s: the voice button held is Siri\'s, the car sees nothing: %r %r' % (what, w.asked, got))
        time.sleep(7)
    check(until(lambda: w.s.taken and k.have, 30), 'the launcher holds the buttons for CarPlay')
    time.sleep(1.5)
    t.new(0)
    b.press(A.SEEK_NEXT)
    got = t.new(1)
    if seek:
        check(got == [] and w.pressed == [], 'SEEK with Surround\'s music: not the car\'s, not the phone\'s: %r %r' % (got, w.pressed))
    else:
        check(has(got, 'KEY P[F6]') == 1 and w.pressed == [], 'SEEK is the car\'s: %r %r' % (got, w.pressed))
    siri('first')
    del w.asked[:]
    t.new(0)
    b.press(59)
    got = t.new(3)
    check(has(got, 'KEY P[F1]') == 1 and 2 not in w.asked, 'pressed: the car\'s own voice command: %r %r' % (got, w.asked))
    b.press(82)                                      # HOME ends it
    time.sleep(3)
    check(until(lambda: not w.s.passing, 40), 'it is over')
    w.who = 'driver'
    w.music()
    check(until(lambda: w.m.holds(), 10), 'the phone\'s music')
    time.sleep(2)
    w.pressed[:] = []
    t.new(0)
    b.press(A.SEEK_NEXT)
    got = t.new(1)
    if seek:
        check(w.pressed == [('next', True), ('next', False)] and got == [], 'SEEK is the phone\'s: %r %r' % (w.pressed, got))
    else:
        check(w.pressed == [] and has(got, 'KEY P[F6]') == 1, 'SEEK is the car\'s, as the switch says: %r %r' % (w.pressed, got))
    w.quiet()
    w.m.set(False)
    time.sleep(3)
    if seek:
        for name in ('--keys', None):                # the helper, then the launcher with it
            old = pids('--keys')
            for x in old if name else pids(None):
                os.kill(x, 9)
            check(until(lambda: not k.have, 10), '%s killed: CarPlay hears of it' % (name or 'the launcher'))
            t.new(0)
            b.press(59)
            got = t.new(3)
            check(has(got, 'KEY P[F1]') == 1, 'the voice button is the car\'s meanwhile, or pressed as ever: %r' % got)
            b.press(82)
            check(until(lambda: k.have and pids('--keys') not in ([], old), 60), 'and has them again by itself')
            check(until(lambda: w.s.taken and not w.s.passing, 40), 'Siri has the button')
            time.sleep(2)
            siri('after it')
    w.s.stop()
    w.m.stop()
    time.sleep(1)
    t.new(0)
    b.hold(1.6)
    got = t.new(1)
    check(has(got, 'KEY P[F1]') == 1, 'CarPlay ended: the held voice button is the car\'s: %r' % got)
    b.press(82)
    out('RESULT %d passed, %d failed' % tuple(G.RES))


def pids(word):
    """The launcher's (None), or its helper's (--keys)."""
    got = []
    for p in os.listdir('/proc'):
        try:
            c = p.isdigit() and open('/proc/%s/cmdline' % p).read().split('\0') or ['']
        except (IOError, OSError):
            continue
        if os.path.basename(c[0]) == 'g80launcher' and ('--keys' in c) == (word is not None):
            got.append(int(p))
    return got


def live(die):
    w = World()
    w.who = 'driver'
    until(lambda: w.share.link.sock is not None, 10)
    time.sleep(1)
    w.music()
    out('PLAYS %s' % until(lambda: w.m.holds(), 10))
    if die:
        time.sleep(2)
        os.kill(os.getpid(), 9)
    gone = until(lambda: not w.m.holds(), 60)
    time.sleep(1.5)     # Pause comes just after the sound is let go
    out('LETGO %s %r' % (gone, w.pressed))
    out('GRANT %s' % w.share.music)
    w.quiet()
    w.s.stop()
    w.m.stop()


if __name__ == '__main__':
    if sys.argv[1:2] in (['live'], ['die']):
        live(sys.argv[1] == 'die')
    elif sys.argv[1:2] == ['wheel']:
        wheel(True)
    elif sys.argv[1:2] == ['wheel_off']:
        wheel(False)
    else:
        sys.exit(main())
