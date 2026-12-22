# -*- coding: utf-8 -*-
"""Host tests of Siri on the voice button (cp_siri.py, lib/cpsiri.c, lib/cpkeys.c, cp_snd.py's voice channel; spec 80
section 12).

    python3 test_cp_siri.py          CP_TEST_PY=/full/path/python2.7 also runs the pure parts under Python 2
"""
import math
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
G80_PLATFORM = os.environ.get('G80_PLATFORM') or os.path.join(os.path.dirname(HERE), 'g80-platform')
for p in (HERE, os.path.join(HERE, 'lib'), os.path.join(G80_PLATFORM, 'sdk', 'python', 'g80guide')):
    if p not in sys.path:
        sys.path.insert(0, p)
import cp_music as M  # noqa: E402
import cp_siri as V  # noqa: E402
import cp_snd as S  # noqa: E402
import cp_tp  # noqa: E402
from test_rt import steady  # noqa: E402

FAILS = []
COUNT = [0]


def check(cond, what):
    COUNT[0] += 1
    if not cond:
        FAILS.append(what)
        print('FAIL %s' % what)


class Clock(object):
    t = 1000.0

    def __call__(self):
        return self.t


# ------------------------------------------------------------------ the voice channel's gate
def t_gate():
    c = Clock()
    g = S.Gate(c)
    check(g.offer('mix 1') is None and g.take() == ('mix', 1) and g.take() is None, 'opened once')
    check(g.offer('mix 1') is None and g.take() is None, 'the renewal sends nothing')
    c.t += S.MIX_KEEP_S - 1
    check(g.take() is None and 0 < g.wait() <= 1.01, 'kept')
    g.offer('mix 1')
    c.t += S.MIX_KEEP_S - 1
    check(g.take() is None, 'renewed')
    c.t += 2
    check(g.wait() == 0 and g.take() == ('mix', 0) and g.take() is None, 'a receiver that hangs: closed by itself')
    check(g.offer('mix 0') is None and g.take() is None, 'closed already: nothing to send')
    g.offer('mix 1'); g.take()
    check(g.ending() == [('mix', 0)] and g.ending() == [], 'the end closes it, once')
    g.offer('base 0x10 0'); g.offer('main 1'); g.take(); g.offer('mix 1'); g.take()
    check(g.ending() == [('mix', 0), ('main', 0x10, 0)], 'the channel first, then the source')
    for bad in ('mix', 'mix 2', 'mix 8 1', 'mix 0x01 1'):
        check((g.offer(bad) or '').startswith('refused'), 'refused: %s' % bad)
    n = 0
    for _ in range(200):
        c.t += 0.1
        if g.offer('mix 1') is None and g.take():
            n += 1
        g.offer('mix 0'); g.take()
    check(n <= S.MIX_PER_MIN, 'not a storm of switches (%d)' % n)


def t_serve():
    calls, lines = [], []

    class Out(object):
        def write(self, s):
            lines.append(s.strip())

        def flush(self):
            pass
    r, w = os.pipe()
    setsid = os.setsid
    os.setsid = lambda: None
    try:
        t = threading.Thread(target=S.serve, args=(r, Out(), calls.append))
        t.start()
        os.write(w, b'mix 1\n')
        time.sleep(0.3)
        os.close(w)
        t.join(5)
    finally:
        os.setsid = setsid
        os.close(r)
    check(calls == [('mix', 1), ('mix', 0)] and 'ok mix 1' in lines, 'CarPlay died: the channel is closed: %r' % calls)


# ------------------------------------------------------------------ Siri against scripted helpers
class Proc(object):
    def __init__(self, runs=True):
        self.runs, self.on, self.got, self.starts, self.hook = runs, False, [], 0, None

    def start(self):
        self.starts += 1
        self.on = self.runs
        return self.runs

    def alive(self):
        return self.on

    def put(self, line):
        if not self.on:
            return False
        self.got.append(line)
        if self.hook:
            self.hook(line)
        return True

    def close(self, wait=0):
        self.on = False

    def take(self):
        g, self.got = self.got, []
        return g


class Log(object):
    def __init__(self):
        self.ev = []

    def start(self):
        return None

    def poll(self):
        e, self.ev = self.ev, []
        return e


META = {'type': 100, 'audioFormat': 16, 'audioType': 'speechRecognition', 'input': True, 'dataPort': 50000,
        'in_key': b'\x02' * 32, 'peer': ('fe80::1%ncm0', 6000, 0, 5)}


class Rig(object):
    def __init__(self, **kw):
        self.c = Clock()
        self.keys, self.audio, self.snd, self.log = Proc(), Proc(), Proc(), Log()
        self.asked, self.speech, self.up = [], [], [True]
        self.reach = True
        self.s = V.Siri(self.keys, self.audio, self.snd, self.log, lambda a: (self.asked.append(a), self.reach)[1],
                        lambda: self.up[0], self.speech.append, clock=self.c, **kw)
        self.audio.hook = lambda line: line.startswith('open') and self.s.on_audio('port 7000')
        self.run(0.2)
        self.s.on_keys('ready')

    def run(self, secs):
        for _ in range(int(round(secs / 0.05))):
            self.c.t += 0.05
            self.s.tick()

    def clear(self):
        for p in (self.keys, self.audio, self.snd):
            p.take()
        del self.asked[:]


