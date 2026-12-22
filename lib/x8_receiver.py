# -*- coding: utf-8 -*-
"""Excursion 8: the CarPlay receiver handshake on the head unit, as far as the phone will go.

Runs on the head unit (Python 2.6; also Python 3 / 2.7 for the self-test on a Mac).

    python x8_receiver.py run <report-dir> <seconds> <ready-file> <state-dir>
    python x8_receiver.py selftest          simulated iPhone over IPv6 loopback, no hardware

Built on excursion 6 (tools/excursion6/x6_carplay.py: role switch partner, iAP2 identification,
mDNS, connect-out). Excursion 6 stopped at the phone's first request, `POST /pair-setup`. This
answers it and everything after it that we know how to answer:

  pair-setup    SRP-6a with a setup code (default 3939; list in <state-dir>/setup_codes.txt),
                then the Ed25519 long-term key exchange. The pairing is kept in <state-dir>
  pair-verify   X25519 + Ed25519; afterwards the RTSP connection is ChaCha20-Poly1305 encrypted
  auth-setup    MFi-SAP: the car's Apple chip signs SHA1(our key | phone key)
  GET /info     a binary plist describing a 1280x720 touch display, PCM audio, buttons
  SETUP         session (timing, event and keep-alive ports) and streams (screen 110, audio 100-102)
  RECORD        event channel accepted; requestUI and changeModes (take screen) sent to the phone
  everything else is answered 200 and logged

Everything the phone sends is logged and saved: decrypted requests (rtsp/), the SRP transcripts
(pairing/), the session keys (keys.txt, so the capture can be decrypted on a Mac), up to 6 MB of
the screen stream (screen_*.bin) and the first audio packets. Nothing is decoded or shown in the
car. tools/excursion8/x8_offline.py turns the screen capture into an H.264 file and pictures.

Protocol sources: AirPlay 2 / HomeKit pairing as public (openairplay notes, HAP spec), and the
receiver in lvalen91/carplayd (Unlicense) for CarPlay-specific values. See docs/13 section 17.
"""
import cp_clock  # noqa: F401  (first: time.time() never jumps)
import binascii
import glob
import os
import re
import socket
import struct
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import cp_crypto as C  # noqa: E402
import bplist as BP  # noqa: E402
import iap2auth as A  # noqa: E402

# The receiver's AirPlay device id (/info deviceID, TXT pi, pairing identifier). Each car has its own,
# made with its identity and kept in <state-dir>/device_id.txt (SPLIT_PLAN.md B3); an identity made
# before that (no device_id.txt) keeps the old fixed id, so a phone that paired with it still knows it.
LEGACY_DEVICE_ID = '0A:47:38:30:00:01'
DEVICE_ID = LEGACY_DEVICE_ID             # set by Store (one store per process)
NAME = 'G80'
MODEL = 'G80-retromod'
SOURCE_VERSION = '320.17'
FEATURES = 0x0000006144440B80            # same value as the _airplay TXT '0x44440B80,0x61'
DISPLAY_UUID = 'E0CB6FB0-0000-0000-0000-0000C0FFEE01'
SCREEN_W, SCREEN_H = 1280, 720
MAX_FPS = 60                    # /info displays[0].maxFPS; excursion 15 sets 30 (docs/13 section 20.5)
KNOB_HID = False                # /info hidDevices: add knob (uid 3); set by x15_live when X15_JOG=knob
PRIMARY_INPUT = 0               # /info displays[0].primaryInputDevice (0 legacy, 1 touch+knob, 3 knob)
SCREEN_CAPTURE_MAX = 6 * 1024 * 1024
AUDIO_SAVE_PACKETS = 40


def hx(b, n=None):
    b = bytearray(b)
    s = binascii.hexlify(C.B(b[:n] if n else b)).decode('ascii')
    return s + ('..' if n and len(b) > n else '')


def close_rst(s):
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack('ii', 1, 0))
    except Exception:
        pass
    try:
        s.close()
    except Exception:
        pass


def ntp_now():
    t = time.time() + 2208988800
    sec = int(t)
    return (sec << 32) | int((t - sec) * (1 << 32))


# ------------------------------------------------------------------ persistent pairing state
_MAC_RE = re.compile(r'^[0-9A-F]{2}(:[0-9A-F]{2}){5}$')


def new_device_id():
    """A random locally administered unicast MAC (first byte xxxxxx10), as 'AA:BB:CC:DD:EE:FF'."""
    b = bytearray(C.rand(6))
    b[0] = (b[0] & 0xFC) | 0x02
    return ':'.join(['%02X' % x for x in b])


def read_device_id(path):
    try:
        v = open(path).read().strip().upper()
    except (IOError, OSError):
        return None
    return v if _MAC_RE.match(v) else None


def write_line(path, text):
    f = open(path, 'w')
    f.write(text + '\n')
    f.flush()
    os.fsync(f.fileno())
    f.close()


class Store(object):
    def __init__(self, path):
        self.path = path
        if not os.path.isdir(path):
            os.makedirs(path)
        seed_file = os.path.join(path, 'identity_seed.hex')
        id_file = os.path.join(path, 'device_id.txt')
        if os.path.exists(seed_file):
            self.seed = bytearray(binascii.unhexlify(open(seed_file).read().strip().encode('ascii')))
            self.device_id = read_device_id(id_file) or LEGACY_DEVICE_ID
            self.created = False
        else:
            # a new identity: the device id first, so a seed never exists without its own id
            self.device_id = new_device_id()
            write_line(id_file, self.device_id)
            self.seed = C.rand(32)
            write_line(seed_file, hx(self.seed))
            self.created = True
        global DEVICE_ID
        DEVICE_ID = self.device_id
        self.ident = bytearray(self.device_id.encode('ascii'))
        self.ltpk = C.ed25519_public(self.seed)
        self.lock = threading.Lock()

    def codes(self):
        f = os.path.join(self.path, 'setup_codes.txt')
        if os.path.exists(f):
            c = [l.strip() for l in open(f) if l.strip() and not l.startswith('#')]
            if c:
                return c
        return ['3939']

    def attempts(self):
        f = os.path.join(self.path, 'setup_attempts.txt')
        out = []
        if os.path.exists(f):
            for line in open(f):
                p = line.split()
                if len(p) >= 3:
                    out.append((p[1], p[2]))
        return out

    def next_code(self):
        """First code that has not failed yet; a code that worked is kept."""
        att = self.attempts()
        for code, res in reversed(att):
            if res == 'ok':
                return code
        failed = set([c for c, r in att if r == 'wrong_code'])
        for c in self.codes():
            if c not in failed:
                return c
        cs = self.codes()
        return cs[len(att) % len(cs)]

    def record_attempt(self, code, result):
        self.lock.acquire()
        try:
            f = open(os.path.join(self.path, 'setup_attempts.txt'), 'a')
            f.write('%s %s %s\n' % (time.strftime('%Y%m%d_%H%M%S'), code, result))
            f.close()
        finally:
            self.lock.release()

    def peers(self):
        out = {}
        f = os.path.join(self.path, 'peers.txt')
        if os.path.exists(f):
            for line in open(f):
                p = line.split()
                if len(p) >= 2:
                    out[p[0]] = bytearray(binascii.unhexlify(p[1].encode('ascii')))
        return out

    def save_peer(self, ident, ltpk):
        self.lock.acquire()
        try:
            f = open(os.path.join(self.path, 'peers.txt'), 'a')
            f.write('%s %s %s\n' % (hx(ident), hx(ltpk), time.strftime('%Y%m%d_%H%M%S')))
            f.close()
        finally:
            self.lock.release()


# ------------------------------------------------------------------ RTSP framing
def parse_request(buf):
    """(request dict, bytes used) or (None, 0) if incomplete."""
    end = bytes(buf).find(b'\r\n\r\n')
    if end < 0:
        return None, 0
    head = bytes(buf[:end]).decode('latin-1')
    lines = head.split('\r\n')
    first = lines[0].split(' ')
    hdrs = {}
    order = []
    for l in lines[1:]:
        if ':' in l:
            k, v = l.split(':', 1)
            hdrs[k.strip().lower()] = v.strip()
            order.append((k.strip(), v.strip()))
    n = int(hdrs.get('content-length', '0') or 0)
    if len(buf) < end + 4 + n:
        return None, 0
    body = bytearray(buf[end + 4:end + 4 + n])
    req = {'method': first[0], 'path': first[1] if len(first) > 1 else '',
           'version': first[2] if len(first) > 2 else 'RTSP/1.0', 'headers': hdrs, 'order': order,
           'body': body, 'line': lines[0]}
    return req, end + 4 + n


def build_response(req, status=200, reason='OK', ctype=None, body=b'', extra=()):
    lines = ['%s %d %s' % (req.get('version', 'RTSP/1.0'), status, reason)]
    if 'cseq' in req['headers']:
        lines.append('CSeq: %s' % req['headers']['cseq'])
    if ctype:
        lines.append('Content-Type: %s' % ctype)
    for k, v in extra:
        lines.append('%s: %s' % (k, v))
    lines.append('Server: AirPlay/%s' % SOURCE_VERSION)
    lines.append('Content-Length: %d' % len(body))
    return bytearray(('\r\n'.join(lines) + '\r\n\r\n').encode('latin-1')) + bytearray(body)


