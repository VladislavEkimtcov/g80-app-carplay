# -*- coding: utf-8 -*-
"""Host tests of the CarPlay music relay (cp_music.py, cp_snd.py, lib/cpaudio.c; spec 80 section 11).

    python3 test_cp_music.py          CP_TEST_PY=/full/path/python2.7 also runs the pure parts under Python 2
"""
import binascii
import math
import os
import shutil
import signal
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


def blk(pid, body):
    body = bytearray(body)
    return bytearray(struct.pack('>HH', 4 + len(body), pid)) + body


def update(title=None, artist=None, status=None):
    item, play = bytearray(), bytearray()
    if title is not None:
        item += blk(1, title.encode('utf-8') + b'\x00')
    if artist is not None:
        item += blk(12, artist.encode('utf-8') + b'\x00')
    if status is not None:
        play += blk(0, [status])
    return [(0, list(item)), (1, list(play))]


# ------------------------------------------------------------------ pure parts
def t_now_playing():
    want = ('00180000 00040001 00040004 00040006 0004000c 00100001 00040000 00040001 00040007').replace(' ', '')
    got = binascii.hexlify(bytes(bytearray(M.start_body()))).decode()
    check(got == want.replace('00180000', '00140000'), '0x5000 body as the working receiver, without artwork: %s' % got)
    n = M.NowPlaying()
    check(n.feed(update(u'Título', u'Björk', 1)) and (n.title, n.artist, n.status) == (u'Título', u'Björk', 1), 'full')
    check(not n.feed(update(status=2)) and n.title == u'Título' and n.status == 2, 'a delta keeps the rest')
    check(n.feed(update(u'Next')) and n.artist == u'Björk', 'title only')
    n.feed([(0, [0, 200, 0, 1, 65]), (1, [0, 1])])
    check(n.title == u'Next', 'malformed is ignored')


def t_line():
    check(M.song_line(u'A', u'B') == u'A \u00b7 B' and M.song_line(u'A', u'') == u'A' and M.song_line(u'', u'') == u'',
          'title and artist')
    check(M.song_line(u'Hey\n\tyou \U0001F600!', u'X\u200b') == u'Hey you ! \u00b7 X', 'control characters and emoji out')


def t_scroll():
    s = M.Scroller()
    s.set(u'x' * 32, 0.0)
    check(s.step(0.0) == u'x' * 32 and s.step(100.0) is None, '32 characters stand still')
    line = u'Bohemian Rhapsody (Remastered 2011) \u00b7 Queen'
    s.set(line, 0.0)
    out, t = [], 0.0
    while t < 200:
        x = s.step(t)
        if x is not None:
            out.append((t, x))
        t += 0.1
    check(all([len(x) == 32 for _, x in out]), 'every window is 32 wide')
    check(out[0][1] == line[:32] and out[1][1] == line[3:35] and abs(out[1][0] - 3.0) < 0.2, 'stands 3 s, then 3 on')
    gaps = [b[0] - a[0] for a, b in zip(out, out[1:])]
    check(min(gaps) > 0.95, 'at most one a second')
    check([x for _, x in out].count(line[:32]) == 3 and out[-1][1] == line[:32], 'twice around, rests on the start')
    n = len(out)
    s.set(line, 300.0)
    check(s.step(300.0) is None and n == len(out), 'the same song does not start over')


