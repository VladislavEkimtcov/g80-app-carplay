# -*- coding: utf-8 -*-
"""Host tests of Siri on the voice button (cp_siri.py, lib/cpsiri.c, lib/cpkeys.c, cp_snd.py's voice channel; spec 80
section 12).

    python3 test_cp_siri.py          CP_TEST_PY=/full/path/python2.7 also runs the pure parts under Python 2
"""
import collections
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
    check(g.ending() == [('mix', 0), ('main', 0x10, 0), ('paint', 5)], 'the channel first, then the source, then its app draws it')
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
        self.now = []                        # cp_snd's "now" lines, apart

    def start(self):
        self.starts += 1
        self.on = self.runs
        return self.runs

    def alive(self):
        return self.on

    def put(self, line):
        if not self.on:
            return False
        (self.now if line.startswith('now ') else self.got).append(line)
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
        self.ev, self.on = [], (0x10, 0)

    def start(self):
        return self.on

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
        self.acks = True
        self.snd.hook = lambda line: self.acks and line[:3] == 'mix' and self.s.on_snd('ok ' + line)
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


def t_source():
    """The car's source is sent again after our channel closes: cp_snd is told which."""
    r = Rig()
    check(r.snd.now == ['now 0x10 0'], 'known from the log: %r' % r.snd.now)
    r.log.ev = [('main', 0xB0, 0)]; r.run(0.3)
    check(r.snd.now[1:] == ['now 0xb0 0'], 'the driver chose XM')
    r.log.ev = [('main', 0xFE, 1)]; r.run(0.3)
    check(r.snd.now[-1] == 'now none', 'muted: the car sends it')
    r.log.ev = [('main', 0xB0, 0), ('main', 0x61, 0)]; r.run(0.3)
    check(r.snd.now[-1] == 'now 0x61 0', 'another app plays')
    r.s.extra = lambda: {'media': 1}
    r.run(0.3)
    check(r.snd.now[-1] == 'now 0x61 0 0xb0 0', 'our relay plays: at the end of CarPlay the radio')
    r.s.extra = lambda: {}
    r.log.ev = [('main', 0xB0, 0)]; r.run(0.3)
    r.clear()
    r.s.on_keys('hold'); r.s.on_keys('up')
    r.log.ev = [('mix', 1, 1), ('mix', 0, 1)]; r.run(5.5)
    check(r.s.state == 'idle' and r.snd.got[-1] == 'mix 0' and r.snd.now[-1] == 'now none', 'the map speaks at our end: not into its sentence')
    r.log.ev = [('mix', 1, 0), ('mix', 0, 0)]; r.run(0.3)
    check(r.snd.got[-1] == 'again' and r.snd.now[-1] == 'now 0xb0 0', 'after it')
    r.run(3)
    check(r.snd.got.count('again') == 1, 'once')
    r = Rig()
    r.log.on = None
    r.up[0] = False; r.run(0.1); r.up[0] = True; r.clear(); r.run(0.1)
    check(r.snd.got == ['query'], 'not in the log: asked for')
    r.s.on_snd('last none'); r.s.on_snd('last 0xb0')
    check(r.snd.now[-1] == 'now 0xb0 0', 'and known')
    r = Rig()
    r.acks = False
    r.clear(); r.s.on_keys('hold')
    check(r.audio.got == [], 'no microphone before the channel')
    r.s.on_snd('ok mix 1')
    check(r.audio.got == ['arm'], 'then at once')
    r.s.on_snd('refused mix: busy')
    check(r.s.state == 'idle' and r.audio.got[-1] == 'close' and not r.s.sent, 'no channel: ended')
    r = Rig()
    r.s.open_stream(META, b'\x01' * 32); r.run(3); r.clear(); del r.snd.now[:]
    r.snd.on = False; r.s.on_snd('gone')
    check(r.s.state == 'open' and r.snd.now == ['now 0x10 0'] and r.snd.got == ['mix 1'], 'the helper was killed: a new one opens the channel again')
    r.snd.on = False; r.s.on_snd('gone')
    check(r.s.state == 'idle', 'and once more at once: ended')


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
    for k, v in (('input', None), ('audioFormat', 0x8000), ('type', 101)):
        m = dict(META)
        m[k] = v
        check(r.s.open_stream(m, b'\x01' * 32) is None, 'not a talk we can serve: %s' % k)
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
    check([x for x in r.keys.got if x[:4] == 'pass'][-1] == 'pass 0', 'after it ours again; a spoken prompt is no reason')
    r.log.ev = [('mix', 1, 1)]
    r.run(0.3)
    check([x for x in r.keys.got if x[:4] == 'pass'][-1] == 'pass 1', 'the car\'s own voice command')
    r.log.ev = [('mix', 1, 0)]
    r.run(0.3)
    check([x for x in r.keys.got if x[:4] == 'pass'][-1] == 'pass 0', 'and its end')


