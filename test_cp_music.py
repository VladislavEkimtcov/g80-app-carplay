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


def update(title=None, artist=None, status=None, album=None, track=None, ms=None, app=None):
    item, play = bytearray(), bytearray()
    if title is not None:
        item += blk(1, title.encode('utf-8') + b'\x00')
    if artist is not None:
        item += blk(12, artist.encode('utf-8') + b'\x00')
    if album is not None:
        item += blk(6, album.encode('utf-8') + b'\x00')
    if track is not None:
        item += blk(7, struct.pack('>H', track))
    if status is not None:
        play += blk(0, [status])
    if ms is not None:
        play += blk(1, struct.pack('>I', ms))
    if app is not None:
        play += blk(7, app.encode('utf-8') + b'\x00')
    return [(0, list(item)), (1, list(play))]


# ------------------------------------------------------------------ pure parts
def t_now_playing():
    want = ('00180000 00040001 00040004 00040006 00040007 0004000c 00100001 00040000 00040001 00040007').replace(' ', '')
    got = binascii.hexlify(bytes(bytearray(M.start_body()))).decode()
    check(got == want, '0x5000 body as the working receiver, without artwork: %s' % got)
    n = M.NowPlaying()
    check(n.feed(update(u'Título', u'Björk', 1)) and (n.title, n.artist, n.status) == (u'Título', u'Björk', 1), 'full')
    check(not n.feed(update(status=2)) and n.title == u'Título' and n.status == 2, 'a delta keeps the rest')
    check(n.feed(update(u'Next')) and n.artist == u'Björk', 'title only')
    n.feed([(0, [0, 200, 0, 1, 65]), (1, [0, 1])])
    check(n.title == u'Next', 'malformed is ignored')
    n = M.NowPlaying()
    n.feed(update(u'Song', u'Band', 1, track=7, ms=61500), 100.0)
    check(n.track == 7 and n.position(100.0) == 61 and n.position(110.0) == 71, 'track, and the time goes on by itself')
    n.feed(update(status=2), 110.0)
    check(n.position(500.0) == 71, 'a pause stops it')
    n.feed(update(status=1), 600.0)
    check(n.position(601.0) == 72, 'and it goes on from there')
    n.feed(update(ms=5000), 700.0)
    check(n.position(700.0) == 5 and n.track == 7, 'wound back')
    n.feed(update(u'Other'), 800.0)
    check(n.position(800.0) is None and n.track == 0, 'another song: not the old numbers')
    n.feed([(1, list(blk(1, struct.pack('>I', 9000)))), (0, list(blk(1, b'Third\x00') + blk(7, b'\x00\x02')))], 900.0)
    check(n.position(900.0) == 9 and n.track == 2, 'the title behind the numbers')
    n = M.NowPlaying()
    check(n.feed(update(u'Episode 12', u'', album=u'The Show')) and n.line() == u'Episode 12 \u00b7 The Show', 'a podcast: its show')
    n = M.NowPlaying()
    check(n.feed(update(app=u'YouTube')) and n.line() == u'YouTube', 'no title at all: the app')


