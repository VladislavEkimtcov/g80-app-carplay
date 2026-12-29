# -*- coding: utf-8 -*-
"""Host tests of CarPlay's side of sharing the car's sound (cp_share.py, cp_service.AudioBridge; spec 80 section 11.7), with
the real Relay and Siri, a scripted cp_snd.py and a launcher made of lists.

    python3 test_cp_share.py          CP_TEST_PY=/full/path/python2.7 runs all of it under Python 2, too
"""
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
G80_PLATFORM = os.environ.get('G80_PLATFORM') or os.path.join(os.path.dirname(HERE), 'g80-platform')
for p in (HERE, os.path.join(HERE, 'lib'), os.path.join(G80_PLATFORM, 'sdk', 'python', 'g80guide')):
    if p not in sys.path:
        sys.path.insert(0, p)
import cp_music as M  # noqa: E402
import cp_service as SV  # noqa: E402
import cp_share as H  # noqa: E402
import cp_siri as V  # noqa: E402
import cp_snd as S  # noqa: E402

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


class Snd(object):
    """cp_snd.py's own Gate behind a list: what MICOM gets is in car.sent, and in the car's log."""

    def __init__(self, car, clock):
        self.car, self.gate, self.up, self.on_line, self.lines, self.dead = car, S.Gate(clock), False, None, [], False
        car.snds.append(self)

    def start(self):
        self.up = not self.dead
        return self.up

    def alive(self):
        return self.up

    def put(self, line):
        if self.up:
            self.lines.append(line)
            why = self.gate.offer(line)
            if why:
                self.car.words.append((self, why))
        return self.up

    def work(self, ops=None):
        for op in ops if ops is not None else iter(self.gate.take, None):
            if op[0] in ('main', 'mix', 'say'):
                ev = ('main', op[1], op[2]) if op[0] == 'main' else ('mix', S.CHANNEL[op[0]], op[1])
                self.car.log(*ev)
                self.car.words.append((self, 'ok main 0x%02x %d' % op[1:] if op[0] == 'main' else 'ok %s %s' % (op[0], op[-1])))

    def close(self, wait=0):
        if self.up:
            self.work(self.gate.ending())
        self.up = False


class Car(object):
    def __init__(self, src):
        self.src, self.sent, self.words, self.snds, self.readers = src, [], [], [], []

    def log(self, kind, a, b):
        self.sent.append((kind, a, b))
        if kind == 'main':
            self.src = a
        for r in self.readers:
            r.ev.append((kind, a, b))


class Log(object):
    """The car's log for one reader."""

    def __init__(self, car):
        self.car, self.ev, self.on = car, [], None
        car.readers.append(self)

    def start(self):
        self.ev = []
        self.on = (self.car.src, 0)
        return self.on if self.car.src != 0x61 else (0x10, 0)

    def poll(self):
        e, self.ev = self.ev, []
        return e


class Dumb(object):
    """cpaudio, cpsiri, cpkeys."""

    def __init__(self):
        self.up, self.got, self.hook = False, [], None

    def start(self):
        self.up = True
        return True

    def alive(self):
        return self.up

    def put(self, s):
        self.got.append(s)
        if self.hook:
            self.hook(s)
        return True

    def close(self, wait=0):
        self.up = False


META = {'type': 100, 'audioFormat': 16, 'audioType': 'speechRecognition', 'input': True, 'dataPort': 50000,
        'in_key': b'\x02' * 32, 'peer': ('fe80::1%ncm0', 6000, 0, 5)}
MEDIA = {'type': 100, 'audioFormat': 0x8000, 'audioType': 'media', 'input': None}
NAVI = {'type': 101, 'audioFormat': 0x8000, 'audioType': 'default', 'input': None}
KEY = b'\x01' * 32