# Optional native AEAD for the framed channels (excursion 15: touch reports go through the event
# channel; pure Python costs ~12 ms per report on the head unit). (encrypt, decrypt) with the
# signatures of cp_crypto.aead_encrypt / aead_decrypt; None keeps pure Python.
AEAD = None


class Channel(object):
    """ChaCha20-Poly1305 framed channel: [len u16 LE][ciphertext][tag], AAD = len, nonce counter."""

    def __init__(self, read_key, write_key):
        self.rk, self.wk = read_key, write_key
        self.rc = self.wc = 0
        self.buf = bytearray()

    def seal(self, data):
        data = bytearray(data)
        out = bytearray()
        for i in range(0, max(len(data), 1), 1024):
            chunk = data[i:i + 1024]
            ln = bytearray(struct.pack('<H', len(chunk)))
            enc = AEAD[0] if AEAD else C.aead_encrypt
            out += ln + bytearray(enc(self.wk, C.nonce_counter(self.wc), chunk, ln))
            self.wc += 1
        return out

    def feed(self, data):
        """Append ciphertext; return decrypted plaintext of every complete frame (None on a bad tag)."""
        self.buf += bytearray(data)
        out = bytearray()
        while len(self.buf) >= 2:
            n = struct.unpack('<H', C.B(self.buf[:2]))[0]
            if len(self.buf) < 2 + n + 16:
                break
            dec = AEAD[1] if AEAD else C.aead_decrypt
            pt = dec(self.rk, C.nonce_counter(self.rc), self.buf[2:2 + n + 16], self.buf[:2])
            if pt is None:
                return None
            self.rc += 1
            out += pt
            self.buf = self.buf[2 + n + 16:]
        return out


def control_keys(shared):
    """Server side: decrypt with Control-Write, encrypt with Control-Read (the names are the
    controller's point of view)."""
    return (C.hkdf_sha512(shared, b'Control-Salt', b'Control-Write-Encryption-Key'),
            C.hkdf_sha512(shared, b'Control-Salt', b'Control-Read-Encryption-Key'))


def event_keys(shared):
    """Receiver -> phone event channel (we are the client): read, write."""
    return (C.hkdf_sha512(shared, b'Events-Salt', b'Events-Read-Encryption-Key'),
            C.hkdf_sha512(shared, b'Events-Salt', b'Events-Write-Encryption-Key'))


def stream_keys(shared, scid):
    # The scid is an unsigned 64-bit value the phone picks at random. Apple writes it as an
    # 8-byte two's-complement int, so bplist.py (struct.unpack('>q')) hands us a NEGATIVE
    # number whenever the top bit is set (~50% of sessions): '%d' would put a minus sign
    # into the salt and every frame would fail AEAD (0 frames, "cpstream: BAD 1" from the
    # first packet, the phone later dropping the whole USB link). Mask to the unsigned
    # value. Proven on the car 2026-11-27 (findings.md F18): the failing runs' saved
    # streams decrypt 79/79 frames with the unsigned salt, 0 with the signed one. Our own
    # bplist.dumps() writes big ints as 16-byte (parsed back unsigned), so the selftest
    # never met the 8-byte signed form - only the real iPhone does.
    salt = ('DataStream-Salt%d' % (scid & 0xFFFFFFFFFFFFFFFF)).encode('ascii')
    return (C.hkdf_sha512(shared, salt, b'DataStream-Output-Encryption-Key'),
            C.hkdf_sha512(shared, salt, b'DataStream-Input-Encryption-Key'))


# ------------------------------------------------------------------ /info
def _mode(resource_id):
    return {'resourceID': resource_id, 'transferType': 1, 'transferPriority': 100,
            'takeConstraint': 100, 'borrowConstraint': 100}


# Rotary knob HID report descriptor (from steelbrain/carplay, MIT):
# report is 4 bytes, no report ID: [buttons: select 0x01, home 0x02, back 0x04][X i8][Y i8][wheel i8 rel].
# X/Y are absolute -127..127 (iOS ignores the middle 10% deadzone, so a nudge sends +-127 then 0);
# Wheel is relative -127..127 (positive = clockwise, then 0).
KNOB_DESCRIPTOR = bytearray([
    0x05, 0x01,             # Usage Page (Generic Desktop)
    0x09, 0x08,             # Usage (Multi-axis Controller)
    0xA1, 0x01,             # Collection (Application)
    0x05, 0x09,             #   Usage Page (Button)
    0x09, 0x01,             #   Usage (Button 1) - Select
    0x15, 0x00,             #   Logical Minimum (0)
    0x25, 0x01,             #   Logical Maximum (1)
    0x75, 0x01,             #   Report Size (1)
    0x95, 0x01,             #   Report Count (1)
    0x81, 0x02,             #   Input (Data, Variable, Absolute)
    0x05, 0x0C,             #   Usage Page (Consumer)
    0x0A, 0x23, 0x02,       #   Usage (AC Home)
    0x0A, 0x24, 0x02,       #   Usage (AC Back)
    0x95, 0x02,             #   Report Count (2)
    0x81, 0x02,             #   Input (Data, Variable, Absolute)
    0x75, 0x05,             #   Report Size (5)
    0x95, 0x01,             #   Report Count (1)
    0x81, 0x03,             #   Input (Constant) padding
    0x05, 0x01,             #   Usage Page (Generic Desktop)
    0x09, 0x30,             #   Usage (X)
    0x09, 0x31,             #   Usage (Y)
    0x15, 0x81,             #   Logical Minimum (-127)
    0x25, 0x7F,             #   Logical Maximum (127)
    0x75, 0x08,             #   Report Size (8)
    0x95, 0x02,             #   Report Count (2)
    0x81, 0x02,             #   Input (Data, Variable, Absolute)
    0x09, 0x38,             #   Usage (Wheel)
    0x95, 0x01,             #   Report Count (1)
    0x81, 0x06,             #   Input (Data, Variable, Relative)
    0xC0,                   # End Collection
])


def knob_report(select=False, home=False, back=False, x=0, y=0, wheel=0):
    """4-byte knob HID input report matching KNOB_DESCRIPTOR."""
    def clamp(v):
        return max(-127, min(127, int(v)))
    buttons = (1 if select else 0) | (2 if home else 0) | (4 if back else 0)
    return bytearray([buttons, clamp(x) & 0xFF, clamp(y) & 0xFF, clamp(wheel) & 0xFF])


def info_plist():
    touch = bytearray([0x05, 0x0D, 0x09, 0x04, 0xA1, 0x01, 0x05, 0x0D, 0x09, 0x22, 0xA1, 0x02,
                       0x05, 0x0D, 0x09, 0x33, 0x15, 0x00, 0x25, 0x01, 0x75, 0x01, 0x95, 0x01, 0x81, 0x02,
                       0x75, 0x07, 0x95, 0x01, 0x81, 0x01,
                       0x05, 0x01, 0x09, 0x30, 0x15, 0x00, 0x26, 0xFF, 0x7F, 0x75, 0x10, 0x95, 0x01, 0x81, 0x02,
                       0x09, 0x31, 0x15, 0x00, 0x26, 0xFF, 0x7F, 0x75, 0x10, 0x95, 0x01, 0x81, 0x02,
                       0xC0, 0xC0])
    touch[39], touch[40] = SCREEN_W & 0xff, SCREEN_W >> 8
    touch[52], touch[53] = SCREEN_H & 0xff, SCREEN_H >> 8
    buttons = bytearray([0x05, 0x0C, 0x09, 0x01, 0xA1, 0x01, 0x15, 0x00, 0x25, 0x05, 0x05, 0x0C,
                         0x0A, 0x00, 0x00, 0x0A, 0xB0, 0x00, 0x0A, 0xB1, 0x00, 0x0A, 0xCD, 0x00,
                         0x0A, 0xB5, 0x00, 0x0A, 0xB6, 0x00, 0x75, 0x08, 0x95, 0x01, 0x81, 0x00, 0xC0])

    def hid(uid, name, pid, desc):
        return {'uuid': '%X' % uid, 'name': name, 'displayUUID': DISPLAY_UUID, 'hidProductID': pid,
                'hidVendorID': 0x05AC, 'hidCountryCode': 0, 'hidDescriptor': BP.Data(desc)}
    devices = [hid(1, 'Touch Screen', 1, touch), hid(2, 'Media Buttons', 2, buttons)]
    if KNOB_HID:
        devices.append(hid(3, 'Knob', 3, KNOB_DESCRIPTOR))
    return {
        'audioFormats': [{'type': 100, 'audioInputFormats': 0x10, 'audioOutputFormats': 0x8010},
                         {'type': 101, 'audioInputFormats': 0x10, 'audioOutputFormats': 0x8000}],
        'audioLatencies': [{'inputLatencyMicros': 0, 'outputLatencyMicros': 0}],
        'deviceID': DEVICE_ID,
        'displays': [{'uuid': DISPLAY_UUID, 'features': 0x0A, 'primaryInputDevice': PRIMARY_INPUT, 'maxFPS': MAX_FPS,
                      'widthPixels': SCREEN_W, 'heightPixels': SCREEN_H, 'widthPhysical': 205,
                      # same 6.25 px/mm whatever the size asked (115 at 720, the car's own figure)
                      'heightPhysical': int(round(205.0 * SCREEN_H / SCREEN_W)), 'type': 110}],
        'features': FEATURES,
        'firmwareRevision': '1.0',
        'hidDevices': devices,
        'keepAliveLowPower': True,
        # Initial modes: the car may take the main screen (1) and main audio (2) at any time, nice
        # to have. Without this the phone tears the session down right after RECORD/modesChanged
        # (excursion 8 v1, first session; carplayd info.rs says the same).
        'modes': {'resources': [_mode(1), _mode(2)]},
        'keepAliveSendStatsAsBody': True,
        'manufacturer': 'G80 retromod',
        'model': MODEL,
        'name': NAME,
        'pi': DEVICE_ID,
        'sourceVersion': SOURCE_VERSION,
        'statusFlags': 4,
    }


