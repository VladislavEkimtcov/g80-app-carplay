# -*- coding: utf-8 -*-
"""The CarPlay music relay's hand on the car's audio source and the cluster's Jukebox text (spec 80 section 11).

The receiver runs as root, and root cannot use meego's session bus, so these calls are made by this file run as
meego (as cp_tp.py does for the HUD street):

    cp_snd.py serve      stdin, one command per line:
        base SRC MUTE    the car's own source, from its MICOM log: what "main 0" and the end go back to
        main 1           take the source: 0x0110 61 00 (Jukebox, S/PDIF = hw:0,1; heard on the car 2026-12-21)
        main 0           give the source back
        away             the driver chose another source: nothing to give back any more
        text HEX         one Jukebox line for the cluster (04 E2 <len> <UTF-16LE>); the newest wins
        query            ask MICOM for the current source (0x0212)
        mix 1|0          the car's voice channel (0x0112 01, the one its own voice recognition uses) for Siri and
                         calls: microphone on, the music down. "mix 1" again at least every 15 s keeps it open
        say 1|0          the car's prompt channel (0x0112 2A) for a spoken direction over the car's own source; the
                         same 15 s
        hush             the car's map voice (0x0112 00) off, now: the driver has switched directions off
      stdout: 'ok ...' / 'last SRC' / 'error <why>' / 'refused <why>'

The end of stdin (also when CarPlay crashes), SIGTERM and SIGHUP: the voice channel is closed, the source given
back, the text cleared.

Safety (Gate, pure and host-tested): the only source ever taken is OURS; without a "base" nothing is taken, for
there would be nothing to go back to; never from a disc (leaving CD/DVD needs a sound chip bit only the factory
code changes); only Jukebox text payloads; of the mixed channels only two can be opened and one closed; calls are rate-limited. Head unit Python 2.6; Python 3 for the tests.
"""
import os
import select
import signal
import sys
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
for _p in (os.path.join(_HERE, 'lib'), _HERE):      # lib/ = in the repository; one folder on the car
    if _p not in sys.path:
        sys.path.append(_p)
import cp_clock  # noqa: E402,F401  (before our other modules: time.time() never jumps)
import cp_tp  # noqa: E402

OURS = 0x61                              # eJukeBoxAudioSPDIF
DISC = (0x20, 0x21, 0x22, 0x23)          # eDeck*: S/PDIF loop-through
NOT_A_SOURCE = (0xFE, 0xFF)              # mute between two sources, none
TP_JUKEBOX = 0x4E2
TEXT_MAX = 32
TEXT_GAP = 0.9
MAIN_GAP = 0.15
MAIN_PER_MIN = 40
AUDIO_PATH = '/'
AUDIO_IF = 'com.lge.car.micom.audioif'
AUDIO_METHOD = 'ProcessAudioControlMessage'
CMD_MAIN, CMD_MIX, CMD_LAST = 0x0110, 0x0112, 0x0212
VOICE_CH = 0x01                          # eVR: AppVR's own channel (car 2026-12-21: taken from us too, 2 of 2)
SAY_CH = 0x2A                            # the Bluetooth TTS's: heard over FM (car 2026-12-21)
MAP_CH = 0x00                            # AppVR's for the map's guidance: only ever closed from here
CHANNEL = {'mix': VOICE_CH, 'say': SAY_CH}
MIX_KEEP_S = 15.0                        # a receiver that hangs must not keep the car's music down
MIX_PER_MIN = 30


def tp_line(text):
    """The payload the factory Jukebox sends for a song: 04 E2 <len> <UTF-16LE>; empty = its clear."""
    raw = (text or u'').encode('utf-16-le')[:2 * TEXT_MAX] or b'\x00\x00'
    return bytes(bytearray([TP_JUKEBOX >> 8, TP_JUKEBOX & 0xFF, len(raw)]) + bytearray(raw))


TP_CLEAR = tp_line(u'')


def tp_valid(payload):
    b = bytearray(payload)
    n = len(b) - 3
    return (len(b) >= 5 and b[0] == TP_JUKEBOX >> 8 and b[1] == TP_JUKEBOX & 0xFF and b[2] == n
            and n % 2 == 0 and 2 <= n <= 2 * TEXT_MAX)


class _Mix(object):
    """One of the mixed channels we may open."""

    def __init__(self):
        self.open = False
        self.next = None                 # the waiting 0x0112 (0 or 1)
        self.kept = -1e9                 # the last "1"
        self.times = []


