# -*- coding: utf-8 -*-
"""Two-way voice through the car's microphone and speakers (Siri, phone calls, voice apps), and the steering wheel's
buttons for CarPlay (spec 80 section 12).

    voice button --> lib/cpkeys (held = Siri, pressed = the car's own voice command) --> Siri --requestSiri--> iPhone
    iPhone --SETUP type 100 with input--> Siri --> lib/cpsiri (speakers plughw:0,0, microphone hw:1,0,3, echo out)
                                          Siri --> cp_snd.py (meego) --> MICOM 0x0112 01: the car's voice channel
    CALL, END --> lib/cpkeys --> Siri --> the receiver (iAP2 call control)

With launcher 1.13.0 (G80_KEYS=1) it is the launcher that holds the buttons (cp_share.Wheel in the place of lib/cpkeys), and SEEK
comes from it while our music is the car's source. lib/cpkeys is only for a start without that launcher: one process can hold the device.

Everything here runs only while a CarPlay session is live. The sound path is there with "Enable audio relay" or "Siri
on voice button" (`sound`), the voice button's hold only with the second (`on`). The buttons go back to the car when
the session ends, when the switches are off, during the car's own call or voice command, and when any helper is
missing. Siri opened on the iPhone or by "Hey Siri" uses the same path without the button.

Head unit Python 2.6; also Python 3. Host tests (test_cp_siri.py) drive Siri with a fake clock and fake helpers.
"""
import collections
import os
import sys
import threading
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
for _p in (os.path.join(_HERE, 'lib'), _HERE):      # lib/ = in the repository; one folder on the car
    if _p not in sys.path:
        sys.path.append(_p)
import cp_clock  # noqa: E402,F401  (before our other modules: time.time() never jumps)
import cp_music  # noqa: E402
import cp_snd  # noqa: E402
import cp_tp  # noqa: E402

LineProc = cp_music.LineProc
PCM_16K_MONO = 0x10                      # the AirPlay audioFormat bit
PREWARM, DOWN, UP = 1, 2, 3              # requestSiri's siriAction
PLAYER = 'exec aplay -q -D %s -t raw -f S16_LE -r 48000 -c 2 --buffer-time=120000 --period-time=20000'
# as AppVR opens it: stereo, 1024 frames at a time
RECORDER = 'exec arecord -q -D %s -t raw -f S16_LE -r 16000 -c 2 --period-size=1024 --buffer-size=8192'
MIC_STATUS = '/proc/asound/card1/pcm0c/sub3/status'
# 0x0112 channels that use the microphone or ring: VR, phone, bells, iBox phone and VR, Bluetooth Siri
MIC_CH = (0x01, 0x02, 0x03, 0x04, 0x05, 0x06, 0x07, 0x08)


def is_talk(meta):
    """A stream both ways: 'siri', 'call' (telephony, and whatever else asks for the microphone), or None."""
    if meta.get('type') != 100 or not meta.get('input') or meta.get('audioFormat') != PCM_16K_MONO:
        return None
    return 'siri' if meta.get('audioType') == 'speechRecognition' else 'call'


