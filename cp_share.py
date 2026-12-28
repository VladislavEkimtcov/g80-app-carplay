# -*- coding: utf-8 -*-
"""CarPlay's side of sharing the car's sound with other apps (launcher 1.11.0, g80-platform specs/30_launcher.md
section 11; spec 80 section 11.7).

    Relay (cp_music.py) --> SndGate --> cp_snd.py --> MICOM
    Siri  (cp_siri.py)  --> SndGate --> cp_snd.py --> MICOM
                              |  Share: one state for both
                              '--> Link --> /tmp/g80carplay_audio.sock --> cp_service.py --> the launcher

The relay and Siri talk to cp_snd.py through an object with start, put, alive and close. SndGate is one more of them: it
holds "main 1", "say 1" and "mix 1" back until the launcher has said yes, and tells it when CarPlay has let go. It is
attached only when the launcher shares the sound out (X15_AUDIO=1); without it nothing here runs.

SEEK is the launcher's to give (launcher 1.13.0, its section 12): "audio key next|prev 1|0" comes in here while our music is the
car's source. Wheel asks it for the other buttons (voice, CALL, END) and is Siri's `keys` in the place of lib/cpkeys.

When the service cannot be reached, everything goes on unasked, as with an older launcher; when it is back it is told
what CarPlay holds. Lock order: relay or Siri, then Share. Share never calls up with its own lock held.

Head unit Python 2.6; also Python 3. Host tests: test_cp_share.py.
"""
import os
import select
import socket
import sys
import threading
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
for _p in (os.path.join(_HERE, 'lib'), _HERE):      # lib/ = in the repository; one folder on the car
    if _p not in sys.path:
        sys.path.append(_p)
import cp_clock  # noqa: E402,F401  (before our other modules: time.time() never jumps)

SOCK = '/tmp/g80carplay_audio.sock'
KIND = {'say': 'speech', 'mix': 'talk'}