CALL = dict(META, audioType='telephony')


def msg(*kv):
    return [(k, list(bytearray(v if isinstance(v, bytes) else bytes(bytearray([v]))))) for k, v in kv]


def t_calls():
    """A phone call or a voice app: the sound path without the voice button; the phone's calls and the wheel."""
    r = Rig(on=False, sound=True)
    r.run(0.2)
    check('voice 0' in r.keys.got, 'the voice button is the car\'s alone')
    r.clear()
    check(r.s.open_stream(CALL, b'\x01' * 32) == 7000 and r.audio.got[-1].endswith(' 50000 call') and r.snd.got == ['mix 1'],
          'a call: %r' % r.audio.got)
    r.run(12)
    check(r.keys.got.count('siri 1') == 0 and r.s.state == 'open' and r.snd.got.count('mix 1') >= 3, 'kept open; no Siri in it')
    r.s.teardown([100]); r.run(4)
    check(r.s.state == 'idle' and r.snd.got[-1] == 'mix 0' and r.s.count['calls'] == 1, 'hung up')
    check(r.s.open_stream(dict(CALL, audioType='default'), b'\x01' * 32) == 7000, 'an app that asks for the microphone')
    r.s.set(False, False)
    check(r.s.state == 'idle' and r.s.open_stream(CALL, b'\x01' * 32) is None, 'switched off in the middle')
    got, wants = [], {'media': 0, 'call': 0}
    r = Rig(on=False, sound=True, extra=lambda: wants, press=lambda n, d: got.append((n, d)))
    r.run(0.2)
    r.clear()
    wants.update({'media': 1})
    r.run(0.1)
    check('media 1' in r.keys.got, 'told at once')
    r.run(3)
    check(r.keys.got.count('media 1') >= 3, 'and once a second')
    check(not [k for k in r.keys.got if k.startswith('mute')], 'MUTE is not ours')
    for l in ('next 1', 'next 0', 'mute', 'call 1', 'junk 1', 'end 2'):
        r.s.on_keys(l)
    check(got == [('next', True), ('next', False), ('call', True)], 'presses: %r' % got)
    r.audio.got[:] = []
    r.s.set_level(6)
    check(r.audio.got == ['level 6'], 'the volume, live')
    r.audio.on = False
    r.run(0.1)
    check(r.s.open_stream(CALL, b'\x01' * 32) and r.audio.got[1].startswith('level 6'), 'a new cpsiri is told first: %r' % r.audio.got[:3])
    sent = []
    c = V.Calls(lambda m, b: sent.append((m, b)) or True)
    check(bytes(bytearray(c.start_body())) == b'\0\4\0\0\0\4\0\1\0\4\0\2\0\4\0\3\0\4\0\4', '0x4154 body')
    check(c.ringing() is None and not c.busy() and c.key('end') == 'no call' and c.key('call') == 'nobody is calling', 'no call')
    c.on_iap2(0x4155, msg((1, b'Mom\0'), (2, 2), (3, 1), (4, b'u1\0')))
    check(c.ringing() == u'Mom' and c.busy() and c.key('call') == 'answered' and sent == [(0x415B, [0, 5, 0, 0, 0])], 'answered')
    c.on_iap2(0x4155, msg((2, 4), (4, b'u1\0')))
    check(c.ringing() is None and c.busy() and c.key('end') == 'ended' and sent[-1][0] == 0x415C, 'ended')
    c.on_iap2(0x4155, msg((2, 0), (4, b'u1\0')))
    check(not c.busy(), 'over')
    c.on_iap2(0x4155, msg((0, b'+15550100\0'), (2, 1), (3, 2), (4, b'u2\0')))
    check(c.ringing() is None and c.busy(), 'our own call out is not somebody calling')
    c.on_iap2(0x4155, [(2, []), (77, [1, 2])])
    check(not V.Calls(None).busy() and V.Calls(None).key('call') == 'not possible', 'the phone did not allow it')