def t_hold():
    r = Rig()
    check(r.keys.on and r.audio.on and r.snd.on and r.snd.take() == [], 'helpers wait, nothing is switched')
    r.clear()
    r.s.on_keys('pre')
    check(r.asked == [1] and r.snd.got == [] and r.audio.got == [], 'get ready: only the phone hears of it')
    r.s.on_keys('hold')
    check(r.asked == [1, 2] and r.snd.got == ['mix 1'] and r.audio.got == ['arm'] and r.keys.got == ['siri 1']
          and r.speech == [True] and r.s.state == 'ask', 'held: channel, microphone, button down')
    r.run(0.3)
    port = r.s.open_stream(META, b'\x01' * 32)
    check(port == 7000 and r.s.state == 'open' and
          r.audio.got[1:] == ['open %s %s fe80::1 5 50000' % ('01' * 32, '02' * 32)], 'the phone\'s stream: %r' % r.audio.got[1:])
    r.s.on_audio('player start')
    r.s.on_audio('mic start')
    r.s.on_keys('up')
    check(r.asked == [1, 2, 3], 'button up')
    r.log.ev = [('mix', 1, 1)]
    r.run(20)
    check(not r.s.busy and 'pass 1' not in r.keys.got, 'our own channel is not the car talking')
    check(3 <= r.snd.got.count('mix 1') <= 6 and 'mix 0' not in r.snd.got, 'kept open while Siri is')
    check(r.keys.got.count('siri 1') >= 18, 'the heartbeat says that Siri is open')
    r.clear()
    r.s.on_keys('hold')
    r.s.on_keys('up')
    check(r.audio.got == ['listen'] and r.asked == [2, 3], 'pressed while Siri is open')
    r.s.teardown([100])
    check(r.audio.got[-1] == 'close' and r.s.state == 'drain' and r.snd.got == [], 'the last words still play')
    r.run(1)
    check(r.s.state == 'drain', 'as long as the player runs')
    r.s.on_audio('player end 0')
    r.run(0.1)
    check(r.s.state == 'idle' and r.snd.got[-1] == 'mix 0' and r.snd.got.count('mix 0') == 1 and r.keys.got[-1] == 'siri 0' and r.speech == [True, False],
          'then everything goes back')
    r.log.ev = [('mix', 1, 0)]
    r.run(1)
    check(not r.s.busy, 'and our closing line is ours')


def t_silent():
    r = Rig()
    r.clear()
    r.s.on_keys('hold')
    r.s.on_keys('up')
    r.run(5.2)
    check(r.s.state == 'idle' and r.snd.got[-1] == 'mix 0' and r.audio.got[-1] == 'close' and r.s.count['silent'] == 1,
          'no answer from the phone: the car gets its sound back')
    r.clear()
    r.reach = False
    r.s.on_keys('hold')
    check(r.s.state == 'idle' and r.snd.got == ['mix 1', 'mix 0'], 'the phone cannot be reached')
    r.reach = True
    r.clear()
    r.s.on_keys('tap')
    check(r.asked == [] and r.snd.got == [] and r.s.count['taps'] == 1, 'a short press is none of ours')


def t_phone_opens():
    r = Rig()
    r.clear()
    check(r.s.open_stream(META, b'\x01' * 32) == 7000 and r.snd.got == ['mix 1'] and r.audio.got[0].startswith('open'),
          '"Hey Siri" without the button; the answer to the phone waits for no device')
    r.s.teardown([110])
    check(r.s.state == 'open', 'another stream\'s end')
    r.s.teardown([100])
    r.run(0.1)
    check(r.s.open_stream(META, b'\x01' * 32) == 7000 and 'mix 0' not in r.snd.got, 'a second stream at once')
    r.s.teardown(None)
    r.run(4)
    check(r.s.state == 'idle' and r.snd.got[-1] == 'mix 0', 'a player that hangs is not waited for')
    for k, v in (('audioType', 'telephony'), ('input', None), ('audioFormat', 0x8000), ('type', 101)):
        m = dict(META)
        m[k] = v
        check(r.s.open_stream(m, b'\x01' * 32) is None, 'not Siri: %s' % k)
    for k, v in (('peer', None), ('peer', ('x;rm', 1, 0, 0)), ('dataPort', None), ('in_key', None)):
        m = dict(META)
        m[k] = v
        check(r.s.open_stream(m, b'\x01' * 32) is None and r.s.state == 'idle', 'nowhere to send the voice: %s' % k)
    r.audio.hook = None
    r.clear()
    t = time.time()
    check(r.s.open_stream(META, b'\x01' * 32, timeout=0.2) is None and time.time() - t < 1 and r.s.state == 'idle'
          and r.snd.got[-1] == 'mix 0', 'cpsiri gives no port: drained as before, channel closed')


def t_car():
    r = Rig()
    r.clear()
    r.log.ev = [('mix', 2, 1)]
    r.run(0.3)
    check('pass 1' in r.keys.got, 'a call: the button is the car\'s')
    r.log.ev = [('mix', 2, 0), ('mix', 0x2A, 1)]
    r.run(0.3)
    check(r.keys.got[-2:] == ['pass 0', 'siri 0'], 'after it ours again; a spoken prompt is no reason')
    r.log.ev = [('mix', 1, 1)]
    r.run(0.3)
    check(r.keys.got[-2] == 'pass 1', 'the car\'s own voice command')
    r.log.ev = [('mix', 1, 0)]
    r.run(0.3)
    check(r.keys.got[-2] == 'pass 0', 'and its end')


