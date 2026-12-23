# -*- coding: utf-8 -*-
"""Emulator only (siri_emulator_e2e.sh): Siri on the voice button against the real Xorg, UISM, AppVR and MICOM
manager. The real cp_siri.py, cpkeys, cpsiri and cp_snd.py; the iPhone and the microphone are stand-ins (the
emulated sound card has no microphone and its driver hangs when asked for one). Guest root, Python 2.6."""
import fcntl
import math
import os
import re
import struct
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import cp_siri as V  # noqa: E402
import dcard  # noqa: E402
import test_cp_siri as T  # noqa: E402

LOG = '/log_data/log/log.log'
WANT = re.compile(r'OnHandlePTT\w+|OnHandleSiriVRStart|MW to Micom\(6\) ?: ?(01 12 00 02 (01|08) 0[01]|01 10 00 02 .. ..)')
KO, KI = b'\x11' * 32, b'\x22' * 32
RES = [0, 0]


def out(s):
    sys.stdout.write('%8.2f %s\n' % (time.time() % 10000, s))
    sys.stdout.flush()


def check(good, what):
    RES[0 if good else 1] += 1
    out('%s %s' % ('PASS' if good else 'FAIL', what))


class Buttons(object):
    """The car's button device (016e:0002) as a uinput device: udev names it /dev/input/micom/buttons."""

    def __init__(self):
        self.fd = os.open('/dev/uinput', os.O_WRONLY)
        fcntl.ioctl(self.fd, 0x40045564, 1)
        for c in range(1, 256):
            fcntl.ioctl(self.fd, 0x40045565, c)
        os.write(self.fd, struct.pack('80sHHHHi', b'LGE IVI MICOM Buttons (emulated)', 0x19, 0x016E, 2, 1, 0) +
                 b'\0' * (4 * 64 * 4))
        fcntl.ioctl(self.fd, 0x5501)

    def key(self, code, val):
        for e in ((1, code, val), (0, 0, 0)):
            os.write(self.fd, struct.pack('llHHi', 0, 0, *e))

    def press(self, code, secs=0.1):
        self.key(code, 1)
        time.sleep(secs)
        self.key(code, 0)

    def hold(self, secs):
        """The voice button held: the MICOM adds its pulse after 0.95 s (car, Excursion 27)."""
        self.key(59, 1)
        time.sleep(0.95)
        self.press(76, 0.0)
        time.sleep(secs - 0.95)
        self.key(59, 0)


class Tail(object):
    def __init__(self):
        self.pos = os.stat(LOG).st_size

    def new(self, wait):
        time.sleep(wait)
        f = open(LOG)
        f.seek(self.pos)
        d = f.read()
        self.pos = f.tell()
        f.close()
        return [m.group(0) for m in [WANT.search(x) for x in d.split('\n')] if m]


    def closed(self):
        """HOME was pressed: wait for the car's voice command to close its channel (5 to 20 s in the emulator)."""
        got = []
        end = time.time() + 40
        while time.time() < end and not count(got, '01 12 00 02 01 00'):
            got += self.new(0.5)
        time.sleep(1)


def talk(got):
    """Our channel opened and closed, and the car's source sent again after it, once."""
    return got[:2] == ['MW to Micom(6) : 01 12 00 02 01 01', 'MW to Micom(6) : 01 12 00 02 01 00'] and len(got) == 3 and \
        got[2].startswith('MW to Micom(6) : 01 10 00 02')


def count(lines, what):
    return len([x for x in lines if what in x])


def until(f, secs):
    end = time.time() + secs
    while time.time() < end and not f():
        time.sleep(0.02)
    return bool(f())


class World(object):
    def __init__(self):
        self.asked, self.sent, self.bad, self.level = [], 0, 0, 0
        self.nat = dcard.Native(os.path.join(HERE, 'libcpchacha.so'))
        self.s = V.make(os.path.join(HERE, 'cpsiri'), os.path.join(HERE, 'cpkeys'), self.ask, lambda: True, log=out,
                        outdir=HERE, recorder='exec %s %s mic' % (sys.executable, os.path.abspath(__file__)),
                        mic_status=None, clock_ioctl=0)

    def ask(self, action):
        self.asked.append(action)
        if action == 2:
            t = threading.Thread(target=self.phone)
            t.daemon = True
            t.start()
        return True

    def phone(self):
        time.sleep(0.3)
        ph = T.Phone(self.nat, KO, KI)
        port = self.s.open_stream({'type': 100, 'audioFormat': 16, 'audioType': 'speechRecognition', 'input': True,
                                   'dataPort': ph.port, 'in_key': KI, 'peer': ('::1', 1, 0, 0)}, KO)
        if port:
            ph.talk(port, 0.5)
            time.sleep(2.0)
            self.s.teardown([100])
        self.sent, self.bad = len(ph.got), ph.bad
        self.level = max([max(g[6]) for g in ph.got] or [0])
        ph.close()