# ------------------------------------------------------------------ the receiver
class Receiver(object):
    """One per run. x6_carplay's network phase calls start(), stop() and reads .count."""

    def __init__(self, outdir, store, signer=None, cert=None, port=5000):
        self.outdir, self.store, self.signer, self.cert, self.port = outdir, store, signer, cert, port
        for d in ('rtsp', 'pairing', 'streams'):
            p = os.path.join(outdir, d)
            if not os.path.isdir(p):
                os.makedirs(p)
        self.state = {}
        self.lock = threading.Lock()
        self.chip_lock = threading.Lock()
        self.quit = False
        self.count = 0
        self.socks = []
        self.open_streams = []                  # [type, scid, still wanted] per socket reader (end_streams)
        self.shared = None
        self.event_listener = None
        self.event = None
        self.open_conns = 0
        self.seq = 0
        self.eph = []
        self.event_lock = threading.Lock()
        # hooks for excursion 14 (live video/audio); None keeps the excursion 8 behaviour
        self.frame_hook = None                  # fn(label, scid, op, header, body) per screen frame
        self.audio_hook = None                  # fn(label, meta, packet) per audio packet
        self.audio_open = None                  # fn(meta, key) -> UDP port of another reader, or None
        self.request_hook = None                # excursion 15: fn(method, path, plist) per request
        self.stream_takeover = None             # excursion 15: fn(conn, scid, label) -> True = a native
                                                # process owns the screen-stream socket from now on
        self.audio_save_packets = AUDIO_SAVE_PACKETS
        # precompute what is slow on the head unit
        C._expand_key(bytearray(16))
        t = threading.Thread(target=self._fill_eph)
        t.daemon = True
        t.start()

    # -- bookkeeping
    def _fill_eph(self):
        while len(self.eph) < 4 and not self.quit:
            sk = C.rand(32)
            self.eph.append((sk, C.x25519_base(sk)))

    def ephemeral(self):
        try:
            return self.eph.pop(0)
        except IndexError:
            sk = C.rand(32)
            return sk, C.x25519_base(sk)
        finally:
            t = threading.Thread(target=self._fill_eph)
            t.daemon = True
            t.start()

    def note(self, key, value):
        self.lock.acquire()
        try:
            self.state[key] = value
        finally:
            self.lock.release()

    def bump(self, key, by=1):
        self.lock.acquire()
        try:
            self.state[key] = self.state.get(key, 0) + by
        finally:
            self.lock.release()

    def add_list(self, key, value):
        if not A.logging_open():                  # past the logging window: lists stop growing
            return
        self.lock.acquire()
        try:
            cur = self.state.get(key, '')
            self.state[key] = (cur + ',' + value) if cur else value
        finally:
            self.lock.release()

    def save(self, sub, name, data):
        if not A.logging_open():                  # past the logging window: no more message files
            return
        try:
            f = open(os.path.join(self.outdir, sub, name), 'wb')
            f.write(C.B(data))
            f.close()
        except Exception as e:
            A.log('save %s/%s: %r' % (sub, name, e))

    def keylog(self, line):
        if not A.logging_open():
            return
        f = open(os.path.join(self.outdir, 'keys.txt'), 'a')
        f.write(line + '\n')
        f.close()

    def connect_out_allowed(self):
        return self.open_conns == 0

    def bind_state(self, state):
        """x6 passes its result dict; ours is merged into it at the end."""
        self.x6_state = state
        return self

    # -- listener
    def start(self):
        s = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(('::', self.port))
        s.listen(8)
        s.settimeout(0.5)
        self.sock = s
        self.socks.append(s)
        if self.port == 0:
            self.port = s.getsockname()[1]
        t = threading.Thread(target=self._accept_loop)
        t.daemon = True
        t.start()
        A.log('receiver listening on port %d' % self.port)

    def _accept_loop(self):
        while not self.quit:
            try:
                c, peer = self.sock.accept()
            except socket.timeout:
                continue
            except Exception as e:
                if not self.quit:
                    A.log('accept: %r' % (e,))
                break
            self.count += 1
            self.socks.append(c)
            A.log('C%d CONNECTION from %r' % (self.count, peer))
            self.note('rx_connections_%d' % 5000, self.count)
            t = threading.Thread(target=Conn(self, c, peer, self.count).run)
            t.daemon = True
            t.start()

    def stop(self):
        self.quit = True
        for s in list(self.socks):
            try:
                udp = s.type == socket.SOCK_DGRAM
            except Exception:                     # already closed (Python 2 raises EBADF here)
                udp = True
            if udp:
                try:
                    s.close()
                except Exception:
                    pass
            else:
                close_rst(s)
        A.log('receiver stopped: %d control connection(s), %d socket(s) closed' % (self.count, len(self.socks)))
        if hasattr(self, 'x6_state'):
            for k, v in self.state.items():
                self.x6_state['x8_' + k] = v

    # -- helpers used by the handlers
    def udp_socket(self):
        s = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
        s.bind(('::', 0))
        s.settimeout(0.5)
        self.socks.append(s)
        return s

    def tcp_listener(self):
        s = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(('::', 0))
        s.listen(2)
        s.settimeout(0.5)
        self.socks.append(s)
        return s

    def forget(self, s):
        """A socket whose reader is done: closed here and no longer kept for stop()."""
        try:
            self.socks.remove(s)
        except ValueError:
            pass
        try:
            s.close()
        except Exception:
            pass

    def open_stream(self, ty, scid=None):
        """The mark a socket reader watches: it ends when the phone closes that stream (end_streams)."""
        mark = [ty, scid, True]
        self.open_streams.append(mark)
        return mark

    def end_streams(self, streams):
        """The phone closed these streams (TEARDOWN's list; a stream without an id = all of its type): their
        readers end and close their sockets. Without this every spoken direction left a thread and an open
        socket behind until the cable was pulled (a stream of type 101 per direction)."""
        for s in streams:
            ty, scid = s.get('type'), s.get('streamConnectionID')
            for m in list(self.open_streams):
                if m[0] == ty and (not scid or m[1] == scid):
                    m[2] = False
                    self.open_streams.remove(m)

    def spawn(self, fn, *args):
        t = threading.Thread(target=fn, args=args)
        t.daemon = True
        t.start()
        return t

    def sign_with_chip(self, digest):
        if self.signer is None:
            return None, 'no chip'
        self.chip_lock.acquire()
        try:
            return self.signer.sign(list(bytearray(digest)))
        finally:
            self.chip_lock.release()

    # -- stream workers
    def timing_loop(self, s, mark):
        n = 0
        while not self.quit and mark[2]:
            try:
                data, peer = s.recvfrom(256)
            except socket.timeout:
                continue
            except Exception:
                break
            d = bytearray(data)
            n += 1
            self.note('timing_requests', n)
            if n <= 3:
                A.log('timing request %d from %r: %s' % (n, peer, hx(d, 32)))
            if len(d) >= 32 and d[1] == 210:
                t2 = ntp_now()
                r = bytearray([0x80, 211]) + bytearray(struct.pack('>H', 7)) + d[4:8] + d[24:32]
                r += bytearray(struct.pack('>QQ', t2, ntp_now()))
                try:
                    s.sendto(C.B(r), peer)
                except Exception as e:
                    A.log('timing reply: %r' % (e,))
        self.forget(s)

    def audio_port(self, meta, key):
        """audio_open hook (cp_music.Relay, cp_siri.Siri: open_stream): the UDP port of whoever plays this stream, or None."""
        if self.audio_open is None:
            return None
        try:
            return self.audio_open(meta, key)
        except Exception as e:
            A.log('audio_open: %r' % (e,))
            return None

    def udp_drain(self, s, label, meta, mark):
        n = nbytes = 0
        f = None
        while not self.quit and mark[2]:
            try:
                data, peer = s.recvfrom(65536)
            except socket.timeout:
                continue
            except Exception:
                break
            n += 1
            nbytes += len(data)
            if n <= self.audio_save_packets:
                try:
                    if f is None:
                        f = open(os.path.join(self.outdir, 'streams', '%s.bin' % label), 'wb')
                    f.write(C.B(bytearray(struct.pack('<I', len(data))) + bytearray(data)))
                    f.flush()
                except Exception as e:
                    A.log('save %s: %r' % (label, e))
            if n == 1:
                A.log('%s: first packet from %r, %d bytes: %s' % (label, peer, len(data), hx(data, 24)))
            if self.audio_hook is not None and meta is not None:
                try:
                    self.audio_hook(label, meta, data)
                except Exception as e:
                    if n < 5:
                        A.log('%s: audio hook: %r' % (label, e))
            if n == 1 or A.logging_open():        # a drive has hundreds of streams: no notes for each
                self.note('%s_packets' % label, n)
                self.note('%s_bytes' % label, nbytes)
        if f is not None:
            f.close()
        self.forget(s)

    def screen_loop(self, lst, scid, label, mark):
        conn = None
        while not self.quit and mark[2] and conn is None:
            try:
                conn, peer = lst.accept()
            except socket.timeout:
                continue
            except Exception:
                break
        self.forget(lst)                          # one connection per stream
        if conn is None:
            return
        self.socks.append(conn)
        A.log('%s: phone connected from %r' % (label, peer))
        self.note('%s_connected' % label, True)
        if self.stream_takeover is not None:      # before settimeout: the socket stays blocking
            try:
                if self.stream_takeover(conn, scid, label):
                    return
            except Exception as e:
                A.log('%s: stream takeover failed (%r); reading it in Python' % (label, e))
        conn.settimeout(0.5)
        f = open(os.path.join(self.outdir, 'streams', '%s.bin' % label), 'wb')
        total = 0
        frames = {}
        buf = bytearray()
        while not self.quit:
            try:
                d = conn.recv(65536)
            except socket.timeout:
                continue
            except Exception:
                break
            if not d:
                break
            total += len(d)
            if total <= SCREEN_CAPTURE_MAX:
                f.write(d)
            buf += bytearray(d)
            while len(buf) >= 128:                      # frame index: 128-byte header + body
                size = struct.unpack('<I', C.B(buf[:4]))[0]
                if len(buf) < 128 + size:
                    break
                op = buf[4]
                frames[op] = frames.get(op, 0) + 1
                if sum(frames.values()) <= 12:
                    A.log('%s frame: op %d, body %d, header %s' % (label, op, size, hx(buf[:24])))
                if self.frame_hook is not None:
                    try:
                        self.frame_hook(label, scid, op, buf[:128], buf[128:128 + size])
                    except Exception as e:
                        A.log('%s: frame hook: %r' % (label, e))
                buf = buf[128 + size:]
            self.note('%s_bytes' % label, total)
            self.note('%s_frames' % label, ' '.join(['op%d=%d' % kv for kv in sorted(frames.items())]))
        f.close()
        self.forget(conn)
        A.log('%s: closed after %d bytes, frames %r' % (label, total, frames))

    def event_reader(self, s, ch):
        n = 0
        while not self.quit:
            try:
                d = s.recv(65536)
            except socket.timeout:
                continue
            except Exception:
                break
            if not d:
                A.log('event channel closed by the phone')
                break
            pt = ch.feed(d)
            if pt is None:
                A.log('event channel: decrypt failed')
                break
            if pt:
                n += 1
                self.save('rtsp', 'event_in_%03d.bin' % n, pt)
                req, _u = parse_request(pt)
                line = pt.split(b'\r\n', 1)[0] if b'\r\n' in bytes(pt) else pt[:80]
                A.log('event channel <- %r (%d bytes)' % (bytes(line), len(pt)))
                if req and req['body'][:8] == bytearray(b'bplist00'):
                    try:
                        A.log(BP.describe(BP.loads(req['body']), 1))
                    except Exception as e:
                        A.log('  plist: %r' % (e,))
                self.add_list('event_messages', bytes(line).decode('latin-1')[:40])

    def send_event(self, plist, quiet=False):
        ev = self.event
        if not ev:
            return False
        s, ch, seq = ev
        body = BP.dumps(plist)
        self.event_lock.acquire()               # one writer at a time: the channel nonce is a counter
        try:
            seq[0] += 1
            msg = ('POST /command RTSP/1.0\r\nCSeq: %d\r\nContent-Type: application/x-apple-binary-plist\r\n'
                   'Content-Length: %d\r\n\r\n' % (seq[0], len(body))).encode('ascii') + body
            try:
                s.sendall(C.B(ch.seal(msg)))
            except Exception as e:
                A.log('event send: %r' % (e,))
                return False
        finally:
            self.event_lock.release()
        if not quiet:
            A.log('event channel -> %s' % plist.get('type'))
            self.add_list('events_sent', plist.get('type'))
        return True

    def send_hid(self, uid, report):
        """HID input report to the phone (docs/30 section 6.1; carplayd events.rs send_hid_report):
        touch uid 1 = [down][x LE16][y LE16], media buttons uid 2 = [array index] (0 = release),
        knob uid 3 = [buttons][x i8][y i8][wheel i8 rel] (when KNOB_HID is enabled)."""
        return self.send_event({'type': 'hidSendReport', 'uuid': '%X' % uid,
                                'hidReport': BP.Data(bytearray(report))}, quiet=True)