def t_life():
    r = Rig()
    r.s.on_keys('hold')
    r.up[0] = False
    r.clear()
    r.run(0.1)
    check([x for x in r.keys.got if x.startswith('siri') or x == 'quit'] == ['siri 0', 'quit'] and r.snd.got == ['mix 0'], 'the link is lost: %r' % r.keys.got)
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


def t_buttons_lost():
    """The launcher's helper ended, or the way to it: the car has the buttons until "ready"."""
    r = Rig()
    r.run(0.1)
    r.s.on_keys('hold')
    r.clear()
    r.s.on_keys('lost')
    check(r.asked[-1] == 3 and not r.s.taken and not r.s.held, 'held then: "button up" to the phone, nobody else will say it: %r' % r.asked)
    r.clear()
    r.s.on_keys('ready')
    r.run(0.1)
    check(r.s.taken and 'voice 1' in r.keys.got and r.keys.starts == 1, 'back: told all again: %r' % r.keys.got)
    # our "mix 1" came late in the car's log and was taken for the car's; our own closing ends that, too
    r = Rig()
    r.log.ev = [('mix', 1, 1)]
    r.run(0.3)
    check('pass 1' in r.keys.got and r.s.busy, 'somebody has the microphone')
    r.s.sent.append((0, r.c.t))
    r.log.ev = [('mix', 1, 0)]
    r.run(0.3)
    check(not r.s.busy and not r.s.car_open and [x for x in r.keys.got if x[:4] == 'pass'][-1] == 'pass 0',
          'closed is closed, whoever closed it: the voice button does not stay the car\'s')