class Share(object):
    """send(line) -> False when the launcher cannot be asked. by() -> 'driver' or 'auto': who started the music."""
    MUSIC_S = 5.5                        # the launcher answers within 5 s
    VOICE_S = 2.5                        # a sentence cannot wait longer
    DONE_S = 1.0                         # no word from cp_snd that it let go

    def __init__(self, send, by=None, log=None, clock=time.time):
        self.send_out = send
        self.by = by or (lambda: 'driver')
        self.log = log or (lambda s: None)
        self.clock = clock
        self.lock = threading.RLock()
        self.gates = []
        self.let_go = lambda why: False  # the relay's
        self.press = lambda name, down: None     # SEEK: next, prev
        self.wheel = None
        self.music = None                # None, asked, yes, giving
        self.music_at = 0.0
        self.music_gate = None
        self.wish = False                # wanted again while the source is given back
        self.voice = None                # None, speech, talk: what the launcher said yes to
        self.own = True                  # we send the main source again after our channel; else the app that waits
        self.lanes = {'say': [None, 0.0, None], 'mix': [None, 0.0, None]}     # asked, open, closing, sending; since; gate

    def _send(self, line):
        ok = self.send_out('audio ' + line)
        if ok:
            self.log('share: > %s' % line)
        return ok

    # -- from the relay and Siri, by way of their gate
    def put(self, gate, line):
        self.lock.acquire()
        try:
            up, p = gate.snd.alive(), line.split()
            c, v = (p + ['', ''])[:2]
            if c == 'main':
                self.music_gate = gate
                (self._main_on if v == '1' else self._main_off)(gate)
            elif c == 'away':
                gate.snd.put(line)
                if self.music in ('yes', 'giving'):
                    self._music_done('car')
                elif self.music == 'asked':
                    self._music_done('end')
            elif c == 'text':
                if self.music in ('yes', 'giving'):      # one field for all apps
                    gate.snd.put(line)
            elif c == 'now':
                gate.now = line
                self._tell_now(gate)
            elif c == 'again':
                if self.own:
                    gate.snd.put(line)
            elif c in self.lanes:
                self._lane(gate, c, v, line)
            else:
                gate.snd.put(line)
            return up
        finally:
            self.lock.release()

    def _tell_now(self, gate):
        line = gate.now if self.own else 'now none'
        if line is not None and line != gate.now_told and gate.snd.put(line):
            gate.now_told = line

    def _main_on(self, gate):
        if self.music == 'yes':
            gate.snd.put('main 1')
        elif self.music == 'giving':
            self.wish = True
        elif self.music is None:
            self.music, self.music_at = 'asked', self.clock()
            if not self._send('want music %s' % self.by()):
                self.music = 'yes'
                gate.snd.put('main 1')

    def _main_off(self, gate):
        self.wish = False
        if self.music == 'asked':
            self._music_done('end')
            return
        gate.snd.put('main 0')
        if self.music == 'yes':
            self.music, self.music_at = 'giving', self.clock()

    def _music_done(self, why):
        self.music = None
        self._send('done music %s' % why)
        if self.wish:
            self.wish = False
            self._main_on(self.music_gate)

    def _lane(self, gate, c, v, line):
        lane, now = self.lanes[c], self.clock()
        lane[2] = gate
        if v == '1':
            if lane[0] == 'open':
                gate.snd.put(line)
            elif lane[0] != 'asked':
                if self.voice == 'talk' or self.voice == KIND[c]:
                    self._open(c)
                else:
                    lane[0], lane[1] = 'asked', now
                    if not self._send('want %s' % KIND[c]):
                        self._open(c)
        elif v in ('mine', 'again'):
            gate.snd.put(line)
            lane[0] = 'open'
        elif lane[0] == 'asked':
            lane[0] = None
            self._voice_over()
        else:
            gate.snd.put(line)
            if lane[0] == 'open':
                lane[0], lane[1] = 'closing' if v == '0' else None, now
                self._voice_over()

    def _open(self, c):
        lane = self.lanes[c]
        lane[0], lane[1] = 'open', self.clock()
        self._tell_now(lane[2])
        lane[2].snd.put(c + ' 1')

    def _voice_over(self, why='end'):
        if [x for x in self.lanes.values() if x[0] is not None]:
            return
        self._send('done voice %s' % why)
        self.voice, self.own = None, True
        for g in self.gates:
            self._tell_now(g)

    def closed(self, gate):
        """The gate's cp_snd has ended: everything it held is given back."""
        self.lock.acquire()
        try:
            self.wish = False
            if gate is self.music_gate and self.music is not None:
                self._music_done('end')
            mine = [x for x in self.lanes.values() if x[2] is gate and x[0] is not None]
            for x in mine:
                x[0] = None
            if mine:
                self._voice_over()
        finally:
            self.lock.release()

    # -- from cp_snd
    def answer(self, gate, line):
        self.lock.acquire()
        try:
            p = line.split()
            if p[:2] == ['ok', 'main']:
                if self.music == 'giving' and gate is self.music_gate and p[2:3] != ['0x61']:
                    self._music_done('end')
                for x in self.lanes.values():
                    if x[2] is gate and x[0] == 'sending':
                        x[0] = None
                        self._voice_over()
            elif p[:1] == ['ok'] and len(p) == 3 and p[1] in self.lanes and p[2] == '0':
                x = self.lanes[p[1]]
                if x[0] == 'closing':
                    # Siri's channel: the source follows, and the next app must not take it before that
                    again = p[1] == 'mix' and (gate.now_told or 'now none') != 'now none'
                    x[0] = 'sending' if again else None
                    self._voice_over()
            elif p == ['gone']:
                gate.now_told = None
        finally:
            self.lock.release()

    # -- from the launcher
    def on_line(self, line):
        p, calls = line.split(), []
        self.lock.acquire()
        try:
            self.log('share: < %s' % line[:80])
            if p[:2] == ['yes', 'music']:
                if self.music == 'asked':
                    self.music = 'yes'
                    self.music_gate.snd.put('main 1')
                elif self.music is None:
                    self._send('done music end')         # withdrawn meanwhile
            elif p[:2] == ['no', 'music']:
                if self.music == 'asked':
                    self.music = None
                    calls.append((self.music_gate.up, 'refused main: ' + (
                        'voice' if p[2:] == ['voice'] else 'another app plays')))
                elif self.music == 'yes':                # told again after a restart of the service
                    calls.append((self.let_go, 'another app plays'))
            elif p[:1] == ['yes'] and p[1:2] in (['speech'], ['talk']):
                self.voice, self.own = p[1], p[2:] != ['other']
                for g in self.gates:
                    self._tell_now(g)
                for c in ('say', 'mix'):
                    if self.lanes[c][0] == 'asked' and (p[1] == 'talk' or c == 'say'):
                        self._open(c)
                self._voice_over()                       # nobody wants it any more
            elif p[:1] == ['no'] and p[1:2] in (['speech'], ['talk']):
                for c in ('say', 'mix'):
                    x = self.lanes[c]
                    if KIND[c] == p[1] and x[0] == 'asked':
                        x[0] = None
                        calls.append((x[2].up, 'refused %s: busy' % c))
            elif len(p) == 3 and p[0] == 'key' and p[1] in ('next', 'prev') and p[2] in ('0', '1'):
                calls.append((lambda down, name=p[1]: self.press(name, down), p[2] == '1'))
            elif p[:2] == ['stop', 'music'] or p == ['hold']:
                # no other app speaks today, so "hold" is not worth a pause of its own: CarPlay lets go
                if self.music == 'yes':
                    calls.append((self.let_go, '%s plays' % p[2] if p[0] == 'stop' and p[2:] else 'another app speaks'))
        finally:
            self.lock.release()
        for f, a in calls:
            f(a)

    def on_link(self, up):
        """The service is there (again): it is told what we have."""
        self.lock.acquire()
        try:
            if up:
                if self.music in ('asked', 'yes'):
                    self._send('want music %s' % (self.by() if self.music == 'asked' else 'auto'))
                for c in ('say', 'mix'):
                    if self.lanes[c][0] in ('asked', 'open'):
                        self._send('want %s' % KIND[c])
            else:
                self.voice, self.own = None, True
                for g in self.gates:
                    self._tell_now(g)
                self._unasked(-1.0)
        finally:
            self.lock.release()

    def _unasked(self, wait):
        """What was asked longer ago goes on without an answer (wait < 0: everything)."""
        now = self.clock()
        if self.music == 'asked' and now - self.music_at > (wait if wait < 0 else self.MUSIC_S):
            self.log('share: no answer: the source is taken')
            self.music = 'yes'
            self.music_gate.snd.put('main 1')
        for c in ('say', 'mix'):
            if self.lanes[c][0] == 'asked' and now - self.lanes[c][1] > (wait if wait < 0 else self.VOICE_S):
                self.log('share: no answer: %s goes on' % KIND[c])
                self._open(c)

    def tick(self):
        self.lock.acquire()
        try:
            now = self.clock()
            self._unasked(0.0)
            if self.music == 'giving' and now - self.music_at > self.DONE_S:
                self._music_done('end')
            late = [x for x in self.lanes.values() if x[0] in ('closing', 'sending') and now - x[1] > self.DONE_S]
            for x in late:
                x[0] = None
            if late:
                self._voice_over()
        finally:
            self.lock.release()