class Calls(object):
    """The phone's own calls as it tells them (iAP2 CallStateUpdate 0x4155), and the answers to them."""
    UPDATE, ACCEPT, END = 0x4155, 0x415B, 0x415C
    SENDING, RINGING, CONNECTING, ACTIVE, HELD = 1, 2, 3, 4, 5

    def __init__(self, send=None, clock=time.time):
        self.send = send                         # send(msgid, body) -> bool; None = the phone did not allow it
        self.clock = clock
        self.lock = threading.Lock()
        self.calls = {}                          # uuid -> [name, status, direction]
        self.last = None
        self.note = None                         # x15_live's fuse

    @staticmethod
    def start_body():
        """StartCallStateUpdates (0x4154): number, name, status, direction, call id."""
        return [x for i in (0, 1, 2, 3, 4) for x in (0, 4, 0, i)]

    def on_iap2(self, msgid, plist):
        if msgid != self.UPDATE:
            return
        p = dict([(k, bytes(bytearray(v))) for k, v in plist])

        def text(k):
            return p[k].split(b'\x00')[0].decode('utf-8', 'replace') if k in p else None
        self.lock.acquire()
        try:
            uid = text(4) or self.last or u''
            c = self.calls.setdefault(uid, [u'', None, None])
            self.last = uid
            c[0] = text(1) or c[0] or text(0) or u''
            for i, k in ((1, 2), (2, 3)):
                if p.get(k):
                    c[i] = bytearray(p[k])[0]
            if c[1] in (0, 6, None) or len(self.calls) > 8:
                self.calls.pop(uid, None)
        finally:
            self.lock.release()

    def _any(self, *states):
        self.lock.acquire()
        try:
            return [c for c in self.calls.values() if c[1] in states]
        finally:
            self.lock.release()

    def clear(self):
        self.lock.acquire()
        self.calls = {}
        self.lock.release()

    def ringing(self):
        """The name (or number) of who is calling, u'' if not known; None = nobody."""
        got = [c for c in self._any(self.RINGING) if c[2] != 2]
        return got[0][0] if got else None

    def busy(self):
        """CALL and END on the wheel are the phone's."""
        return self.send is not None and bool(self._any(self.SENDING, self.RINGING, self.CONNECTING, self.ACTIVE, self.HELD))

    def key(self, name):
        """A press of CALL or END -> what was done."""
        if self.send is None:
            return 'not possible'
        action = [0, 5, 0, 0, 0]                 # parameter 0, one byte 0: accept / end; the call id may be left out
        if name == 'call':
            return self.send(self.ACCEPT, action) and 'answered' if self.ringing() is not None else 'nobody is calling'
        return self.send(self.END, action) and 'ended' if self.busy() else 'no call'


def peer_address(peer):
    """('fe80::1', scope) for cpsiri from a socket's peer name; None when it is no address."""
    try:
        host = peer[0].split('%')[0]
        scope = int(peer[3]) if len(peer) > 3 else 0
    except (TypeError, IndexError, ValueError, AttributeError):
        return None
    if not host or [c for c in host if c not in '0123456789abcdefABCDEF:.']:
        return None
    return (host if ':' in host else '::ffff:' + host), scope