def t_kept(tmp):
    """The records on the card, written while the session runs."""
    import x15_live as X15
    p = os.path.join(tmp, 'kept.txt')
    open(p, 'w').write('---- before\n    1.00 old\n')
    k, ev = X15.Kept(p), collections.deque(maxlen=3)
    k.save(ev)
    check(open(p).read().startswith('---- before'), 'nothing happened: nothing is written')
    ev.append('    1.00 a')
    k.save(ev)
    ev.append(u'    2.00 b')
    k.save(ev)
    txt = open(p).read()
    check(txt.count('----') == 2 and txt.split('\n')[1:] == ['    1.00 a', '    2.00 b', '---- before', '    1.00 old', ''],
          'this session once, then the earlier ones: %r' % txt)
    at = os.stat(p).st_ino
    k.save(ev)
    check(os.stat(p).st_ino == at, 'nothing new: not written again')
    X15.Kept(os.path.join(tmp, 'no', 'such')).save(ev)

    # the session is to end: written before anything is closed, whatever closing takes
    class Part(object):
        events = ['    1.00 button: hold']

    class Rx(object):
        quit = exiting = False
    keep, d, rx = (X15.SIRI, X15.MUSIC, X15.HUD_RELAY, X15.KEEP_S), os.path.join(tmp, 'card'), Rx()
    os.makedirs(d)
    old = os.environ.get('X15_HUD_DUMP')
    os.environ['X15_HUD_DUMP'] = d
    X15.SIRI, X15.MUSIC, X15.HUD_RELAY, X15.KEEP_S = Part(), None, None, 0.3
    th = threading.Thread(target=X15.keep_run, args=(rx,))
    th.start()
    f = os.path.join(d, 'siri_last.txt')
    time.sleep(0.8)
    check(os.path.exists(f) and 'hold' in open(f).read(), 'while it runs')
    X15.KEEP_S = 60.0
    time.sleep(0.4)
    Part.events = Part.events + ['    2.00 button: up']
    rx.exiting = True
    th.join(2.0)
    check(not th.is_alive() and 'button: up' in open(f).read(), 'and at the word that it ends')
    X15.SIRI, X15.MUSIC, X15.HUD_RELAY, X15.KEEP_S = keep
    if old is None:
        del os.environ['X15_HUD_DUMP']
    else:
        os.environ['X15_HUD_DUMP'] = old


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
    check(P.CONFIG['SIRI'][0] == 1, 'on by default (owner, 2026-12-29)')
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
            k = rnd.choice((59, 59, 63, 63, 76, 30, 64, 61))
            c = rnd.random()
            if c < 0.15:
                script.append('%d siri %d' % (t, rnd.randint(0, 1)))
            elif c < 0.3:
                script.append('%d pass %d' % (t, rnd.randint(0, 1)))
            elif c < 0.45:
                script.append('%d %s %d' % (t, rnd.choice(('voice', 'media', 'call')), rnd.randint(0, 1)))
            else:
                down[k] = 1 - down.get(k, 0)
                script.append('%d key %d %d' % (t, k, down[k]))
        for k in (59, 63, 76, 30, 64, 61):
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
    # MUTE, SEEK, CALL and END
    MD, MU = '%d key 63 1', '%d key 63 0'
    check(sim([MD % 0, MU % 100]) == ['key 63 1', 'key 63 0'], 'MUTE: the car\'s, at once')
    check(sim([MD % 0, '520 tick', '950 tick', MU % 1900]) == ['key 63 1', 'key 63 0'], 'held: the car\'s as well (owner, 2026-12-24)')
    seek = ['%d key 64 1', '%d key 64 0', '%d key 17 1', '%d key 17 0']
    check(sim([k % (10 * i + 10) for i, k in enumerate(seek)]) == ['key 64 1', 'key 64 0', 'key 17 1', 'key 17 0'], 'SEEK: the car\'s')
    check(sim(['0 media 1'] + [k % (10 * i + 10) for i, k in enumerate(seek)]) == ['next 1', 'next 0', 'prev 1', 'prev 0'], 'or ours')
    check(sim(['0 media 1', '10 key 64 1', '20 media 0', '30 key 64 2', '40 key 64 0', '50 key 64 1', '60 media 1', '70 key 64 0']) ==
          ['next 1', 'next 0', 'key 64 1', 'key 64 0'], 'a release goes the way its press went')
    check(sim(['0 call 1', '10 key 61 1', '20 key 61 0', '30 key 62 1', '40 call 0', '50 key 62 0', '60 key 61 1', '70 key 61 0']) ==
          ['call 1', 'call 0', 'end 1', 'end 0', 'key 61 1', 'key 61 0'], 'CALL and END')
    check(sim(['0 voice 0', D % 10, '700 tick', '950 key 76 1', '950 key 76 0', U % 2000]) ==
          ['key 59 1', 'key 76 1', 'key 76 0', 'key 59 0'], 'the voice button switched off')
    check(sim(['0 mute 1', '0 media 2', '0 nonsense 1', MD % 10, MU % 20]) == ['key 63 1', 'key 63 0'], 'bad settings change nothing')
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
    d = os.read(0, 1920)
    if not d:
        break
    if t is None:
        t = time.time()
        open(sys.argv[1] + '.t', 'w').write('%.6f' % t)
    out.write(d); out.flush(); n += len(d)
    w = t + n / 192000.0 - 0.12 - time.time()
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

    def talk(self, port, secs, amp=6000, hz=800, wave=None):
        t = time.time()
        for k in range(int(secs * 16000 / 120)):
            i = self.seq
            pcm = struct.pack('>120h', *wave[k * 120:(k + 1) * 120]) if wave else struct.pack('>120h', *[int(amp * math.sin(2 * math.pi * hz * (i * 120 + j) / 16000.0)) for j in range(120)])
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
    spx = os.path.join(HERE, 'third_party', 'speexdsp')
    spxc = [os.path.join(spx, f + '.c') for f in ('mdf', 'preprocess', 'fftwrap', 'smallft', 'filterbank')]
    inc = ['-DHAVE_CONFIG_H', '-I' + spx, '-I' + os.path.join(HERE, 'lib')]
    objs = [os.path.join(tmp, os.path.basename(f)[:-2] + '.o') for f in spxc]
    for f, o in zip(spxc, objs):
        subprocess.check_call(['cc', '-O2', '-w', '-c', '-o', o, f] + inc)
    ours = ['cc', '-O2', '-Wall', '-Wextra', '-Werror'] + inc
    cpdsp = os.path.join(HERE, 'lib', 'cpdsp.c')
    subprocess.check_call(ours + ['-o', exe, os.path.join(HERE, 'lib', 'cpsiri.c'), cpdsp, chacha] + objs + ['-lpthread', '-lm'])
    subprocess.check_call(ours + ['-o', os.path.join(tmp, 'test_cpdsp'), os.path.join(HERE, 'lib', 'test_cpdsp.c'), cpdsp] + objs + ['-lm'])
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
    s = Sound(tmp, exe, 'a', extra=('--duplex', '0', '--aec', '0'))      # steady tones: road noise to the canceller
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
    pcm = heard(s.out)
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