def t_frame():
    """0x114 as ExternalNotifier::SendClusterData_Progress builds it."""
    f = bytearray(M.state_frame(track=12, secs=3 * 3600 + 25 * 60 + 9))
    v = 0
    for x in f:
        v = (v << 8) | x
    got = [(v >> 57) & 0x7F, (v >> 56) & 0, (v >> 32) & 0xFFFF, (v >> 26) & 0x3F, (v >> 19) & 0x7F, (v >> 13) & 0x3F,
           (v >> 4) & 0x1FF, v & 0xF]
    check(len(f) == 8 and f[0] == 0x07 and f[1] == 0xFF and got[2:] == [12, 9, 25, 3, 0x1FF, 0xF], 'fields: %r' % got)
    check(M.state_frame(secs=5)[2:4] == b'\xff\xff', 'no track number: FFFF, as the factory')
    check(M.state_frame(secs=10 ** 7) and M.state_frame(track=70000, secs=1)[2:4] == b'\xff\xff', 'never out of its field')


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
    gaps = [b[0] - a[0] for a, b in zip(out, out[1:])]
    check(0.95 < min(gaps) and max(gaps) < 1.15, 'one a second, and it never stops: %.2f to %.2f' % (min(gaps), max(gaps)))
    ring = (line + s.GAP) * 3
    check([x for _, x in out[:40]] == [ring[k * 3 % (len(line) + 3):][:32] for k in range(40)], '3 on each time, the end runs into the start')
    n = len(out)
    s.set(line, 300.0)
    check(s.step(300.0) == ring[n * 3 % (len(line) + 3):][:32], 'the same song does not start over')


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
    check(g.take() == ('main', 0x10, 0) and g.ending() == [('paint', 5)] and g.ending() == [], 'given back once')
    g.offer('main 1'); c.t += 1; g.take()
    g.offer('text ' + cp_tp.hexs(S.tp_line(u'Song'))); g.take()
    check(g.ending() == [('text', S.TP_CLEAR), ('main', 0x10, 0), ('paint', 5)] and g.ending() == [], 'the end puts both back')
    g.offer('main 1'); c.t += 1; g.take(); g.offer('away')
    check(g.ending() == [], 'after the driver chose, nothing is put back')
    g = S.Gate(c)
    for bad in ('now', 'now 0xfe 0', 'now 0x61', 'now 0x10 2', 'now 0x61 0 0x61 0', 'now x 0', 'again', 'mix away', 'base mine'):
        check((g.offer(bad) or '').startswith('refused'), 'refused: %s' % bad)

    def talk(*lines):
        """Siri opened and closed: what is sent."""
        got = []
        for l in ('mix 1', 'mix 0') + lines:
            check(g.offer(l) is None, l)
            got += [g.take()]
        for _ in range(12):
            c.t += 0.1
            got += [g.take()]
        return [x for x in got if x]
    check(talk() == [('mix', 1), ('mix', 0)], 'source not known: nothing is sent again')
    g.offer('now 0xb0 0')
    check(talk() == [('mix', 1), ('mix', 0), ('main', 0xB0, 0), ('back',)], 'the source is sent again after Siri, and looked at')
    check(talk('mix 1', 'mix 0', 'now none')[:4] == [('mix', 1), ('mix', 0), ('mix', 1), ('mix', 0)], 'opened again at once: not into the talk')
    check(talk() == [('mix', 1), ('mix', 0)], 'another app sends it')
    g.offer('now 0x61 0 0x10 0')
    check(talk()[2:3] == [('main', 0x61, 0)] and not g.taken, 'the Jukebox source, without taking it')
    g.offer('mix 1'); g.take()
    check(g.ending() == [('mix', 0), ('main', 0x10, 0)] and g.ending() == [], 'the end: not the Jukebox source, it ends with us')
    g.offer('now 0x61 0'); g.offer('mix 1'); g.take()
    check(g.ending() == [('mix', 0)], 'another app\'s Jukebox source: that app sees to it')
    g.offer('now 0xb0 0'); g.offer('mix 1'); g.take(); c.t += S.MIX_KEEP_S + 1
    check([g.take(), g.take()] == [('mix', 0), ('main', 0xB0, 0)], 'a receiver that hangs: sent again too')
    c.t += 5; g.take()
    g.offer('say 1'); g.take(); g.offer('say 0')
    check([g.take(), g.take()] == [('say', 0), None], 'the map\'s channel: MICOM does it')
    g.offer('say 1'); g.take(); g.offer('say away')
    check(g.take() is None and g.ending() == [], 'the car has the channel: not closed')
    g.offer('say 1'); g.take(); g.offer('say again')
    check([g.take(), g.take()] == [('say', 1), None] and g.ending() == [('say', 0)], 'closed by the car in our sentence: opened again')
    g.offer('mix mine'); g.offer('mix 0')
    check(g.take() == ('mix', 0), 'opened by a helper that was killed: closed')
    g.offer('now 0x10 0'); g.offer('again'); c.t += 1
    check(g.take() == ('main', 0x10, 0), 'again')
    n = 0
    for _ in range(100):
        c.t += 0.2
        if g.offer('main 1') is None:
            n += 1
            g.take()
    check(n <= S.MAIN_PER_MIN, 'at most %d switches a minute' % S.MAIN_PER_MIN)
    check(S.TP_CLEAR == b'\x04\xe2\x02\x00\x00' and S.tp_line(u'AB') == b'\x04\xe2\x04A\x00B\x00', 'the factory payload')
    g = S.Gate(c)
    check(g.offer('say 1') is None and g.take() == ('say', 1) and g.offer('mix 1') is None and g.take() == ('mix', 1),
          'the prompt channel and the voice channel')
    c.t += S.MIX_KEEP_S + 1
    check([g.take(), g.take(), g.take()] == [('mix', 0), ('say', 0), None], 'a receiver that hangs: both close')
    g.offer('say 1'); g.take()
    check(g.ending() == [('say', 0)], 'and at the end')
    for bad in ('say', 'say 2', 'hush'):
        check((g.offer(bad) or '').startswith('refused'), 'refused: %s' % bad)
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
        self.snd.on = self.gate
        self.acks = True
        self.dead = self.two = False
        self.said = 'say 0'

    def gate(self, s):
        if s == 'main 1' and self.acks:
            self.r.on_snd('ok main 0x61 0')
            self.car.ev.append(('main', 0x61, 0))
        elif s in ('say 1', 'say 0') and self.acks:
            if s == self.said:
                return                       # a renewal
            self.said = s
            self.r.on_snd('ok ' + s)
            self.car.ev.append(('mix', S.SAY_CH, int(s[4])))         # our own line comes back in the car's log

    def player(self, s):
        if s == 'play 2':
            self.r.on_audio('player start')
            self.r.on_audio('player end 1' if self.dead else 'player ready')
            self.two = not self.dead
        elif s == 'play 0' and self.two:
            self.two = False
            self.r.on_audio('player end 0')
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
    check(g.r.state == 'idle' and g.snd.take() == [], 'directions alone do not take the source, and without the switch say nothing')