class SndGate(object):
    """In the place of the LineProc of a cp_snd.py. up(line): who reads its answers."""

    def __init__(self, share, snd, up):
        self.share, self.snd, self.up = share, snd, up
        self.now = self.now_told = None
        share.gates.append(self)

    def start(self):
        self.now_told = None
        return self.snd.start()

    def alive(self):
        return self.snd.alive()

    def put(self, line):
        return self.share.put(self, line)

    def close(self, wait=4.0):
        self.snd.close(wait)
        self.share.closed(self)

    def answer(self, line):
        self.share.answer(self, line)
        self.up(line)


class Wheel(object):
    """The voice button, CALL and END through the launcher, which alone holds the car's button device (its keys.c). LineProc-like,
    with the words of lib/cpkeys.c. own: that helper's LineProc; it is used when the launcher says no or cannot be
    reached. on_line: Siri's."""
    ANSWER_S = 10.0                      # the launcher's helper needs up to 1.5 s to take the buttons

    def __init__(self, share, own, on_line, hold_ms=500, clock=time.time):
        self.share, self.own, self.on_line, self.hold_ms, self.clock = share, own, on_line, hold_ms, clock
        self.mode = None                 # None, asked, on (the launcher's), own
        self.at = 0.0
        self.refused = False
        share.wheel = self

    def _send(self, line):
        self.share.lock.acquire()        # one line at a time
        try:
            return self.share.send_out('keys ' + line)
        finally:
            self.share.lock.release()

    def start(self):
        if not self.refused and self._send('on %d' % self.hold_ms):
            self.mode, self.at = 'asked', self.clock()
            return True
        self.mode = 'own'
        return self.own.start()

    def alive(self):
        return self.own.alive() if self.mode == 'own' else self.mode is not None

    def put(self, line):
        if self.mode == 'own':
            return self.own.put(line)
        if self.mode is None:
            return False
        if line == 'quit':
            self._send('off')
            self.mode = None
            self.on_line('gone')
            return True
        if line.split()[0] in ('media', 'hb'):   # the launcher knows whose SEEK is
            return True
        return self._send(line)

    def close(self, wait=4.0):
        if self.mode in ('asked', 'on'):
            self._send('off')
        self.mode = None
        self.own.close(wait)

    # -- from the link's thread, without Share's lock
    def answer(self, line):
        if self.mode not in ('asked', 'on'):
            return
        if line.startswith('no'):
            self.share.log('wheel: the launcher: %s: our own helper' % line)
            self.refused = True
            self.mode = 'own'
            if not self.own.start():
                self.on_line('gone')
            return
        if line == 'ready':
            self.mode = 'on'
        self.on_line(line)

    def on_link(self, up):
        if up:
            self.refused = False
        elif self.mode in ('asked', 'on'):
            self.mode = None
            self.on_line('gone')

    def tick(self):
        if self.mode == 'asked' and self.clock() - self.at > self.ANSWER_S:
            self._send('off')
            self.answer('no answer')