class Gate(object):
    """What may be sent now. offer(line) -> None or 'refused <why>'; take() -> ('mix', 0|1) | ('say', 0|1) |
    ('hush',) | ('main', src, mute) | ('text', payload) | ('query',) | None."""

    def __init__(self, clock=time.time):
        self.clock = clock
        self.base = None
        self.taken = False               # our source is on
        self.shown = False               # our text is on the cluster
        self.main = None                 # the waiting 0x0110 (src, mute)
        self.text = None
        self.query = False
        self.last_main = self.last_text = -1e9
        self.mains = []
        self.mixed = [('mix', _Mix()), ('say', _Mix())]
        self.hush = False
        self.hushes = []

    def offer(self, line):
        p = line.split()
        c = p[0] if p else ''
        if c == 'base' and len(p) == 3:
            try:
                src, mute = int(p[1], 0), int(p[2], 0)
            except ValueError:
                return 'refused base: not a number'
            if not (0 <= src <= 0xFF and mute in (0, 1)) or src in NOT_A_SOURCE or src == OURS:
                return 'refused base 0x%02x %d: not a source to go back to' % (src & 0xFF, mute)
            self.base = (src, mute)
            return None
        if c == 'main' and p[1:] == ['1']:
            if self.base is None:
                return 'refused main: no known source to go back to'
            if self.base[0] in DISC:
                return 'refused main: a disc is playing'
            now = self.clock()
            self.mains = [t for t in self.mains if now - t < 60.0]
            if len(self.mains) >= MAIN_PER_MIN:
                return 'refused main: too many switches'
            self.main = (OURS, 0)
            return None
        if c == 'main' and p[1:] == ['0']:
            self.main = self.base if self.taken else None
            return None
        if c == 'away' and len(p) == 1:
            self.taken, self.main = False, None
            return None
        if c in CHANNEL and p[1:] == ['1']:
            m, now = dict(self.mixed)[c], self.clock()
            m.kept = now
            if m.open:
                m.next = None
                return None
            m.times = [t for t in m.times if now - t < 60.0]
            if len(m.times) >= MIX_PER_MIN:
                return 'refused %s: too many switches' % c
            m.next = 1
            return None
        if c in CHANNEL and p[1:] == ['0']:
            m = dict(self.mixed)[c]
            m.next = 0 if m.open else None
            return None
        if c == 'hush' and len(p) == 1:
            now = self.clock()
            self.hushes = [t for t in self.hushes if now - t < 60.0]
            if len(self.hushes) >= MIX_PER_MIN:
                return 'refused hush: too many'
            self.hushes.append(now)
            self.hush = True
            return None
        if c == 'text' and len(p) == 2:
            try:
                b = cp_tp.unhex(p[1])
            except ValueError:
                return 'refused text: not hex'
            if not tp_valid(b):
                return 'refused text: not a Jukebox line'
            self.text = b
            return None
        if c == 'query' and len(p) == 1:
            self.query = True
            return None
        return 'refused %s' % (c or 'empty line')[:20]

    def wait(self):
        """Seconds until take() has something (None: nothing waits)."""
        now, w = self.clock(), []
        for _c, m in self.mixed:
            if m.next is not None:
                w.append(0.0)
            if m.open:
                w.append(max(0.0, m.kept + MIX_KEEP_S - now))
        if self.query or self.hush:
            w.append(0.0)
        if self.main is not None:
            w.append(max(0.0, self.last_main + MAIN_GAP - now))
        if self.text is not None:
            w.append(max(0.0, self.last_text + TEXT_GAP - now))
        return min(w) if w else None

    def take(self):
        now = self.clock()
        if self.hush:
            self.hush = False
            return ('hush',)
        for c, m in self.mixed:
            if m.open and m.next is None and now - m.kept >= MIX_KEEP_S:
                m.next = 0
            if m.next is not None:
                v, m.next = m.next, None
                m.open = v == 1
                m.times.append(now)
                return (c, v)
        if self.main is not None and now >= self.last_main + MAIN_GAP:
            m, self.main = self.main, None
            self.last_main = now
            self.mains.append(now)
            self.taken = m[0] == OURS
            return ('main', m[0], m[1])
        if self.query:
            self.query = False
            return ('query',)
        if self.text is not None and now >= self.last_text + TEXT_GAP:
            t, self.text = self.text, None
            self.last_text = now
            self.shown = t != TP_CLEAR
            return ('text', t)
        return None

    def ending(self):
        """What is left to send at the end: our channels first, the text, then the source (the sound is off)."""
        out = [(c, 0) for c, m in self.mixed if m.open]
        if self.shown or (self.text is not None and self.text != TP_CLEAR):
            out.append(('text', TP_CLEAR))
        if self.taken and self.base is not None:
            out.append(('main', self.base[0], self.base[1]))
        self.main = self.text = None
        for _c, m in self.mixed:
            m.open, m.next = False, None
        self.taken = self.shown = self.hush = False
        return out