def t_life():
    r = Rig()
    r.s.on_keys('hold')
    r.up[0] = False
    r.clear()
    r.run(0.1)
    check(r.keys.got == ['siri 0', 'quit'] and r.snd.got == ['mix 0'], 'the link is lost: %r' % r.keys.got)
    r.keys.on = False
    r.s.on_keys('gone')
    r.run(5)
    check(r.keys.starts == 1, 'not taken without a session')
    r.up[0] = True
    r.run(0.1)
    check(r.keys.starts == 2, 'taken again with the next')
    for wait in (2, 10, 60, 60):
        r.keys.on = False
        r.s.on_keys('gone')
        n = r.keys.starts
        r.run(wait - 0.5)
        check(r.keys.starts == n, 'cpkeys ended: not at once')
        r.run(1)
        check(r.keys.starts == n + 1, 'again after %d s' % wait)
    r.clear()
    r.s.set(False)
    r.run(0.1)
    check(r.keys.got[-1] == 'quit' and r.s.open_stream(META, b'\x01' * 32) is None, 'switched off: the car\'s button')
    r.keys.on = False
    r.s.on_keys('gone')
    r.s.set(True)
    n = r.keys.starts
    r.run(0.1)
    check(r.keys.starts == n + 1, 'and on again, live')


def t_failures():
    r = Rig()
    r.s.on_keys('hold')
    r.clear()
    for _ in range(5):
        r.s.on_audio('mic end 1')
        r.run(0.7)
    check(r.audio.got == ['arm'] * 3, 'the microphone is tried again 3 times: %r' % r.audio.got)
    r.audio.on = False
    r.s.on_audio('gone')
    check(r.s.state == 'idle' and r.snd.got[-1] == 'mix 0', 'cpsiri died: the channel closes')
    r.audio.runs = False
    r.clear()
    r.s.on_keys('hold')
    check(r.s.state == 'idle' and r.asked == [] and r.snd.got == [], 'without cpsiri Siri is not opened')
    d = tempfile.mkdtemp()
    r.s.stop(os.path.join(d, 'siri_last.txt'))
    r.s.stop()
    txt = open(os.path.join(d, 'siri_last.txt')).read()
    check('siri: holds 2' in txt and '01' * 32 not in txt and '02' * 32 not in txt, 'the record holds no keys')
    shutil.rmtree(d)
    check(not (r.keys.on or r.audio.on or r.snd.on), 'all helpers closed')


def t_relay():
    """The music relay keeps the source while Siri talks, and a while after it."""
    c = Clock()
    snd, audio = Proc(), Proc()
    src = Log()
    src.start = lambda: (0x10, 0)
    r = M.Relay(snd, audio, src, clock=c, hold_s=15.0)
    snd.hook = lambda line: line == 'main 1' and r.on_snd('ok main 0x61 0')

    def run(secs):
        for _ in range(int(secs / 0.1)):
            c.t += 0.1
            r.tick()
    audio.start()
    r.on_audio('audible media')
    run(1)
    check(r.state == 'hold', 'music plays')
    r.speech(True)
    run(60)
    check(r.state == 'hold', 'a minute with Siri')
    r.speech(False)
    r.on_audio('st m_heard=60000')
    run(10)
    check(r.state == 'hold', 'the phone has time to go on with the music')
    run(8)
    check(r.state == 'idle' and 'main 0' in snd.got, 'then the usual end')


def t_menu():
    import cp_proto as P
    import json
    check(P.CONFIG['SIRI'][0] == 0, 'off until the car has proven it')
    check(P.parse_app_line('set SIRI 1') == ('set', 'SIRI', 1) and P.menu_toggle_label('siri', False) ==
          'Siri on voice button: Off', 'the menu\'s switch')
    items = json.load(open(os.path.join(HERE, 'app.json')))['menu_items']
    check(len(items) <= 6 and 'siri' in [i['id'] for i in items] and all([len(i['label']) <= 30 for i in items]), 'app.json')