def attach(share, part):
    """part: the Relay or Siri."""
    g = SndGate(share, part.snd, part.on_snd)
    part.snd.on_line = g.answer
    if hasattr(part, 'let_go'):
        share.let_go = part.let_go
        part.CLAIM_MAX_S = share.MUSIC_S + 1.0
    part.snd = g
    return g


class Link(object):
    """The socket to cp_service.py, with a thread: lines in, a beat every 2 s, Share's clock."""
    BEAT_S = 2.0

    def __init__(self, path=None, log=None):
        self.path = path or os.environ.get('CP_AUDIO_SOCK') or SOCK
        self.log = log or (lambda s: None)
        self.sock = None
        self.share = None
        self.buf = b''
        self.beat_at = self.try_at = -1e9
        self.stopped = False

    def send(self, line):
        """Called with Share's lock held: one line at a time."""
        s = self.sock
        if s is None:
            return False
        try:
            s.sendall((line + '\n').encode('ascii', 'replace'))
            return True
        except (socket.error, OSError):
            return False                                 # the thread sees the end, too

    def _connect(self):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            s.settimeout(1.0)
            s.connect(self.path)
        except (socket.error, OSError):
            s.close()
            return
        self.sock, self.buf = s, b''
        self.log('share: the launcher shares the sound out')
        self.share.on_link(True)
        if self.share.wheel is not None:
            self.share.wheel.on_link(True)

    def _drop(self):
        s, self.sock = self.sock, None
        if s is not None:
            s.close()
            self.log('share: the service is gone: unasked until it is back')
            self.share.on_link(False)
            if self.share.wheel is not None:
                self.share.wheel.on_link(False)

    def step(self, wait=0.1):
        now = time.time()
        if self.sock is None and now - self.try_at >= self.BEAT_S:
            self.try_at = now
            if os.path.exists(self.path):
                self._connect()
        if self.sock is None:
            time.sleep(wait)
        else:
            if now - self.beat_at >= self.BEAT_S:
                self.beat_at = now
                self.share.lock.acquire()
                try:
                    self.send('beat')
                finally:
                    self.share.lock.release()
            try:
                got = select.select([self.sock], [], [], wait)[0]
                data = self.sock.recv(4096) if got else None
            except (select.error, socket.error, OSError):
                data = b''
            if data == b'':
                self._drop()
            elif data:
                lines = (self.buf + data).split(b'\n')
                self.buf = lines.pop()[-1000:]
                for x in lines:
                    if x.startswith(b'audio '):
                        self.share.on_line(x[6:].decode('ascii', 'replace'))
                    elif x.startswith(b'keys ') and self.share.wheel is not None:
                        self.share.wheel.answer(x[5:].decode('ascii', 'replace'))
        self.share.tick()
        if self.share.wheel is not None:
            self.share.wheel.tick()

    def run(self):
        while not self.stopped:
            try:
                self.step()
            except Exception as e:
                self.log('share: %r' % (e,))
                time.sleep(0.5)


def make(by=None, log=None, path=None):
    """The Share with its link and thread."""
    link = Link(path, log)
    link.share = Share(link.send, by, log)
    link.share.link = link
    t = threading.Thread(target=link.run)
    t.daemon = True
    t.start()
    return link.share