def t_gate():
    c = Clock()
    g = S.Gate(c)
    check((g.offer('main 1') or '').startswith('refused') and g.take() is None, 'nothing taken without a source to go back to')
    check((g.offer('base 0x23 0') or 'ok') == 'ok' and 'disc' in (g.offer('main 1') or ''), 'never from a disc')
    for bad in ('base 0xfe 1', 'base 0x61 0', 'base 300 0', 'base x 0', 'main 0x41', 'main', 'rm -rf', '', 'text zz',
                'text ' + cp_tp.hexs(cp_tp.tp_street(u'Main St')), 'text 04E2FF41'):
        check((g.offer(bad) or '').startswith('refused'), 'refused: %s' % bad)
    check(g.offer('base 0x10 0') is None and g.offer('main 1') is None and g.take() == ('main', 0x61, 0), 'taken')
    g.offer('main 0')
    check(g.take() is None and g.wait() > 0, 'calls keep a gap')
    c.t += 1
    check(g.take() == ('main', 0x10, 0) and g.ending() == [], 'given back once')
    g.offer('main 1'); c.t += 1; g.take()
    g.offer('text ' + cp_tp.hexs(S.tp_line(u'Song'))); g.take()
    check(g.ending() == [('text', S.TP_CLEAR), ('main', 0x10, 0)] and g.ending() == [], 'the end puts both back')
    g.offer('main 1'); c.t += 1; g.take(); g.offer('away')
    check(g.ending() == [], 'after the driver chose, nothing is put back')
    n = 0
    for _ in range(100):
        c.t += 0.2
        if g.offer('main 1') is None:
            n += 1
            g.take()
    check(n <= S.MAIN_PER_MIN, 'at most %d switches a minute' % S.MAIN_PER_MIN)
    check(S.TP_CLEAR == b'\x04\xe2\x02\x00\x00' and S.tp_line(u'AB') == b'\x04\xe2\x04A\x00B\x00', 'the factory payload')
    check(S.last_source([0x8212, 0xB0, 0x22]) == 0xB0 and S.last_source([0x82, 0x12, 0x10]) == 0x10
          and S.last_source([1, 2]) is None and S.last_source(None) is None, 'the 0x0212 answer')


MM = 'Dec 21 22:53:26 localhost MMus[342]:  High      :: [184.934227] [342] %s to M%s(6) : %s \n'


def mm(hexs, tx=True):
    return MM % (('MW', 'icom', hexs) if tx else ('MICOM', 'W', hexs))


def t_log(tmp):
    p = os.path.join(tmp, 'log.log')
    open(p, 'w').write(mm('01 10 00 02 10 00') + mm('01 10 00 02 b0 00') + mm('81 10 00 02 41 00', False)
                       + mm('01 10 00 02 fe 01') + mm('01 10 00 02 61 00') + 'junk\n')
    s = M.SourceLog(p)
    check(s.start() == (0xB0, 0), 'the newest real source: not the mute, not ours, not an answer')
    check(s.poll() == [], 'nothing new')
    f = open(p, 'a'); line = mm('01 12 00 02 01 00')
    f.write(line[:30]); f.flush()
    check(s.poll() == [], 'half a line waits')
    f.write(line[30:] + mm('01 10 00 02 b0 00')); f.close()
    check(s.poll() == [('mix', 1, 0), ('main', 0xB0, 0)], 'in order')
    os.rename(p, p + '.1')
    check(s.poll() == [], 'gone for a moment')
    open(p, 'w').write(mm('01 10 00 02 11 00'))
    check(s.poll() == [('main', 0x11, 0)], 'a rotated log is read from its start')
    check(M.SourceLog(p + 'x').start() is None, 'no log')


# ------------------------------------------------------------------ the relay, with a car made of lists
class Fake(object):
    def __init__(self, ok=True):
        self.out, self.up, self.ok = [], False, ok
        self.on = None

    def start(self):
        self.up = self.ok
        return self.up

    def alive(self):
        return self.up

    def put(self, s):
        if self.up:
            self.out.append(s)
            if self.on:
                self.on(s)
        return self.up

    def close(self, wait=0):
        self.up = False

    def take(self):
        o, self.out = self.out, []
        return o


class Car(object):
    base = (0x10, 0)

    def __init__(self):
        self.ev = []

    def start(self):
        return self.base

    def poll(self):
        e, self.ev = self.ev, []
        return e


class Can(object):
    def __init__(self):
        self.inbox, self.sent = [], []

    def recv(self):
        return self.inbox.pop(0) if self.inbox else None

    def send(self, i, d):
        self.sent.append((i, d))
        return True

    def close(self):
        pass


MEDIA = {'type': 100, 'audioFormat': 0x8000, 'audioType': 'media', 'input': None}
FM114 = b'\x01\xff\x00\x01\x00\x00\x1f\xff'