class Rig(object):
    def __init__(self, src=0xB0, linked=True):
        self.c = Clock()
        self.car = Car(src)
        self.linked, self.said, self.who, self.pauses = linked, [], 'driver', []
        self.share = H.Share(lambda s: self.linked and (self.said.append(s) or True), lambda: self.who, None, self.c)
        self.audio, self.heard = Dumb(), 0
        self.audio.hook = self.player
        self.r = M.Relay(Snd(self.car, self.c), self.audio, Log(self.car), lambda: self.pauses.append(1), None, None, self.c, navi=True)
        self.talk = Dumb()
        self.talk.hook = lambda s: s.startswith('open') and self.s.on_audio('port 7000')
        self.s = V.Siri(Dumb(), self.talk, Snd(self.car, self.c), Log(self.car), lambda a: True, lambda: True, self.r.speech,
                        clock=self.c, extra=lambda: {'media': int(self.r.holds())})
        for x in (self.r, self.s):
            H.attach(self.share, x)
        self.run(0.3)
        self.new()

    def player(self, s):
        w = s.split()
        if w[0] == 'open':
            self.r.on_audio('port %s 5555' % w[1])
        elif w[0] == 'play' and w[1] != '0':
            self.r.on_audio('player start'); self.r.on_audio('player ready')
        elif s == 'play 0' and (self.r.player or self.r.say in ('play', 'end')):
            self.r.on_audio('player end 0')

    def run(self, secs):
        for i in range(int(round(secs * 20))):
            self.c.t += 0.05
            for x in self.car.snds:
                x.work()
            words, self.car.words = self.car.words, []
            for x, w in words:
                x.on_line(w)
            if i % 20 == 0 and self.r.media:
                self.r.on_audio('st m_heard=%d' % (self.heard * 1000))
            self.r.tick(); self.s.tick(); self.share.tick()

    def new(self):
        """(lines to the launcher, commands to the car) since the last call."""
        a, b = self.said[:], self.car.sent[:]
        del self.said[:], self.car.sent[:]
        return a, b

    def tell(self, *lines):
        for x in lines:
            self.share.on_line(x)

    def music(self):
        self.r.open_stream(MEDIA, KEY); self.r.on_audio('audible media'); self.run(0.3)


OURS, XM = ('main', 0x61, 0), ('main', 0xB0, 0)
SAY1, SAY0, MIX1, MIX0 = ('mix', S.SAY_CH, 1), ('mix', S.SAY_CH, 0), ('mix', 1, 1), ('mix', 1, 0)


def t_music():
    g = Rig()
    g.music(); g.run(2)
    check(g.new() == (['audio want music driver'], []) and g.r.state == 'claim', 'asked first')
    g.car.log('main', 0x61, 0); g.car.log('main', 0x10, 0); g.run(0.3); g.new()       # the other app lets go: FM, chosen meanwhile
    g.tell('yes music'); g.run(1)
    check(g.new() == ([], [OURS]) and g.r.state == 'hold' and not g.pauses, 'then taken')
    g.r.set(False); g.run(0.5)
    check(g.new() == (['audio done music end'], [('main', 0x10, 0)]), 'given back, then said')
    g = Rig()
    g.who = 'auto'
    g.music(); g.tell('no music busy'); g.run(2)
    check(g.new() == (['audio want music auto'], []) and g.r.state == 'idle' and g.pauses == [1], 'a phone that starts by itself: paused')
    g.who, g.heard = 'driver', 9
    g.run(1); g.heard = 0; g.r.on_audio('audible media'); g.run(0.5)
    check(g.new()[0] == ['audio want music driver'], 'play is pressed: asked again')
    g.tell('yes music'); g.run(1); g.new()
    g.tell('stop music surround'); g.run(1)
    check(g.new() == (['audio done music end'], [XM]) and g.r.state == 'idle' and len(g.pauses) == 2, 'another app is chosen')
    g.tell('go', 'hold', 'stop music surround'); g.run(1)
    check(g.new() == ([], []), 'lines that cross')
    g = Rig()
    g.music(); g.tell('yes music'); g.run(1); g.new()
    g.car.log('main', 0x10, 0); g.new(); g.run(0.5)
    check(g.new() == (['audio done music car'], []) and len(g.pauses) == 1, 'the driver chose the radio')
    g = Rig()
    g.music(); g.new(); g.r.teardown([100]); g.r.set(False); g.run(3)
    check(g.r.state == 'idle' and g.new() == (['audio done music end'], []), 'not wanted any more: withdrawn')
    g.tell('yes music'); g.run(1)
    check(g.new() == (['audio done music end'], []), 'a yes that comes too late')
    g = Rig()
    g.music(); g.run(6)
    check(g.r.state == 'hold' and OURS in g.new()[1], 'a launcher that does not answer')
    g = Rig()
    g.music(); g.tell('yes music'); g.run(1); g.new()
    g.r.snd.put('main 0'); g.r.snd.put('main 1'); g.run(0.5)
    x = g.new()                                  # (the relay did not ask for it itself and takes it for the driver's choice)
    check((x[0][:2], x[1]) == (['audio done music end', 'audio want music driver'], [XM]), 'given back and wanted again at once: asked again')


