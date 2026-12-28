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
        paint SRC        ask the car's app of that source to draw it on the cluster again (EVT_UPDATE_CLUSTER, as UISM does
                         after a call). Done by itself after every "main 0" and at the end, also after a crash
        query            ask MICOM for the current source (0x0212)
        mix 1|0          the car's voice channel (0x0112 01, the one its own voice recognition uses) for Siri and
                         calls: microphone on, the music down. "mix 1" again at least every 15 s keeps it open
        say 1|0          the map's channel (0x0112 00) for a spoken direction: MICOM turns the source down for it and up
                         again after it; the same 15 s
        say away         the car's own map has the channel now: ours is over, nothing is sent
        say again        the car closed it in the middle of ours: opened once more
        mix|say mine     the helper before this one was killed with the channel open: it can be closed from here
        now SRC MUTE [SRC MUTE]     what the car plays now (also 61). It is sent again after each channel closed here,
                         or a source like SiriusXM stays silent (docs/54 section 10). The second one: at the end of this
                         process instead of the first, when the first ends with us
        now none         nothing is sent again: another app does it, or the car itself is busy
        again            send "now" once more, now
      stdout: 'ok ...' / 'last SRC' / 'back SRC' (half a second after a source was given back or sent again: what MICOM
              says is on; for the record only) / 'error <why>' / 'refused <why>'

The end of stdin (also when CarPlay crashes), SIGTERM and SIGHUP: our channels are closed, the source given back or
sent again, the text cleared.

Safety (Gate, pure and host-tested): the only source ever taken is OURS; without a "base" nothing is taken, for
there would be nothing to go back to; never from a disc (leaving CD/DVD needs a sound chip bit only the factory
code changes); only Jukebox text payloads; of the mixed channels only two can be opened and closed; calls are rate-limited.
Head unit Python 2.6; Python 3 for the tests.
"""
import os
import select
import signal
import struct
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
MAP_CH = 0x00                            # AppVR's for the map's guidance: the source goes on, softer (car 2026-12-22)
SAY_CH = MAP_CH                          # CarPlay's directions, too
MICOM_BACK = (0x00, 0x70)                # MICOM brings the source back by itself; after all others UISM sends it again
BACK_S = 0.5
CHANNEL = {'mix': VOICE_CH, 'say': SAY_CH}
MIX_KEEP_S = 15.0                        # a receiver that hangs must not keep the car's music down
MIX_PER_MIN = 30
EV_CLUSTER = 6025                        # EVT_UPDATE_CLUSTER: the radio, XM and the player send their 0x114 and text again
PAINTER = {0x10: 5, 0x11: 5, 0x12: 5, 0xB0: 23, 0x31: 28, 0x41: 28, 0x70: 28}      # source -> APP_RADIO, XM_AUDIO, AVP
PAINT_S = 0.3                            # after the source is back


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
    ('main', src, mute) | ('text', payload) | ('paint', app) | ('query',) | ('back',) | None."""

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
        self.now = self.after = None     # what the car plays; what it is to play when this process ends (src, mute)
        self.resend = None               # the waiting repeat of it
        self.back_at = None
        self.paint, self.paint_at = None, 0.0        # the app that is to draw its source again
        self.mixed = [('mix', _Mix()), ('say', _Mix())]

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
            if CHANNEL[c] not in MICOM_BACK:
                self.resend = None           # not into the talk; its end sends it
            if m.open:
                m.next = None
                return None
            m.times = [t for t in m.times if now - t < 60.0]
            if len(m.times) >= MIX_PER_MIN:
                return 'refused %s: too many switches' % c
            m.next = 1
            return None
        if c == 'now':
            try:
                v = [int(x, 0) for x in p[1:]] if p[1:] != ['none'] else []
            except ValueError:
                return 'refused now: not a number'
            if p[1:] != ['none'] and (len(v) not in (2, 4) or [x for x in v if not 0 <= x <= 0xFF] or
                                      [x for x in v[::2] if x in NOT_A_SOURCE] or [x for x in v[1::2] if x > 1] or
                                      v[2:3] == [OURS]):
                return 'refused now: not a source'
            self.now = tuple(v[:2]) or None
            # at our end the Jukebox source may end with us: only who asked for it knows
            self.after = tuple(v[2:]) or (self.now if self.now and self.now[0] != OURS else None)
            if self.now is None:
                self.resend = None
            return None
        if c == 'again' and len(p) == 1:
            if self.now is None:
                return 'refused again: nothing to send'
            self.resend = self.now
            return None
        if c == 'say' and p[1:] == ['again']:
            m = dict(self.mixed)[c]
            m.times = [t for t in m.times if self.clock() - t < 60.0]
            if len(m.times) >= MIX_PER_MIN:
                return 'refused say: too many switches'
            m.next, m.kept = 1, self.clock()
            return None
        if c == 'say' and p[1:] == ['away'] or c in CHANNEL and p[1:] == ['mine']:
            m = dict(self.mixed)[c]
            m.open, m.next, m.kept = p[1] == 'mine', None, self.clock()
            return None
        if c in CHANNEL and p[1:] == ['0']:
            m = dict(self.mixed)[c]
            m.next = 0 if m.open else None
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
        if c == 'paint' and len(p) == 2:
            try:
                app = PAINTER.get(int(p[1], 0))
            except ValueError:
                app = None
            if app is None or self.taken:
                return 'refused paint: %s' % ('our source is on' if app else 'no app of the car draws that source')
            self.paint, self.paint_at = app, self.clock() + PAINT_S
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
        if self.query:
            w.append(0.0)
        if self.main is not None or self.resend is not None:
            w.append(max(0.0, self.last_main + MAIN_GAP - now))
        if self.back_at is not None:
            w.append(max(0.0, self.back_at - now))
        if self.paint is not None:
            w.append(max(0.0, self.paint_at - now))
        if self.text is not None:
            w.append(0.0 if self.text == TP_CLEAR else max(0.0, self.last_text + TEXT_GAP - now))
        return min(w) if w else None

    def take(self):
        now = self.clock()
        for c, m in self.mixed:
            if m.open and m.next is None and now - m.kept >= MIX_KEEP_S:
                m.next = 0
            if m.next is not None:
                v, m.next = m.next, None
                m.open = v == 1
                m.times.append(now)
                if v == 0 and CHANNEL[c] not in MICOM_BACK:
                    self.resend = self.now
                return (c, v)
        if self.text == TP_CLEAR:            # at once, before the source: the next app's line must not be wiped by it
            return self._text(now)
        if self.main is not None and now >= self.last_main + MAIN_GAP:
            m, self.main = self.main, None
            self.resend = None               # this one is newer
            self.last_main = now
            self.mains.append(now)
            self.taken = m[0] == OURS
            self.back_at = None if self.taken else now + BACK_S
            self.paint, self.paint_at = None if self.taken else PAINTER.get(m[0]), now + PAINT_S
            return ('main', m[0], m[1])
        if self.resend is not None and now >= self.last_main + MAIN_GAP:
            m, self.resend = self.resend, None
            self.last_main = now
            self.back_at = now + BACK_S
            return ('main', m[0], m[1])      # not a switch: "taken" stays as it is
        if self.back_at is not None and now >= self.back_at:
            self.back_at = None
            return ('back',)
        if self.paint is not None and now >= self.paint_at:
            app, self.paint = self.paint, None
            return ('paint', app)
        if self.query:
            self.query = False
            return ('query',)
        if self.text is not None and now >= self.last_text + TEXT_GAP:
            return self._text(now)
        return None

    def _text(self, now):
        t, self.text = self.text, None
        self.last_text = now
        self.shown = t != TP_CLEAR
        return ('text', t)

    def ending(self):
        """What is left to send at the end: our channels first, the text, then the source (the sound is off)."""
        out = [(c, 0) for c, m in self.mixed if m.open]
        if self.shown or (self.text is not None and self.text != TP_CLEAR):
            out.append(('text', TP_CLEAR))
        if self.taken and self.base is not None:
            out.append(('main', self.base[0], self.base[1]))
            if self.base[0] in PAINTER:
                out.append(('paint', PAINTER[self.base[0]]))
        elif self.paint is not None:
            out.append(('paint', self.paint))
        elif self.after is not None and (self.resend is not None or
                                         [c for c, m in self.mixed if m.open and CHANNEL[c] not in MICOM_BACK]):
            out.append(('main', self.after[0], self.after[1]))
        self.main = self.text = self.resend = self.back_at = self.paint = None
        for _c, m in self.mixed:
            m.open, m.next = False, None
        self.taken = self.shown = False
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
    return v[0] if v and 0 < v[0] <= 0xFF else None