class Rig(object):
    def __init__(self, base=(0x10, 0), can=None, **kw):
        self.c = Clock()
        self.snd, self.audio, self.car, self.pauses = Fake(), Fake(), Car(), []
        self.car.base = base
        self.snd.up = True
        self.r = M.Relay(self.snd, self.audio, self.car, lambda: self.pauses.append(self.c.t), can, None, self.c, **kw)
        self.audio.on = self.player
        self.snd.on = lambda s: s == 'main 1' and self.acks and self.r.on_snd('ok main 0x61 0')
        self.acks = True
        self.dead = False

    def player(self, s):
        if s.startswith('open'):
            self.r.on_audio('port %s 5555' % s.split()[1])
        elif s == 'play 1':
            self.r.on_audio('player start')
            self.r.on_audio('player end 1' if self.dead else 'player ready')
        elif s == 'play 0' and self.r.player:
            self.r.on_audio('player end 0')

    def run(self, secs, heard=None):
        n = int(secs * 10)
        for i in range(n):
            self.c.t += 0.1
            if heard is not None and i % 10 == 0:
                self.r.on_audio('st m_heard=%d' % heard)
            self.r.tick()

    def play(self):
        p = self.r.open_stream(MEDIA, b'\x01' * 32)
        self.r.tick()
        self.r.on_audio('audible media')
        self.run(1, heard=0)
        return p


def t_relay_basic():
    g = Rig()
    check(g.play() == 5555 and g.r.state == 'hold', 'music plays')
    check(g.snd.take() == ['base 0x10 0', 'main 1'], 'the source is taken once, with the way back first')
    check(g.audio.take()[1:] == ['play 1'], 'sound after the switch')
    g.run(14, heard=9000)
    check(g.r.state == 'hold', 'a pause keeps the source for a while')
    for h in range(10, 17):
        g.run(1, heard=h * 1000)
    check(g.r.state == 'idle' and g.snd.take() == ['main 0'] and g.audio.take() == ['play 0'],
          'after 15 s of silence the radio is back')
    g.r.on_audio('audible media')
    g.run(1, heard=0)
    check(g.r.state == 'hold', 'play again: taken again')
    g.r.stop()
    check(not g.snd.up and not g.audio.up, 'the end closes both')


def t_relay_silent():
    g = Rig()
    g.r.open_stream(MEDIA, b'\x01' * 32)
    g.run(5, heard=-1)
    check(g.snd.take() == [] and g.r.state == 'idle', 'an open but silent stream takes nothing')
    for meta in ({'type': 100, 'audioFormat': 16, 'audioType': 'speechRecognition', 'input': True},
                 {'type': 102, 'audioFormat': 0x400000}, {'type': 100, 'audioFormat': 0x8000, 'input': True}):
        check(g.r.open_stream(meta, b'\x01' * 32) is None, 'not ours: %r' % (meta,))
    check(g.r.open_stream(dict(MEDIA, type=101, audioType='default'), b'\x01' * 32) == 5555, 'directions')
    g.r.on_audio('audible voice')
    g.run(2)
    check(g.r.state == 'idle', 'directions alone do not take the source (step 2 of the plan)')


def t_relay_driver():
    g = Rig()
    g.play()
    g.snd.take(); g.audio.take()
    g.car.ev = [('main', 0xB0, 0)]
    g.run(0.1)
    check(g.r.state == 'idle' and g.snd.take() == ['away'] and g.audio.take() == ['play 0'] and len(g.pauses) == 1,
          'the driver picks XM: let go at once, phone paused, nothing given back')
    g.r.on_audio('audible media')
    g.run(2, heard=0)
    check(g.r.state == 'idle' and g.snd.take() == [], 'a phone that plays on does not take it back')
    g.r.on_audio('st m_heard=4000')
    g.r.on_audio('audible media')
    g.run(1, heard=0)
    check(g.r.state == 'hold' and g.snd.take()[0] == 'base 0xb0 0', 'play on the phone after the pause: taken from XM')
    g.car.ev = [('main', 0xB0, 0)]
    g.run(0.1)
    check(g.r.state == 'idle', 'the driver picks the same source again: also let go')