def t_text():
    g = Rig()
    line = 'text 04E2020000'
    g.r.snd.put(line); g.run(1)
    check(line not in g.car.snds[0].lines, 'no title on the cluster while another app plays')
    g.music(); g.tell('yes music'); g.run(1)
    g.r.snd.put(line)
    check(line in g.car.snds[0].lines, 'with our music')


def direction(g):
    g.r.open_stream(NAVI, KEY); g.r.on_audio('audible voice'); g.run(0.3)


def t_speech():
    g = Rig(src=0x61)                            # Surround plays
    direction(g)
    check(g.new() == (['audio want speech'], []) and 'play 2' not in g.audio.got, 'a direction over another app: asked')
    g.tell('yes speech other'); g.run(0.5)
    check(g.new() == ([], [SAY1]) and g.audio.got[-1] == 'play 2', 'spoken')
    g.run(12)
    check(g.new() == ([], []), 'a long one is kept open, not asked for again')
    g.r.on_audio('quiet voice'); g.run(0.3)
    check(g.new() == (['audio done voice end'], [SAY0]), 'closed, then said; the source is the other app\'s')
    direction(g); g.tell('no speech busy'); g.run(1)
    check(g.r.say is None and g.new() == (['audio want speech'], []), 'somebody else speaks: this one is not heard')
    g.r.on_audio('quiet voice'); direction(g); g.run(3.5)
    check(SAY1 in g.new()[1], 'no answer: it is spoken all the same')
    g = Rig()
    direction(g); g.r.on_audio('quiet voice'); g.run(0.2)
    check(g.new() == (['audio want speech', 'audio done voice end'], []), 'over before the answer: withdrawn')
    g.tell('yes speech own'); g.run(0.3)
    check(g.new() == (['audio done voice end'], []), 'and a late yes is given back')
    g.car.log('mix', 0, 1); g.car.log('mix', 0, 0); g.run(0.3)
    check(not g.r.mix_open, 'the map\'s voice after that is the map\'s')


def t_talk():
    g = Rig()                                    # the radio plays, no other app
    g.s.on_keys('hold'); g.s.on_keys('up')
    check(g.new() == (['audio want talk'], []) and 'arm' not in g.talk.got, 'Siri: asked, no microphone yet')
    g.tell('yes talk own'); g.run(0.2)
    check(g.new() == ([], [MIX1]) and g.talk.got[-1] == 'arm', 'open')
    g.s.open_stream(META, KEY); g.run(8); g.s.teardown([100]); g.run(1)
    check(g.new() == (['audio done voice end'], [MIX0, XM]), 'closed, SiriusXM sent again, then said')
    g = Rig(src=0x61)
    g.s.open_stream(META, KEY); g.tell('yes talk other'); g.run(1); g.new(); g.s.teardown(); g.run(1)
    check(g.new() == (['audio done voice end'], [MIX0]), 'Surround waits: it sends its source itself')
    g.s.open_stream(META, KEY); g.tell('yes talk other'); g.run(1); g.car.log('main', 0xB0, 0); g.run(0.3)
    g.tell('yes talk own'); g.new(); g.s.teardown(); g.run(1)
    check(g.new() == (['audio done voice end'], [MIX0, XM]), 'Surround died meanwhile: we do')
    g.s.open_stream(META, KEY); g.tell('no talk busy'); g.run(1)
    check(g.s.state == 'idle' and MIX1 not in g.new()[1], 'another app talks: ended cleanly')
    g = Rig()                                    # our own music, then Siri over it
    g.music(); g.tell('yes music'); g.run(1); g.new()
    g.s.on_keys('hold'); g.tell('yes talk own'); g.s.open_stream(META, KEY); g.run(5); g.s.on_keys('up'); g.s.teardown(); g.run(1)
    check(g.new() == (['audio want talk', 'audio done voice end'], [MIX1, MIX0, OURS]) and g.r.state == 'hold', 'over our own music: it goes on')
    g.car.snds[1].close(); g.car.snds[0].close()
    check(g.car.src == 0xB0, 'the end: the radio')
    g = Rig()
    g.music(); g.tell('yes music'); g.run(1); g.s.on_keys('hold'); g.tell('yes talk own'); g.run(1); g.new()
    g.car.snds[0].close(); g.car.snds[1].close()       # all of CarPlay killed in a talk, in the worse order
    check(g.new()[1] == [XM, MIX0, XM], 'killed: channel closed, the radio on, whoever ends last')
    g = Rig()                                    # "Hey Siri, play ..."
    g.s.open_stream(META, KEY); g.tell('yes talk own'); g.run(1); g.new()
    g.music(); g.tell('no music voice'); g.run(1)
    check(g.r.want or g.r.state == 'claim', 'the wish stays while somebody speaks')
    g.s.teardown(); g.run(1); g.tell('yes music'); g.run(2)
    check(g.r.state == 'hold' and g.car.src == 0x61, 'the music starts after it')