class Siri(object):
    """keys, audio, snd: LineProc-like. source: SourceLog-like (what the car itself opens). ask(action) sends
    requestSiri; ready() = the session can take it; speech(on) tells the music relay. tick() about 20 times a second."""
    ANSWER_S = 5.0                       # held, but the phone sets up no stream
    DRAIN_S = 3.0                        # the speaker's last words after the phone closed the stream
    LINGER_S = 0.3                       # a second stream right after the first keeps the channel open
    KEEP_S = 5.0                         # cp_snd closes the channel 15 s after the last word from here
    BEAT_S = 1.0
    SND_AGAIN_S = 2.0                    # cp_snd died so soon after its start: it does not run here
    MIC_TRIES = 3
    WORDS = ('next', 'prev', 'call', 'end')
    KEY_WAIT = (2.0, 10.0, 60.0)         # between two tries to take the button

    def __init__(self, keys, audio, snd, source=None, ask=None, ready=None, speech=None, log=None, clock=time.time,
                 on=True, sound=None, extra=None, press=None, level=0):
        self.keys, self.audio, self.snd, self.source = keys, audio, snd, source
        self.ask = ask or (lambda action: False)
        self.ready = ready or (lambda: True)
        self.speech = speech or (lambda on: None)
        self.log_out = log or (lambda s: None)
        self.clock = clock
        self.on = on                     # the voice button's hold is Siri's
        self.sound = on if sound is None else sound      # the phone's two-way streams are played
        self.extra = extra or (lambda: {})               # what cpkeys is to know besides: {'media': 0|1, 'call': 0|1}
        self.press = press or (lambda name, down: None)  # next, prev, call, end
        self.level = level               # of what the phone says, dB
        self.told = {}
        self.kind = None                 # the open stream: siri or call
        self.lock = threading.RLock()
        self.cv = threading.Condition(self.lock)
        self.events = collections.deque(maxlen=400)
        self.t0 = clock()
        self.state = 'idle'              # idle, ask (button held), open (the phone's stream), drain
        self.state_at = self.t0
        self.live = False                # the helpers run for this session
        self.taken = False               # cpkeys has the button
        self.key_fails = 0
        self.key_at = None
        self.held = False
        self.port = None
        self.busy = set()                # the car's own microphone channels, open now
        self.sent = []                   # our own channel switches, still to be seen in the car's log
        self.src = self.base = None      # what the car plays, (source, mute); the same without the Jukebox source
        self.quiet = False               # the car itself is between two sources or speaks through its main one
        self.car_open = {}               # its mixed channels: channel -> since when
        self.owed = False                # ours closed while one of those was open: the source is sent again after it
        self.relay_on = False            # the Jukebox source is our own relay's
        self.now_told = None
        self.snd_at = -1e9
        self.arm_due = False
        self.passing = False
        self.mix = False
        self.kept_at = self.beat_at = self.polled_at = -1e9
        self.player = self.mic = False
        self.mic_fails = 0
        self.mic_again = None
        self.stats = {}
        self.stopped = False
        self.count = {'holds': 0, 'taps': 0, 'streams': 0, 'calls': 0, 'presses': 0, 'silent': 0, 'errors': 0}

    def log(self, s):
        self.events.append('%8.2f %s' % (self.clock() - self.t0, s))
        self.log_out('siri: %s' % s)

    def go(self, state):
        if state != self.state:
            self.log('%s -> %s' % (self.state, state))
        self.state, self.state_at = state, self.clock()

    def _tell(self, what, n):
        """One of cpkeys' settings, when it changes."""
        if self.told.get(what) != int(n):
            self.told[what] = int(n)
            self.keys.put('%s %d' % (what, int(n)))

    # -- the car's source, sent again by cp_snd after the voice channel closes (docs/54 section 10)
    def _tell_now(self):
        if self.src is None or self.quiet or self.car_open:
            line = 'now none'
        else:
            line = 'now 0x%02x %d' % self.src
            if self.src[0] == cp_snd.OURS and self.relay_on and self.base is not None:
                line += ' 0x%02x %d' % self.base     # if all of CarPlay ends, the relay's source ends with it
        if line != self.now_told and self.snd.put(line):
            self.now_told = line

    def _snd_up(self):
        if self.snd.alive():
            return True
        self.now_told, self.snd_at = None, self.clock()
        return self.snd.start()

    def _audio_up(self):
        if self.audio.alive():
            return True
        if not self.audio.start():
            return False
        if self.level:
            self.audio.put('level %d' % self.level)
        return True

    def set_level(self, db):
        """The menu: how loud Siri and calls are, in dB against what the phone sends."""
        self.lock.acquire()
        try:
            self.level = db
            if self.audio.alive():
                self.audio.put('level %d' % db)
        finally:
            self.lock.release()

    # -- the car's voice channel, the microphone, the speakers
    def _begin(self, arm=True):
        """Channel, microphone and speakers open: at the hold, so that they are ready when the phone listens.
        arm=False: "open" does it, after its answer (the phone waits for that)."""
        now = self.clock()
        if not self._audio_up():
            return False
        if not self._snd_up():
            self.log('no way to open the car\'s voice channel')
        self.owed = False
        self._tell_now()
        was, self.arm_due = self.mix, arm
        if not self.mix:
            self.mix = True
            self.sent.append((1, now))
            self.speech(True)
        # the microphone has a signal only while the channel is open: "ok mix 1" arms it
        if not self.snd.put('mix 1') or was:
            self._arm()
        self.kept_at = now
        self.mic_fails = 0
        self.mic_again = None
        self._tell('siri', arm or self.kind == 'siri')
        return True

    def _arm(self):
        if self.arm_due:
            self.arm_due = False
            self.audio.put('arm')

    def _end(self):
        """Everything back to the car. The microphone is closed already or closes now."""
        if self.state != 'idle':
            st = self.stats
            self.log('stream: %s' % ' '.join(['%s=%s' % (k, st.get(k, '-')) for k in (
                'call', 'form', 'left', 'right', 'out_rms', 'out_peak', 'gain', 'sent', 'senderr', 'muted', 'm_under', 'pkts',
                'bad', 'lost', 'under', 'echo', 'delay', 'gone', 'leak')]))
            self.audio.put('close')
        self.arm_due = False
        if self.mix:
            self.mix = False
            self._tell_now()
            self.owed = bool(self.car_open)
            self.sent.append((0, self.clock()))
            self.snd.put('mix 0')
            self.speech(False)
        self._tell('siri', 0)
        self.kind = None
        self.go('idle')

    # -- from the receiver
    def open_stream(self, meta, key, timeout=1.0):
        """The phone's two-way stream -> cpsiri's UDP port, or None (not one, or no way: the receiver drains it)."""
        kind = is_talk(meta)
        if kind is None:
            if meta.get('input'):
                self.log('a stream with a microphone we cannot serve: type %s %s format %s' % (
                    meta.get('type'), meta.get('audioType'), meta.get('audioFormat')))
            return None
        self.lock.acquire()
        try:
            to = peer_address(meta.get('peer'))
            port, in_key = meta.get('dataPort'), meta.get('in_key')
            if not self.sound or self.stopped:
                return None
            if to is None or not port or not in_key:
                self.log('the phone gave no microphone port (%r %r): not played' % (to, port))
                return None
            self.kind = kind
            if not self._begin(arm=False):
                self.log('cpsiri does not run: not played')
                return None
            self.port = None
            self.audio.put('open %s %s %s %d %d%s' % (cp_tp.hexs(key), cp_tp.hexs(in_key), to[0], to[1], int(port),
                                                      ' call' if kind == 'call' else ''))
            end = time.time() + timeout
            while self.port is None and time.time() < end and self.audio.alive():
                self.cv.wait(0.05)
            self.log('%s stream (%s): port %s' % (kind, meta.get('audioType'), self.port))
            if not self.port:
                self.count['errors'] += 1
                self._end()
                return None
            self.count['streams' if kind == 'siri' else 'calls'] += 1
            self.go('open')
            return self.port
        finally:
            self.lock.release()

    def teardown(self, types=None):
        self.lock.acquire()
        try:
            if self.state == 'open' and (types is None or 100 in types):
                self.audio.put('close')
                self.go('drain')
        finally:
            self.lock.release()

    def set(self, on, sound=None):
        """The menu's switches, live: the voice button, the sound path."""
        sound = on if sound is None else sound
        self.lock.acquire()
        try:
            self.log('button %s, sound %s' % ('on' if on else 'off', 'on' if sound else 'off'))
            self.on, self.sound = on, sound
            self.key_fails = 0
            if not self.keys.alive():
                self.key_at = self.clock() if self.live else None
            if not sound:
                self._end()
        finally:
            self.lock.release()

    # -- from the helpers
    def on_keys(self, line):
        self.lock.acquire()
        try:
            if self.stopped:
                return
            if line == 'pre':
                self.ask(PREWARM)
                return
            w = line.split()
            if len(w) == 2 and w[0] in self.WORDS and w[1] in ('0', '1'):
                down = w[1] == '1'
                self.count['presses'] += down
                if down:
                    self.log('button: %s' % w[0])
                try:
                    self.press(w[0], down)
                except Exception as e:
                    self.log('button %s: %r' % (line, e))
                return
            self.log('button: %s' % line)
            if line == 'ready':
                self.taken = True
                self.told = {}                   # a new cpkeys knows nothing yet
                self.key_fails = 0
            elif line == 'hold':
                self.held = True
                self.count['holds'] += 1
                if self.state == 'open':
                    self.audio.put('listen')     # pressed while Siri talks: it stops and listens
                elif not self._begin():
                    self.log('cpsiri does not run')
                    return
                else:
                    self.go('ask')
                if not self.ask(DOWN):
                    self.log('the phone was not reached')
                    if self.state == 'ask':
                        self._end()
            elif line == 'up':
                if self.held:
                    self.held = False
                    self.ask(UP)
            elif line == 'tap':
                self.count['taps'] += 1
            elif line in ('gone', 'lost') or line.startswith('error'):
                if self.held:
                    self.ask(UP)                 # nobody will tell of the release
                self.taken = self.held = False
                if line == 'gone' and self.live:
                    self.key_at = self.clock() + self.KEY_WAIT[min(self.key_fails, len(self.KEY_WAIT) - 1)]
                    self.key_fails += 1
        finally:
            self.lock.release()

    def on_audio(self, line):
        self.lock.acquire()
        try:
            p = line.split()
            if not p:
                return
            if p[0] == 'st':
                self.stats = dict([kv.split('=', 1) for kv in p[1:] if '=' in kv])
                return
            if p[0] == 'port' and len(p) == 2 and p[1].isdigit():
                self.port = int(p[1])
                self.cv.notifyAll() if hasattr(self.cv, 'notifyAll') else self.cv.notify_all()
                return
            self.log('cpsiri: %s' % line)
            if p[:2] == ['player', 'start']:
                self.player = True
            elif p[:2] == ['player', 'end']:
                self.player = False
            elif p[:2] == ['mic', 'start']:
                self.mic = True
            elif p[:2] == ['mic', 'end']:
                self.mic = False
                if self.state in ('ask', 'open') and not self.stopped:
                    self.mic_fails += 1
                    if self.mic_fails <= self.MIC_TRIES:
                        self.mic_again = self.clock() + 0.5
            elif p[0] == 'error':
                self.count['errors'] += 1
            elif p == ['gone']:
                self.player = self.mic = False
                self.port = 0
                self.cv.notifyAll() if hasattr(self.cv, 'notifyAll') else self.cv.notify_all()
                if self.state != 'idle' and not self.stopped:
                    self._end()
        finally:
            self.lock.release()

    def on_snd(self, line):
        self.lock.acquire()
        try:
            self.log('cp_snd: %s' % line)
            p = line.split()
            if p == ['ok', 'mix', '1']:
                self._arm()
            elif p[:1] == ['last'] and len(p) == 2 and self.src is None and p[1] != 'none':
                self._source(int(p[1], 16), 0)
                self._tell_now()
            elif p == ['gone'] and not self.stopped:
                self._snd_gone()
            elif p[:1] in (['error'], ['refused']):
                self.count['errors'] += 1
                if p[1:2] == ['mix']:
                    self._arm()                          # as well as it goes
                elif p[1:2] == ['mix:'] and self.mix:
                    self.log('no voice channel: ended')
                    self._end()
                    self.sent = []
        finally:
            self.lock.release()

    def _snd_gone(self):
        """cp_snd died. It closes the channel on its way out, but not when it was killed: a new one opens it again."""
        self.now_told = None
        if not self.mix:
            return
        now = self.clock()
        if now - self.snd_at < self.SND_AGAIN_S or not self._snd_up():
            self.log('cp_snd does not run: ended')
            self._end()
            return
        self._tell_now()
        self.sent.append((1, now))
        self.snd.put('mix 1')
        self.kept_at = now

    # -- time
    def _source(self, src, mute):
        self.quiet = src in cp_music.TRANSIENT or src == 0xFF
        if not self.quiet:
            self.src = (src, mute)
            if src != cp_snd.OURS:
                self.base = self.src

    def _car(self, now):
        """The car's log: its source, and which channels it has open itself."""
        self.sent = [x for x in self.sent if now - x[1] < 5.0]
        for kind, ch, val in self.source.poll():
            if kind == 'main':
                self._source(ch, val)
            if kind != 'mix':
                continue
            if ch == 0x01:
                own = [x for x in self.sent if x[0] == (1 if val else 0)]
                if own:
                    self.sent.remove(own[0])
                    if not val:                  # closed is closed, whoever opened it: else the buttons stay the car's
                        self.car_open.pop(ch, None)
                        self.busy.discard(ch)
                    continue
            if val:
                self.car_open[ch] = now
            else:
                self.car_open.pop(ch, None)
            if ch not in MIC_CH:
                continue
            if val:
                self.busy.add(ch)
            else:
                self.busy.discard(ch)
            self.log('the car: channel 0x%02x %s' % (ch, 'open' if val else 'closed'))
        if now - self.car_open.get(cp_snd.MAP_CH, now) > cp_music.Relay.MAP_MAX_S:
            del self.car_open[cp_snd.MAP_CH]             # its closing line was missed
        self._tell_now()
        if self.owed and not self.car_open and not self.quiet:
            self.owed = False
            if self.src is not None:
                self.snd.put('again')

    def _live(self, now):
        want = (self.on or self.sound) and self.ready()
        if want and not self.live:
            self.live = True
            self.busy.clear()
            self.sent, self.car_open, self.owed = [], {}, False
            self.src = self.base = None
            if self.source is not None:
                got = self.source.start()
                self.src = getattr(self.source, 'on', None) or got
                self.base, self.quiet = got, False
            self.key_fails, self.key_at = 0, now
            self.passing = False
            # their start takes a second: before the first press, not at it
            self._audio_up()
            if self._snd_up() and self.src is None:
                self.snd.put('query')                    # not in the log: a radio that plays since long ago
        elif self.live and not want:
            self.live = False
            self.log('the button goes back to the car')
            if self.state != 'idle':
                self._end()
            self.taken = self.held = False
            self.key_at = None
            self.keys.put('quit')                # it ends when no button is held; its "gone" comes back here
        if self.live and self.key_at is not None and now >= self.key_at and not self.keys.alive():
            self.key_at = None
            if not self.keys.start():
                self.key_at = now + self.KEY_WAIT[-1]

    def tick(self):
        self.lock.acquire()
        try:
            if self.stopped:
                return
            now = self.clock()
            self._live(now)
            if not self.live:
                return
            more = self.extra()
            self.relay_on = bool(more.get('media'))
            if self.source is not None and now - self.polled_at >= 0.2:
                self.polled_at = now
                self._car(now)
            passing = bool(self.busy)
            if now - self.beat_at >= self.BEAT_S:
                self.beat_at, self.told = now, {}        # all of it once a second: that is the heartbeat, too
            if passing != self.passing:
                self.passing = passing
            self._tell('pass', passing)
            self._tell('siri', self.state == 'ask' or (self.state != 'idle' and self.kind == 'siri'))
            self._tell('voice', self.on)
            for what in ('media', 'call'):
                self._tell(what, more.get(what, 0))
            s = self.state
            if s != 'idle' and now - self.kept_at >= self.KEEP_S:
                self.kept_at = now
                self.snd.put('mix 1')
            if self.mic_again is not None and now >= self.mic_again:
                self.mic_again = None
                if s in ('ask', 'open'):
                    self.audio.put('arm')
            if s == 'ask' and not self.held and now - self.state_at > self.ANSWER_S or \
                    s == 'ask' and now - self.state_at > 4 * self.ANSWER_S:
                self.count['silent'] += 1
                self.log('the phone opened no Siri stream')
                self._end()
            elif s == 'drain' and (now - self.state_at > self.DRAIN_S or
                                   (not self.player and now - self.state_at > self.LINGER_S)):
                self._end()
        finally:
            self.lock.release()

    def summary(self):
        return 'siri: holds %(holds)d taps %(taps)d streams %(streams)d calls %(calls)d buttons %(presses)d ' \
            'unanswered %(silent)d errors %(errors)d' % \
            self.count

    def stop(self, dump=None):
        """The end of the session: the button first, then the channel (cp_snd closes it at its stdin's end too)."""
        self.lock.acquire()
        try:
            if self.stopped:
                return
            if self.state != 'idle':
                self._end()
            self.stopped = True
            self.log(self.summary())
        finally:
            self.lock.release()
        for p, wait in ((self.keys, 4.0), (self.audio, 3.5), (self.snd, 5.0)):
            p.close(wait)
        if dump:
            cp_music.dump_events(dump, self.events)      # times and levels, no sound