def t_relay_vr():
    g = Rig()
    g.play()
    g.snd.take(); g.audio.take()
    g.car.ev = [('mix', 1, 1)]
    g.run(3, heard=0)
    g.car.ev = [('mix', 1, 0), ('main', 0x10, 0)]
    g.run(0.2, heard=0)
    check(g.r.state == 'hold' and g.snd.take() == [], 'VR closed: wait a moment')
    g.run(1, heard=0)
    check(g.snd.take() == ['main 1'] and g.audio.take() == [] and not g.pauses, 'then take the source back')
    g.car.ev = [('main', 0xFE, 1), ('main', 0x10, 0)]
    g.run(1, heard=0)
    check(g.r.state == 'hold' and g.snd.take() == ['main 1'], 'mute and back is not the driver choosing')
    g.car.ev = [('main', 0xFE, 1), ('main', 0x23, 0)]
    g.run(1, heard=0)
    check(g.r.state == 'idle' and g.r.base == (0x23, 0), 'mute, then a disc (car, 2026-12-16): the driver chose')
    g = Rig()
    g.play()
    for _ in range(8):
        g.car.ev = [('mix', 1, 0), ('main', 0x10, 0)]
        g.run(1, heard=0)
    check(g.r.state == 'idle', 'no endless fight over the source')


def t_relay_blocked():
    g = Rig(base=(0x23, 0))
    g.play()
    check(g.r.state == 'idle' and 'main 1' not in g.snd.take(), 'a disc is left alone')
    g = Rig(base=None)
    g.play()
    check(g.snd.take() == ['query'], 'no source in the log: ask')
    g.r.on_snd('last 0xb0')
    g.run(1, heard=0)
    check(g.r.state == 'hold' and g.snd.take() == ['base 0xb0 0', 'main 1'], 'the answer is the way back')
    g = Rig(base=None)
    g.play()
    g.run(4, heard=0)
    check(g.r.state == 'idle' and g.snd.take() == ['query'], 'no answer: nothing is taken')
    g = Rig()
    g.acks = False
    g.play()
    check(g.r.state == 'claim' and 'play 1' not in g.audio.take(), 'no sound before the source is switched')
    g.run(5, heard=0)
    check(g.r.state == 'idle' and g.snd.take()[-1] == 'main 0', 'no answer: given up, and given back')
    g = Rig()
    g.dead = True
    g.play()
    g.run(12, heard=0)
    o = g.snd.take()
    check(o.count('main 1') == 4 and o.count('main 0') == 4 and g.r.state == 'idle', 'a busy device: 3 more tries, always given back')
    g = Rig()
    g.play()
    g.r.on_snd('gone')
    check(g.r.state == 'idle' and g.audio.take()[-1] == 'play 0', 'without the helper the sound stops')


def t_relay_off():
    g = Rig()
    g.play()
    g.snd.take()
    g.r.set(False)
    g.run(0.3)
    check(g.snd.take() == ['main 0'] and g.r.state == 'idle', 'the menu switch gives the source back')
    check(g.r.open_stream(MEDIA, b'\x01' * 32) is None, 'and later streams are not ours')
    g = Rig()
    g.play(); g.snd.take()
    g.r.teardown([110])
    check(g.r.media, 'a screen teardown is not ours')
    g.audio.take()
    g.r.command({'type': 'duckAudio', 'params': {'durationMs': 500, 'volume': -13.98}})
    g.r.command({'type': 'unduckAudio', 'params': {'durationMs': 500}})
    g.r.command({'type': 'modesChanged'})
    check(g.audio.take() == ['duck -1398 500', 'unduck 500'], 'the phone ducks')


def t_relay_text():
    can = Can()
    g = Rig(can=can)
    can.inbox = [(0x114, FM114)]
    g.r.on_iap2(0x5001, update(u'Song', u'Band', 1))
    g.run(1)
    check(g.snd.take() == [], 'no text before our source is on')
    g.play()
    g.run(1, heard=0)
    texts = [x for x in g.snd.take() if x.startswith('text')]
    check(texts == ['text ' + cp_tp.hexs(S.tp_line(u'Song \u00b7 Band'))] and can.sent == [(0x114, M.state_frame())],
          'one line, and the Jukebox state')
    g.r.on_iap2(0x5001, update(u'A much longer song title than fits', None))
    g.r.on_iap2(0x5001, update(None, u'Someone Else'))
    g.run(6, heard=0)
    texts = [x for x in g.snd.take() if x.startswith('text')]
    check(3 <= len(texts) <= 5 and texts[0] == 'text ' + cp_tp.hexs(S.tp_line(u'A much longer song title than fi')),
          'a long one scrolls, both parts changed at once (%d)' % len(texts))
    g.car.ev = [('mix', 1, 1)]
    g.run(5, heard=0)
    check([x for x in g.snd.take() if x.startswith('text')] == [], 'no scrolling while the car talks')
    can.inbox = [(0x114, FM114)]
    g.run(2, heard=0)
    check(can.sent[1:] == [(0x114, M.state_frame())], 'the radio wrote its state: ours again')
    g.r.set(False)
    g.run(1)
    o = g.snd.take()
    check(o == ['text ' + cp_tp.hexs(S.TP_CLEAR), 'main 0'] and can.sent[-1] == (0x114, FM114),
          'cleared, and the radio\'s state is back: %r' % (o,))
    g = Rig(can=Can())
    g.r.on_iap2(0x5001, update(u'Song', u'Band', 1))
    g.play()
    check(g.r.can.sent == [], 'no state frame when there is none to go back to')
    check(M.state_frame() == b'\x07\xff\xff\xff\xff\xff\xe0\x0f', 'the state-only frame')