class Conn(object):
    def __init__(self, rx, sock, peer, n):
        self.rx, self.sock, self.peer, self.n = rx, sock, peer, n
        self.ch = None
        self.srp = None
        self.code = None
        self.pv = None
        self.sap = None
        self.reqno = 0

    def log(self, msg):
        A.log('C%d %s' % (self.n, msg))

    def run(self):
        rx = self.rx
        rx.open_conns += 1
        self.sock.settimeout(0.5)
        buf = bytearray()
        try:
            while not rx.quit:
                try:
                    d = self.sock.recv(65536)
                except socket.timeout:
                    continue
                except Exception as e:
                    self.log('recv: %r' % (e,))
                    break
                if not d:
                    self.log('closed by the phone')
                    break
                if self.ch:
                    pt = self.ch.feed(d)
                    if pt is None:
                        self.log('DECRYPT FAILED on the control channel')
                        rx.note('control_decrypt_failed', True)
                        break
                    buf += pt
                else:
                    buf += bytearray(d)
                while True:
                    req, used = parse_request(buf)
                    if not req:
                        break
                    buf = buf[used:]
                    self.handle(req)
        except Exception:
            import traceback
            self.log('handler crashed: %s' % traceback.format_exc())
            rx.note('handler_error', 'C%d' % self.n)
        rx.open_conns -= 1
        close_rst(self.sock)
        rx.forget(self.sock)

    def send(self, data, encrypted_before=None):
        enc = self.ch if encrypted_before is None else encrypted_before
        out = enc.seal(data) if enc else bytearray(data)
        self.sock.sendall(C.B(out))

    # -- dispatch
    def handle(self, req):
        rx = self.rx
        self.reqno += 1
        m, path, body = req['method'], req['path'], req['body']
        safe = ''.join([c if c.isalnum() or c in '-_.' else '_' for c in m + '_' + path.split('/')[-1]])
        tag = '%02d_%03d_%s' % (self.n, self.reqno, safe[:40])
        rx.save('rtsp', tag + '_req.bin', bytearray(req['line'].encode('latin-1')) + b'\r\n' + body)
        hdrs = ', '.join(['%s: %s' % kv for kv in req['order'] if kv[0].lower() not in ('content-length',)])
        self.log('> %s %s (%s, %d bytes) %s' % (m, path, 'enc' if self.ch else 'plain', len(body), hdrs))
        plist = None
        if body[:8] == bytearray(b'bplist00'):
            try:
                plist = BP.loads(body)
                self.log('  plist:\n' + BP.describe(plist, 2))
            except Exception as e:
                self.log('  plist unreadable: %r' % (e,))
        rx.add_list('requests', '%s %s' % (m, path.split('?')[0]))
        if rx.request_hook is not None:
            try:
                rx.request_hook(m, path, plist)
            except Exception as e:
                self.log('  request hook: %r' % (e,))
        t0 = time.time()
        p = path.split('?')[0]
        status, ctype, out, extra, after = 200, None, b'', (), None
        if m == 'POST' and p.endswith('/pair-setup'):
            ctype, out = 'application/octet-stream', self.pair_setup(body)
        elif m == 'POST' and p.endswith('/pair-verify'):
            ctype, out, after = 'application/octet-stream', self.pair_verify(body), self.after_verify
        elif m == 'POST' and p.endswith('/auth-setup'):
            ctype, out = 'application/octet-stream', self.auth_setup(body)
        elif p.endswith('/info') and m in ('GET', 'POST'):
            ctype, out = 'application/x-apple-binary-plist', BP.dumps(info_plist())
            rx.bump('info_requests')
        elif m == 'OPTIONS':
            extra = (('Public', 'ANNOUNCE, SETUP, RECORD, PAUSE, FLUSH, TEARDOWN, OPTIONS, '
                                'GET_PARAMETER, SET_PARAMETER, POST, GET, PUT'),)
        elif m == 'SETUP':
            ctype, out = 'application/x-apple-binary-plist', self.setup(plist or {})
        elif m == 'RECORD':
            self.record()
        elif m == 'GET_PARAMETER':
            ctype, out = 'text/parameters', b'volume: 0.000000\r\n'
        elif m == 'TEARDOWN':
            rx.add_list('teardowns', 'streams' if plist and 'streams' in plist else 'session')
            if plist and plist.get('streams'):
                rx.end_streams(plist['streams'])
        elif m == 'POST' and p.endswith('/command'):
            ctype = 'application/x-apple-binary-plist'
            rx.add_list('phone_commands', '%s' % ((plist or {}).get('type'),))
            if plist and plist.get('type') == 'modesChanged':
                owners = []
                for r in (plist.get('params') or {}).get('resources') or []:
                    owners.append('%s:%s' % ({1: 'screen', 2: 'audio'}.get(r.get('resourceID'), r.get('resourceID')),
                                             {1: 'phone', 2: 'car'}.get(r.get('entity'), r.get('entity'))))
                rx.add_list('modes_changed', '/'.join(owners))
        elif m in ('SET_PARAMETER', 'FLUSH') or (m == 'POST' and p.split('/')[-1] in (
                'feedback', 'diag-info', 'log', 'logs', 'audioMode')):
            pass
        elif m in ('GET', 'POST', 'PUT'):
            status = 404
        else:
            status = 501
        if out is None:                       # a handler refused
            status, ctype, out = 470, None, b''
        resp = build_response(req, status, {200: 'OK', 404: 'Not Found', 501: 'Not Implemented',
                                            470: 'Connection Authorization Required'}.get(status, 'Error'),
                              ctype, out, extra)
        rx.save('rtsp', tag + '_resp.bin', resp)
        self.send(resp)
        self.log('< %d %s (%d bytes, %.2fs)' % (status, ctype or '', len(out), time.time() - t0))
        if after:
            after()

    # -- pair-setup
    def pair_setup(self, body):
        rx = self.rx
        items = C.tlv_decode(body)
        st = C.tlv_get(items, C.T_STATE)
        self.log('  pair-setup %s' % C.tlv_describe(items))
        st = st[0] if st else 0
        if st == 1:
            self.code = rx.store.next_code()
            t = time.time()
            self.srp = C.SrpServer(b'Pair-Setup', self.code.encode('ascii'))
            self.log('  M1 -> M2 with setup code %r (SRP %.2fs)' % (self.code, time.time() - t))
            rx.add_list('pair_setup_codes', self.code)
            rx.save('pairing', 'srp_C%d.txt' % self.n,
                    ('code %s\nsalt %s\nb %s\nB %s\nM1 %s\n' % (
                        self.code, hx(self.srp.salt), '%x' % self.srp.b, hx(self.srp.public()),
                        hx(body))).encode('ascii'))
            return C.tlv_encode([(C.T_STATE, [2]), (C.T_SALT, self.srp.salt),
                                 (C.T_PUBLIC_KEY, self.srp.public())])
        if st == 3 and self.srp:
            a = C.tlv_get(items, C.T_PUBLIC_KEY)
            proof = C.tlv_get(items, C.T_PROOF)
            t = time.time()
            m2 = self.srp.verify(a or b'', proof or b'')
            f = open(os.path.join(rx.outdir, 'pairing', 'srp_C%d.txt' % self.n), 'a')
            f.write('A %s\nclient_proof %s\nresult %s\n' % (hx(a or b''), hx(proof or b''), 'ok' if m2 else 'wrong'))
            f.close()
            if m2 is None:
                self.log('  M3: PROOF DOES NOT MATCH (code %r is wrong, or the SRP variant differs)' % self.code)
                rx.store.record_attempt(self.code, 'wrong_code')
                rx.note('pair_setup', 'WRONG CODE %s' % self.code)
                return C.tlv_encode([(C.T_ERROR, [2]), (C.T_STATE, [4])])
            self.log('  M3: proof OK with code %r (%.2fs) -> M4' % (self.code, time.time() - t))
            rx.store.record_attempt(self.code, 'ok')
            rx.note('pair_setup', 'SRP OK code %s' % self.code)
            return C.tlv_encode([(C.T_STATE, [4]), (C.T_PROOF, m2)])
        if st == 5 and self.srp and self.srp.K:
            key = C.hkdf_sha512(self.srp.K, b'Pair-Setup-Encrypt-Salt', b'Pair-Setup-Encrypt-Info')
            pt = C.aead_decrypt(key, C.nonce8(b'PS-Msg05'), C.tlv_get(items, C.T_ENCRYPTED) or b'')
            if pt is None:
                self.log('  M5: decrypt failed')
                rx.note('pair_setup', 'M5 DECRYPT FAILED')
                return C.tlv_encode([(C.T_ERROR, [2]), (C.T_STATE, [6])])
            sub = C.tlv_decode(pt)
            self.log('  M5 contents: %s' % C.tlv_describe(sub))
            cid = C.tlv_get(sub, C.T_IDENTIFIER) or b''
            cltpk = C.tlv_get(sub, C.T_PUBLIC_KEY) or b''
            csig = C.tlv_get(sub, C.T_SIGNATURE) or b''
            dk = C.hkdf_sha512(self.srp.K, b'Pair-Setup-Controller-Sign-Salt', b'Pair-Setup-Controller-Sign-Info')
            ok = C.ed25519_verify(cltpk, dk + cid + cltpk, csig)
            self.log('  M5: controller id %r, signature %s' % (bytes(cid), 'valid' if ok else 'INVALID'))
            rx.store.save_peer(cid, cltpk)
            ak = C.hkdf_sha512(self.srp.K, b'Pair-Setup-Accessory-Sign-Salt', b'Pair-Setup-Accessory-Sign-Info')
            st_ = rx.store
            sig = C.ed25519_sign(st_.seed, ak + st_.ident + st_.ltpk, st_.ltpk)
            enc = C.aead_encrypt(key, C.nonce8(b'PS-Msg06'),
                                 C.tlv_encode([(C.T_IDENTIFIER, st_.ident), (C.T_PUBLIC_KEY, st_.ltpk),
                                               (C.T_SIGNATURE, sig)]))
            rx.note('pair_setup', 'PAIRED (controller signature %s)' % ('valid' if ok else 'invalid'))
            return C.tlv_encode([(C.T_ENCRYPTED, enc), (C.T_STATE, [6])])
        self.log('  pair-setup state %r not handled' % st)
        return C.tlv_encode([(C.T_ERROR, [1]), (C.T_STATE, [(st or 0) + 1])])

    # -- pair-verify
    def pair_verify(self, body):
        rx = self.rx
        items = C.tlv_decode(body)
        self.log('  pair-verify %s' % C.tlv_describe(items))
        st = (C.tlv_get(items, C.T_STATE) or [0])[0]
        if st == 1:
            peer_pk = C.tlv_get(items, C.T_PUBLIC_KEY) or b''
            sk, pk = rx.ephemeral()
            shared = C.x25519(sk, peer_pk)
            key = C.hkdf_sha512(shared, b'Pair-Verify-Encrypt-Salt', b'Pair-Verify-Encrypt-Info')
            st_ = rx.store
            sig = C.ed25519_sign(st_.seed, pk + st_.ident + bytearray(peer_pk), st_.ltpk)
            enc = C.aead_encrypt(key, C.nonce8(b'PV-Msg02'),
                                 C.tlv_encode([(C.T_IDENTIFIER, st_.ident), (C.T_SIGNATURE, sig)]))
            self.pv = {'shared': shared, 'key': key, 'our': pk, 'peer': bytearray(peer_pk)}
            return C.tlv_encode([(C.T_ENCRYPTED, enc), (C.T_STATE, [2]), (C.T_PUBLIC_KEY, pk)])
        if st == 3 and self.pv:
            pt = C.aead_decrypt(self.pv['key'], C.nonce8(b'PV-Msg03'), C.tlv_get(items, C.T_ENCRYPTED) or b'')
            if pt is None:
                self.log('  M3: decrypt failed')
                rx.note('pair_verify', 'M3 DECRYPT FAILED')
                return C.tlv_encode([(C.T_ERROR, [2]), (C.T_STATE, [4])])
            sub = C.tlv_decode(pt)
            pid = C.tlv_get(sub, C.T_IDENTIFIER) or b''
            sig = C.tlv_get(sub, C.T_SIGNATURE) or b''
            ltpk = rx.store.peers().get(hx(pid))
            if ltpk is None:
                verdict = 'unknown controller'
            else:
                verdict = 'valid' if C.ed25519_verify(ltpk, self.pv['peer'] + pid + self.pv['our'], sig) else 'INVALID'
            # Accepted either way: this receiver exists to learn what the phone does next.
            self.log('  M3: controller %r, signature %s -> M4, channel encrypted from now on' % (bytes(pid), verdict))
            rx.note('pair_verify', 'OK (controller signature %s)' % verdict)
            self.pv['done'] = True
            return C.tlv_encode([(C.T_STATE, [4])])
        return C.tlv_encode([(C.T_ERROR, [1]), (C.T_STATE, [(st or 0) + 1])])

    def after_verify(self):
        if self.pv and self.pv.get('done') and not self.ch:
            rk, wk = control_keys(self.pv['shared'])
            self.ch = Channel(rk, wk)
            self.rx.shared = self.pv['shared']
            self.rx.keylog('C%d pair-verify shared %s' % (self.n, hx(self.pv['shared'])))

    # -- MFi-SAP
    def auth_setup(self, body):
        rx = self.rx
        body = bytearray(body)
        self.log('  auth-setup %d bytes: %s' % (len(body), hx(body, 40)))
        if len(body) != 33 or body[0] != 1:
            rx.note('auth_setup', 'unexpected body (%d bytes, first %02x)' % (len(body), body[0] if body else 0))
            return None
        peer = body[1:]
        sk, pk = rx.ephemeral()
        shared = C.x25519(sk, peer)
        aes_key = C.sha1(b'AES-KEY', shared)[:16]
        aes_iv = C.sha1(b'AES-IV', shared)[:16]
        digest = C.sha1(pk, peer)
        t = time.time()
        sig, why = rx.sign_with_chip(digest)
        if sig is None:
            self.log('  chip signature failed: %s' % why)
            rx.note('auth_setup', 'CHIP FAILED: %s' % why)
            return None
        self.log('  chip signed SHA1(our|phone) in %.2fs: %d bytes' % (time.time() - t, len(sig)))
        sap = C.AesCtr(aes_key, aes_iv)
        esig = sap.crypt(bytearray(sig))
        cert = bytearray(rx.cert or b'')
        rx.keylog('C%d mfi-sap shared %s' % (self.n, hx(shared)))
        rx.note('auth_setup', 'answered (cert %d bytes, signature %d bytes)' % (len(cert), len(sig)))
        return (pk + bytearray(struct.pack('>I', len(cert))) + cert +
                bytearray(struct.pack('>I', len(esig))) + esig)

    # -- session
    def setup(self, plist):
        rx = self.rx
        rx.save('streams', 'setup_C%d_%d.plist' % (self.n, self.reqno), BP.dumps(plist) if plist else b'')
        if 'streams' in plist:
            resp = []
            shared = rx.shared or bytearray(32)
            for s in plist.get('streams') or []:
                ty = s.get('type')
                scid = s.get('streamConnectionID', 0) or 0
                label = 'stream%s_C%d_%d' % (ty, self.n, self.reqno)
                out_key, in_key = stream_keys(shared, scid)
                rx.keylog('%s type %s scid %d (salt %d) output_key %s input_key %s'
                          % (label, ty, scid, scid & 0xFFFFFFFFFFFFFFFF, hx(out_key), hx(in_key)))
                if ty == 110:
                    lst = rx.tcp_listener()
                    rx.spawn(rx.screen_loop, lst, scid, 'screen_' + label, rx.open_stream(ty, scid))
                    resp.append({'type': 110, 'dataPort': lst.getsockname()[1]})
                elif ty in (100, 101, 102):
                    meta = {'type': ty, 'scid': scid, 'audioFormat': s.get('audioFormat'),
                            'audioType': s.get('audioType'), 'input': s.get('input')}
                    self.log('  audio stream %s: %r' % (label, meta))
                    if s.get('input'):                    # Siri: our microphone goes to the phone's own port
                        meta.update({'dataPort': s.get('dataPort'), 'peer': self.peer, 'in_key': in_key})
                    port = rx.audio_port(meta, out_key)
                    if port:                              # the music relay's own process reads it
                        resp.append({'type': ty, 'streamConnectionID': scid, 'dataPort': port})
                        rx.add_list('streams_setup', '%s' % (ty,))
                        continue
                    d = rx.udp_socket()
                    rx.spawn(rx.udp_drain, d, 'audio_' + label, meta, rx.open_stream(ty, scid))
                    r = {'type': ty, 'streamConnectionID': scid, 'dataPort': d.getsockname()[1]}
                    if ty == 102:
                        c = rx.udp_socket()
                        rx.spawn(rx.udp_drain, c, 'audioctl_' + label, None, rx.open_stream(ty, scid))
                        r['controlPort'] = c.getsockname()[1]
                    resp.append(r)
                else:
                    self.log('  stream type %r not answered' % (ty,))
                rx.add_list('streams_setup', '%s' % (ty,))
            return BP.dumps({'streams': resp})
        rx.end_streams([{'type': 'session'}])     # a second session on this receiver replaces the first
        timing = rx.udp_socket()
        rx.spawn(rx.timing_loop, timing, rx.open_stream('session'))
        if rx.event_listener is not None:
            rx.forget(rx.event_listener)
        rx.event_listener = rx.tcp_listener()
        d = {'timingPort': timing.getsockname()[1], 'eventPort': rx.event_listener.getsockname()[1]}
        if plist.get('keepAliveLowPower'):
            ka = rx.udp_socket()
            rx.spawn(rx.udp_drain, ka, 'keepalive', None, rx.open_stream('session'))
            d['keepAlivePort'] = ka.getsockname()[1]
        feats = [f for f in (plist.get('features') or []) if f in ('mainBuffered', 'videoPlayback')]
        if feats:
            d['features'] = feats
        rx.note('setup_session', 'ports %s' % ' '.join(['%s=%s' % kv for kv in sorted(d.items()) if kv[0] != 'features']))
        return BP.dumps(d)

    def record(self):
        rx = self.rx
        lst = rx.event_listener
        rx.note('record', True)
        if not lst:
            return
        end = time.time() + 5
        while time.time() < end and not rx.quit:
            try:
                s, peer = lst.accept()
            except socket.timeout:
                continue
            except Exception:
                break
            rx.socks.append(s)
            s.settimeout(0.5)
            rk, wk = event_keys(rx.shared or bytearray(32))
            ch = Channel(rk, wk)
            rx.event = (s, ch, [0])
            self.log('  RECORD: event channel accepted from %r' % (peer,))
            rx.note('event_channel', 'connected')
            rx.spawn(rx.event_reader, s, ch)
            # v1 also sent changeModes "take main screen" (priority 500) as carplayd does; the phone
            # then gave the screen to the car (modesChanged: resource 1 -> entity 2) and set up no
            # video. v2 only asks the phone to show its UI.
            rx.send_event({'type': 'requestUI'})
            return
        rx.note('event_channel', 'not connected within 5 s')