def mic():
    c = [b''.join([struct.pack('<hh', int(1000 * math.sin(math.pi * (k * 1024 + i) / 16.0)), 0) for i in range(1024)])
         for k in range(1)]
    t0, k = time.time(), 0
    while True:
        os.write(1, c[0])
        k += 1
        d = t0 + k * 0.064 - time.time()
        if d > 0:
            time.sleep(d)


def stand_ins():
    return open('/proc/bus/input/devices').read().count('G80 CarPlay Buttons')


def main():
    b = Buttons()
    time.sleep(6)                                    # udev and Xorg are slow here
    if not os.path.exists('/dev/input/micom/buttons'):
        time.sleep(10)
    t = Tail()
    b.press(59)
    got = t.new(5)
    check(count(got, 'OnHandlePTTKey') == 1 and count(got, '01 12 00 02 01 01') == 1,
          'without us a short press starts the car\'s voice command: %r' % got)
    b.press(82)                                      # HOME ends it
    t.closed()

    child = subprocess.Popen([sys.executable, os.path.abspath(__file__), 'killed'], stdout=subprocess.PIPE)
    line = child.stdout.readline()                   # it holds the buttons
    b.key(59, 1)
    time.sleep(1.3)
    check(b'taken' in line and stand_ins() == 1, 'the button is taken')
    child.kill()
    child.wait()
    got = t.new(3)
    b.key(59, 0)
    check(talk(got) and
          until(lambda: stand_ins() == 0, 2), 'CarPlay killed in the middle of a hold: channel closed, source sent again, buttons free: %r' % got)
    t.new(1)

    b.key(30, 1)                                     # another button is held when the session begins
    w = World()
    until(lambda: w.s.taken, 3)
    held = w.s.taken
    b.key(30, 0)
    check(not held and until(lambda: w.s.taken, 10), 'the button is taken, but not while another one is held')
    time.sleep(1)
    t.new(0)
    b.hold(1.6)
    until(lambda: w.s.state == 'idle' and w.sent, 8)
    got = t.new(2)
    check(w.asked == [1, 2, 3], 'held: ready, down, up reach the phone: %r' % w.asked)
    check(talk(got), 'the car saw no press, only our channel, and its source again: %r' % got)
    check(w.sent > 80 and w.bad == 0 and w.level > 900, 'microphone packets: %d, bad %d, level %d' % (
        w.sent, w.bad, w.level))
    check(int(w.s.stats.get('pkts', 0)) > 50 and w.s.stats.get('bad') == '0' and not w.s.busy, 'Siri\'s sound: %r' % w.s.stats)
    size = sum([os.path.getsize(os.path.join(HERE, f)) for f in ('cpsiri.err', 'cpkeys.err')])
    check(size < 4096, 'the ALSA library\'s debug lines stay out of the RAM disk (%d bytes)' % size)

    del w.asked[:]
    b.press(59)
    got = t.new(5)
    check(count(got, 'OnHandlePTTKey') == 1 and count(got, '01 12 00 02 01 01') == 1 and 2 not in w.asked,
          'a short press is still the car\'s: %r' % got)
    check(until(lambda: w.s.passing, 5), 'and its channel is seen: the button stays the car\'s meanwhile')
    b.press(82)
    until(lambda: not w.s.passing, 40)
    check(not w.s.passing, 'until it is over')
    w.s.stop(os.path.join(HERE, 'siri_last.txt'))
    check(until(lambda: stand_ins() == 0, 3), 'the end gives the buttons back')
    t.new(1)
    b.press(59)
    got = t.new(5)
    check(count(got, 'OnHandlePTTKey') == 1, 'and they work: %r' % got)
    b.press(82)
    time.sleep(2)
    out('RESULT %d passed, %d failed' % tuple(RES))
    return 1 if RES[1] else 0


def killed():
    log, V_out = [], out
    globals()['out'] = log.append                    # its parent reads one line
    w = World()
    until(lambda: w.s.taken, 10)
    globals()['out'] = V_out
    out('taken' if w.s.taken else 'not taken')
    globals()['out'] = log.append
    time.sleep(60)


if __name__ == '__main__':
    if sys.argv[1:] == ['mic']:
        mic()
    elif sys.argv[1:] == ['killed']:
        killed()
    else:
        sys.exit(main())