def t_lanes():
    g = Rig(src=0x61)
    direction(g); g.tell('yes speech other'); g.run(1); g.new()
    g.s.on_keys('hold'); g.run(0.5)              # Siri in the middle of a direction
    a, b = g.new()
    check(a == ['audio want talk'] and b == [SAY0], 'the direction stops; "done voice" is not said while Siri waits: %r %r' % (a, b))
    g.tell('yes talk other'); g.run(0.5)
    check(g.new() == ([], [MIX1]), 'Siri')
    g.s.on_keys('up'); g.run(6)
    check(g.new() == (['audio done voice end'], [MIX0]), 'one "done" for both')


def t_link():
    g = Rig(linked=False)
    g.music(); g.run(1)
    check(g.r.state == 'hold', 'no service: as with an older launcher')
    g.linked = True; g.share.on_link(True)
    check(g.new()[0] == ['audio want music auto'], 'it is back: told what we have')
    g.tell('no music busy'); g.run(1)
    check(g.r.state == 'idle' and g.car.src == 0xB0, 'another app has it by now')
    g = Rig()
    g.music(); g.s.on_keys('hold'); g.linked = False; g.share.on_link(False); g.run(0.5)
    check(g.new()[1][:1] in ([MIX1], [OURS]) and g.car.src == 0x61, 'gone while we waited: go on')
    g = Rig()
    g.music(); g.tell('yes music'); g.run(1); g.new(); g.r.stop(); g.s.stop()
    check(g.new() == (['audio done music end'], [XM]), 'the end of the session')


# ------------------------------------------------------------------ the service's side
class Slog(object):
    def __init__(self):
        self.got = []

    def add(self, s):
        self.got.append(s)