# ------------------------------------------------------------------ the button's logic (cpkeys --sim)
def t_keys(tmp):
    exe = os.path.join(tmp, 'cpkeys')
    subprocess.check_call(['cc', '-O2', '-Wall', '-Wextra', '-Werror', '-o', exe, os.path.join(HERE, 'lib', 'cpkeys.c')])

    def sim(script, *args):
        p = subprocess.Popen([exe, '--sim'] + list(args), stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        out = p.communicate('\n'.join(script).encode() + b'\n')[0].decode().split('\n')
        return [x for x in out if x]
    D, U = '%d key 59 1', '%d key 59 0'
    check(sim([D % 0, U % 100, '200 tick']) == ['tap', 'key 59 1', 'key 59 0'], 'short press: sent on when released')
    check(sim([D % 0, U % 499, '600 tick'])[1:] == ['tap', 'key 59 1', 'key 59 0'], 'just under the limit')
    car = [D % 0, '950 key 76 1', '950 key 76 0', U % 2000]
    check(sim(car) == ['pre', 'hold', 'up'], 'held: the car sees nothing, not even its long-press pulse')
    check(sim([D % 0, U % 700, '950 key 76 1', '950 key 76 0', '1000 tick']) ==
          ['pre', 'hold', 'up', 'key 76 1', 'key 76 0'], 'a pulse without a held button is not ours to eat')
    check(sim(['0 siri 1', D % 10, U % 90, D % 300, U % 1500]) == ['hold', 'up', 'hold', 'up'],
          'Siri is open: every press is Siri\'s, from its down edge')
    check(sim(['0 pass 1'] + car) == ['key 59 1', 'key 76 1', 'key 76 0', 'key 59 0'], 'a call: as if we were not there')
    check(sim([D % 0, '300 pass 1', '950 key 76 1', '950 key 76 0', U % 2000]) ==
          ['pre', 'key 59 1', 'key 76 1', 'key 76 0', 'key 59 0'], 'a call while the button is held back')
    check(sim([D % 0, '600 tick', '700 pass 1', '950 key 76 1', '951 key 76 0', U % 2000]) == ['pre', 'hold', 'up'],
          'a call during a hold: Siri\'s press stays Siri\'s to its end')
    check(sim([D % 0, '100 key 115 1', '150 key 115 0', U % 200, '300 tick']) ==
          ['key 115 1', 'key 115 0', 'tap', 'key 59 1', 'key 59 0'], 'every other key goes through at once')
    check(sim([U % 0, '100 tick']) == [], 'a release from before the grab')
    check(sim([D % 0, U % 100, D % 120, U % 200, '300 tick']) ==
          ['tap', 'key 59 1', 'key 59 0', 'tap', 'key 59 1', 'key 59 0'], 'two quick presses stay two')
    check(sim([D % 0, '300 key 59 2', U % 400, '500 tick']) == ['pre', 'tap', 'key 59 1', 'key 59 0'], 'repeats are dropped')
    # whatever happens, every key that went down for the car comes up again
    import random
    rnd = random.Random(7)
    for n in range(60):
        t, down, script = 0, {}, []
        for _ in range(60):
            t += rnd.choice((5, 40, 200, 600))
            k = rnd.choice((59, 59, 59, 76, 30))
            c = rnd.random()
            if c < 0.15:
                script.append('%d siri %d' % (t, rnd.randint(0, 1)))
            elif c < 0.3:
                script.append('%d pass %d' % (t, rnd.randint(0, 1)))
            else:
                down[k] = 1 - down.get(k, 0)
                script.append('%d key %d %d' % (t, k, down[k]))
        for k in (59, 76, 30):
            if down.get(k):
                script.append('%d key %d 0' % (t + 5, k))
        script.append('%d tick' % (t + 500))
        st, bad = {}, 0
        for x in sim(script):
            if x.startswith('key'):
                _, k, v = x.split()
                bad += st.get(k, '0') == v
                st[k] = v
        if bad or '1' in st.values():
            check(False, 'random keys %d: %r\n%s\n%r' % (n, st, ' | '.join(script), sim(script)))
            return
    check(True, 'random keys')
    p = subprocess.Popen([exe], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    out = p.communicate(b'')[0]
    check(p.returncode == 3 and out.startswith(b'error'), 'no devices: an error, no hang')


# ------------------------------------------------------------------ cpsiri with a phone that decrypts
MIC = '''import math, os, struct, sys, time
form, n, t0 = sys.argv[1], 0, time.time()
while True:
    b = bytearray()
    for i in range(1024):
        l = int(1000 * math.sin(2 * math.pi * 500 * n / 16000.0)) + int(3000 * math.sin(2 * math.pi * 20 * n / 16000.0))
        r = int(8000 * math.sin(2 * math.pi * 1500 * n / 16000.0))
        n += 1
        if form == '14':
            l = (int(l / 4) & 0x3FFF) | ((n * 7919 >> 3) & 1) << 14
            r = l
        b += struct.pack('<HH', l & 0xFFFF, r & 0xFFFF)
    d = t0 + n / 16000.0 - time.time()
    if d > 0:
        time.sleep(d)
    try:
        os.write(1, bytes(b))
    except OSError:
        break
'''
PLAYER = '''import os, sys, time
out, t, n = open(sys.argv[1], 'ab'), None, 0
while True:
    d = os.read(0, 320)
    if not d:
        break
    t = t or time.time()
    out.write(d); out.flush(); n += len(d)
    w = t + n / 32000.0 - 0.12 - time.time()
    if w > 0:
        time.sleep(w)
'''


def level(v, hz, rate=16000.0):
    re = sum([x * math.cos(2 * math.pi * hz * i / rate) for i, x in enumerate(v)])
    im = sum([x * math.sin(2 * math.pi * hz * i / rate) for i, x in enumerate(v)])
    return 2 * math.hypot(re, im) / max(1, len(v))


def tone(v, hz):
    """The usual amplitude of a tone: the middle one of 20 ms blocks (a gap shifts its phase, which would cancel it)."""
    got = sorted([level(v[i:i + 320], hz) for i in range(0, len(v) - 319, 320)])
    return got[len(got) // 2] if got else 0


class Phone(object):
    """The iPhone's end of a Siri stream: takes the microphone, plays a tone as its voice."""

    def __init__(self, nat, out_key, in_key):
        self.nat, self.ko, self.ki = nat, out_key, in_key
        self.u = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
        self.u.bind(('::1', 0))
        self.u.settimeout(0.2)
        self.port = self.u.getsockname()[1]
        self.got, self.bad, self.quit, self.seq = [], 0, False, 0
        self.t = threading.Thread(target=self.rx)
        self.t.start()

    def rx(self):
        while not self.quit:
            try:
                d = self.u.recv(4096)
            except socket.timeout:
                continue
            h, n8 = d[:12], d[-8:]
            pt = self.nat.decrypt(self.ki, b'\0' * 4 + n8, d[12:-8], h[4:12])
            if pt is None:
                self.bad += 1
                continue
            v = struct.unpack('>BBHII', h)
            pt = bytes(bytearray(pt))
            self.got.append((time.time(), v[0], v[1], v[2], v[3], struct.unpack('<Q', n8)[0],
                             struct.unpack('>%dh' % (len(pt) // 2), pt), len(d)))

    def talk(self, port, secs, amp=6000, hz=800):
        t = time.time()
        for k in range(int(secs * 16000 / 120)):
            i = self.seq
            pcm = struct.pack('>120h', *[int(amp * math.sin(2 * math.pi * hz * (i * 120 + j) / 16000.0)) for j in range(120)])
            h = struct.pack('>BBHII', 0x80, 100, (i + 1) & 0xFFFF, i * 120, 0)
            n8 = struct.pack('<Q', i)
            self.u.sendto(h + bytes(bytearray(self.nat.encrypt(self.ko, b'\0' * 4 + n8, pcm, h[4:12]))) + n8, ('::1', port))
            self.seq += 1
            d = t + (k + 1) * 0.0075 - time.time()
            if d > 0:
                time.sleep(d)

    def close(self):
        self.quit = True
        self.t.join()
        self.u.close()


def build(tmp):
    exe, lib = os.path.join(tmp, 'cpsiri'), os.path.join(tmp, 'libcpchacha.so')
    chacha = os.path.join(HERE, 'lib', 'cpchacha.c')
    subprocess.check_call(['cc', '-O2', '-Wall', '-Wextra', '-Werror', '-o', exe, os.path.join(HERE, 'lib', 'cpsiri.c'),
                           chacha, '-lpthread', '-lm'])
    subprocess.check_call(['cc', '-O2', '-shared', '-fPIC', '-o', lib, chacha])
    for name, text in (('mic.py', MIC), ('player.py', PLAYER)):
        f = open(os.path.join(tmp, name), 'w')
        f.write(text)
        f.close()
    import dcard
    return exe, dcard.Native(lib)


class Sound(object):
    def __init__(self, tmp, exe, tag, form='16', rec=None, extra=()):
        self.out = os.path.join(tmp, 'out_%s.pcm' % tag)
        if os.path.exists(self.out):
            os.remove(self.out)                           # a run before this one (steady)
        self.lines = []
        py = sys.executable
        rec = rec or 'exec "%s" "%s" %s' % (py, os.path.join(tmp, 'mic.py'), form)
        self.p = M.LineProc('cpsiri', [exe, '--player', 'exec "%s" "%s" "%s"' % (py, os.path.join(tmp, 'player.py'), self.out),
                                       '--recorder', rec] + list(extra), None, self.lines.append)
        self.p.start()

    def wait(self, pre, secs=4.0):
        end = time.time() + secs
        while time.time() < end:
            for x in list(self.lines):
                if x.startswith(pre):
                    return x
            time.sleep(0.01)
        return None

    def stats(self):
        st = [x for x in self.lines if x.startswith('st ')]
        return dict([kv.split('=') for kv in st[-1].split()[1:]]) if st else {}


def t_vector(exe):
    out = subprocess.Popen([exe, '--vector'], stdout=subprocess.PIPE).communicate()[0].decode().strip()
    check(out == '8064ffff000001e0deadbeefc9dbc9f6f2f1ae10af8c8b1ef2e99192784543199af1b44c2dcde00000000000000000',
          'steelbrain-carplay\'s microphone packet, byte for byte')


def t_talk(tmp, exe, nat):
    ko, ki = b'\x11' * 32, b'\x22' * 32
    ph = Phone(nat, ko, ki)
    s = Sound(tmp, exe, 'a', extra=('--duplex', '0'))
    s.p.put('arm')
    check(s.wait('mic ok') == 'mic ok 16bit left', 'the factory\'s form: %r' % s.lines)
    check(not ph.got, 'armed: nothing is sent')
    s.p.put('open %s %s ::1 0 %d' % (cp_tp.hexs(ko), cp_tp.hexs(ki), ph.port))
    port = s.wait('port ')
    t0 = time.time()
    check(port is not None, 'a port')
    port = int(port.split()[1])
    ph.talk(port, 0.5)                                    # the chime
    time.sleep(2.5)
    n_quiet = len(ph.got)
    ph.talk(port, 2.5)                                    # Siri speaks
    time.sleep(1.5)
    s.p.put('close')
    check(s.wait('mic end'), 'the microphone closes')
    check(s.wait('player end') == 'player end 0', 'the speaker after it: %r' % [x for x in s.lines if x[:3] != 'st '])
    n = len(ph.got)
    time.sleep(0.4)
    check(len(ph.got) - n <= 1, 'nothing is sent after the end')
    got = ph.got
    check(got and got[0][0] - t0 < 0.4, 'the first packet comes at once (%.2f s)' % (got[0][0] - t0 if got else -1))
    check(ph.bad == 0 and set([(g[1], g[2], len(g[6]), g[7]) for g in got]) == set([(0x80, 100, 320, 676)]), 'form')
    check([g[3] for g in got] == [i & 0xFFFF for i in range(len(got))] and [g[5] for g in got] == list(range(len(got))),
          'every number once, none missing')
    check(all([(b[4] - a[4]) == 320 for a, b in zip(got, got[1:])]), 'the time stamps follow the samples')
    gaps = sorted([b[0] - a[0] for a, b in zip(got, got[1:])])
    check(gaps[len(gaps) // 2] < 0.024 and gaps[int(len(gaps) * 0.98)] < 0.06, 'evenly spaced: median %.3f, 98 %% %.3f' % (
        gaps[len(gaps) // 2], gaps[int(len(gaps) * 0.98)]))
    v = [x for g in got[n_quiet - 60:n_quiet - 10] for x in g[6]]
    a, rumble, right = level(v, 500), level(v, 20), level(v, 1500)
    check(900 < a < 4500 and rumble < a * 0.25 and right < a * 0.02,
          'left channel, rumble taken out: speech %d, 20 Hz %d (was 3 times the speech), right %d' % (a, rumble, right))
    loud = [max([abs(x) for x in g[6]]) for g in got]
    check(min(loud[30:n_quiet - 5]) > 400, 'the chime does not close the microphone')
    talk = [m for g, m in zip(got, loud) if t0 + 5.0 < g[0] < t0 + 5.7]
    check(talk and max(talk) == 0, 'silence while Siri speaks (%r)' % (max(talk) if talk else None))
    check(min(loud[-20:]) > 400, 'and the microphone again after it')
    pcm = open(s.out, 'rb').read()
    pcm = struct.unpack('<%dh' % (len(pcm) // 2), pcm)
    voiced = [i for i in range(0, len(pcm) - 1600, 1600) if max(pcm[i:i + 1600]) > 3000]
    check(28 <= len(voiced) <= 33, '3 s of Siri reached the speaker (%d tenths)' % len(voiced))
    mid = pcm[voiced[-12]:voiced[-12] + 8000]
    check(abs(tone(mid, 800) - 6000) < 250, 'at its level, right byte order (%d)' % tone(mid, 800))
    st = s.stats()
    check(st.get('bad') == '0' and st.get('lost') == '0' and st.get('senderr') == '0' and st.get('m_skip') == '0'
          and st.get('m_under') == '0', 'counts: %r' % st)
    # the same stream again: a number is never used twice with one key
    del ph.got[:]
    del s.lines[:]
    s.p.put('open %s %s ::1 0 %d' % (cp_tp.hexs(ko), cp_tp.hexs(ki), ph.port))
    time.sleep(1.2)
    check(ph.got and ph.got[0][5] >= n and s.wait('mic start'), 'opened again: the counter goes on')
    s.p.close(4.0)
    ph.close()


def t_forms(tmp, exe, nat):
    ko, ki = b'\x31' * 32, b'\x32' * 32
    ph = Phone(nat, ko, ki)
    s = Sound(tmp, exe, 'b', '14')
    s.p.put('open %s %s ::1 0 %d' % (cp_tp.hexs(ko), cp_tp.hexs(ki), ph.port))
    check(s.wait('mic ok') == 'mic ok 14bit left', 'Excursion 27\'s form is recognised: %r' % s.lines)
    time.sleep(1.5)
    v = [x for g in ph.got[-40:] for x in g[6]]
    a = level(v, 500)
    e = math.sqrt(sum([x * x for x in v]) / float(len(v)))
    check(a > 800 and e < a, 'and decoded: tone %d, all %d' % (a, e))
    s.p.close(4.0)
    ph.close()


def t_trouble(tmp, exe, nat):
    ko, ki = b'\x41' * 32, b'\x42' * 32
    ph = Phone(nat, ko, ki)
    s = Sound(tmp, exe, 'c', rec='exec false')
    s.p.put('open %s %s ::1 0 %d' % (cp_tp.hexs(ko), cp_tp.hexs(ki), ph.port))
    check(s.wait('mic end') == 'mic end 1', 'no microphone: said')
    time.sleep(1.2)
    check(len(ph.got) > 20 and max([max(g[6]) for g in ph.got]) == 0, 'the phone gets silence, not nothing')
    n = len([x for x in s.lines if x.startswith('mic')])
    check(n <= 2, 'it does not try on its own: %r' % s.lines)
    for bad in ('open x', 'open %s %s nowhere 0 5' % ('0' * 64, '0' * 64), 'open %s %s ::1 0 0' % ('0' * 64, '0' * 64), 'zz'):
        s.p.put(bad)
    time.sleep(0.2)
    check(len([x for x in s.lines if x.startswith('error')]) == 4 and s.p.alive(), 'bad commands: %r' % s.lines)
    s.p.close(4.0)
    s = Sound(tmp, exe, 'd', rec='trap "" TERM; sleep 60')
    s.p.put('open %s %s ::1 0 %d' % (cp_tp.hexs(ko), cp_tp.hexs(ki), ph.port))
    check(s.wait('error mic gives nothing'), 'a recorder stuck in the driver is said')
    t, p = time.time(), s.p.p
    s.p.close(5.0)
    check(time.time() - t < 4.5 and p.returncode == 0, 'and does not hold up the end (%.1f s)' % (time.time() - t))
    st = os.path.join(tmp, 'status')
    f = open(st, 'w')
    f.write('state: RUNNING\n')
    f.close()
    s = Sound(tmp, exe, 'e', extra=('--mic-status', st))
    s.p.put('arm')
    time.sleep(0.5)
    check(not s.wait('mic start', 0.1), 'the car\'s own voice command still has the microphone: waits')
    f = open(st, 'w')
    f.write('closed\n')
    f.close()
    check(s.wait('mic start', 1.5), 'then takes it')
    s.p.close(4.0)
    ph.close()


def t_noise(tmp, exe):
    """The unit's ALSA library writes debug lines all the time (24 KB a second): never into /tmp."""
    err = os.path.join(tmp, 'noise.err')
    cmd = 'yes "ALSA lib pcm.c:2400:(snd1_pcm_wait_nocheck) Calling My Poll" | head -20000 >&2; echo "%s: busy" >&2; exit 1'
    p = M.LineProc('cpsiri', [exe, '--player', cmd % 'aplay', '--recorder', cmd % 'arecord'], None, errlog=err)
    p.start()
    p.put('arm')
    time.sleep(1.0)
    p.close(4.0)
    check(sorted(open(err).read().split('\n')) == ['', 'aplay: busy', 'arecord: busy'], 'only the real words are kept')


def t_receiver(tmp):
    """SETUP and TEARDOWN on the real receiver, and the button's command as the phone reads it."""
    import x8_receiver as X8
    import bplist as BP
    out = os.path.join(tmp, 'rx')
    for d in ('', 'rtsp', 'pairing', 'streams'):
        p = os.path.join(out, d)
        if not os.path.isdir(p):
            os.makedirs(p)
    X8.A.LOGF = open(os.path.join(out, 'log.txt'), 'w')
    rx = X8.Receiver(out, X8.Store(os.path.join(out, 'state')), None, None, port=0)
    r = Rig()
    r.clear()
    seen = []
    rx.audio_open = lambda meta, key: (seen.append(meta), r.s.open_stream(meta, key))[1]
    rx.start()
    try:
        ph = X8._Phone(rx.port)
        rx.shared = bytearray(32)
        req = {'type': 100, 'streamConnectionID': 7, 'audioFormat': 16, 'audioType': 'speechRecognition', 'input': True,
               'dataPort': 60985, 'audioLatencyMs': 32}
        st, b = ph.req('SETUP', '/sim', BP.dumps({'streams': [req]}), 'application/x-apple-binary-plist')
        got = BP.loads(b)['streams']
        check(st == 200 and got == [{'type': 100, 'streamConnectionID': 7, 'dataPort': 7000}], 'SETUP: %r' % got)
        ko, ki = X8.stream_keys(bytearray(32), 7)
        w = r.audio.got[-1].split()
        check(w[0] == 'open' and w[1] == cp_tp.hexs(ko) and w[2] == cp_tp.hexs(ki) and w[1] != w[2] and w[5] == '60985',
              'both keys and the phone\'s port reach cpsiri')
        check('in_key' not in open(os.path.join(out, 'log.txt')).read(), 'the key is not in the log')
        req['input'], req['audioType'], req['audioFormat'] = False, 'media', 0x8000
        ph.req('SETUP', '/sim', BP.dumps({'streams': [req]}), 'application/x-apple-binary-plist')
        check('in_key' not in seen[-1], 'music gets no microphone key')
    finally:
        rx.stop()
    import x15_live as X15
    sent = []

    class R(object):
        send_event = staticmethod(lambda plist, quiet=False: sent.append(plist) or True)
    fn = X15.Live15.siri_ask
    getattr(fn, '__func__', fn)(R(), 2)
    check(sent == [{'type': 'requestSiri', 'params': {'siriAction': 2}}], 'requestSiri: %r' % sent)


KEYS = '''#!%s
import os, sys, time
out = os.environ['SIRI_TEST_DIR']
def say(s):
    sys.stdout.write(s + '\\n'); sys.stdout.flush()
say('ready')
while not os.path.exists(os.path.join(out, 'press')):
    time.sleep(0.02)
say('pre'); time.sleep(0.1); say('hold'); time.sleep(0.5); say('up')
f = open(os.path.join(out, 'keys.txt'), 'w')
while True:
    l = sys.stdin.readline()
    if not l:
        break
    f.write(l); f.flush()
'''
SND = '''import os, sys
f = open(os.path.join(os.environ['SIRI_TEST_DIR'], 'snd.txt'), 'w')
while True:
    l = sys.stdin.readline()
    if not l:
        break
    f.write(l); f.flush()
    sys.stdout.write('ok ' + l); sys.stdout.flush()
f.write('end\\n')
'''


def t_live(tmp, exe, nat):
    """The whole receiver: the button's helper says "hold", the phone reads requestSiri on its event channel, sets
    the stream up, hears the car's microphone, speaks, and closes it."""
    import x15_live as X15
    X8, BP = X15.X8, X15.BP
    d = os.path.join(tmp, 'live')
    for x in ('', 'out', 'bin', 't', 'dump'):
        os.makedirs(os.path.join(d, x)) if x or not os.path.isdir(d) else None
    files = {'cpkeys': KEYS % sys.executable, 'snd.py': SND,
             'arecord': '#!/bin/sh\nexec "%s" "%s" 16\n' % (sys.executable, os.path.join(tmp, 'mic.py')),
             'aplay': '#!/bin/sh\nexec "%s" "%s" "%s"\n' % (sys.executable, os.path.join(tmp, 'player.py'),
                                                          os.path.join(d, 'out.pcm'))}
    for n, text in files.items():
        f = open(os.path.join(d, 'bin', n), 'w')
        f.write(text)
        f.close()
        os.chmod(os.path.join(d, 'bin', n), 0o755)
    saved, snd = dict(os.environ), M.snd_command
    os.environ.update({'PATH': os.path.join(d, 'bin') + os.pathsep + os.environ['PATH'], 'SIRI_TEST_DIR': d,
                       'X15_SIRI': '1', 'X15_CPSIRI': exe, 'X15_CPKEYS': os.path.join(d, 'bin', 'cpkeys'),
                       'X15_LINK_IFACE': '-', 'X15_GUIDE': '0', 'X15_HUD_DUMP': os.path.join(d, 'dump'),
                       'X15_TMP': os.path.join(d, 't'), 'X15_CPSTREAM': '-', 'X15_LIB': os.path.join(tmp, 'libcpchacha.so'),
                       'X15_TOUCH_PORT': '0', 'X15_KEYS_PORT': '0', 'X15_FIFO': os.path.join(d, 'fifo')})
    M.snd_command = lambda *a: ([sys.executable, os.path.join(d, 'bin', 'snd.py')], None)
    X15.A.LOGF = open(os.path.join(d, 'out', 'log.txt'), 'w')
    os.mkfifo(os.path.join(d, 'fifo'))
    got, ev, ph = [], None, None
    rx = X15.live15_factory(os.path.join(d, 'out'), X8.Store(os.path.join(d, 'state')), None, None, 0)
    rx.start()
    try:
        shared = bytearray(range(32))
        rx.shared = shared
        c = X8._Phone(rx.port)
        st, b = c.req('SETUP', '/sim', BP.dumps({'timingProtocol': 'NTP'}), 'application/x-apple-binary-plist')
        check(X15.SIRI is not None and not X15.SIRI.live, 'no button before the phone can be asked')
        ev = socket.create_connection(('::1', BP.loads(b)['eventPort']))
        c.req('RECORD', '/sim')
        erk, ewk = X8.event_keys(shared)
        ch = X8.Channel(ewk, erk)

        def events():
            buf = bytearray()
            while True:
                try:
                    data = ev.recv(65536)
                except (OSError, IOError):
                    break
                if not data:
                    break
                buf += ch.feed(data)
                while True:
                    req, used = X8.parse_request(buf)
                    if not req:
                        break
                    buf = buf[used:]
                    got.append((time.time(), BP.loads(req['body'])))
        th = threading.Thread(target=events)
        th.daemon = True
        th.start()

        def until(f, secs=5.0):
            end = time.time() + secs
            while time.time() < end and not f():
                time.sleep(0.01)
            return bool(f())
        check(until(lambda: X15.SIRI.taken), 'the button is taken once the phone is there')
        open(os.path.join(d, 'press'), 'w').close()

        def actions():
            return [p['params']['siriAction'] for _, p in got if p.get('type') == 'requestSiri']
        check(until(lambda: 2 in actions()), 'the phone reads "button down": %r' % got)
        ko, ki = X8.stream_keys(shared, -5)
        ph = Phone(nat, C32(ko), C32(ki))
        s1 = {'type': 100, 'streamConnectionID': -5, 'audioFormat': 16, 'audioType': 'speechRecognition', 'input': True,
              'dataPort': ph.port, 'audioLatencyMs': 32}
        t0 = time.time()
        st, b = c.req('SETUP', '/sim', BP.dumps({'streams': [s1]}), 'application/x-apple-binary-plist')
        port = BP.loads(b)['streams'][0]['dataPort']
        check(st == 200 and time.time() - t0 < 0.5, 'the stream is answered (%.2f s)' % (time.time() - t0))
        check(until(lambda: len(ph.got) > 30, 3.0) and ph.bad == 0, 'the car\'s microphone arrives (%d, bad %d)' % (
            len(ph.got), ph.bad))
        check(until(lambda: actions() == [1, 2, 3]), 'ready, down, up: %r' % actions())
        ph.talk(port, 1.0)
        c.req('TEARDOWN', '/sim', BP.dumps({'streams': [s1]}), 'application/x-apple-binary-plist')
        check(until(lambda: X15.SIRI.state == 'idle', 5.0), 'and everything closes: %s' % X15.SIRI.state)
        check(X15.siri_set(rx, False) == 'siri off' and until(lambda: not X15.SIRI.live), 'the menu\'s switch, live')
        check(X15.siri_set(rx, True) == 'siri on' and until(lambda: X15.SIRI.live), 'and on again')
    finally:
        rx.stop()
        X15.siri_stop()
        for x in (ev, ph):
            if x is not None:
                x.close()
        X15.SIRI = None
        M.snd_command = snd
        os.environ.clear()
        os.environ.update(saved)
    pcm = open(os.path.join(d, 'out.pcm'), 'rb').read()
    check(max(struct.unpack('<%dh' % (len(pcm) // 2), pcm)) > 5000, 'Siri was heard in the car')
    time.sleep(0.2)
    snd = open(os.path.join(d, 'snd.txt')).read().split('\n')
    check(snd[0] == 'mix 1' and [x for x in snd if x][-2:] == ['mix 0', 'end'], 'the car\'s channel: %r' % snd)
    check('streams 1' in open(os.path.join(d, 'dump', 'siri_last.txt')).read(), 'the record is written')


def C32(k):
    return bytes(bytearray(k))


def main():
    pure = '--pure' in sys.argv
    tmp = tempfile.mkdtemp(prefix='cp_siri_')
    try:
        for f in (t_gate, t_serve, t_hold, t_silent, t_phone_opens, t_car, t_life, t_failures, t_relay, t_menu):
            f()
        if not pure:
            t_keys(tmp)
            exe, nat = build(tmp)
            t_vector(exe)
            steady(lambda: t_talk(tmp, exe, nat), FAILS, ('evenly spaced', 'the chime does not close', 'counts',
                                                          'the first packet comes at once', 'the time stamps'))
            steady(lambda: t_forms(tmp, exe, nat), FAILS)
            steady(lambda: t_trouble(tmp, exe, nat), FAILS)
            steady(lambda: t_noise(tmp, exe), FAILS)
            t_receiver(tmp)
            steady(lambda: t_live(tmp, exe, nat), FAILS)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    py2 = os.environ.get('CP_TEST_PY')
    if py2 and sys.version_info[0] == 3:
        check(subprocess.call([py2, os.path.abspath(__file__), '--pure']) == 0, 'the same under %s' % py2)
    print('test_cp_siri: %d checks, %d failed (Python %d.%d)' % (COUNT[0], len(FAILS), sys.version_info[0],
                                                                sys.version_info[1]))
    return 1 if FAILS else 0


if __name__ == '__main__':
    sys.exit(main())