def heard(path):
    """What the player got, 48 kHz stereo, as 16 kHz mono."""
    pcm = open(path, 'rb').read()
    n = len(pcm) // 12 * 12
    return struct.unpack('<%dh' % (n // 2), pcm[:n])[::6]


def t_echo_alone(tmp):
    """The canceller by itself, in a car made of numbers."""
    p = subprocess.Popen([os.path.join(tmp, 'test_cpdsp')], stdout=subprocess.PIPE)
    out = p.communicate()[0].decode().strip()
    check(p.returncode == 0 and 'checks, 0 failed' in out, 'the echo canceller: %s' % out)


CABIN = '''import math, os, struct, sys, time
# the car's microphone: what its loudspeakers said 0.15 s ago, with some reflections, and a driver who says 500 Hz now
# and then; t = seconds since the start of the recorder
path, n, t0 = sys.argv[1], 0, time.time()
D = ((0, .5), (37, -.3), (90, .2), (233, .15), (610, -.08))
far, at, tp = [], 0, None
while True:
    d = t0 + (n + 1024) / 16000.0 - time.time()
    if d > 0:
        time.sleep(d)
    try:
        if tp is None:
            tp = float(open(path + '.t').read())
        f = open(path, 'rb'); f.seek(at); b = f.read(); f.close()
        b = b[:len(b) // 12 * 12]; at += len(b)
        far += struct.unpack('<%dh' % (len(b) // 2), b)[::6]
    except (IOError, OSError, ValueError):
        pass
    o = bytearray()
    base = None if tp is None else int((t0 - tp - 0.15) * 16000)
    for i in range(n, n + 1024):
        v = 0.0
        if base is not None:
            for k, g in D:
                j = base + i - k
                if 0 <= j < len(far):
                    v += g * far[j]
        s = i / 16000.0
        if s > 9.0 and s % 1.0 < 0.5:
            v += 1500 * math.sin(2 * math.pi * 500 * s)
        v = int(max(-32000, min(32000, v)))
        o += struct.pack('<hh', v, 0)
    n += 1024
    try:
        os.write(1, bytes(o))
    except OSError:
        break
'''


def t_echo(tmp, exe, nat):
    """The whole path: the other side talks for 13 s, its voice comes back through the car's microphone. First the
    microphone is closed meanwhile; then the echo is taken out and both sides are heard at once."""
    import random
    ko, ki = b'\x51' * 32, b'\x52' * 32
    f = open(os.path.join(tmp, 'cabin.py'), 'w')
    f.write(CABIN)
    f.close()
    ph = Phone(nat, ko, ki)
    out = os.path.join(tmp, 'out_echo.pcm')
    s = Sound(tmp, exe, 'echo', rec='exec "%s" "%s" "%s"' % (sys.executable, os.path.join(tmp, 'cabin.py'), out))
    s.p.put('open %s %s ::1 0 %d call' % (cp_tp.hexs(ko), cp_tp.hexs(ki), ph.port))
    port = int(s.wait('port ').split()[1])
    rnd, v, y, e, to = random.Random(3), [], 0.0, 0.0, 0.0
    for i in range(16000 * 13):                           # hiss in syllables: no speech, but as rich
        if i % 1600 == 0:
            to = rnd.choice((0.0, 0.5, 0.8, 1.0))
        e += (to - e) * 0.004
        y = 0.6 * y + rnd.uniform(-1, 1)
        v.append(int(5000 * e * y))
    t0 = time.time()
    ph.talk(port, 13.0, wave=v)
    time.sleep(0.3)
    s.p.put('close')
    s.wait('player end')
    check(s.wait('echo cancelled', 0.1), 'learned: %r' % [x for x in s.lines if x[:4] == 'echo'])
    st = s.stats()
    check(st.get('call') == '1' and st.get('echo') == 'cancelled' and 100 <= int(st['delay']) <= 1100, 'said so: %r' % st)

    def part(a, b):
        return [x for g in ph.got if t0 + a < g[0] < t0 + b for x in g[6]]

    def rms(v):
        return math.sqrt(sum([x * x for x in v]) / float(max(1, len(v))))
    first = [max([abs(x) for x in g[6]]) for g in ph.got if t0 + 1.0 < g[0] < t0 + 1.8]
    check(first and max(first) == 0, 'before that nothing goes back')
    late = part(7.6, 9.0)
    check(rms(late) < 150, 'then the echo is gone: %.0f (it was about 1200)' % rms(late))
    both = part(9.6, 13.0)
    lv = [level(both[i:i + 1600], 500) for i in range(0, len(both) - 1599, 1600)]
    loud = [x for x in lv if x > 700]
    check(len(loud) >= 8, 'and the driver is heard while the other side talks (%d tenths of about 17)' % len(loud))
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
        touched = lambda self: None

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
    snd = [x for x in snd if x and x != 'query' and not x.startswith('now ')]
    check(snd[0] == 'mix 1' and snd[-2:] == ['mix 0', 'end'], 'the car\'s channel: %r' % snd)
    check('streams 1' in open(os.path.join(d, 'dump', 'siri_last.txt')).read(), 'the record is written')


def t_glue(tmp):
    """The receiver between the wheel, the tile, the menu and the relay; the fuse of CALL_KEYS."""
    import x15_live as X15
    import x6_carplay as X6

    class Relay(object):
        def __init__(self):
            self.got, self.playing, self.src = [], False, False

        def __getattr__(self, name):
            return lambda *a: self.got.append((name,) + a)

        def play(self):
            self.got.append(('play',))
            return self.playing

        def holds(self):
            return self.src

    class Rx(X15.Live15):
        def __init__(self):
            self.sent, self.up, self.tile_done = [], True, None

        def send_hid(self, uid, rep):
            self.sent.append((uid, list(rep)))
            return True

        def siri_ready(self):
            return self.up
    keep = (X15.MUSIC, X15.CALLS, X15.SIRI, X6.CALL_STATE, X6.CALL_STATE_BODY, X6.CALL_CONTROL, X6.CALL_TRIED,
            X6.IDENTIFIED[0], dict(os.environ))
    d = os.path.join(tmp, 'glue')
    os.makedirs(d) if not os.path.isdir(d) else None
    fuse = os.path.join(d, 'call_keys.txt')
    try:
        for k in ('X15_MUSIC', 'X15_NAVI', 'X15_NAVI_VOICE', 'X15_SIRI', 'X15_CALL_KEYS'):
            os.environ.pop(k, None)
        rx, r = Rx(), Relay()
        X15.MUSIC, X15.CALLS, X15.SIRI = None, None, None
        check(X15.wheel_wants() == {'media': 0, 'call': 0}, 'nothing on: every button is the car\'s')
        X15.MUSIC = r
        r.src = True
        check(X15.wheel_wants() == {'media': 1, 'call': 0}, 'the relay says what it wants')
        rx.wheel('next', True); rx.wheel('next', False); rx.wheel('prev', True); rx.wheel('prev', False)
        ix = X15.common.MEDIA_INDEX
        check(rx.sent == [(2, [ix['next']]), (2, [0]), (2, [ix['prev']]), (2, [0])], 'SEEK: down and up: %r' % rx.sent)
        rx.wheel('call', True); rx.wheel('end', True)
        check(len(rx.sent) == 4, 'CALL and END without calls: nothing')
        del rx.sent[:]
        check(rx.tile_play('7') == 'audio relay off' and rx.sent == [], 'the tile without the relay: only opens CarPlay')
        os.environ['X15_MUSIC'] = '1'
        rx.up = False
        check(rx.tile_play('7') == 'not ready', 'no phone yet')
        rx.up = True
        check(rx.tile_play('7') == 'play' and rx.sent == [(2, [1]), (2, [0])] and ('play',) in r.got, 'then our source and Play')
        check(rx.tile_play('7') == 'done' and len(rx.sent) == 2, 'once for one tap')
        r.playing = True
        check(rx.tile_play('8') == 'play' and len(rx.sent) == 2, 'it plays already: not paused by it')
        X15.navi_set(rx, True)
        X15.music_set(rx, False)
        check(('set_navi', True) in r.got and ('set', False) in r.got and os.environ['X15_NAVI'] == '1'
              and os.environ['X15_MUSIC'] == '0', 'the two switches, live')
        X15.navi_voice_set(False)
        check(r.got[-1] == ('set_voice', False) and os.environ['X15_NAVI_VOICE'] == '0', 'CarPlay\'s own directions, live')
        X15.level_set('V', 6)
        check(r.got[-1] == ('set_level', 6) and os.environ['X15_NAVI_LEVEL'] == '6', 'their volume')
        X15.level_set('S', 99)
        check(os.environ['X15_SIRI_LEVEL'] == '12', 'Siri\'s, kept for the next receiver, within its limits')
        os.environ.pop('X15_SIRI_LEVEL'); os.environ.pop('X15_NAVI_LEVEL')
        # the fuse
        X15.calls_start(d)
        check(X15.CALLS is None and not os.path.exists(fuse), 'CALL_KEYS is off: nothing is declared')
        os.environ['X15_CALL_KEYS'] = '1'
        X15.calls_start(d)
        check(X15.CALLS is not None and X6.CALL_CONTROL, 'on: tried')
        X6.CALL_TRIED('sent')
        check(open(fuse).read() == 'sent\n', 'noted before the phone answers')
        X6.IDENTIFIED[0] = 'full'
        check(X15.wheel_wants(lambda: True)['call'] == 0 and open(fuse).read() == 'sent\n', 'not taken: the buttons stay the car\'s')
        X6.IDENTIFIED[0] = 'calls'
        X15.CALLS.on_iap2(0x4155, msg((1, b'Mom\0'), (2, 2), (3, 1), (4, b'u1\0')))
        check(X15.wheel_wants(lambda: False)['call'] == 1 and open(fuse).read() == 'sent\n' and r.got[-1] == ('show', u'Mom'),
              'it rings: CALL, END and the name')
        X15.wheel_wants(lambda: True)
        check(open(fuse).read() == 'works\n', 'the session came up with it')
        rx.wheel('call', True)
        check(X6.OUTBOX and X6.OUTBOX.pop()[0] == 0x415B, 'CALL answers')
        for word, again in (('sent', False), ('rejected', False), ('works', True)):
            X15.CALLS = None
            f = open(fuse, 'w')
            f.write(word + '\n')
            f.close()
            X15.calls_start(d)
            check((X15.CALLS is not None) == again, 'after "%s": %s' % (word, 'again' if again else 'never again'))
    finally:
        del X6.OUTBOX[:]
        X15.MUSIC, X15.CALLS, X15.SIRI, X6.CALL_STATE, X6.CALL_STATE_BODY, X6.CALL_CONTROL, X6.CALL_TRIED = keep[:7]
        X6.IDENTIFIED[0] = keep[7]
        os.environ.clear()
        os.environ.update(keep[8])


def C32(k):
    return bytes(bytearray(k))


def main():
    pure = '--pure' in sys.argv
    tmp = tempfile.mkdtemp(prefix='cp_siri_')
    try:
        for f in (t_gate, t_serve, t_hold, t_source, t_silent, t_phone_opens, t_car, t_calls, t_life, t_buttons_lost, t_failures, t_relay, t_menu):
            f()
        if not pure:
            t_glue(tmp)
            t_kept(tmp)
            t_keys(tmp)
            exe, nat = build(tmp)
            t_vector(exe)
            steady(lambda: t_talk(tmp, exe, nat), FAILS, ('evenly spaced', 'the chime does not close', 'counts',
                                                          'the first packet comes at once', 'the time stamps'))
            t_echo_alone(tmp)
            steady(lambda: t_echo(tmp, exe, nat), FAILS)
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