def t_bridge():
    d = tempfile.mkdtemp(prefix='cps')
    path, sent = os.path.join(d, 's'), []
    try:
        a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        chan = SV.Chan(a)
        slog = Slog()
        chan.side = B = SV.AudioBridge(lambda s: sent.append(s), slog, path)
        check(os.stat(path).st_mode & 0o77 == 0, 'only for this user and root')

        def turn(n=3):
            for _ in range(n):
                chan.poll(0.01)

        def new():
            o = sent[:]
            del sent[:]
            return o
        b.sendall(b'audio hold\naudio yes music\nok opened\n'); turn()
        check(new() == ['audio done music phone-gone'] * 2 and chan.lines == ['ok opened'], 'nobody there: answered at once; other lines stay')
        got = []
        link = H.Link(path)
        link.share = H.Share(link.send, None, None)
        link.share.on_line = got.append
        link.step(0); turn(); link.step(0); turn()
        check(link.sock is not None and B.conn is not None, 'connected')
        link.share.lock.acquire(); link.send('audio want music driver'); link.share.lock.release()
        turn()
        check(new() == ['audio want music driver'] and B.held['music'], 'up')
        b.sendall(b'audio yes music\n'); turn(); link.step(0.05)
        check(got == ['yes music'], 'down')
        b.sendall(b'audio stop music surround\n'); turn()
        B.work([], time.time() + 3)
        check(new() == ['audio done music device'] and B.conn is None, 'a receiver that does not let go: given up, before the launcher kills us')
        link.step(0.05); link.step(0.05)
        check(link.sock is None, 'and it is told')
        link.try_at = -1e9
        link.step(0); turn(); link.send('audio want talk'); turn(); new()
        link.sock.close(); link.sock = None
        turn()
        check(new() == [] and B.conn is None, 'the receiver ended: its helpers clean up first')
        B.work([], time.time() + 1.1)
        check(new() == ['audio done voice phone-gone'], 'then the launcher is told')
        link.try_at = -1e9
        link.step(0); turn(); link.send('audio want music auto'); turn(); new()
        B.work([], time.time() + 16)
        check(new() == ['audio done music device'] and B.conn is None, 'a receiver that hangs')
        class W(object):
            said, up = [], []
            answer = said.append
            on_link = up.append

            def tick(self):
                pass
        link.step(0.05); link.step(0.05)
        link.share.wheel = W()
        link.try_at = -1e9
        link.step(0); turn(); link.send('keys on 500'); turn()
        check(new() == ['keys on 500'] and B.keys and W.up == [True], 'the wheel: up')
        b.sendall(b'keys ready\naudio key next 1\n'); turn(); link.step(0.05)
        check(W.said == ['ready'] and got[-1] == 'key next 1', 'and down: %r %r' % (W.said, got))
        link.sock.close(); link.sock = None; turn()
        check(new() == ['keys off'] and not B.keys, 'the receiver ended: the buttons are the car\'s at once')
        b.sendall(b'keys ready\naudio key next 0\n'); turn()
        check(new() == [], 'nobody there: nothing to say')
        # what the car leaves in service.log: who has the music, whether the buttons are ours, each press; not each question
        del slog.got[:]
        link.try_at = -1e9
        link.step(0); turn()
        for x in ('audio want music driver', 'keys on 500', 'keys on 500', 'keys voice 1', 'keys voice 1', 'keys siri 0'):
            link.send(x)
        turn()
        b.sendall(b'audio no music voice\n'); turn()
        link.send('audio want music driver'); turn()
        b.sendall(b'audio no music voice\nkeys ready\nkeys pre\nkeys hold\nkeys up\nkeys lost\nkeys ready\naudio yes music\n'
                  b'audio key next 1\naudio key next 0\naudio key next 1\n'); turn()
        B.held['voice'] = True
        b.sendall(b'keys no busy\n'); turn()
        check(B.held['voice'], 'a "no" about the buttons is none about the voice')
        B.held['voice'] = False
        link.send('audio done music end'); turn()
        check(slog.got[1:] == ['music: want music driver', 'wheel: on', 'voice button held: ours', 'music: no music voice', 'wheel: ready',
                               'press: hold', 'wheel: lost', 'wheel: ready', 'music: yes music', 'press: SEEK next', 'press: SEEK next',
                               'wheel: no busy', 'music: done music end'], 'service.log: %r' % slog.got)
        for _ in range(B.LINES + 50):
            B.tell('press', 'tap')
        check(len(slog.got) <= B.LINES + 1 and 'the last' in slog.got[-1], 'and not without an end: %d' % len(slog.got))
        link.sock.close(); link.sock = None; turn(); new()
        chan.eof = False
        t = time.time()
        b.sendall(b'audio go\n')
        check(chan.request('rw', ('rw-ok',), 0.3, lambda s: None) is None and time.time() - t < 1.0, 'a request goes on beside it')
        B.close()
        check(not os.path.exists(path), 'cleaned up')
        for s in (a, b):
            s.close()
    finally:
        shutil.rmtree(d, ignore_errors=True)


def t_seek():
    """The launcher gives SEEK to who has the music."""
    got = []
    sh = H.Share(lambda s: True)
    sh.press = lambda n, d: got.append((n, d))
    for x in ('key next 1', 'key next 0', 'key prev 1', 'key prev 0', 'key next', 'key up 1', 'key next 2'):
        sh.on_line(x)
    check(got == [('next', True), ('next', False), ('prev', True), ('prev', False)], 'SEEK: down and up: %r' % got)