def dbus_caller():
    """call(op) for the ops of Gate.take(); 'query' and 'back' return the source or None."""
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
        elif op[0] in CHANNEL:
            audio.ProcessAudioControlMessage(dbus.UInt16(CMD_MIX), dbus.Byte(CHANNEL[op[0]]), dbus.Byte(op[1]),
                                             ignore_reply=True)
            bus.flush()
        elif op[0] == 'text':
            bus.call_blocking(cp_tp.MICOM, cp_tp.MICOM_PATH, cp_tp.MICOM_IF, cp_tp.TP_METHOD, 'ay',
                              (dbus.ByteArray(op[1]),), timeout=1.5)
        elif op[0] == 'paint':
            data = struct.pack('<5i', op[1], EV_CLUSTER, 20, 0, 0)       # the header every event has; no data
            ev = dbus.Struct((dbus.Int32(EV_CLUSTER), dbus.Int32(1), dbus.Int32(op[1]), dbus.Int32(5), dbus.ByteArray(data)),
                             signature='iiiiay')                         # from UISM (1), command 5, both displays (5)
            bus.call_async('com.lge.car.afw.app%d' % op[1], '/event', 'com.lge.car.afw.iface', 'ReceiveEvent',
                           '(iiiiay)i', (ev, dbus.Int32(5)), None, None)
            bus.flush()
        else:
            return last_source(audio.ProcessAudioControlMessage(dbus.UInt16(CMD_LAST),
                                                                 timeout=1.0 if op[0] == 'back' else 2.0))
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
            elif op[0] == 'text':
                say('ok text %d' % (len(op[1]) - 3))
            elif op[0] == 'paint':
                say('ok paint %d' % op[1])
            else:
                say('%s %s' % ('back' if op[0] == 'back' else 'last', 'none' if r is None else '0x%02x' % r))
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