NAVI = {'type': 101, 'audioFormat': 0x8000, 'audioType': 'default', 'input': None}


def t_say():
    """Directions over the car's own source."""
    g = Rig(on=False, navi=True)
    check(g.r.open_stream(MEDIA, b'\x01' * 32) is None and g.r.open_stream(NAVI, b'\x01' * 32) == 5555, 'only directions')
    g.run(1)
    g.snd.take(); g.audio.take()
    g.r.on_audio('audible voice')
    g.r.tick()
    check(g.snd.take() == ['say 1'] and g.audio.take() == [], 'the channel first')
    g.run(0.4)
    check(g.audio.take() == ['play 2'] and g.r.state == 'idle' and g.r.say == 'play', 'then the words; the source stays')
    g.run(12)
    check(g.snd.take().count('say 1') == 2, 'a long one keeps it open')
    check(not g.r.mix_open, 'our own channel is not the car talking')
    g.r.on_audio('quiet voice')
    check(g.audio.take() == ['play 0'] and g.snd.take() == ['say 0'] and g.r.say is None, 'and closed after the last word')
    g.r.set_navi(False)
    g.r.on_audio('audible voice')
    g.run(1)
    check(g.snd.take() == [], 'switched off, live')
    g = Rig(navi=True)                               # with the relay: over the music nothing is switched
    g.r.open_stream(NAVI, b'\x01' * 32)
    g.play(); g.snd.take(); g.audio.take()
    g.r.on_audio('audible voice'); g.run(2, heard=0); g.r.on_audio('quiet voice'); g.run(1, heard=0)
    check(g.snd.take() == [] and g.audio.take() == [], 'our source is on: mixed there')
    g = Rig(navi=True)                               # music starts in the middle of a direction
    g.r.open_stream(NAVI, b'\x01' * 32)
    g.run(0.2)
    g.r.on_audio('audible voice'); g.run(0.6)
    g.r.open_stream(MEDIA, b'\x01' * 32); g.r.on_audio('audible media'); g.run(1, heard=0)
    check(g.r.state == 'idle' and 'main 1' not in g.snd.take(), 'music waits for the end of the sentence')
    g.r.on_audio('quiet voice'); g.run(1, heard=0)
    check(g.r.state == 'hold' and g.audio.take()[-1] == 'play 1', 'then it is the source')
    for what, ev in (('the car talks', ('mix', 1, 1)), ('the map talks', ('mix', 0, 1))):
        g = Rig(on=False, navi=True)
        g.r.open_stream(NAVI, b'\x01' * 32); g.run(0.2)
        g.car.ev = [ev]; g.run(0.2); g.snd.take()
        g.r.on_audio('audible voice'); g.run(1)
        check(g.snd.take() == [], '%s: ours waits' % what)
        g.car.ev = [(ev[0], ev[1], 0)]; g.run(0.5)
        check(g.snd.take()[:1] == ['say 1'], 'and comes after it')
    g.car.ev = [('mix', 0, 1)]; g.run(0.2)
    check(g.r.say is None and g.snd.take()[-1] == 'say away', 'the map starts during ours: one voice at a time, and its channel is not closed')
    check(g.r.mix_open == set([0]), 'the map speaks on')
    g.car.ev = [('mix', 0, 0)]; g.r.on_audio('quiet voice'); g.run(0.2); g.said = 'say 0'
    g.r.on_audio('audible voice'); g.run(0.6); g.snd.take()
    g.said = 'say 0'; g.car.ev = [('mix', 0, 0)]; g.run(0.2)
    check(g.snd.take() == ['say again'] and g.r.say == 'play' and not g.r.mix_open, 'the car closes the channel in our sentence: opened again')
    g.r.on_audio('quiet voice')
    check(g.snd.take() == ['say 0'], 'and closed after it')
    g = Rig(on=False, navi=True)
    g.r.open_stream(NAVI, b'\x01' * 32); g.run(0.2)
    g.r.on_audio('audible voice'); g.run(1)
    g.snd.take(); g.car.ev = [('mix', 1, 1)]; g.run(0.5)
    check(g.r.say is None and g.snd.take() == ['say 0'], 'the car\'s voice command opens: ours stops, it needs the device')
    g = Rig(on=False, navi=True)
    g.r.open_stream(NAVI, b'\x01' * 32); g.run(0.2)
    g.dead = True
    g.r.on_audio('audible voice'); g.run(3)
    o = g.snd.take()
    check(o == ['say 1', 'say 0'] and g.r.count['errors'] == 1, 'the device is busy: given up for this one: %r' % o)
    g.dead, g.acks = False, False
    g.audio.take()
    g.r.on_audio('quiet voice'); g.r.on_audio('audible voice'); g.run(5)
    check(g.snd.take() == ['say 1', 'say 0'] and 'play 2' not in g.audio.take(), 'no answer: nothing is played')
    g.acks = True
    g.r.on_audio('quiet voice'); g.r.on_audio('audible voice'); g.run(0.6)
    g.snd.take()
    g.r.speech(True)
    check(g.r.say is None and g.snd.take() == ['say 0'], 'Siri opens: the direction stops')