def last_source(reply):
    """The current source from MICOM's 0x0212 answer: 0x8212, then the sources, newest first (car, 2 of 2:
    b0 ... while on b0, 10 ... while on 10); None if it is not that answer."""
    try:
        v = [int(x) for x in reply]
    except (TypeError, ValueError):
        return None
    if v[:1] == [0x8212]:
        v = v[1:]
    elif v[:2] == [0x82, 0x12]:
        v = v[2:]
    else:
        return None
    return v[0] if v and 0 <= v[0] <= 0xFF else None


def dbus_caller():
    """call(op) for the ops of Gate.take(); 'query' returns the source or None."""
    import dbus
    import dbus.bus
    addr = os.environ.get('DBUS_SESSION_BUS_ADDRESS') or cp_tp.find_bus_address()
    if not addr:
        raise RuntimeError('DBUS_SESSION_BUS_ADDRESS not found')
    bus = dbus.bus.BusConnection(addr)
    audio = dbus.Interface(bus.get_object(cp_tp.MICOM, AUDIO_PATH, introspect=False), AUDIO_IF)

    def call(op):
        if op[0] == 'main':
            audio.ProcessAudioControlMessage(dbus.UInt16(CMD_MAIN), dbus.Byte(op[1]), dbus.Byte(op[2]),
                                             ignore_reply=True)
            bus.flush()
        elif op[0] in CHANNEL or op[0] == 'hush':
            ch, on = (MAP_CH, 0) if op[0] == 'hush' else (CHANNEL[op[0]], op[1])
            audio.ProcessAudioControlMessage(dbus.UInt16(CMD_MIX), dbus.Byte(ch), dbus.Byte(on), ignore_reply=True)
            bus.flush()
        elif op[0] == 'text':
            bus.call_blocking(cp_tp.MICOM, cp_tp.MICOM_PATH, cp_tp.MICOM_IF, cp_tp.TP_METHOD, 'ay',
                              (dbus.ByteArray(op[1]),), timeout=1.5)
        else:
            return last_source(audio.ProcessAudioControlMessage(dbus.UInt16(CMD_LAST), timeout=2.0))
        return None
    return call


def serve(fd=0, out=None, call=None):
    out = out or sys.stdout
    stop = [False]

    def say(s):
        try:
            out.write(s + '\n')
            out.flush()
        except (IOError, OSError, ValueError):
            pass

    def do(op):
        try:
            r = call(op)
            if op[0] == 'main':
                say('ok main 0x%02x %d' % (op[1], op[2]))
            elif op[0] in CHANNEL:
                say('ok %s %d' % (op[0], op[1]))
            elif op[0] == 'hush':
                say('ok hush')
            elif op[0] == 'text':
                say('ok text %d' % (len(op[1]) - 3))
            else:
                say('last %s' % ('none' if r is None else '0x%02x' % r))
        except Exception:
            say('error %s %s' % (op[0], str(sys.exc_info()[1]).replace('\n', ' ')[:140]))

    try:
        os.setsid()                      # a kill of the receiver's group must not take the way back with it
    except (OSError, AttributeError):
        pass
    try:
        for s in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
            signal.signal(s, lambda _s, _f: stop.__setitem__(0, True))
    except ValueError:
        pass                             # a test calls this in a thread
    if call is None:
        try:
            call = dbus_caller()
        except Exception:
            say('error no session bus: %s' % str(sys.exc_info()[1]).replace('\n', ' ')[:140])
            return 2
    gate = Gate()
    say('ok ready')
    buf = b''
    try:
        while not stop[0]:
            w = gate.wait()
            try:
                ready = select.select([fd], [], [], 1.0 if w is None else min(w, 1.0))[0]
                d = os.read(fd, 4096) if ready else None
            except (select.error, OSError):
                if stop[0]:
                    break
                continue
            if d == b'':
                break
            if d:
                buf += d
                lines = buf.split(b'\n')
                buf = lines.pop()[:1000]
                for line in lines:
                    why = gate.offer(line.decode('ascii', 'replace'))
                    if why:
                        say(why)
            op = gate.take()
            if op is not None:
                do(op)
    finally:
        for op in gate.ending():
            do(op)
    return 0


if __name__ == '__main__':
    if sys.argv[1:2] == ['serve']:
        sys.exit(serve())
    sys.stderr.write(__doc__)
    sys.exit(2)
