# -*- coding: utf-8 -*-
"""The CarPlay relay's next-street text on the HUD: CAN-TP 0x49B opcode F0 (docs/43 section 7, docs/51).

AppNavi puts its next street on the HUD with one D-Bus call, LgeDBus_CANTPSendMsg on com.lge.car.micom
/Dtc (interface com.lge.car.micom.dtc), payload 04 9B <len> F0 <UTF-16LE text> (car, Excursion 18); the
clear is 04 9B 03 F0 00 00. Excursions 22 and 23 made the same call from a card and the HUD drew the text
(docs/50 section 8, docs/51 section 8).

The relay runs in the CarPlay engine as root, and root cannot use meego's session bus (findings F8 item 3),
so the call is made by this file run as meego (as the Excursion 22/23 cards' x2x_bus.py):

    cp_tp.py serve        stdin: one payload per line in hex; stdout: 'ok <hex>' / 'error <why>' /
                          'refused <why>'. The newest line wins while a call waits for the gap; at stdin's
                          end the last waiting payload (the relay's clear) is still sent.

Safety: the only method ever named is LgeDBus_CANTPSendMsg (the same interface has DTC clear and MOST reset:
they are never named here), only with next-street payloads (tp_valid), at most one call per GAP seconds.
Head unit Python 2.6; also Python 3 for the host tests (the pure parts: tp_street, tp_valid, Gate).
"""
import os
import sys
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
for _p in (os.path.join(_HERE, 'lib'), _HERE):      # lib/ = in the repository; one folder on the car
    if _p not in sys.path:
        sys.path.append(_p)
import cp_clock  # noqa: E402,F401  (before our other modules: time.time() never jumps)

TP_NAVI = 0x49B
TP_STREET = 0xF0
TEXT_MAX = 32                 # UTF-16 code units (the media apps cap their texts at 0x40 bytes)
GAP = 0.5                     # seconds between two calls
MICOM = 'com.lge.car.micom'
MICOM_PATH = '/Dtc'
MICOM_IF = 'com.lge.car.micom.dtc'
TP_METHOD = 'LgeDBus_CANTPSendMsg'


def tp_street(text):
    """The payload AppNavi sends for its next street: 049B <len> F0 <UTF-16LE>, len = 1 + 2 * units;
    an empty text is AppNavi's own clear 049B03F00000. Longer texts are cut at TEXT_MAX units."""
    raw = (text or u'').encode('utf-16-le')[:2 * TEXT_MAX] or b'\x00\x00'
    body = bytearray([TP_STREET]) + bytearray(raw)
    return bytes(bytearray([TP_NAVI >> 8, TP_NAVI & 0xFF, len(body)]) + body)


TP_CLEAR = tp_street(u'')


def tp_valid(payload):
    """Only next-street payloads: TP 0x49B, the length byte right, opcode F0, whole UTF-16 units."""
    b = bytearray(payload)
    n = len(b) - 4
    return (len(b) >= 6 and b[0] == TP_NAVI >> 8 and b[1] == TP_NAVI & 0xFF and b[2] == len(b) - 3
            and b[3] == TP_STREET and n % 2 == 0 and 2 <= n <= 2 * TEXT_MAX)


def hexs(b):
    return ''.join(['%02X' % x for x in bytearray(b)])


def unhex(s):
    s = ''.join(s.split())
    if len(s) % 2:
        raise ValueError('odd hex')
    return bytes(bytearray([int(s[i:i + 2], 16) for i in range(0, len(s), 2)]))


def find_bus_address():
    """meego's session bus, from the environment of a running UI process (read as root), else our own."""
    for comm in ('UIStateManagerDaemon', 'DHAVN_MOSTManager'):
        try:
            pids = [p for p in os.listdir('/proc') if p.isdigit()]
        except OSError:
            break
        for p in pids:
            try:
                if open('/proc/%s/comm' % p).read().strip()[:15] != comm[:15]:
                    continue
                env = open('/proc/%s/environ' % p).read().split('\x00')
            except (IOError, OSError):
                continue
            for e in env:
                if e.startswith('DBUS_SESSION_BUS_ADDRESS='):
                    return e.split('=', 1)[1]
    return os.environ.get('DBUS_SESSION_BUS_ADDRESS')


def safe_address(addr):
    """A bus address we may put inside a shell command (su -c): letters, digits and = : / , . _ - only."""
    if not addr or len(addr) > 200:
        return False
    for ch in addr:
        if not (ch.isalnum() or ch in '=:/,._-'):
            return False
    return True


class Gate(object):
    """Which payload to send now (pure; the host tests drive it): the newest wins, one call per GAP."""

    def __init__(self, clock=time.time, gap=GAP):
        self.clock = clock
        self.gap = gap
        self.pending = None
        self.last = -1e9

    def offer(self, line):
        """A line from the relay -> None (taken) or 'refused <why>'."""
        try:
            p = unhex(line)
        except ValueError:
            return 'refused not hex'
        if not tp_valid(p):
            return 'refused not a next-street payload'
        self.pending = p
        return None

    def wait(self):
        """Seconds until the pending payload may go (None: nothing pending)."""
        if self.pending is None:
            return None
        return max(0.0, self.last + self.gap - self.clock())

    def take(self):
        if self.pending is None or self.wait() > 0:
            return None
        p, self.pending = self.pending, None
        self.last = self.clock()
        return p


def serve(inp=None, out=None, call=None):
    """The meego side: read payload lines, make the calls. call(payload) is the D-Bus call (tests: a fake)."""
    import select
    inp = inp or sys.stdin
    out = out or sys.stdout

    def say(s):
        try:
            out.write(s + '\n')
            out.flush()
        except (IOError, OSError, ValueError):
            pass
    if call is None:
        try:
            call = dbus_caller()
        except Exception:
            say('error no session bus: %s' % str(sys.exc_info()[1]).replace('\n', ' ')[:160])
            return 2
    gate = Gate()
    eof = False
    while True:
        w = gate.wait()
        if eof:
            if w is None:
                return 0
            time.sleep(w)
        else:
            try:
                ready = select.select([inp], [], [], w)[0]
            except (select.error, ValueError):
                ready, eof = [], True
            if ready:
                line = inp.readline()
                if not line:
                    eof = True
                elif line.strip():
                    why = gate.offer(line.strip())
                    if why:
                        say(why)
        p = gate.take()
        if p is None:
            continue
        try:
            call(p)
            say('ok %s' % hexs(p))
        except Exception:
            say('error %s' % str(sys.exc_info()[1]).replace('\n', ' ')[:160])


def dbus_caller():
    """call(payload): one LgeDBus_CANTPSendMsg on the micom manager, 3 s timeout (meego, session bus)."""
    import dbus
    import dbus.bus
    addr = os.environ.get('DBUS_SESSION_BUS_ADDRESS') or find_bus_address()
    if not addr:
        raise RuntimeError('DBUS_SESSION_BUS_ADDRESS not found')
    bus = dbus.bus.BusConnection(addr)

    def call(payload):
        bus.call_blocking(MICOM, MICOM_PATH, MICOM_IF, TP_METHOD, 'ay', (dbus.ByteArray(payload),), timeout=3.0)
    return call


if __name__ == '__main__':
    if sys.argv[1:2] == ['serve']:
        sys.exit(serve())
    sys.stderr.write(__doc__)
    sys.exit(2)