# ------------------------------------------------------------------ car run
def valid_certificate(data):
    """The MFi chip's certificate as cp_prime.py saved it: one DER SEQUENCE (30 82 hi lo), whole, of a
    plausible size. Returns the byte list or None."""
    b = list(bytearray(data or b''))
    if len(b) < 200 or len(b) > 4096 or b[0] != 0x30 or b[1] != 0x82:
        return None
    if 4 + ((b[2] << 8) | b[3]) != len(b):
        return None
    return b


def cached_certificate(path):
    """The boot read of the chip's certificate (root-only RAM file), or None: no file, not root's, not 0600
    or not a whole certificate. Anything doubtful = read the chip as before."""
    if not path:
        return None
    try:
        st = os.stat(path)
        if st.st_uid != os.getuid() or (st.st_mode & 0o077):
            return None
        f = open(path, 'rb')
        try:
            return valid_certificate(f.read(8192))
        finally:
            f.close()
    except (IOError, OSError):
        return None


def run(outdir, seconds, ready_file, state_dir, factory=None):
    """factory(outdir, store, chip, cert, port) -> Receiver; excursion 14 passes its live receiver."""
    import x6_carplay as X6
    A.LOGF = open(os.path.join(outdir, 'x8_receiver.txt'), 'a')
    A.FSYNC = True
    A.log('x8_receiver start, %ds, state %s' % (seconds, state_dir))
    store = Store(state_dir)
    A.log('identity %s%s ltpk %s; next setup code %r of %r; peers %d' % (
        DEVICE_ID, ' (new)' if store.created else '', hx(store.ltpk), store.next_code(), store.codes(),
        len(store.peers())))
    state = {}
    chip = cert = None
    try:
        chip = A.Chip()
        cert = cached_certificate(os.environ.get('X15_CHIP_CERT', ''))
        if cert is not None:
            # read at boot by cp_prime.py (no i2c read now, so no clash with the car's own iPod check on
            # the chip right after a plug-in); the chip still signs every challenge itself
            A.log('chip certificate: %d bytes from the boot read %s' % (len(cert), os.environ.get('X15_CHIP_CERT')))
        else:
            cert = chip.certificate()        # read once; the chip fails a quick second read
    except Exception as e:
        A.log('chip: %r' % (e,))
    open(ready_file, 'w').write('ok' if cert else 'nocert')
    if not cert:
        state['chip_certificate'] = 'not read'
        _finish(state)
        return 1
    state['chip_certificate'] = '%d bytes' % len(cert)
    rx = (factory or Receiver)(outdir, store, chip, cert, port=X6.RX_PORT)
    X6.STOP_REQUESTED = lambda: rx.quit      # a stopped receiver ends the iAP2 and net loops early
    X6.DEVICE_ID = DEVICE_ID
    X6.TXT_EXTRA = {'pi': DEVICE_ID, 'model': MODEL}
    X6.LISTENER_FACTORY = lambda port, od, st: rx.bind_state(st)
    X6.CONNECT_OUT_ALLOWED = rx.connect_out_allowed
    t = time.time() + 30
    while time.time() < t and not glob.glob('/dev/ttyIAP2*'):
        time.sleep(0.05)
    ttys = sorted(glob.glob('/dev/ttyIAP2*'))
    if not ttys:
        state['gadget_tty'] = 'never_appeared'
        _finish(state)
        return 1
    state['gadget_tty'] = ttys[0]
    time.sleep(0.1)
    net = threading.Thread(target=X6.net_phase, args=(outdir, seconds, state, None))
    net.daemon = True
    net.start()
    tr = X6.TtyTransport(ttys[0])
    try:
        X6.iap2_session(tr, chip, cert, seconds, state)
    except Exception as e:
        A.log('iAP2 session error: %r' % (e,))
        state['iap2_error'] = repr(e)
    tr.close()
    net.join(25)
    state['net_closed'] = not net.is_alive()
    _finish(state)
    A.log('x8_receiver end')
    return 0