# ------------------------------------------------------------------ cp_snd.py as a process
def t_serve():
    r, w = os.pipe()
    calls, lines = [], []

    class Out(object):
        def write(self, s):
            lines.append(s.strip())

        def flush(self):
            pass

    def call(op):
        calls.append(op)
        return 0x10 if op[0] == 'query' else None
    t = threading.Thread(target=S.serve, args=(r, Out(), call))
    setsid, os.setsid = os.setsid, lambda: None
    try:
        t.start()
        os.write(w, b'query\nbase 0x10 0\nmain 1\ntext ' + cp_tp.hexs(S.tp_line(u'Song')).encode() + b'\nbad\n')
        time.sleep(0.5)
        os.close(w)                       # CarPlay died
        t.join(5)
    finally:
        os.setsid = setsid
        os.close(r)
    check(('main', 0x61, 0) in calls and calls[-2:] == [('text', S.TP_CLEAR), ('main', 0x10, 0)],
          'lines sent together all count; its input closed: text cleared, source back: %r' % calls)
    check('last 0x10' in lines and 'refused bad' in lines, 'answers')


# ------------------------------------------------------------------ cpaudio with real packets
def build(tmp):
    exe = os.path.join(tmp, 'cpaudio')
    subprocess.check_call(['cc', '-O2', '-Wall', '-Wextra', '-Werror', '-o', exe, os.path.join(HERE, 'lib', 'cpaudio.c'),
                           os.path.join(HERE, 'lib', 'cpchacha.c'), '-lpthread'])
    lib = os.path.join(tmp, 'libcpchacha.so')
    subprocess.check_call(['cc', '-O2', '-shared', '-fPIC', '-o', lib, os.path.join(HERE, 'lib', 'cpchacha.c')])
    return exe, lib


class Phone(object):
    """One stream: a big-endian tone in the phone's packets, in real time."""
    N = 352

    def __init__(self, enc, port, key, hz, amp):
        self.enc, self.port, self.key, self.hz, self.amp = enc, port, key, hz, amp
        self.u = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
        self.i = 0

    def packet(self, i, amp=None):
        a = self.amp if amp is None else amp
        v = [int(a * math.sin(2 * math.pi * self.hz * (i * self.N + j) / 48000.0)) for j in range(self.N)]
        pcm = b''.join([struct.pack('>hh', x, x) for x in v])
        hdr = struct.pack('>BBHII', 0x80, 0x60, i & 0xFFFF, (i * self.N) & 0xFFFFFFFF, 0x1234)
        n8 = struct.pack('<Q', i)
        return hdr + self.enc(self.key, b'\x00' * 4 + n8, pcm, hdr[4:12]) + n8

    def run(self, secs, amp=None, drop=()):
        t = time.time()
        for k in range(int(secs * 48000 / self.N)):
            if k not in drop:
                self.u.sendto(self.packet(self.i, amp), ('::1', self.port))
            self.i += 1
            d = t + (k + 1) * self.N / 48000.0 - time.time()
            if d > 0:
                time.sleep(d)


# "aplay" of the host: takes 48 kHz stereo S16 in real time, as a sound card does
PLAYER = '''import os, sys, time
out, t, n = open(sys.argv[1], 'ab'), None, 0
while True:
    d = os.read(0, 1920)
    if not d:
        break
    t = t or time.time()
    out.write(d); out.flush(); n += len(d)
    w = t + n / 192000.0 - 0.06 - time.time()
    if w > 0:
        time.sleep(w)
'''


