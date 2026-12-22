# -*- coding: utf-8 -*-
"""iAP2 authentication test: does the iPhone accept the car's 2.0B Apple chip over iAP2?

Runs on the head unit (Python 2.6; also valid Python 3 for the self-test on a Mac).

    python iap2auth.py run  <report-dir>     on the car
    python iap2auth.py selftest              mock phone + mock chip, no hardware

What "run" does, with the phone as a USB device on the console port (audio + HID):
  1. dumps the chip's registers and its certificate (i2c-0 @0x11) to the report;
  2. freezes AppMediaPlayer (SIGSTOP) so the factory iPod code does not read the same HID node;
  3. sends the iAP2 detect bytes over the HID interface; if the phone does not echo them,
     resets the phone on USB and tries once more;
  4. iAP2 link handshake (SYN / SYN+ACK / ACK);
  5. answers RequestAuthenticationCertificate with the chip's certificate and
     RequestAuthenticationChallengeResponse with the chip's signature;
  6. records AuthenticationSucceeded / AuthenticationFailed and whatever follows for 3 s;
  7. resets the phone on USB again and lets AppMediaPlayer continue (SIGCONT).
Every byte in both directions is logged with a timestamp. Nothing is written to the head unit.

The protocol constants here are from memory and public implementations, not from Apple's
specification; a failure before step 5 says more about this script than about the chip.
"""
import cp_clock  # noqa: F401  (first: time.time() never jumps)
import ctypes
import glob
import os
import select
import signal
import sys
import time

DETECT = [0xFF, 0x55, 0x02, 0x00, 0xEE, 0x10]
SYN, ACK, EAK, RST = 0x80, 0x40, 0x20, 0x10
MSG = {0xAA00: 'RequestAuthenticationCertificate', 0xAA01: 'AuthenticationCertificate',
       0xAA02: 'RequestAuthenticationChallengeResponse', 0xAA03: 'AuthenticationResponse',
       0xAA04: 'AuthenticationFailed', 0xAA05: 'AuthenticationSucceeded',
       0x1D00: 'StartIdentification', 0x1D01: 'IdentificationInformation',
       0x1D02: 'IdentificationAccepted', 0x1D03: 'IdentificationRejected'}
# Factory table (DHAVN_IPodController_hidRawPacketWriter.h); used if the descriptor cannot be parsed.
FACTORY_REPORTS = [(0x0d, 0x05), (0x0e, 0x09), (0x0f, 0x0d), (0x10, 0x11), (0x11, 0x19),
                   (0x12, 0x31), (0x13, 0x5f), (0x14, 0xc1), (0x15, 0xff)]

T0 = time.time()
LOGF = None
FSYNC = False          # fsync every line (excursion 6 v4: a head-unit reboot lost unsynced lines)
# Logging window (excursion 15 normal use runs without end; only its first minutes are logged).
# None = log forever. After LOG_UNTIL only RESULT lines are written, unless LOG_FORCE (set at exit).
LOG_UNTIL = None
LOG_FORCE = False
_window_noted = [False]


def logging_open():
    return LOG_UNTIL is None or LOG_FORCE or time.time() < LOG_UNTIL


def log(s):
    if not logging_open() and 'RESULT' not in s:
        if _window_noted[0]:
            return
        _window_noted[0] = True
        s = 'logging window over: only RESULT lines and the exit are logged from now on'
    line = '[%7.3f] %s' % (time.time() - T0, s)
    if sys.version_info[0] < 3 and not isinstance(line, str):
        line = line.encode('utf-8', 'replace')     # py2 unicode (e.g. "User\u2019s iPhone")
    try:
        if LOGF:
            LOGF.write(line + '\n')
            LOGF.flush()
            if FSYNC:
                os.fsync(LOGF.fileno())
        else:
            print(line)
    except Exception:
        try:
            LOGF.write('[%7.3f] (unprintable) %r\n' % (time.time() - T0, s))
        except Exception:
            pass


def result(k, v):
    log('RESULT %s=%s' % (k, v))


def hx(b):
    return ' '.join(['%02x' % x for x in b])