def _finish(state):
    for k in sorted(state.keys()):
        v = state[k]
        if not isinstance(v, (str, int, float)):
            v = repr(v)
        A.result(k, v)
    if A.LOGF:
        A.LOGF.flush()


# ------------------------------------------------------------------ self-test: a simulated iPhone
class _MockChip(object):
    def __init__(self):
        self.digests = []

    def sign(self, digest):
        self.digests.append(bytearray(digest))
        return [0xA5] * 108 + list(bytearray(digest)), 'ok'


class _Phone(object):
    """Controller side over loopback, following the same protocol notes as the receiver."""

    def __init__(self, port):
        self.s = socket.create_connection(('::1', port))
        self.s.settimeout(10)
        self.ch = None
        self.cseq = 0
        self.seed = C.rand(32)
        self.ident = bytearray(b'AAAAAAAA-PHONE-0000-0000-000000000001')

    def req(self, method, path, body=b'', ctype='application/octet-stream'):
        self.cseq += 1
        msg = ('%s %s RTSP/1.0\r\nCSeq: %d\r\nContent-Type: %s\r\nContent-Length: %d\r\n\r\n' % (
            method, path, self.cseq, ctype, len(body))).encode('ascii') + C.B(body)
        self.s.sendall(C.B(self.ch.seal(msg) if self.ch else msg))
        buf = bytearray()
        while True:
            d = self.s.recv(65536)
            if not d:
                raise IOError('closed')
            if self.ch:
                pt = self.ch.feed(d)
                if pt is None:
                    raise IOError('decrypt failed')
                buf += pt
            else:
                buf += bytearray(d)
            end = bytes(buf).find(b'\r\n\r\n')
            if end >= 0:
                head = bytes(buf[:end]).decode('latin-1')
                n = 0
                for l in head.split('\r\n'):
                    if l.lower().startswith('content-length:'):
                        n = int(l.split(':')[1])
                if len(buf) >= end + 4 + n:
                    return int(head.split(' ')[1]), bytearray(buf[end + 4:end + 4 + n])

    def pair_setup(self, code):
        st, b = self.req('POST', '/pair-setup', C.tlv_encode([(C.T_METHOD, [0]), (C.T_STATE, [1])]))
        it = C.tlv_decode(b)
        salt, bpub = C.tlv_get(it, C.T_SALT), C.tlv_get(it, C.T_PUBLIC_KEY)
        a, m1, k = C.srp_client(b'Pair-Setup', code, salt, bpub)
        st, b = self.req('POST', '/pair-setup', C.tlv_encode([(C.T_STATE, [3]), (C.T_PUBLIC_KEY, a), (C.T_PROOF, m1)]))
        it = C.tlv_decode(b)
        if C.tlv_get(it, C.T_ERROR):
            return 'error'
        assert C.tlv_get(it, C.T_PROOF) == C.sha512(a, m1, k)
        key = C.hkdf_sha512(k, b'Pair-Setup-Encrypt-Salt', b'Pair-Setup-Encrypt-Info')
        ltpk = C.ed25519_public(self.seed)
        dk = C.hkdf_sha512(k, b'Pair-Setup-Controller-Sign-Salt', b'Pair-Setup-Controller-Sign-Info')
        sig = C.ed25519_sign(self.seed, dk + self.ident + ltpk)
        enc = C.aead_encrypt(key, C.nonce8(b'PS-Msg05'), C.tlv_encode(
            [(C.T_IDENTIFIER, self.ident), (C.T_PUBLIC_KEY, ltpk), (C.T_SIGNATURE, sig)]))
        st, b = self.req('POST', '/pair-setup', C.tlv_encode([(C.T_STATE, [5]), (C.T_ENCRYPTED, enc)]))
        sub = C.tlv_decode(C.aead_decrypt(key, C.nonce8(b'PS-Msg06'), C.tlv_get(C.tlv_decode(b), C.T_ENCRYPTED)))
        acc_id, acc_ltpk, acc_sig = [C.tlv_get(sub, t) for t in (C.T_IDENTIFIER, C.T_PUBLIC_KEY, C.T_SIGNATURE)]
        ak = C.hkdf_sha512(k, b'Pair-Setup-Accessory-Sign-Salt', b'Pair-Setup-Accessory-Sign-Info')
        assert C.ed25519_verify(acc_ltpk, ak + acc_id + acc_ltpk, acc_sig), 'accessory M6 signature'
        self.acc_ltpk, self.acc_id = acc_ltpk, acc_id
        return 'paired'

    def pair_verify(self):
        sk = C.rand(32)
        pk = C.x25519_base(sk)
        st, b = self.req('POST', '/pair-verify', C.tlv_encode([(C.T_STATE, [1]), (C.T_PUBLIC_KEY, pk)]))
        it = C.tlv_decode(b)
        acc_pk = C.tlv_get(it, C.T_PUBLIC_KEY)
        shared = C.x25519(sk, acc_pk)
        key = C.hkdf_sha512(shared, b'Pair-Verify-Encrypt-Salt', b'Pair-Verify-Encrypt-Info')
        sub = C.tlv_decode(C.aead_decrypt(key, C.nonce8(b'PV-Msg02'), C.tlv_get(it, C.T_ENCRYPTED)))
        assert C.ed25519_verify(self.acc_ltpk, acc_pk + C.tlv_get(sub, C.T_IDENTIFIER) + pk,
                                C.tlv_get(sub, C.T_SIGNATURE)), 'accessory M2 signature'
        sig = C.ed25519_sign(self.seed, pk + self.ident + acc_pk)
        enc = C.aead_encrypt(key, C.nonce8(b'PV-Msg03'), C.tlv_encode([(C.T_IDENTIFIER, self.ident), (C.T_SIGNATURE, sig)]))
        st, b = self.req('POST', '/pair-verify', C.tlv_encode([(C.T_STATE, [3]), (C.T_ENCRYPTED, enc)]))
        assert C.tlv_get(C.tlv_decode(b), C.T_STATE) == bytearray([4])
        rk, wk = control_keys(shared)
        self.ch = Channel(wk, rk)               # the phone's view is mirrored
        self.shared = shared

    def auth_setup(self, chip, cert):
        sk = C.rand(32)
        pk = C.x25519_base(sk)
        st, b = self.req('POST', '/auth-setup', bytearray([1]) + pk)
        acc_pk = b[:32]
        n = struct.unpack('>I', C.B(b[32:36]))[0]
        assert b[36:36 + n] == bytearray(cert)
        sn = struct.unpack('>I', C.B(b[36 + n:40 + n]))[0]
        esig = b[40 + n:40 + n + sn]
        shared = C.x25519(sk, acc_pk)
        sig = C.AesCtr(C.sha1(b'AES-KEY', shared)[:16], C.sha1(b'AES-IV', shared)[:16]).crypt(esig)
        assert sig[-20:] == C.sha1(acc_pk, pk), 'chip signed the wrong digest'
        return st