def level(pcm, hz, at, secs):
    """Amplitude of one tone in S16_LE stereo PCM."""
    v = struct.unpack('<%dh' % (len(pcm) // 2), pcm)[::2][int(at * 48000):int((at + secs) * 48000)]
    re = sum([x * math.cos(2 * math.pi * hz * i / 48000.0) for i, x in enumerate(v)])
    im = sum([x * math.sin(2 * math.pi * hz * i / 48000.0) for i, x in enumerate(v)])
    return 2 * math.hypot(re, im) / max(1, len(v))


def levels(pcm):
    """[(1000 Hz, 3000 Hz)] amplitude of each 20 ms: whole periods of both, so a lost packet spoils one block only."""
    n = 960 * 4
    return [(level(pcm[i:i + n], 1000, 0, 0.02), level(pcm[i:i + n], 3000, 0, 0.02))
            for i in range(0, len(pcm) - n + 1, n)]


def near(got, want, tol):
    return abs(got - want) <= tol


def t_cpaudio(tmp):
    import dcard
    exe, lib = build(tmp)
    enc = dcard.Native(lib).encrypt
    pl = os.path.join(tmp, 'player.py')
    open(pl, 'w').write(PLAYER)
    out = os.path.join(tmp, 'out.pcm')
    if os.path.exists(out):
        os.remove(out)                    # a run before this one (steady)
    lines = []
    a = M.LineProc('cpaudio', [exe, '--player', 'exec "%s" "%s" "%s"' % (sys.executable, pl, out)], None, lines.append)

    def wait(pred, secs=3.0):
        end = time.time() + secs
        while time.time() < end:
            got = [x for x in list(lines) if pred(x)]
            if got:
                return got[-1]
            time.sleep(0.01)
        return None
    check(a.start(), 'cpaudio runs')
    k1, k2 = b'\x11' * 32, b'\x22' * 32
    a.put('open media ' + cp_tp.hexs(k1))
    a.put('open voice ' + cp_tp.hexs(k2))
    p1, p2 = wait(lambda x: x.startswith('port media')), wait(lambda x: x.startswith('port voice'))
    check(p1 and p2, 'two ports')
    music = Phone(enc, int(p1.split()[2]), k1, 1000, 8000)
    voice = Phone(enc, int(p2.split()[2]), k2, 3000, 8000)
    music.run(0.3, amp=0)
    check(not wait(lambda x: x.startswith('audible'), 0.1), 'silence is not music')
    music.run(0.5)
    check(wait(lambda x: x == 'audible media') and not os.path.exists(out), 'music is heard, nothing plays unasked')
    voice.u.sendto(b'\x00' * 1444, ('::1', voice.port))        # garbage on the port
    a.put('play 1')
    tm = threading.Thread(target=music.run, args=(6.0,), kwargs={'drop': (300, 301)})
    tm.start()
    time.sleep(2.0)
    a.put('duck -1398 200')
    time.sleep(0.3)
    voice.run(1.0)
    a.put('unduck 200')
    time.sleep(0.5)
    tm.join()
    a.put('play 0')
    check(wait(lambda x: x == 'player end 0'), 'the player ends cleanly')
    st = wait(lambda x: x.startswith('st '))
    time.sleep(1.1)
    st = dict([kv.split('=') for kv in [x for x in lines if x.startswith('st ')][-1].split()[1:]])
    a.close()
    pcm = open(out, 'rb').read()
    secs = len(pcm) / 192000.0
    check(5.5 < secs < 6.7, 'about 6 s of sound (%.2f)' % secs)
    # What is played when follows this computer's clock, a busy one is late: so not "at 3.0 s", but what comes after what
    b = levels(pcm)
    both = [i for i, (m, v) in enumerate(b) if near(v, 8000, 500) and near(m, 1600, 250)]
    alone = [i for i, (m, v) in enumerate(b) if near(m, 8000, 300) and v < 300]
    check(len(both) >= 20, 'under the voice the music is 14 dB down (%d blocks of 20 ms)' % len(both))
    mid = both[len(both) // 2] if both else 0
    check(len([i for i in alone if i < mid]) >= 40, 'music at its level, right byte order, before it')
    check(len([i for i in alone if i > mid]) >= 40, 'and back up after it')
    check(len([1 for m, v in b if v > 7000 and m > 3000]) <= 15, 'the voice is never under loud music for long')
    check(st['m_bad'] == '0' and st['v_bad'] == '1' and st['m_lost'] == '2', 'counts: %r' % st)
    check(int(st['m_under']) <= 2 and st['m_over'] == '0', 'no starving, no overflow: %r' % st)


def t_cpaudio_ends(tmp):
    exe = os.path.join(tmp, 'cpaudio')
    lines = []
    a = M.LineProc('cpaudio', [exe, '--player', 'exit 1'], None, lines.append)
    a.start()
    a.put('play 1')
    time.sleep(1.0)
    check('player end 1' in lines, 'a player that cannot open the device is reported: %r' % lines)
    a.close()
    err = os.path.join(tmp, 'noise.err')
    noise = 'yes "ALSA lib pcm.c:2400:(snd1_pcm_wait_nocheck) Calling My Poll" | head -20000 >&2; echo busy >&2; exit 1'
    a = M.LineProc('cpaudio', [exe, '--player', noise], None, lines.append, errlog=err)
    a.start()
    a.put('play 1')
    time.sleep(1.0)
    a.close()
    check(open(err).read() == 'busy\n', 'the ALSA library\'s debug lines (24 KB a second on the unit) are not kept')
    a = M.LineProc('cpaudio', [exe, '--player', 'exec sleep 60'], None, lines.append)
    a.start()
    p = a.p
    a.put('play 1')
    time.sleep(0.5)
    t = time.time()
    a.close(4.0)
    check(time.time() - t < 3.5 and p.returncode == 0, 'a stuck player does not keep it (%.1f s, rc %r)' % (time.time() - t, p.returncode))
    a = M.LineProc('x', ['/does/not/exist'])
    check(not a.start() and not a.put('x'), 'a missing helper is no crash')


def t_receiver(tmp):
    """SETUP on the real receiver: with the hook the port is cpaudio's, without it the old one."""
    import x8_receiver as X8
    import bplist as BP
    out = os.path.join(tmp, 'rx')
    for d in ('', 'rtsp', 'pairing', 'streams'):
        os.makedirs(os.path.join(out, d)) if not os.path.isdir(os.path.join(out, d)) else None
    X8.A.LOGF = open(os.path.join(out, 'log.txt'), 'w')
    rx = X8.Receiver(out, X8.Store(os.path.join(out, 'state')), None, None, port=0)
    seen = []
    rx.audio_open = lambda meta, key: (seen.append((meta, len(bytearray(key)))), 4321 if meta['type'] == 100 else None)[1]
    rx.start()
    try:
        ph = X8._Phone(rx.port)
        rx.shared = bytearray(32)
        body = BP.dumps({'streams': [{'type': t, 'streamConnectionID': 7, 'audioFormat': 0x8000, 'audioType': 'media'}
                                     for t in (100, 101)]})
        st, b = ph.req('SETUP', '/sim', body, 'application/x-apple-binary-plist')
        got = BP.loads(b)['streams']
        check(got[0] == {'type': 100, 'streamConnectionID': 7, 'dataPort': 4321} and got[1]['dataPort'] not in (0, 4321),
              'SETUP answers with the relay\'s port, or drains: %r' % got)
        check(len(seen) == 2 and seen[0][1] == 32, 'the hook gets the key')
    finally:
        rx.stop()


def main():
    tmp = tempfile.mkdtemp(prefix='cp_music_')
    try:
        for f in (t_now_playing, t_line, t_scroll, t_gate, t_relay_basic, t_relay_silent, t_relay_driver, t_relay_vr,
                  t_relay_blocked, t_relay_off, t_relay_text, t_serve):
            f()
        t_log(tmp)
        if '--pure' not in sys.argv:
            steady(lambda: t_cpaudio(tmp), FAILS, ('no starving',))
            steady(lambda: t_cpaudio_ends(tmp), FAILS)
            t_receiver(tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    py2 = os.environ.get('CP_TEST_PY')
    if py2 and sys.version_info[0] == 3:
        check(subprocess.call([py2, os.path.abspath(__file__), '--pure']) == 0, 'the same under %s' % py2)
    print('test_cp_music: %d checks, %d failed (Python %d.%d)' % (COUNT[0], len(FAILS), sys.version_info[0],
                                                                 sys.version_info[1]))
    return 1 if FAILS else 0


if __name__ == '__main__':
    sys.exit(main())