def t_wheel():
    """Siri's buttons are the launcher's: wanted once, asked for until they are there, whatever starts first."""
    clock, sent, up, link = Clock(), [], [], [True]

    def send(line):
        if link[0]:
            sent.append(line)
        return link[0]

    def new():
        o = sent[:]
        del sent[:]
        return o

    def later(s):
        clock.t += s
        w.tick()
    w = H.Wheel(H.Share(send), up.append, 400, clock)
    check(not w.alive() and not w.put('voice 1'), 'not started')
    w.answer('hold'); later(9); w.on_link(True)
    check(up == [] and new() == [], 'nobody wants them')
    check(w.start() and w.alive() and new() == ['keys on 400'], 'the launcher is asked')
    later(4)
    check(new() == [], 'waits')
    later(2)
    check(new() == ['keys on 400'], 'no answer: asked again')
    w.answer('ready'); w.answer('ready')
    later(60)
    check(up == ['ready'] and new() == [], 'ready, said once')
    for x in ('voice 1', 'siri 0', 'media 1', 'call 1'):
        check(w.put(x), x)
    check(new() == ['keys voice 1', 'keys siri 0', 'keys call 1'], 'told, but not whose SEEK is')
    for x in ('pre', 'hold', 'up', 'call 1'):
        w.answer(x)
    check(up[1:] == ['pre', 'hold', 'up', 'call 1'], 'its words come through')
    del up[:]
    w.answer('lost'); w.answer('lost')
    check(up == ['lost'] and w.alive(), 'the launcher\'s helper ended')
    w.answer('ready')
    check(up == ['lost', 'ready'] and new() == [], 'and is back')
    del up[:]
    link[0] = False
    w.on_link(False)
    check(up == ['lost'] and w.alive() and w.put('voice 1'), 'the service, or the whole launcher, is gone: still wanted')
    later(30)
    link[0] = True
    w.on_link(True)
    check(new() == ['keys on 400'], 'it is back: asked at once')
    w.answer('no busy')
    check(up == ['lost'], 'refused')
    later(6)
    check(new() == ['keys on 400'], 'and asked again')
    w.answer('ready')
    del up[:]
    check(w.put('quit') and not w.alive() and new() == ['keys off'] and up == ['gone'], 'given back')
    w.answer('hold'); later(9); w.on_link(False); w.on_link(True)
    check(up == ['gone'] and new() == [], 'a late word is dropped')
    link[0] = False
    check(w.start() and w.alive() and new() == [], 'started before the service is there')
    link[0] = True
    w.on_link(True)
    check(new() == ['keys on 400'], 'asked when it is')
    w.close()
    check(not w.alive() and new() == ['keys off'], 'closed')


def t_who():
    """The real receiver's word for who started the music; when the service has to stay."""
    import x15_live as L

    class Rx(object):
        pass
    by, rx = getattr(L.Live15.music_by, '__func__', L.Live15.music_by), Rx()
    check(by(rx) == 'driver', 'nothing known')
    rx.up_t = time.time() - 5
    check(by(rx) == 'auto', 'soon after the plug-in')
    getattr(L.Live15.touched, '__func__', L.Live15.touched)(rx)
    check(by(rx) == 'driver', 'after a touch')
    rx.driver_t, rx.up_t = 0.0, time.time() - 40
    check(by(rx) == 'driver', 'later on')
    L.MUSIC = Rx()
    L.MUSIC.alert = True
    check(by(rx) == 'auto', 'a ringtone')
    L.MUSIC = None
    for shared, cfg, want in ((False, 'NAVI', []), (True, 'NAVI', ['NAVI']), (True, 'SIRI', ['SIRI']), (False, 'MUSIC', ['MUSIC'])):
        rx.shared, rx.cfg = shared, dict([(k, int(k == cfg)) for k in ('MUSIC', 'NAVI', 'SIRI')])
        check(getattr(SV.Service.sound, '__func__', SV.Service.sound)(rx) == want, 'the service stays for %s: %r' % (cfg, want))


def main():
    for f in (t_music, t_text, t_speech, t_talk, t_lanes, t_link, t_bridge, t_seek, t_wheel, t_who):
        f()
    py2 = os.environ.get('CP_TEST_PY')
    if py2 and sys.version_info[0] == 3:
        check(subprocess.call([py2, os.path.abspath(__file__)]) == 0, 'the same under %s' % py2)
    print('test_cp_share: %d checks, %d failed (Python %d.%d)' % (COUNT[0], len(FAILS), sys.version_info[0], sys.version_info[1]))
    return 1 if FAILS else 0


if __name__ == '__main__':
    sys.exit(main())