def selftest_run_wiring():
    """run() with the hardware replaced: chip, gadget tty, iAP2 and ncm0 (x6's net_phase)."""
    import shutil
    import tempfile
    import x6_carplay as X6
    tmp = tempfile.mkdtemp()
    saved = (A.Chip, glob.glob, X6.net_phase, X6.TtyTransport, X6.iap2_session, A.LOGF, X6.RX_PORT)
    seen = {}

    class FakeChip(_MockChip):
        def certificate(self):
            return [7] * 908

    def fake_net(outdir, seconds, state, identified):
        lst = X6.LISTENER_FACTORY(0, outdir, state)
        lst.start()
        ph = _Phone(lst.port)
        seen['first'] = ph.req('POST', '/pair-setup', C.tlv_encode([(C.T_METHOD, [0]), (C.T_STATE, [1])]))[0]
        seen['dial'] = X6.CONNECT_OUT_ALLOWED()
        ph.s.close()
        time.sleep(0.3)
        lst.stop()
        seen['txt'] = X6.TXT_EXTRA

    class FakeTty(object):
        def __init__(self, path):
            pass

        def close(self):
            pass
    try:
        A.Chip = FakeChip
        X6.RX_PORT = 0                 # 5000 is macOS's own AirPlay receiver
        glob.glob = lambda pat: ['/dev/ttyIAP20'] if 'ttyIAP2' in pat else saved[1](pat)
        X6.net_phase = fake_net
        X6.TtyTransport = FakeTty
        X6.iap2_session = lambda tr, chip, cert, sec, st: st.update({'identification': 'ACCEPTED (fake)'})
        rc = run(tmp, 3, os.path.join(tmp, 'ready'), os.path.join(tmp, 'state'))
        log = open(os.path.join(tmp, 'x8_receiver.txt')).read()
        ok = (rc == 0 and open(os.path.join(tmp, 'ready')).read() == 'ok' and seen.get('first') == 200
              and seen.get('dial') is False and 'RESULT x8_pair_setup_codes=3939' in log
              and 'RESULT identification=ACCEPTED (fake)' in log and seen['txt'].get('pi') == DEVICE_ID)
        if not ok:
            print('FAIL run wiring rc=%r seen=%r\n%s' % (rc, seen, log[-1500:]))
        return ok
    finally:
        A.Chip, glob.glob, X6.net_phase, X6.TtyTransport, X6.iap2_session, A.LOGF, X6.RX_PORT = saved
        shutil.rmtree(tmp, ignore_errors=True)