def t_chosen_by_voice():
    """"Sirius XM" to the car's own voice command, over a source of ours that SiriusXM lies under: the lines are those of a
    cancelled command, but for the one that names the command (emulator, UISM's own log, 2026-12-24)."""
    vr = b'Dec 24 07:35:43 localhost UIStateManagerDaemon[378]:  High      :: OnHandleVehicleVRCommand C[%d]\n'
    got = M.SourceLog('/nowhere')._parse(b''.join([vr.replace(b'%d', str(n).encode()) for n in (100, 101, 126, 200, 7)]))
    check(got == [('chose', 100, 0), ('chose', 126, 0)], 'a source and a channel are choices; pause, a phone call and the map are not: %r' % got)

    def rig():
        g = Rig(hold_s=60.0); g.play(); g.run(4); g.snd.take(); g.audio.take()
        return g
    base = rig().r.base[0]
    g = rig()
    g.car.ev = [('mix', 1, 1)]; g.run(2)
    g.car.ev = [('mix', 1, 0), ('main', base, 0)]; g.run(2)
    check('main 1' in g.snd.take() and g.r.state == 'hold', 'cancelled: ours is taken back')
    g = rig()
    g.car.ev = [('mix', 1, 1)]; g.run(2)
    g.car.ev = [('chose', 100, 0), ('mix', 1, 0), ('main', base, 0)]; g.run(2)
    sent = g.snd.take()
    check('away' in sent and 'main 1' not in sent and g.r.state == 'idle' and g.r.count['yields'] == 1, 'chosen: let go: %r' % sent)
    g = rig()
    g.car.ev = [('mix', 1, 1)]; g.run(2)
    g.car.ev = [('mix', 1, 0), ('main', base, 0), ('chose', 100, 0)]; g.run(2)
    sent = g.snd.take()
    check('away' in sent and 'main 1' not in sent and g.r.state == 'idle', 'the two lines the other way round: %r' % sent)
    g = rig()
    g.car.ev = [('chose', 100, 0)]; g.run(M.Relay.CHOSE_S + 1)
    g.car.ev = [('mix', 1, 1), ('mix', 1, 0), ('main', base, 0)]; g.run(2)
    check('main 1' in g.snd.take(), 'an old choice does not count')

    g = Rig(hold_s=60.0)
    g.car.ev = [('chose', 100, 0), ('main', base, 0)]; g.run(0.5)
    g.play(); g.run(3); g.snd.take()
    g.car.ev = [('mix', 1, 1), ('mix', 1, 0), ('main', base, 0)]; g.run(2)
    check('main 1' in g.snd.take(), 'nor one the car has answered before ours began')