def cksum(b):
    return (0x100 - (sum(b) & 0xFF)) & 0xFF


def tobytes(lst):
    return bytes(bytearray(lst))


# ------------------------------------------------------------------ iAP2 link + messages
def link_packet(control, seq, ack, session=0, payload=None):
    payload = list(payload or [])
    n = 9 + (len(payload) + 1 if payload else 0)
    hdr = [0xFF, 0x5A, n >> 8, n & 0xFF, control, seq & 0xFF, ack & 0xFF, session]
    hdr.append(cksum(hdr))
    if payload:
        return hdr + payload + [cksum(payload)]
    return hdr


def syn_payload(max_out=1, max_len=4096, retx_ms=2000, cumack_ms=30, max_retx=30, max_cumack=0,
                sessions=((1, 0, 1),)):
    p = [1, max_out, max_len >> 8, max_len & 0xFF, retx_ms >> 8, retx_ms & 0xFF,
         cumack_ms >> 8, cumack_ms & 0xFF, max_retx, max_cumack]
    for s in sessions:
        p += list(s)
    return p


def control_message(msgid, params=()):
    body = []
    for pid, data in params:
        data = list(data)
        n = 4 + len(data)
        body += [n >> 8, n & 0xFF, pid >> 8, pid & 0xFF] + data
    n = 6 + len(body)
    return [0x40, 0x40, n >> 8, n & 0xFF, msgid >> 8, msgid & 0xFF] + body


def parse_control_message(p):
    if len(p) < 6 or p[0] != 0x40 or p[1] != 0x40:
        return None, {}
    msgid = (p[4] << 8) | p[5]
    params, i = {}, 6
    while i + 4 <= len(p):
        n = (p[i] << 8) | p[i + 1]
        if n < 4:
            break
        params[(p[i + 2] << 8) | p[i + 3]] = p[i + 4:i + n]
        i += n
    return msgid, params


class Stream(object):
    """Pulls detect sequences and iAP2 link packets out of a byte stream (HID padding is skipped)."""

    def __init__(self):
        self.buf = []

    def feed(self, data):
        self.buf += list(data)

    def next(self):
        b = self.buf
        while b:
            if b[0] != 0xFF:
                b.pop(0)
                continue
            if len(b) < 2:
                return None
            if b[1] == 0x55:
                if len(b) < 6:
                    return None
                pkt = b[:6]
                if pkt == DETECT:
                    del b[:6]
                    return ('detect', pkt)
                # an iAP1 packet: FF 55 len lingo cmd ... checksum
                n = b[2] + 4
                if len(b) < n:
                    return None
                pkt = b[:n]
                del b[:n]
                return ('iap1', pkt)
            if b[1] == 0x5A:
                if len(b) < 4:
                    return None
                n = (b[2] << 8) | b[3]
                if n < 9:
                    b.pop(0)
                    continue
                if len(b) < n:
                    return None
                pkt = b[:n]
                del b[:n]
                ok = cksum(pkt[:8]) == pkt[8] and (n == 9 or cksum(pkt[9:-1]) == pkt[-1])
                return ('link' if ok else 'badlink', pkt)
            b.pop(0)
        return None


# ------------------------------------------------------------------ HID transport (hidraw)
def parse_report_descriptor(desc):
    """Return ({id: bytes} for output reports, {id: bytes} for input reports)."""
    out, inp = {}, {}
    rid = size = count = 0
    i = 0
    while i < len(desc):
        b = desc[i]
        if b == 0xFE:                       # long item
            i += 3 + (desc[i + 1] if i + 1 < len(desc) else 0)
            continue
        n = (0, 1, 2, 4)[b & 3]
        val = 0
        for k in range(n):
            if i + 1 + k < len(desc):
                val |= desc[i + 1 + k] << (8 * k)
        tag = b & 0xFC
        if tag == 0x84:
            rid = val
        elif tag == 0x74:
            size = val
        elif tag == 0x94:
            count = val
        elif tag == 0x90:
            out[rid] = out.get(rid, 0) + (size * count) // 8
        elif tag == 0x80:
            inp[rid] = inp.get(rid, 0) + (size * count) // 8
        i += 1 + n
    return out, inp