def make(cpsiri, cpkeys, ask, ready, speech=None, log=None, hold_ms=500, duplex=0, outdir=None, snd_cmd=None,
         keys_cmd=None, player=None, recorder=None, mic_status=MIC_STATUS, clock_ioctl=1, source=None, on=True, sound=None,
         extra=None, press=None, level=0, wheel=None):
    """Siri with its real helpers and a timer thread; None when it cannot work here. wheel(on_line): what to use for
    the buttons instead of cpkeys."""
    log = log or (lambda s: None)
    cmd = snd_cmd or cp_music.snd_command()
    if cmd is None or not cpsiri or not os.path.exists(cpsiri):
        log('siri: off: %s' % ('no session bus address' if cmd is None else 'no cpsiri'))
        return None
    box = []

    def err(name):
        return os.path.join(outdir, name) if outdir else None
    keys = LineProc('cpkeys', keys_cmd or [cpkeys, '--hold-ms', str(hold_ms)], None, lambda s: box[0].on_keys(s), log,
                    err('cpkeys.err'))
    if wheel is not None:
        keys = wheel(lambda s: box[0].on_keys(s))
    args = [cpsiri, '--player', player or PLAYER % 'plughw:0,0', '--recorder', recorder or RECORDER % 'hw:1,0,3',
            '--clock', str(clock_ioctl), '--duplex', str(duplex)]
    if mic_status:
        args += ['--mic-status', mic_status]
    audio = LineProc('cpsiri', args, None, lambda s: box[0].on_audio(s), log, err('cpsiri.err'))
    snd = LineProc('cp_snd', cmd[0], cmd[1], lambda s: box[0].on_snd(s), log)
    # of the log's past only the car's source counts: an old "open" may be from before a restart
    s = Siri(keys, audio, snd, source or cp_music.SourceLog(), ask, ready, speech, log, on=on,
             sound=sound, extra=extra, press=press, level=level)
    box.append(s)

    def run():
        while not s.stopped:
            try:
                s.tick()
            except Exception as e:
                s.log('tick: %r' % (e,))
            time.sleep(0.05)
    t = threading.Thread(target=run)
    t.daemon = True
    t.start()
    return s