def t_level():
    """The menu's volume for the directions."""
    g = Rig(on=False, navi=True)
    g.r.set_level(6)
    check(g.audio.take() == [], 'no cpaudio yet: nothing is sent')
    g.r.open_stream(NAVI, b'\x01' * 32)
    check(g.audio.take()[0] == 'level 6', 'told before the first word')
    g.r.set_level(-6)
    check(g.audio.take() == ['level -6'], 'live')


def t_voice():
    """The menu's switch for CarPlay's own directions; the car map's voice is not its business."""
    g = Rig(on=False, navi=True, voice=False)
    g.r.open_stream(NAVI, b'\x01' * 32)
    check(g.audio.take()[0] == 'vmute 1', 'off in the settings: cpaudio is told before the first word')
    g.r.command({'type': 'duckAudio', 'params': {'durationMs': 500, 'volume': -14.0}})
    check(g.audio.take() == [], 'and the music is not lowered')
    g.run(0.2); g.snd.take()
    g.car.ev = [('mix', 0, 1)]; g.run(0.2)
    check('hush' not in g.snd.take(), 'the car\'s own map voice speaks on')
    g.car.ev = [('mix', 0, 0)]; g.run(0.2)
    g.r.on_audio('quiet voice'); g.run(3); g.snd.take()
    g.r.set_voice(True)
    check(g.audio.take()[-1:] == ['vmute 0'], 'on, live')
    g.r.on_audio('audible voice'); g.run(0.6)
    check(g.snd.take()[-1:] == ['say 1'], 'a direction is heard')
    g.audio.take()
    g.r.set_voice(False); g.run(0.5)
    check(g.audio.take()[0] == 'vmute 1' and 'say 0' in g.snd.take() and g.r.say is None, 'off in the middle of one: it stops, the channel is closed')
    g = Rig(on=False, navi=True)
    g.r.set_voice(False)
    check(g.audio.take() == [], 'no cpaudio yet: nothing is sent')


def t_tile():
    """The tile in Home > Media, a ringtone, and who is calling."""
    g = Rig()
    check(not g.r.play(), 'nothing plays yet: Play is to be pressed')
    g.play()
    g.car.ev = [('main', 0xB0, 0)]; g.run(0.1)
    check(g.r.state == 'idle' and not g.r.holds(), 'the driver chose XM')
    g.r.on_audio('st m_heard=0')
    check(g.r.play(), 'the phone plays on')
    g.run(1, heard=0)
    check(g.r.state == 'hold' and g.r.holds(), 'the tile takes it back')
    g = Rig(hold_s=15.0)
    g.r.open_stream(dict(MEDIA, audioType='alert'), b'\x01' * 32)
    g.r.tick(); g.r.on_audio('audible media'); g.run(1, heard=0)
    check(g.r.state == 'hold', 'it rings through the car')
    for h in range(1, 5):
        g.run(1, heard=h * 1000)
    check(g.r.state == 'idle' and g.snd.take()[-1] == 'main 0', 'and the radio is back soon after')
    g = Rig()
    g.r.on_iap2(0x5001, update(u'Song', u'Band', 1)); g.play(); g.run(1, heard=0); g.snd.take()
    g.r.show(u'Mom'); g.run(1.5, heard=0)
    g.r.show(None); g.run(1.5, heard=0)
    t = [x for x in g.snd.take() if x.startswith('text')]
    check(t == ['text ' + cp_tp.hexs(S.tp_line(x)) for x in (u'Mom', u'Song \u00b7 Band')], 'the caller, then the song: %r' % t)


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
    g.play(); g.snd.take()
    g.snd.up = False; g.r.on_snd('gone')
    check(g.r.state == 'retry' and g.audio.take()[-1] == 'play 0' and g.snd.take()[:2] == ['now 0x10 0', 'again'],
          'the helper was killed: the sound stops, a new one gives the source back')
    g.run(2, heard=0)
    check(g.r.state == 'hold', 'and the music comes back')
    g.snd.up = g.snd.ok = False; g.r.on_snd('gone')
    check(g.r.state == 'idle' and g.audio.take()[-1] == 'play 0', 'no helper any more: silent')
    g = Rig(on=False, navi=True)
    g.r.open_stream(NAVI, b'\x01' * 32); g.run(0.2); g.r.on_audio('audible voice'); g.run(0.6); g.snd.take()
    g.snd.up = False; g.r.on_snd('gone')
    check(g.snd.take() == ['say mine', 'say 0'] and g.r.say is None, 'killed in a direction: the new one closes the channel')