class HidTransport(object):
    def __init__(self, path):
        self.path = path
        self.fd = os.open(path, os.O_RDWR | os.O_NONBLOCK)
        self.reports = None
        try:
            libc = ctypes.CDLL('libc.so.6')
            size = ctypes.c_int(0)
            HIDIOCGRDESCSIZE = (2 << 30) | (4 << 16) | (ord('H') << 8) | 1
            HIDIOCGRDESC = (2 << 30) | (4100 << 16) | (ord('H') << 8) | 2
            libc.ioctl(self.fd, ctypes.c_ulong(HIDIOCGRDESCSIZE), ctypes.byref(size))
            buf = ctypes.create_string_buffer(4100)
            ctypes.memmove(buf, ctypes.byref(size), 4)
            if libc.ioctl(self.fd, ctypes.c_ulong(HIDIOCGRDESC), buf) >= 0 and size.value > 0:
                desc = list(bytearray(buf.raw[4:4 + size.value]))
                log('hid report descriptor (%d bytes): %s' % (len(desc), hx(desc)))
                out, inp = parse_report_descriptor(desc)
                log('hid output reports {id: bytes}: %s' % sorted(out.items()))
                log('hid input reports  {id: bytes}: %s' % sorted(inp.items()))
                if out:
                    self.reports = sorted(out.items(), key=lambda x: x[1])
        except Exception as e:
            log('report descriptor not read: %r' % (e,))
        if not self.reports:
            # the factory table gives payload sizes; one more byte for the link control byte
            self.reports = [(i, n + 1) for i, n in FACTORY_REPORTS]
            log('using the factory report table')

    def send(self, data, pad=True):
        data = list(data)
        maxpay = self.reports[-1][1] - 1
        chunks = [data[i:i + maxpay] for i in range(0, len(data), maxpay)] or [[]]
        for k, c in enumerate(chunks):
            if len(chunks) == 1:
                lcb = 0x00
            elif k == 0:
                lcb = 0x02
            elif k == len(chunks) - 1:
                lcb = 0x01
            else:
                lcb = 0x03
            rid, size = self.reports[-1]
            for i, n in self.reports:
                if n - 1 >= len(c):
                    rid, size = i, n
                    break
            rep = [rid, lcb] + c
            if pad:
                rep += [0] * (1 + size - len(rep))
            log('  hid> %s' % hx(rep))
            try:
                os.write(self.fd, tobytes(rep))
            except OSError as e:
                log('  hid write error: %r' % (e,))
                raise

    def recv(self, timeout):
        r, _, _ = select.select([self.fd], [], [], timeout)
        if not r:
            return []
        try:
            d = list(bytearray(os.read(self.fd, 4096)))
        except OSError as e:
            log('  hid read error: %r' % (e,))
            return None
        log('  hid< %s' % hx(d))
        return d[2:] if len(d) >= 2 else []        # drop report id and link control byte

    def close(self):
        try:
            os.close(self.fd)
        except OSError:
            pass