def selftest_device_id():
    """A new identity gets its own random locally administered id, kept with it; an identity made
    before device_id.txt keeps the old fixed id."""
    import shutil
    import tempfile
    tmp = tempfile.mkdtemp()
    try:
        a = Store(os.path.join(tmp, 'a'))
        a2 = Store(os.path.join(tmp, 'a'))
        b = Store(os.path.join(tmp, 'b'))
        first = int(a.device_id[:2], 16)
        ok = (a.created and not a2.created and a.device_id == a2.device_id and a.seed == a2.seed
              and a.device_id != b.device_id and a.device_id != LEGACY_DEVICE_ID and first & 3 == 2
              and _MAC_RE.match(a.device_id) and a.ident == bytearray(a.device_id.encode('ascii')))
        os.makedirs(os.path.join(tmp, 'old'))
        write_line(os.path.join(tmp, 'old', 'identity_seed.hex'), hx(a.seed))
        old = Store(os.path.join(tmp, 'old'))
        ok = ok and old.device_id == LEGACY_DEVICE_ID and DEVICE_ID == LEGACY_DEVICE_ID and not old.created \
            and not os.path.exists(os.path.join(tmp, 'old', 'device_id.txt')) and old.ltpk == a.ltpk
        if not ok:
            print('FAIL device id %r %r %r %r' % (a.device_id, a2.device_id, b.device_id, old.device_id))
        return bool(ok)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def selftest():
    import shutil
    import tempfile
    ok = selftest_device_id()
    ok = selftest_run_wiring() and ok
    tmp = tempfile.mkdtemp()
    try:
        A.LOGF = open(os.path.join(tmp, 'log.txt'), 'w')
        store = Store(os.path.join(tmp, 'state'))
        f = open(os.path.join(tmp, 'state', 'setup_codes.txt'), 'w')
        f.write('1111\n3939\n')
        f.close()
        chip = _MockChip()
        cert = bytearray(b'CERT') * 50
        rx = Receiver(os.path.join(tmp, 'out'), store, chip, cert, port=0)
        rx.start()
        # 1. wrong first code, then the second code works (attempts are remembered)
        ph = _Phone(rx.port)
        r1 = ph.pair_setup(b'3939')
        ph.s.close()
        ph = _Phone(rx.port)
        r2 = ph.pair_setup(b'3939')
        if (r1, r2) != ('error', 'paired') or store.next_code() != '3939':
            print('FAIL pairing sequence %r %r next %r' % (r1, r2, store.next_code()))
            ok = False
        # 2. pair-verify on a new connection, then everything encrypted
        acc_ltpk, acc_id, seed = ph.acc_ltpk, ph.acc_id, ph.seed
        ph.s.close()
        ph = _Phone(rx.port)
        ph.acc_ltpk, ph.acc_id, ph.seed = acc_ltpk, acc_id, seed
        ph.pair_verify()
        if ph.auth_setup(chip, cert) != 200:
            ok = False
        st, b = ph.req('GET', '/info', b'')
        info = BP.loads(b)
        if (info.get('deviceID') != DEVICE_ID or info['displays'][0]['widthPixels'] != SCREEN_W
                or [r['resourceID'] for r in info['modes']['resources']] != [1, 2]):
            print('FAIL /info %r' % (info,))
            ok = False
        # 3. session SETUP, timing, event channel, RECORD
        st, b = ph.req('SETUP', '/12345', BP.dumps({'timingProtocol': 'NTP', 'keepAliveLowPower': True,
                                                     'features': ['mainBuffered', 'hevc']}),
                       'application/x-apple-binary-plist')
        sess = BP.loads(b)
        if sess.get('features') != ['mainBuffered'] or 'keepAlivePort' not in sess:
            print('FAIL session SETUP %r' % (sess,))
            ok = False
        u = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
        u.settimeout(5)
        u.sendto(C.B(bytearray([0x80, 210, 0, 7]) + bytearray(20) + bytearray(b'T1T1T1T1')),
                 ('::1', sess['timingPort']))
        reply = bytearray(u.recvfrom(64)[0])
        if reply[1] != 211 or reply[8:16] != bytearray(b'T1T1T1T1'):
            print('FAIL timing reply %s' % hx(reply))
            ok = False
        ev = socket.create_connection(('::1', sess['eventPort']))
        ev.settimeout(5)
        scid = (1 << 63) + 77
        st, b = ph.req('SETUP', '/12345', BP.dumps({'streams': [{'type': 110, 'streamConnectionID': scid},
                                                               {'type': 100, 'streamConnectionID': 5,
                                                                'audioFormat': 0x8000}]}),
                       'application/x-apple-binary-plist')
        streams = BP.loads(b)['streams']
        st, _b = ph.req('RECORD', '/12345')
        erk, ewk = event_keys(ph.shared)
        evch = Channel(ewk, erk)                       # phone side of the event channel
        got = bytearray()
        end = time.time() + 5
        while time.time() < end and bytes(got).count(b'POST /command') < 1:
            pt = evch.feed(ev.recv(65536))
            got += pt or b''
        time.sleep(0.3)
        ev.settimeout(0.3)
        try:
            got += evch.feed(ev.recv(65536)) or b''
        except socket.timeout:
            pass
        if bytes(got).count(b'POST /command') != 1 or b'requestUI' not in bytes(got) or b'changeModes' in bytes(got):
            print('FAIL event channel commands: %r' % bytes(got)[:200])
            ok = False
        # 4. screen stream: config (plaintext) + one encrypted frame
        sc = socket.create_connection(('::1', [s for s in streams if s['type'] == 110][0]['dataPort']))
        okey, _ikey = stream_keys(ph.shared, scid)
        cfg = bytearray(b'\x01\x64\x00\x1f') + bytearray(30)
        hdr1 = bytearray(struct.pack('<I', len(cfg))) + bytearray([1, 0, 0, 0]) + bytearray(120)
        frame = bytearray(b'\x00\x00\x00\x05\x65IDR!') * 20
        enc = C.aead_encrypt(okey, C.nonce_counter(0), frame,
                             bytearray(struct.pack('<I', len(frame) + 16)) + bytearray([0, 0, 0, 0]) + bytearray(120))
        hdr0 = bytearray(struct.pack('<I', len(enc))) + bytearray([0, 0, 0, 0]) + bytearray(120)
        sc.sendall(C.B(hdr1 + cfg + hdr0 + enc))
        au = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
        au.sendto(b'\x80\x60RTPPACKET', ('::1', [s for s in streams if s['type'] == 100][0]['dataPort']))
        time.sleep(1.0)
        ph.req('POST', '/command', BP.dumps({'type': 'modesChanged', 'params': {'resources': [
            {'resourceID': 2, 'entity': 1}, {'resourceID': 1, 'entity': 1}]}}), 'application/x-apple-binary-plist')
        st, _b = ph.req('TEARDOWN', 'rtsp://fe80::1/12345')
        rx.stop()
        time.sleep(0.6)
        cap = glob.glob(os.path.join(tmp, 'out', 'streams', 'screen_*.bin'))
        data = bytearray(open(cap[0], 'rb').read()) if cap else bytearray()
        if data != hdr1 + cfg + hdr0 + enc:
            print('FAIL screen capture (%d bytes)' % len(data))
            ok = False
        keys = open(os.path.join(tmp, 'out', 'keys.txt')).read()
        if hx(okey) not in keys or hx(ph.shared) not in keys:
            print('FAIL keys.txt')
            ok = False
        want = {'pair_setup': 'PAIRED (controller signature valid)',
                'pair_verify': 'OK (controller signature valid)',
                'event_channel': 'connected', 'timing_requests': 1, 'info_requests': 1,
                'modes_changed': 'audio:phone/screen:phone'}
        for k, v in want.items():
            if rx.state.get(k) != v:
                print('FAIL state %s=%r, want %r' % (k, rx.state.get(k), v))
                ok = False
        if not rx.state.get('auth_setup', '').startswith('answered') or len(chip.digests) != 1:
            print('FAIL auth_setup %r' % rx.state.get('auth_setup'))
            ok = False
        akeys = [k for k in rx.state if k.startswith('audio_stream100') and k.endswith('_packets')]
        if len(akeys) != 1 or rx.state[akeys[0]] != 1:
            print('FAIL audio drain %r' % [(k, rx.state[k]) for k in rx.state if 'audio' in k])
            ok = False
        # 5. offline decrypt of the capture (the Mac tool's logic)
        import x8_offline
        frames = x8_offline.decrypt_screen(data, okey)
        if [f[0] for f in frames] != [1, 0] or frames[1][1] != frame:
            print('FAIL offline screen decrypt')
            ok = False
        A.LOGF.close()
        A.LOGF = None
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print('x8_receiver SELFTEST %s' % ('PASS' if ok else 'FAIL'))
    return ok


if __name__ == '__main__':
    if len(sys.argv) >= 6 and sys.argv[1] == 'run':
        sys.exit(run(sys.argv[2], int(sys.argv[3]), sys.argv[4], sys.argv[5]))
    if len(sys.argv) >= 2 and sys.argv[1] == 'selftest':
        ok = C.selftest() and BP.selftest() and selftest()
        sys.exit(0 if ok else 1)
    sys.stderr.write(__doc__)
    sys.exit(2)