def t_relay_share():
    """What cp_share.py says, and the handover from another app that played on the same source."""
    g = Rig(base=(0xB0, 0))
    g.acks = False
    g.r.open_stream(MEDIA, b'\x01' * 32); g.r.tick()
    g.r.on_audio('audible media'); g.run(0.2, heard=0)
    g.snd.take()
    g.car.ev = [('main', 0x10, 0)]; g.run(0.5, heard=0)          # the other app gives the car's source back
    check(g.r.state == 'claim' and not g.pauses and g.snd.take() == ['base 0x10 0'], 'not the driver choosing: only what we go back to')
    g.r.on_snd('ok main 0x61 0'); g.car.ev = [('main', 0x10, 0), ('main', 0x61, 0)]; g.run(1, heard=0)
    check(g.r.state == 'hold' and not g.pauses, 'also when its line comes late')
    g.car.ev = [('main', 0x10, 0)]; g.run(0.1, heard=0)
    check(g.r.state == 'idle' and len(g.pauses) == 1, 'after our own line it is the driver')
    g = Rig()
    g.acks = False
    g.play(); g.snd.take()
    g.r.on_snd('refused main: voice')
    check(g.r.state == 'idle' and g.r.want and not g.pauses, 'somebody speaks: the wish stays')
    g.run(0.8, heard=0)
    check(g.snd.take().count('main 1') == 1 and g.r.state == 'claim', 'asked again')
    g.r.on_snd('refused main: voice'); g.r.on_audio('st m_heard=4000'); g.run(1, heard=4000)
    check(g.r.state == 'idle' and not g.r.want, 'until the phone is silent')
    g.r.on_audio('audible media'); g.run(0.2, heard=0)
    g.r.on_snd('refused main: another app plays')
    check(g.r.state == 'idle' and not g.r.want and len(g.pauses) == 1, 'another app plays: the phone is paused')
    g = Rig()
    g.play(); g.snd.take(); g.audio.take()
    check(g.r.let_go('surround plays'), 'another app was chosen'); g.run(0.3, heard=0)
    check(g.snd.take() == ['main 0'] and g.audio.take() == ['play 0'] and len(g.pauses) == 1 and g.r.state == 'idle', 'silent, source back, phone paused')
    check(not g.r.let_go('again'), 'nothing to let go')
    g.r.on_audio('audible media'); g.run(1, heard=0)
    check(g.r.state == 'idle', 'a phone that plays on does not take it back')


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
    check(5 <= len(texts) <= 7 and texts[0] == 'text ' + cp_tp.hexs(S.tp_line(u'A much longer song title than fi')),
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
    can = Can()
    g = Rig(can=can)
    g.play()
    check(can.sent == [(0x114, M.state_frame())], 'the state goes out though the car\'s was never seen, and before a song is known')
    g.r.set(False)
    g.run(1)
    check(len(can.sent) == 1 and 'main 0' in g.snd.take(), 'nothing of the car\'s to put back: cp_snd asks its app')
    check(M.state_frame() == b'\x07\xff\xff\xff\xff\xff\xe0\x0f', 'the state-only frame')
    can = Can()
    g = Rig(can=can)
    can.inbox = [(0x114, FM114)]
    g.r.on_iap2(0x5001, update(u'Song', u'Band', 1, track=3, ms=10000))
    g.play(); g.run(4, heard=0)
    f = [d for i, d in can.sent]
    check(4 <= len(f) <= 6 and len(set(f)) == len(f) and all([bytearray(d)[2:4] == bytearray([0, 3]) for d in f]),
          'the time, once a second, with the track: %d' % len(f))
    g.r.on_iap2(0x5001, update(status=2)); g.run(1.2, heard=0); del can.sent[:]
    g.run(5, heard=0)
    check(can.sent == [], 'paused: nothing changes, nothing is sent')
    g.r.on_iap2(0x5001, update(status=1)); g.car.ev = [('mix', 1, 1)]; g.run(0.2, heard=0); del can.sent[:]
    g.run(3, heard=0)
    check(can.sent == [], 'nor while the car talks')


def t_cluster():
    """What a drive with Surround and calls does to the cluster (states as on the car, 2026-12-23 and -25)."""
    def st(op):
        return (0x114, bytes(bytearray([op] + [0xFF] * 7)))
    XM, OUR = (0x114, b'\xb1\xe0' + b'\xff' * 6), (0x114, M.state_frame())
    c, can, put, log = Clock(), Can(), [], []
    k = M.Cluster(lambda s: put.append(s) or True, lambda: can, log.append)

    def run(secs, **kw):
        end = c.t + secs
        while c.t < end:
            k.tick(c.t, **kw)
            c.t += 0.1
    can.inbox = [XM, st(0x72)]
    run(1)
    check(can.sent == [] and k.car == XM[1], 'not ours: only heard, and a call is not the car\'s source')
    can.inbox = [st(0x73)]
    run(1)
    check(k.car == XM[1], 'nor is its end')
    k.show(u'Song', c.t)
    run(1)
    check(can.sent == [OUR] and len(put) == 1, 'ours: the state and the line')
    can.inbox = [(0x114, M.state_frame(secs=7))]
    run(3)
    check(len(can.sent) == 1 and k.car == XM[1], 'another app of ours is not the car')
    can.inbox = [XM]
    run(0.3)
    check(len(can.sent) == 1, 'the radio wrote: not at once')
    run(1.5)
    check(can.sent == [OUR] * 2 and len(put) == 2, 'then the state and the line again')
    can.inbox = [st(0x74)]
    run(2, quiet=True)
    can.inbox = [XM, st(0x72)]
    run(100, quiet=True)
    check(len(can.sent) == 2 and len(put) == 2, 'a call stays on the cluster, however long')
    can.inbox = [st(0x73)]
    run(2, quiet=True)
    check(can.sent[2:] == [OUR] and len(put) == 2, 'its end: the state is ours again, the line when the car is quiet')
    run(1)
    check(len(put) == 3, 'now')
    can.inbox = [st(0x71)]
    run(50)
    check(len(can.sent) == 3, 'a call without an end')
    run(12)
    check(len(can.sent) == 4, 'we play, so it is over')
    k.show(u'x' * 40, c.t)
    del put[:]
    for _ in range(20):
        can.inbox = [XM]                         # an iPod underneath writes its time every second
        run(1)
    check(len(set(put)) > 5, 'a long line still moves (%d)' % len(set(put)))
    k.off()
    check(can.sent[-1] == XM and put[-1] == 'text ' + cp_tp.hexs(S.TP_CLEAR), 'given back')
    n = len(can.sent)
    run(5)
    check(len(can.sent) == n, 'and left alone')

    class Broken(Can):
        def send(self, i, d):
            raise OSError(105, 'no buffer space')
    del put[:], log[:]
    k = M.Cluster(lambda s: put.append(s) or True, Broken(), log.append)
    k.show(u'Song', c.t)
    run(5)
    check(len(put) == 1 and len(log) == 1, 'a bus that takes nothing: the line goes out, one word in the log %r' % (log,))
    made = []
    k = M.Cluster(lambda s: True, lambda: made.append(1) or can.nothing, log.append)
    run(25)
    check(len(made) == 3, 'no can0 yet: tried again every 10 s')


def t_paint():
    """Who draws the car's source again after ours."""
    c = Clock()
    for src, app in ((0x10, 5), (0xB0, 23), (0x41, 28), (0x70, 28), (0x00, None)):
        g = S.Gate(c)
        check(g.offer('base 0x%02x 0' % src) is None and g.offer('main 1') is None and g.take()[0] == 'main', 'taken')
        g.offer('text ' + cp_tp.hexs(S.tp_line(u'Song')))
        check(g.take()[0] == 'text', 'a line')
        c.t += 0.2
        check(g.offer('paint 0xb0').startswith('refused'), 'not while ours is on')
        g.offer('text ' + cp_tp.hexs(S.TP_CLEAR)); g.offer('main 0')
        check([g.take(), g.take()] == [('text', S.TP_CLEAR), ('main', src, 0)], 'the line goes at once, then the source')
        c.t += 1.0
        ops = [g.take(), g.take(), g.take()]
        check([o for o in ops if o and o[0] == 'paint'] == (app and [('paint', app)] or []), '0x%02x: %r' % (src, ops))
        c.t += 1.0
    g = S.Gate(c)
    g.offer('base 0xb0 0'); g.offer('main 1'); g.take(); c.t += 1
    g.offer('main 0'); g.take(); c.t += 0.2
    g.offer('main 1'); g.take(); c.t += 2
    check(g.take() is None, 'taken again at once: nobody draws')
    check([o[0] for o in g.ending()] == ['main', 'paint'], 'also after a crash')
    check(g.offer('paint 0x61').startswith('refused') and g.offer('paint x').startswith('refused') and
          g.offer('paint 0xb0') is None, 'only the car\'s own')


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
    check(('main', 0x61, 0) in calls and calls[-3:] == [('text', S.TP_CLEAR), ('main', 0x10, 0), ('paint', 5)],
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


def t_cpaudio_voice(tmp):
    """A direction alone (play 2): its own player, every word although the channel takes a while, no music in it; the
    driver's switch and its two notes."""
    import dcard
    exe, lib = build(tmp)
    enc = dcard.Native(lib).encrypt
    pl = os.path.join(tmp, 'player.py')
    open(pl, 'w').write(PLAYER)
    out = os.path.join(tmp, 'voice.pcm')
    if os.path.exists(out):
        os.remove(out)
    lines = []
    a = M.LineProc('cpaudio', [exe, '--player', 'exit 9', '--voice-player', 'exec "%s" "%s" "%s"' % (sys.executable, pl, out)],
                   None, lines.append)

    def wait(what, secs=4.0):
        end = time.time() + secs
        while time.time() < end:
            for i, x in enumerate(list(lines)):
                if x.startswith(what):
                    del lines[:i + 1]
                    return x
            time.sleep(0.01)
        return None
    a.start()
    k1, k2 = b'\x31' * 32, b'\x32' * 32
    a.put('open media ' + cp_tp.hexs(k1))
    music = Phone(enc, int(wait('port media').split()[2]), k1, 1000, 8000)
    a.put('open voice ' + cp_tp.hexs(k2))
    voice = Phone(enc, int(wait('port voice').split()[2]), k2, 3000, 8000)
    tm = threading.Thread(target=music.run, args=(4.5,))
    tm.start()

    def say(n):                                          # silence, n s of speech, silence: as the phone sends it
        voice.run(0.8, amp=0)
        voice.run(n)
        voice.run(1.6, amp=0)
    tv = threading.Thread(target=say, args=(1.5,))
    tv.start()
    check(wait('audible voice'), 'heard')
    time.sleep(0.6)                                      # the car's channel opens
    a.put('play 2')
    check(wait('player start') and wait('quiet voice', 6.0), 'over')
    a.put('play 0')
    check(wait('player end') == 'player end 0', 'played by the second player')
    tv.join(); tm.join()
    b = levels(open(out, 'rb').read())
    on = [i for i, (m, v) in enumerate(b) if v > 4000]
    check(72 <= len(on) <= 78, 'all of its 1.5 s, from the first word (%d blocks of 20 ms)' % len(on))
    check(on and on[0] <= 12, 'at once, not after the silence before it (block %d)' % (on[0] if on else -1))
    check(max([m for m, v in b]) < 400, 'no music in it')
    os.remove(out)
    a.put('vmute 1')
    del lines[:]
    say(0.5)
    check(not [x for x in lines if 'voice' in x and not x.startswith('st')], 'switched off: not even announced')
    a.put('vmute 0')
    was = sum([v for m, v in b if v > 4000]) / float(len(on))
    a.put('level 6')
    tv = threading.Thread(target=say, args=(0.6,))
    tv.start()
    check(wait('audible voice'), 'on again')
    a.put('play 2')
    wait('quiet voice', 6.0)
    a.put('play 0')
    wait('player end')
    tv.join()
    now = [v for m, v in levels(open(out, 'rb').read()) if v > 4000]
    ratio = sum(now) / max(1, len(now)) / was
    check(1.85 < ratio < 2.1, 'level 6: twice as loud (%.2f)' % ratio)
    a.close()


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
        for f in (t_now_playing, t_frame, t_line, t_scroll, t_gate, t_relay_basic, t_relay_silent, t_say, t_voice, t_level, t_chosen_by_voice, t_tile, t_relay_driver, t_relay_vr,
                  t_relay_blocked, t_relay_share, t_relay_off, t_relay_text, t_cluster, t_paint, t_serve):
            f()
        t_log(tmp)
        if '--pure' not in sys.argv:
            steady(lambda: t_cpaudio(tmp), FAILS, ('no starving',))
            steady(lambda: t_cpaudio_voice(tmp), FAILS)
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