# ------------------------------------------------------------------ Apple chip (i2c-0 @0x11)
class Chip(object):
    I2C_RDWR, I2C_M_RD = 0x0707, 0x0001

    class _Msg(ctypes.Structure):
        _fields_ = [('addr', ctypes.c_uint16), ('flags', ctypes.c_uint16),
                    ('len', ctypes.c_uint16), ('buf', ctypes.c_void_p)]

    class _RdWr(ctypes.Structure):
        _fields_ = [('msgs', ctypes.c_void_p), ('nmsgs', ctypes.c_uint32)]

    def __init__(self, dev='/dev/i2c-0', addr=0x11):
        self.addr = addr
        self.fd = os.open(dev, os.O_RDWR)
        self.libc = ctypes.CDLL('libc.so.6')

    def _xfer(self, msgs):
        arr = (self._Msg * len(msgs))(*msgs)
        rw = self._RdWr(ctypes.cast(arr, ctypes.c_void_p), len(msgs))
        for _ in range(8):                      # the chip NAKs while busy
            n = self.libc.ioctl(self.fd, ctypes.c_ulong(self.I2C_RDWR), ctypes.byref(rw))
            time.sleep(0.01)
            if n == len(msgs):
                return True
            time.sleep(0.02)
        return False

    def read(self, reg, size):
        rb = ctypes.create_string_buffer(tobytes([reg]), 1)
        data = ctypes.create_string_buffer(size)
        ok = self._xfer([self._Msg(self.addr, 0, 1, ctypes.cast(rb, ctypes.c_void_p)),
                         self._Msg(self.addr, self.I2C_M_RD, size, ctypes.cast(data, ctypes.c_void_p))])
        return list(bytearray(data.raw)) if ok else None

    def write(self, reg, data):
        buf = ctypes.create_string_buffer(tobytes([reg] + list(data)), 1 + len(data))
        return self._xfer([self._Msg(self.addr, 0, 1 + len(data), ctypes.cast(buf, ctypes.c_void_p))])

    def info(self):
        return self.read(0x00, 8)

    def certificate(self):
        n = self.read(0x30, 2)
        if n is None:
            return None
        total = (n[0] << 8) | n[1]
        cert, page = [], 0
        while len(cert) < total and page < 15:
            d = self.read(0x31 + page, min(128, total - len(cert)))
            if d is None:
                return None
            cert += d
            page += 1
        return cert

    def sign(self, challenge):
        n = len(challenge)
        if not self.write(0x20, [n >> 8, n & 0xFF]):
            return None, 'challenge length write failed'
        if not self.write(0x21, challenge):
            return None, 'challenge write failed'
        self.write(0x11, [0x00, 0x80])
        if not self.write(0x10, [0x01]):
            return None, 'control write failed'
        st = None
        for _ in range(100):
            time.sleep(0.02)
            st = self.read(0x10, 1)
            if st is None:
                continue
            if st[0] & 0x80:
                return None, 'chip error, status %02x, error code %s' % (st[0], self.read(0x05, 1))
            if (st[0] >> 4) & 7 == 1:
                break
        else:
            return None, 'no result, last status %r' % (st,)
        n = self.read(0x11, 2)
        if n is None:
            return None, 'signature length read failed'
        size = min((n[0] << 8) | n[1], 128)
        sig = self.read(0x12, size)
        return sig, 'ok'


# ------------------------------------------------------------------ the session
def session(tr, chip, cert, listen_after=3.0):
    """Run detect + link + authentication on transport tr. Returns a result string."""
    st = Stream()

    def pump(timeout):
        d = tr.recv(timeout)
        if d is None:
            return None
        st.feed(d)
        return st.next()

    def wait(kinds, timeout):
        end = time.time() + timeout
        while time.time() < end:
            item = st.next() or pump(min(0.5, max(0.01, end - time.time())))
            if item is None:
                continue
            log(' got %s: %s' % (item[0], hx(item[1][:48]) + (' ...' if len(item[1]) > 48 else '')))
            if item[0] in kinds:
                return item
        return None

    # 1. detect
    for attempt in range(3):
        log('send iAP2 detect')
        tr.send(DETECT)
        item = wait(('detect', 'link'), 1.5)
        if item:
            break
    else:
        result('iap2_detect', 'no_echo')
        return 'no_detect'
    result('iap2_detect', 'echoed')

    # 2. link handshake
    seq = 0x2B
    peer_seq = 0
    synack = None
    for attempt in range(4):
        log('send SYN')
        tr.send(link_packet(SYN, seq, 0, 0, syn_payload()))
        end = time.time() + 2.0
        while time.time() < end and not synack:
            item = wait(('link',), max(0.05, end - time.time()))
            if item and item[1][4] & SYN:
                synack = item[1]
        if synack:
            break
    if not synack:
        result('iap2_link', 'no_syn_ack')
        return 'no_link'
    peer_seq = synack[5]
    pp = synack[9:-1]
    log('phone link parameters: %s' % hx(pp))
    peer_max = ((pp[2] << 8) | pp[3]) if len(pp) >= 4 else 0
    sessions = [tuple(pp[i:i + 3]) for i in range(10, len(pp) - 2, 3)]
    ctrl = 1
    for s in sessions:
        if s[1] == 0:
            ctrl = s[0]
    result('iap2_link', 'up phone_max_packet=%d sessions=%s synack_control=0x%02x' % (peer_max, sessions, synack[4]))
    tr.send(link_packet(ACK, seq, peer_seq))

    def send_msg(msgid, params):
        payload = control_message(msgid, params)
        pkt = link_packet(ACK, send_msg.seq, send_msg.peer, ctrl, payload)
        log('send %s (0x%04x), %d byte packet, seq %d' % (MSG.get(msgid, '?'), msgid, len(pkt), send_msg.seq))
        tr.send(pkt)
        send_msg.seq = (send_msg.seq + 1) & 0xFF
    send_msg.seq = (seq + 1) & 0xFF
    send_msg.peer = peer_seq

    # 3. authentication
    outcome = 'no_auth_request'
    end = time.time() + 12.0
    stop_at = None
    seen = []
    while time.time() < (stop_at or end):
        item = wait(('link',), 0.5)
        if not item:
            continue
        p = item[1]
        if p[4] & RST:
            log('phone sent RST')
            outcome = outcome + '+reset'
            break
        if p[4] & SYN:
            tr.send(link_packet(ACK, seq, p[5]))
            continue
        if len(p) <= 9:
            continue                                     # plain ACK
        send_msg.peer = p[5]
        msgid, params = parse_control_message(p[9:-1])
        name = MSG.get(msgid, 'unknown')
        log('phone message 0x%04x %s, session %d, params %s' % (
            msgid or 0, name, p[7], dict([(k, len(v)) for k, v in params.items()])))
        seen.append('0x%04x' % (msgid or 0))
        if msgid == 0xAA00:
            send_msg(0xAA01, [(0, cert)])
            outcome = 'certificate_sent'
        elif msgid == 0xAA02:
            ch = params.get(0, [])
            log('challenge (%d bytes): %s' % (len(ch), hx(ch)))
            result('challenge_length', len(ch))
            sig, why = chip.sign(ch)
            if sig is None:
                result('chip_signature', 'failed: %s' % why)
                outcome = 'chip_sign_failed'
                break
            log('signature (%d bytes): %s' % (len(sig), hx(sig)))
            result('chip_signature', 'ok %d bytes' % len(sig))
            send_msg(0xAA03, [(0, sig)])
            outcome = 'response_sent'
        elif msgid == 0xAA05:
            outcome = 'AUTHENTICATION_SUCCEEDED'
            stop_at = time.time() + listen_after
        elif msgid == 0xAA04:
            outcome = 'AUTHENTICATION_FAILED'
            stop_at = time.time() + listen_after
        else:
            tr.send(link_packet(ACK, send_msg.seq, send_msg.peer))
    result('phone_messages', ','.join(seen) or 'none')
    result('iap2_authentication', outcome)
    return outcome


# ------------------------------------------------------------------ car plumbing
def find_apple():
    for d in sorted(glob.glob('/sys/bus/usb/devices/[0-9]*-[0-9]*')):
        if ':' in os.path.basename(d):
            continue
        try:
            if open(d + '/idVendor').read().strip() == '05ac':
                return d
        except IOError:
            pass
    return None


def find_hidraw(usbdev):
    real = os.path.realpath(usbdev)
    for h in sorted(glob.glob('/sys/class/hidraw/hidraw*')):
        if os.path.realpath(h + '/device').startswith(real + '/'):
            return '/dev/' + os.path.basename(h)
    return None


def usb_reset(usbdev):
    try:
        bus = int(open(usbdev + '/busnum').read())
        dev = int(open(usbdev + '/devnum').read())
        fd = os.open('/dev/bus/usb/%03d/%03d' % (bus, dev), os.O_RDWR)
        r = ctypes.CDLL('libc.so.6').ioctl(fd, ctypes.c_ulong((ord('U') << 8) | 20), 0)
        os.close(fd)
        log('USB reset of %s: ioctl returned %d' % (os.path.basename(usbdev), r))
    except Exception as e:
        log('USB reset failed: %r' % (e,))


def pids_of(name):
    out = []
    for p in glob.glob('/proc/[0-9]*/cmdline'):
        try:
            c = open(p).read().split('\0')[0]
        except IOError:
            continue
        if os.path.basename(c) == name:
            out.append(int(p.split('/')[2]))
    return out


def run(outdir):
    global LOGF
    LOGF = open(os.path.join(outdir, 'iap2auth.txt'), 'a')
    log('iap2auth start')
    try:
        chip = Chip()
    except Exception as e:
        result('chip', 'cannot open /dev/i2c-0: %r' % (e,))
        return 1
    info = chip.info()
    log('chip registers 0x00..0x07: %s' % (hx(info) if info else 'NO ANSWER'))
    for reg, n in ((0x04, 1), (0x05, 1), (0x10, 1), (0x11, 2), (0x20, 2), (0x30, 2), (0x40, 1), (0x4D, 1), (0x4E, 6)):
        d = chip.read(reg, n)
        log('chip register 0x%02x: %s' % (reg, hx(d) if d else 'no answer'))
    cert = chip.certificate()
    if not cert:
        result('chip_certificate', 'not read')
        return 1
    result('chip_certificate', '%d bytes' % len(cert))
    f = open(os.path.join(outdir, 'chip_certificate.der'), 'wb')
    f.write(tobytes(cert))
    f.close()
    log('certificate: %s' % hx(cert))
    # self-check of the chip, independent of the phone
    sig, why = chip.sign([(i * 7 + 3) & 0xFF for i in range(20)])
    result('chip_selftest_signature', ('ok %d bytes: %s' % (len(sig), hx(sig))) if sig else 'failed: %s' % why)
    LOGF.flush()
    os.fsync(LOGF.fileno())

    dev = find_apple()
    if not dev:
        result('phone', 'no Apple device on USB')
        return 1
    log('phone at %s, configuration %s' % (dev, open(dev + '/bConfigurationValue').read().strip()))

    frozen = pids_of('AppMediaPlayer')
    outcome = 'not_run'
    try:
        for p in frozen:
            os.kill(p, signal.SIGSTOP)
        log('froze AppMediaPlayer %s' % frozen)
        for attempt in ('as found', 'after USB reset'):
            if attempt != 'as found':
                usb_reset(dev)
                time.sleep(2.5)
                dev = find_apple() or dev
            path = None
            for _ in range(20):
                path = find_hidraw(dev)
                if path:
                    break
                time.sleep(0.25)
            log('--- attempt %s: hidraw = %s' % (attempt, path))
            if not path:
                outcome = 'no_hidraw'
                continue
            try:
                tr = HidTransport(path)
            except OSError as e:
                log('cannot open %s: %r' % (path, e))
                outcome = 'hidraw_open_failed'
                continue
            try:
                outcome = session(tr, chip, cert)
            except Exception as e:
                log('session error: %r' % (e,))
                outcome = 'error'
            tr.close()
            if outcome not in ('no_detect', 'no_link', 'error', 'no_auth_request'):
                break
    finally:
        usb_reset(dev)                      # give the factory iPod code a fresh device
        time.sleep(1.0)
        for p in frozen:
            try:
                os.kill(p, signal.SIGCONT)
            except OSError:
                pass
        log('resumed AppMediaPlayer')
    result('final', outcome)
    LOGF.flush()
    return 0


# ------------------------------------------------------------------ self-test (no hardware)
class _MockChip(object):
    def sign(self, challenge):
        return [0x5A] * 128, 'ok'


class _MockPhone(object):
    """Device side of detect, link and authentication; checks what the script sends."""

    def __init__(self, verdict=0xAA05, reports=((0x0d, 6), (0x12, 50), (0x15, 256))):
        self.reports = list(reports)
        self.out = []            # queued HID input reports (without id/lcb stripping)
        self.st = Stream()
        self.seq = 0x80
        self.verdict = verdict
        self.errors = []
        self.partial = []

    def _reply(self, data):
        self.out.append(list(data) + [0, 0, 0])          # HID padding

    def send(self, data, pad=True):
        tr = HidTransport.__new__(HidTransport)
        tr.reports = self.reports
        tr.fd = None
        captured = []
        real_write = os.write
        os.write = lambda fd, b: captured.append(list(bytearray(b)))
        try:
            HidTransport.send(tr, data, pad)
        finally:
            os.write = real_write
        sizes = dict(self.reports)
        for rep in captured:
            if len(rep) != 1 + sizes[rep[0]]:
                self.errors.append('report 0x%02x has %d bytes, wants %d' % (rep[0], len(rep), 1 + sizes[rep[0]]))
            lcb, body = rep[1], rep[2:]
            if lcb in (0x02, 0x03):
                self.partial += body
                continue
            self.st.feed(self.partial + body)
            self.partial = []
        while True:
            item = self.st.next()
            if not item:
                break
            self._handle(item)

    def _handle(self, item):
        kind, p = item
        if kind == 'detect':
            self._reply(DETECT)
        elif kind == 'badlink':
            self.errors.append('bad checksum from accessory')
        elif kind == 'link':
            if p[4] & SYN:
                self._reply(link_packet(SYN | ACK, self.seq, p[5], 0,
                                        syn_payload(4, 65535, 1500, 73, 30, 3, ((10, 0, 2), (11, 2, 1)))))
                self.acc_seq = p[5]
            elif len(p) == 9:
                if not getattr(self, 'asked', False):
                    self.asked = True
                    self.seq += 1
                    self._reply(link_packet(ACK, self.seq, p[5], 10, control_message(0xAA00)))
            else:
                if p[7] != 10:
                    self.errors.append('wrong session id %d' % p[7])
                msgid, params = parse_control_message(p[9:-1])
                self.seq += 1
                if msgid == 0xAA01:
                    if params.get(0) != _CERT:
                        self.errors.append('certificate damaged in transit')
                    self._reply(link_packet(ACK, self.seq, p[5], 10,
                                            control_message(0xAA02, [(0, list(range(20)))])))
                elif msgid == 0xAA03:
                    if params.get(0) != [0x5A] * 128:
                        self.errors.append('signature damaged in transit')
                    self._reply(link_packet(ACK, self.seq, p[5], 10, control_message(self.verdict)))
                    self.seq += 1
                    self._reply(link_packet(ACK, self.seq, p[5], 10, control_message(0x1D00)))

    def recv(self, timeout):
        if self.out:
            return self.out.pop(0)
        time.sleep(min(timeout, 0.01))
        return []

    def close(self):
        pass


_CERT = [(i * 31 + 7) & 0xFF for i in range(908)]


def selftest():
    ok = True
    out, inp = parse_report_descriptor([0x06, 0x00, 0xFF, 0x09, 0x01, 0xA1, 0x01, 0x75, 0x08, 0x26, 0xFF, 0x00,
                                        0x85, 0x01, 0x95, 0x0C, 0x09, 0x01, 0x82, 0x02, 0x01,
                                        0x85, 0x0D, 0x95, 0x05, 0x09, 0x01, 0x92, 0x02, 0x01,
                                        0x85, 0x15, 0x96, 0xFF, 0x00, 0x09, 0x01, 0x92, 0x02, 0x01, 0xC0])
    if out != {0x0D: 5, 0x15: 255} or inp != {0x01: 12}:
        print('FAIL descriptor parser: %r %r' % (out, inp))
        ok = False
    for verdict, want in ((0xAA05, 'AUTHENTICATION_SUCCEEDED'), (0xAA04, 'AUTHENTICATION_FAILED')):
        phone = _MockPhone(verdict)
        got = session(phone, _MockChip(), _CERT, listen_after=0.3)
        if got != want or phone.errors:
            print('FAIL %s: got %s, errors %s' % (want, got, phone.errors))
            ok = False
    print('SELFTEST %s' % ('PASS' if ok else 'FAIL'))
    return 0 if ok else 1


if __name__ == '__main__':
    if len(sys.argv) >= 3 and sys.argv[1] == 'run':
        sys.exit(run(sys.argv[2]))
    if len(sys.argv) >= 2 and sys.argv[1] == 'selftest':
        sys.exit(selftest())
    sys.stderr.write(__doc__)
    sys.exit(2)
