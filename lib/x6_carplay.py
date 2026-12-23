# -*- coding: utf-8 -*-
"""Excursion 6: wired CarPlay up to the first request from the iPhone.

Runs on the head unit (Python 2.6; also valid Python 3 for the self-test on a Mac).

    python x6_carplay.py run <report-dir> <seconds> <ready-file>     on the car (from the card)
    python x6_carplay.py selftest                                     mock phone, no hardware

"run" is started by the card BEFORE the USB role switch:
  1. reads the Apple chip's certificate once (i2c-0 @0x11) and touches <ready-file>;
  2. waits for the gadget tty /dev/ttyIAP2<n> that appears after the role switch
     (carplay/hu/roleswitch.py session --no-tty, started by the card);
  3. iAP2 on that tty: detect, link, authentication (as excursion 2, now with every phone packet
     acknowledged), then IdentificationInformation (0x1D01) declaring a USB host transport that
     supports CarPlay (parameter 16). The wired start-session messages 0x4300/0x4301 are NOT
     declared: with them iOS waits for an iAP2 session start and skips mDNS (docs/13 section 16);
  4. in parallel, on ncm0: link-local address, mDNS advert of _airplay._tcp "CarPlay" port 5000,
     browse for the phone's _carplay-ctrl._tcp, GET /ctrl-int/1/connect when it appears, and a
     listener on port 5000 that records what the phone sends. Nothing answers the phone there:
     no pairing, no encryption, no video. The phone will give up; that is expected.
Everything is logged with timestamps; results are lines "RESULT key=value".
"""
import cp_clock  # noqa: F401  (first: time.time() never jumps)
import glob
import os
import socket
import struct
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import iap2auth as A          # noqa: E402  (link framing, chip, logging; tools/excursion2)

SYN, ACK, RST = A.SYN, A.ACK, A.RST
NAMES = dict(A.MSG)
NAMES.update({0x4300: 'CarPlayAvailability', 0x4301: 'CarPlayStartSession',
              0x4E0A: 'DeviceLanguageUpdate', 0x4E0B: 'DeviceTimeUpdate',
              0x4E0E: 'DeviceTransportIdentifierNotification', 0x4E09: 'DeviceInformationUpdate',
              0x4155: 'CallStateUpdate', 0x5001: 'NowPlayingUpdate', 0x5201: 'RouteGuidanceUpdate',
              0x5202: 'RouteGuidanceManeuverInformation', 0x5200: 'StartRouteGuidanceUpdates',
              0x5203: 'StopRouteGuidanceUpdates', 0xAE00: 'StartPowerUpdates',
              0xAE01: 'PowerUpdate'})
IFACE = 'ncm0'
RX_PORT = 5000
CP_IFACE = int(os.environ.get('X6_CP_IFACE', '1'))   # NCM control interface number of the gadget
# Hooks for excursion 8 (tools/excursion8/x8_receiver.py), defaults keep excursion 6 behaviour:
DEVICE_ID = None             # fixed AirPlay device id 'AA:BB:..' (default: ncm0's random MAC)
TXT_EXTRA = {}               # _airplay._tcp TXT overrides, e.g. {'pi': ..., 'model': ...}
LISTENER_FACTORY = None      # callable(port, outdir, state) -> object with start(), stop(), count
CONNECT_OUT_ALLOWED = None   # callable() -> bool; False while a session runs (do not re-dial)
STOP_REQUESTED = None  # callable() -> bool; excursion 15 ends the session early
# Route guidance (CarPlay turn-by-turn -> HUD relay, apps/carplay/cp_hud.py). None (default) = the
# excursion 6/8/15 behaviour, unchanged: no StartRouteGuidanceUpdates is sent. A callable(msgid, plist)
# makes the session send StartRouteGuidanceUpdates (0x5200) for display component ROUTE_COMPONENT once
# the identification is accepted, hands every RouteGuidanceUpdate (0x5201) and
# RouteGuidanceManeuverInformation (0x5202) to it as (msgid, [(param id, [bytes])]), and calls it once
# with ('end', []) when the session ends. It must not block; its exceptions are logged and swallowed.
ROUTE_GUIDANCE = None
# What is playing (cp_music.py): a callable(msgid, plist) for NowPlayingUpdate (0x5001), and the body of the
# StartNowPlayingUpdates (0x5000) that asks for it. None (default) = nothing is asked.
NOW_PLAYING = None
NOW_PLAYING_BODY = None
# The phone's calls (cp_siri.Calls): a callable(msgid, plist) for CallStateUpdate (0x4155) and the 0x4154 body that asks
# for them. CALL_CONTROL: AcceptCall and EndCall are declared too, as a first try ('calls'). No phone was seen taking
# that yet, and a new declaration has cost lvalen91/carplayd the whole session until a replug: off by default, and
# CALL_TRIED(word) hears 'sent' and 'rejected', so that the caller tries it once. After a reject: 'full', as ever.
CALL_STATE = None
CALL_STATE_BODY = None
CALL_CONTROL = False
CALL_TRIED = None
OUTBOX = []                  # [(msgid, body)] from other threads, sent one by one when the link is free
IDENTIFIED = [None]          # the variant the phone accepted in this session
ROUTE_COMPONENT = 42         # = the RouteGuidanceDisplayComponent id of identification() parameter 30


# ------------------------------------------------------------------ identification (0x1D01)
def _p(pid, data):
    data = list(bytearray(data))
    n = 4 + len(data)
    return [n >> 8, n & 0xFF, pid >> 8, pid & 0xFF] + data


def _s(pid, text):
    return _p(pid, bytearray(text.encode('utf-8')) + bytearray([0]))


def _u8(pid, v):
    return _p(pid, [v & 0xFF])


def _u16(pid, v):
    return _p(pid, [(v >> 8) & 0xFF, v & 0xFF])


def _ids(pid, ids):
    out = []
    for i in ids:
        out += [i >> 8, i & 0xFF]
    return _p(pid, out)


def identification(variant='full', cp_iface=CP_IFACE):
    """Parameter list of IdentificationInformation. Parameter numbers and layout follow the
    device-verified build_ident_info() in lvalen91/carplayd pi/iap2_pi.c (Unlicense), with the
    wired session-start ids left out. 'minimal' drops everything not needed to declare CarPlay
    (the retry after an IdentificationRejected)."""
    body = (_s(0, 'G80') + _s(1, 'DH92-retromod') + _s(2, 'G80 retromod') +
            _s(3, 'G80RM00001') + _s(4, '1.0.0') + _s(5, '1.0.0'))
    full = variant in ('full', 'calls')
    if full:
        body += _ids(6, [0x4154] + ([0x415B, 0x415C] if variant == 'calls' else []) + [0x5000, 0x5002, 0x5200, 0x5203])
        body += _ids(7, [0x4E0A, 0x4E0B, 0x4E0E, 0x4155, 0x5001, 0x5201, 0x5202])
        body += _u8(8, 2) + _u16(9, 0)
    else:
        body += _p(6, []) + _ids(7, [0x4E0E])
        body += _u8(8, 0) + _u16(9, 0)
    body += _s(12, 'en') + _s(13, 'en')
    usb_host = _u16(0, 1) + _s(1, 'IAP2-USBHost') + _p(2, []) + _u8(3, cp_iface) + _p(4, [])
    body += _p(16, usb_host)
    if full:
        body += _p(20, _u16(0, 2) + _s(1, 'G80') + _u8(2, 0) + _s(6, 'G80'))
        body += _p(30, _u16(0, ROUTE_COMPONENT) + _s(1, 'RouteGuidance'))
    return body


def start_route_guidance_body(component=None):
    """StartRouteGuidanceUpdates (0x5200): uint16 display component id (param 0), then the
    presence-only params 1 (SourceName) and 2 (SourceSupportsRouteGuidance). Byte-identical to
    lvalen91/carplayd crates/metadata/src/subscribe.rs and youcci/playport Iap2Messages.kt."""
    c = ROUTE_COMPONENT if component is None else component
    return _u16(0, c) + _p(1, []) + _p(2, [])


def _call_tried(word):
    try:
        if CALL_TRIED is not None:
            CALL_TRIED(word)
    except Exception as e:
        A.log('call control hook error: %r' % (e,))


def _route_hook(msgid, plist):
    try:
        ROUTE_GUIDANCE(msgid, plist)
    except Exception as e:
        A.log('route guidance hook error: %r' % (e,))


def parse_params(data):
    out, i = [], 0
    while i + 4 <= len(data):
        n = (data[i] << 8) | data[i + 1]
        if n < 4:
            break
        out.append(((data[i + 2] << 8) | data[i + 3], list(data[i + 4:i + n])))
        i += n
    return out


# ------------------------------------------------------------------ tty transport
class TtyTransport(object):
    def __init__(self, path):
        import roleswitch
        self.path = path
        self.fd = roleswitch.open_tty_raw(path)
        self.dead = False

    def send(self, data):
        buf = A.tobytes(data)
        A.log('  tty> %s' % A.hx(list(bytearray(buf))[:64]) + (' ...' if len(buf) > 64 else ''))
        end = time.time() + 2.0
        while buf and time.time() < end:
            try:
                n = os.write(self.fd, buf)
                buf = buf[n:]
            except OSError as e:
                if e.errno in (11, 35):
                    time.sleep(0.01)
                    continue
                A.log('  tty write error: %r' % (e,))
                self.dead = True
                raise
        if buf:
            A.log('  tty write: %d bytes not written' % len(buf))

    def recv(self, timeout):
        import select
        try:
            r, _, _ = select.select([self.fd], [], [], timeout)
        except Exception:
            return None
        if not r:
            return []
        try:
            d = list(bytearray(os.read(self.fd, 65536)))
        except OSError as e:
            A.log('  tty read error: %r' % (e,))
            self.dead = True
            return None
        if not d:
            return []
        A.log('  tty< %s' % (A.hx(d[:64]) + (' ...' if len(d) > 64 else '')))
        return d

    def close(self):
        try:
            os.close(self.fd)
        except OSError:
            pass


# ------------------------------------------------------------------ iAP2 session
class Link(object):
    """Accessory side of the iAP2 link: sequence numbers, acknowledgements, one retransmission
    slot (the phone acknowledges every packet)."""

    def __init__(self, tr):
        self.tr = tr
        self.st = A.Stream()
        self.seq = 0x2B
        self.peer = 0
        self.last_peer = None
        self.ctrl = 1
        self.pending = None          # [seq, packet, sent_at, tries]

    def next_item(self, timeout):
        item = self.st.next()
        if item:
            return item
        d = self.tr.recv(timeout)
        if d is None:
            return 'dead'
        if d:
            self.st.feed(d)
        return self.st.next()

    def ack(self):
        self.tr.send(A.link_packet(ACK, self.seq, self.peer))

    def send_msg(self, msgid, params_body):
        self.seq = (self.seq + 1) & 0xFF
        payload = [0x40, 0x40, (6 + len(params_body)) >> 8, (6 + len(params_body)) & 0xFF,
                   msgid >> 8, msgid & 0xFF] + list(params_body)
        pkt = A.link_packet(ACK, self.seq, self.peer, self.ctrl, payload)
        A.log('send %s (0x%04x), %d byte packet, seq %d' % (NAMES.get(msgid, '?'), msgid, len(pkt), self.seq))
        self.tr.send(pkt)
        self.pending = [self.seq, pkt, time.time(), 1]

    def got_ack(self, ackno):
        if self.pending and ((ackno - self.pending[0]) & 0xFF) < 0x80:
            self.pending = None

    def retransmit(self):
        p = self.pending
        if p and time.time() - p[2] > 2.0:
            if p[3] >= 4:
                A.log('no acknowledgement for seq %d after %d sends' % (p[0], p[3]))
                self.pending = None
                return
            A.log('retransmit seq %d' % p[0])
            self.tr.send(p[1])
            p[2] = time.time()
            p[3] += 1


def iap2_session(tr, chip, cert, seconds, state, on_identified=None):
    """Detect, link, authentication, identification, then keep the link acknowledged until
    <seconds> have passed or the tty goes away. Fills <state> (dict) and returns it."""
    end_all = time.time() + seconds
    L = Link(tr)

    # 1. detect: the gadget path answered on the first try in excursion 2
    for attempt in range(5):
        A.log('send iAP2 detect')
        tr.send(A.DETECT)
        t = time.time() + 1.0
        got = None
        while time.time() < t:
            item = L.next_item(0.2)
            if item == 'dead':
                state['iap2_detect'] = 'tty_gone'
                return state
            if item and item[0] in ('detect', 'link'):
                got = item
                break
        if got:
            break
    else:
        state['iap2_detect'] = 'no_echo'
        return state
    state['iap2_detect'] = 'echoed'
    if got[0] == 'link':
        L.st.buf = list(got[1]) + L.st.buf

    # 2. link
    synack = None
    for attempt in range(4):
        A.log('send SYN')
        tr.send(A.link_packet(SYN, L.seq, 0, 0, A.syn_payload()))
        t = time.time() + 2.0
        while time.time() < t and not synack:
            item = L.next_item(0.2)
            if item == 'dead':
                state['iap2_link'] = 'tty_gone'
                return state
            if item and item[0] == 'link' and item[1][4] & SYN:
                synack = item[1]
        if synack:
            break
    if not synack:
        state['iap2_link'] = 'no_syn_ack'
        return state
    L.peer = synack[5]
    pp = synack[9:-1]
    sessions = [tuple(pp[i:i + 3]) for i in range(10, len(pp) - 2, 3)]
    for s in sessions:
        if s[1] == 0:
            L.ctrl = s[0]
    state['iap2_link'] = 'up params=%s' % A.hx(pp)
    L.ack()

    # 3. authentication, identification, then listen
    seen = []
    state.setdefault('identification', 'no_StartIdentification')
    state['iap2_authentication'] = 'no_request'
    tries = {'ident': 0}
    variants = (['calls'] if CALL_CONTROL else []) + ['full', 'minimal']
    IDENTIFIED[0] = None
    del OUTBOX[:]
    while time.time() < end_all and not (STOP_REQUESTED and STOP_REQUESTED()):
        L.retransmit()
        if OUTBOX and L.pending is None and IDENTIFIED[0]:
            L.send_msg(*OUTBOX.pop(0))
        item = L.next_item(0.25)
        if item == 'dead':
            state['link_end'] = 'tty_gone'
            break
        if not item or item[0] != 'link':
            if item and item[0] == 'detect':
                tr.send(A.DETECT)
            continue
        p = item[1]
        L.got_ack(p[6])
        if p[4] & RST:
            A.log('phone sent RST')
            state['link_end'] = 'phone_reset'
            break
        if p[4] & SYN:
            A.log('phone sent SYN again (link restart); answering with ACK')
            L.peer = p[5]
            L.ack()
            continue
        if len(p) <= 9:
            continue                                        # bare ACK
        if p[5] == L.last_peer:
            A.log('duplicate seq %d, acknowledging again' % p[5])
            L.ack()
            continue
        L.peer = L.last_peer = p[5]
        msgid, params = A.parse_control_message(p[9:-1])
        if msgid is None:
            A.log('non-control payload on session %d: %s' % (p[7], A.hx(p[9:-1][:64])))
            L.ack()
            continue
        plist = parse_params(p[9 + 6:-1])
        name = NAMES.get(msgid, 'unknown')
        A.log('phone message 0x%04x %s, session %d, params %s' % (
            msgid, name, p[7], [(k, len(v)) for k, v in plist]))
        if len(seen) < 500:                       # route guidance sends one a second, all drive long
            seen.append('0x%04x' % msgid)
        replied = False
        if msgid == 0xAA00:
            L.send_msg(0xAA01, A.control_message(0, [(0, cert)])[6:])
            state['iap2_authentication'] = 'certificate_sent'
            replied = True
        elif msgid == 0xAA02:
            ch = params.get(0, [])
            sig, why = chip.sign(ch)
            if sig is None:
                state['iap2_authentication'] = 'chip_sign_failed: %s' % why
            else:
                L.send_msg(0xAA03, A.control_message(0, [(0, sig)])[6:])
                state['iap2_authentication'] = 'response_sent'
                replied = True
        elif msgid == 0xAA05:
            state['iap2_authentication'] = 'SUCCEEDED'
        elif msgid == 0xAA04:
            state['iap2_authentication'] = 'FAILED'
        elif msgid == 0x1D00:
            variant = variants[min(tries['ident'], len(variants) - 1)]
            tries['ident'] += 1
            tries['variant'] = variant
            if variant == 'calls':
                _call_tried('sent')
            body = identification(variant)
            A.log('identification (%s, CarPlay interface %d): %s' % (variant, CP_IFACE, A.hx(body)))
            L.send_msg(0x1D01, body)
            state['identification'] = 'sent_%s' % variant
            replied = True
        elif msgid == 0x1D02:
            state['identification'] = 'ACCEPTED (%s)' % tries['variant'] + (
                ' after REJECTED params=%s' % tries['rejected'] if tries.get('rejected') else '')
            state['identified_at'] = time.time()
            IDENTIFIED[0] = tries['variant']
            if on_identified:
                on_identified()
            if ROUTE_GUIDANCE is not None and tries.get('variant') != 'minimal':
                L.send_msg(0x5200, start_route_guidance_body())
                state['route_guidance'] = 'requested'
                replied = True
            if NOW_PLAYING is not None and NOW_PLAYING_BODY and tries.get('variant') != 'minimal':
                L.send_msg(0x5000, NOW_PLAYING_BODY)
                state['now_playing'] = 'requested'
                replied = True
            if CALL_STATE is not None and CALL_STATE_BODY and tries.get('variant') != 'minimal':
                OUTBOX.append((0x4154, CALL_STATE_BODY))
        elif msgid == 0x1D03:
            bad = ['%d' % k for k, _v in plist]
            A.log('IdentificationRejected, parameters named: %s raw %s' % (bad, A.hx(p[9:-1])))
            state['identification'] = 'REJECTED params=%s' % ','.join(bad)
            tries['rejected'] = ','.join(bad)
            if tries.get('variant') == 'calls':
                _call_tried('rejected')
            if tries['ident'] < len(variants):
                L.ack()
                variant = variants[tries['ident']]
                tries['ident'] += 1
                tries['variant'] = variant
                body = identification(variant)
                A.log('retry with the %s identification: %s' % (variant, A.hx(body)))
                L.send_msg(0x1D01, body)
                state['identification'] = 'REJECTED params=%s, retry_%s_sent' % (','.join(bad), variant)
                replied = True
        elif msgid == 0x4300:
            state['carplay_availability'] = A.hx(p[9 + 6:-1])
        elif msgid == 0x4E0E:
            state['transport_notification'] = A.hx(p[9 + 6:-1])
        elif msgid in (0x5201, 0x5202) and ROUTE_GUIDANCE is not None:
            state['route_guidance'] = 'updates'
            _route_hook(msgid, plist)
        elif msgid == 0x5001 and NOW_PLAYING is not None:
            state['now_playing'] = 'updates'
            try:
                NOW_PLAYING(msgid, plist)
            except Exception as e:
                A.log('now playing hook error: %r' % (e,))
        elif msgid == 0x4155 and CALL_STATE is not None:
            state['calls'] = 'updates'
            try:
                CALL_STATE(msgid, plist)
            except Exception as e:
                A.log('call state hook error: %r' % (e,))
        if not replied:
            L.ack()
    IDENTIFIED[0] = None
    if ROUTE_GUIDANCE is not None:
        _route_hook('end', [])
    state['phone_messages'] = ','.join(seen) or 'none'
    return state


# ------------------------------------------------------------------ network side (ncm0)
def read_file(p):
    try:
        f = open(p)
        try:
            return f.read().strip()
        finally:
            f.close()
    except (IOError, OSError):
        return ''


def connect_out(addr, port, scope, devid, timeout=4.0):
    """GET /ctrl-int/1/connect to the phone's control service. Returns the reply (first 2 KB)."""
    s = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect((addr, port, 0, scope))
        host = '[%s]:%d' % (addr, port)
        req = ('GET /ctrl-int/1/connect HTTP/1.1\r\nHost: %s\r\nUser-Agent: AirPlay/320.17\r\n'
               'AirPlay-Receiver-Device-ID: %d\r\nConnection: keep-alive\r\n\r\n' % (host, devid))
        s.sendall(req.encode('ascii'))
        A.log('connect-out sent to %s: %r' % (host, req))
        data = b''
        end = time.time() + timeout
        while time.time() < end and len(data) < 2048:
            try:
                d = s.recv(2048)
            except socket.timeout:
                break
            if not d:
                break
            data += d
            if b'\r\n\r\n' in data:
                break
        return data
    finally:
        s.close()


class Listener(threading.Thread):
    """Accept on [::]:port and record what arrives (no reply)."""

    def __init__(self, port, outdir, state):
        threading.Thread.__init__(self)
        self.daemon = True
        self.port, self.outdir, self.state = port, outdir, state
        self.quit = False
        self.sock = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(('::', port))
        self.sock.listen(4)
        self.sock.settimeout(0.5)
        self.count = 0
        self.conns = []

    def run(self):
        while not self.quit:
            try:
                c, peer = self.sock.accept()
            except socket.timeout:
                continue
            except Exception as e:
                A.log('listener %d: %r' % (self.port, e))
                break
            self.count += 1
            self.conns.append(c)
            A.log('CONNECTION on port %d from %r' % (self.port, peer))
            self.state['rx_connections_%d' % self.port] = self.count
            t = threading.Thread(target=self._read, args=(c, peer, self.count))
            t.daemon = True
            t.start()

    def _read(self, c, peer, n):
        c.settimeout(1.0)
        data = b''
        end = time.time() + 15
        while time.time() < end and len(data) < 65536 and not self.quit:
            try:
                d = c.recv(8192)
            except socket.timeout:
                continue
            except Exception:
                break
            if not d:
                break
            data += d
        close_rst(c)
        f = open(os.path.join(self.outdir, 'rx%d_%d.bin' % (self.port, n)), 'wb')
        f.write(data)
        f.close()
        first = data.split(b'\r\n', 1)[0][:200]
        A.log('port %d connection %d from %r: %d bytes, first line %r' % (self.port, n, peer, len(data), first))
        A.log('port %d connection %d head: %r' % (self.port, n, data[:600]))
        self.state.setdefault('first_request', first.decode('latin-1') if first else '(no bytes)')

    def stop(self):
        """Close the listener and every accepted connection with a reset (no TIME_WAIT left on
        ncm0 when the port switches back to host; excursion 6 v3 rebooted the head unit there)."""
        self.quit = True
        for c in self.conns + [self.sock]:
            close_rst(c)


def close_rst(s):
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack('ii', 1, 0))
    except Exception:
        pass
    try:
        s.close()
    except Exception:
        pass


def handle_mdns(node, pkt, addr, fq, found, hosts, packets):
    import mdns
    src, resp, qs, recs = pkt
    packets['total'] += 1
    if src != addr:
        packets['from_phone'] += 1
        A.log('mDNS %s from %s: q=%r' % ('RESP' if resp else 'QUERY', src, qs))
        for r in recs:
            A.log('    ' + mdns.fmt_record(r))
    if resp:
        mdns.MDNS._collect(fq, src, recs, found, hosts)
        return
    for svc in node.services:
        if any([node._wanted(n, t, svc) for n, t in qs]):
            msg = mdns.build(answers=node._answers(svc), response=True)
            node.send(msg)
            if src != addr:          # also straight back to the asker (the phone also asks us unicast)
                node.sock.sendto(bytes(msg), (src, mdns.MDNS_PORT, 0, node.index))
            packets['answered'] = packets.get('answered', 0) + 1


def net_phase(outdir, seconds, state, identified):
    """Address, advert, browse, connect-out, listener on ncm0 until <seconds> pass.
    Never lets an exception end the thread silently (excursion 6 v2 lost its mDNS side that way)."""
    try:
        _net_phase(outdir, seconds, state, identified)
    except Exception:
        import traceback
        A.log('net phase crashed: %s' % traceback.format_exc())
        state['net_error'] = 'crashed, see log'


def _net_phase(outdir, seconds, state, identified):
    import mdns
    end = time.time() + seconds
    while not os.path.isdir('/sys/class/net/' + IFACE) and time.time() < end:
        time.sleep(0.2)
    if not os.path.isdir('/sys/class/net/' + IFACE):
        state['ncm0'] = 'never_appeared'
        return
    addr = mdns.wait_link(IFACE, 8)
    if not addr:
        A.log('no link-local address on %s; adding fe80::1' % IFACE)
        os.system('ip -6 addr add fe80::1/64 dev %s >/dev/null 2>&1 || '
                  'ifconfig %s inet6 add fe80::1/64 >/dev/null 2>&1' % (IFACE, IFACE))
        addr = mdns.wait_link(IFACE, 4)
    os.system('ip addr add 169.254.1.1/16 dev %s >/dev/null 2>&1' % IFACE)
    state['our_link_local'] = addr or 'none'
    mac = DEVICE_ID or read_file('/sys/class/net/%s/address' % IFACE) or '02:00:00:00:00:01'
    devid = 0
    for part in mac.split(':'):
        devid = (devid << 8) | int(part, 16)
    A.log('%s: link-local %s, MAC %s' % (IFACE, addr, mac))
    try:
        lst = (LISTENER_FACTORY or Listener)(RX_PORT, outdir, state)
        lst.start()
    except Exception as e:
        A.log('listener on %d failed: %r' % (RX_PORT, e))
        lst = None
    node = None
    while node is None and time.time() < end:
        try:
            node = mdns.MDNS(IFACE)
        except Exception as e:
            A.log('mDNS socket: %r; retrying' % (e,))
            time.sleep(1)
    if node is None:
        state['mdns'] = 'no_socket'
        return
    import uuid
    txt = [('deviceid', mac.upper()), ('features', '0x44440B80,0x61'), ('flags', '0x4'),
           ('model', 'G80-retromod'), ('protovers', '1.0'), ('pi', str(uuid.uuid4())),
           ('srcvers', '320.17')]
    if TXT_EXTRA:
        txt = [(k, TXT_EXTRA.get(k, v)) for k, v in txt] + [
            (k, v) for k, v in sorted(TXT_EXTRA.items()) if k not in dict(txt)]
    try:
        node.register('CarPlay', '_airplay._tcp', RX_PORT, txt)
    except Exception as e:
        A.log('register: %r' % (e,))
    fq = '_carplay-ctrl._tcp.local'
    found, hosts = {}, {}
    dialed = {}
    packets = {'from_phone': 0, 'total': 0}
    next_q = next_ann = time.time()
    anns = 0
    while time.time() < end and not (STOP_REQUESTED and STOP_REQUESTED()):
        now = time.time()
        if not os.path.isdir('/sys/class/net/' + IFACE):
            state['net_end'] = '%s_gone' % IFACE
            break
        try:
            if node.services and anns < 4 and now >= next_ann:
                node.announce()
                anns += 1
                next_ann = now + 2.0 * anns
            if now >= next_q:
                node.query(fq, mdns.T_PTR)
                next_q = now + 2.0
            pkt = node.recv(0.25)
        except Exception as e:
            A.log('mDNS socket error: %r' % (e,))
            time.sleep(0.5)
            continue
        if pkt:
            try:
                handle_mdns(node, pkt, addr, fq, found, hosts, packets)
            except Exception as e:
                A.log('mDNS packet not handled: %r' % (e,))
        for inst, info in found.items():
            if 'port' not in info:
                continue
            state['carplay_ctrl'] = '%r port %d' % (inst, info['port'])
            cands = sorted(hosts.get(info.get('host', ''), set())) + [info['src']]
            for a in cands:
                key = '%s:%d' % (a, info['port'])
                if ':' not in a or time.time() - dialed.get(key, 0) < 30:
                    continue
                if CONNECT_OUT_ALLOWED and not CONNECT_OUT_ALLOWED():
                    continue
                dialed[key] = time.time()
                try:
                    reply = connect_out(a, info['port'], mdns.if_index(IFACE), devid)
                    line = reply.split(b'\r\n', 1)[0].decode('latin-1')
                    A.log('connect-out reply from %s: %r' % (key, reply[:400]))
                    state['connect_out'] = line or '(connected, no reply)'
                    break
                except Exception as e:
                    A.log('connect-out %s failed: %r' % (key, e))
                    state.setdefault('connect_out', 'failed: %r' % (e,))
    state['mdns_packets'] = 'total=%d from_phone=%d answered=%d' % (
        packets['total'], packets['from_phone'], packets.get('answered', 0))
    state['carrier_end'] = read_file('/sys/class/net/%s/carrier' % IFACE)
    if lst:
        lst.stop()
    try:
        group = socket.inet_pton(socket.AF_INET6, mdns.MDNS_GROUP)
        node.sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_LEAVE_GROUP, group + struct.pack('@I', node.index))
    except Exception as e:
        A.log('leave mDNS group: %r' % (e,))
    node.close()
    A.log('network side closed: listener, %d connection(s), mDNS socket' % (lst.count if lst else 0))


# ------------------------------------------------------------------ car run
def run(outdir, seconds, ready_file):
    """<seconds>: budget from the moment the gadget tty appears. The card makes it end well before
    the role switch returns to host mode, so nothing holds ncm0 then."""
    A.LOGF = open(os.path.join(outdir, 'x6_carplay.txt'), 'a')
    A.FSYNC = True
    A.log('x6_carplay start, %ds, CarPlay interface number %d' % (seconds, CP_IFACE))
    state = {}

    def finish():
        for k in sorted(state.keys()):
            v = state[k]
            if not isinstance(v, (str, int, float)):
                v = repr(v)
            A.result(k, v)
        A.LOGF.flush()

    chip = cert = None
    try:
        chip = A.Chip()
        cert = chip.certificate()            # read once: the chip fails a quick second read
    except Exception as e:
        A.log('chip: %r' % (e,))
        cert = None
    open(ready_file, 'w').write('ok' if cert else 'nocert')
    if not cert:
        state['chip_certificate'] = 'not read'
        finish()
        return 1
    state['chip_certificate'] = '%d bytes' % len(cert)

    t = time.time() + 30
    while time.time() < t and not glob.glob('/dev/ttyIAP2*'):
        time.sleep(0.05)
    ttys = sorted(glob.glob('/dev/ttyIAP2*'))
    if not ttys:
        state['gadget_tty'] = 'never_appeared'
        finish()
        return 1
    state['gadget_tty'] = ttys[0]
    time.sleep(0.1)
    left = seconds
    net = threading.Thread(target=net_phase, args=(outdir, left, state, None))
    net.daemon = True
    net.start()
    tr = TtyTransport(ttys[0])
    try:
        iap2_session(tr, chip, cert, left, state)
    except Exception as e:
        A.log('iAP2 session error: %r' % (e,))
        state['iap2_error'] = repr(e)
    tr.close()
    net.join(20)
    state['net_closed'] = not net.is_alive()
    finish()
    A.log('x6_carplay end')
    return 0


# ------------------------------------------------------------------ self-test
class _MockChip(object):
    def sign(self, challenge):
        return [0x5A] * 128, 'ok'


class _MockPhone(object):
    """Phone side over a byte stream. Sends one control message at a time and waits for the
    accessory's acknowledgement before the next (as the real phone did in excursion 2)."""

    def __init__(self, reject_first=False):
        self.st = A.Stream()
        self.out = []
        self.seq = 0x90
        self.unacked = None
        self.queue = []
        self.errors = []
        self.reject_first = reject_first
        self.idents = []

    def _push(self, msgid, params=()):
        self.queue.append(A.control_message(msgid, params))
        self._pump()

    def _pump(self):
        if self.unacked is None and self.queue:
            self.seq = (self.seq + 1) & 0xFF
            self.unacked = self.seq
            self.out.append(A.link_packet(ACK, self.seq, self.acc, 10, self.queue.pop(0)))

    def send(self, data):
        self.st.feed(list(data))
        while True:
            item = self.st.next()
            if not item:
                return
            kind, p = item
            if kind == 'detect':
                self.out.append(A.DETECT)
                continue
            if kind != 'link':
                self.errors.append('bad packet %s' % A.hx(p))
                continue
            if p[4] & SYN:
                self.acc = p[5]
                self.out.append(A.link_packet(SYN | ACK, self.seq, p[5], 0,
                                              A.syn_payload(0x7f, 65535, 2000, 30, 30, 0, ((10, 0, 1),))))
                continue
            if self.unacked is not None and p[6] == self.unacked:
                self.unacked = None
            self.acc = p[5]
            if len(p) == 9:
                if not getattr(self, 'started', False):
                    self.started = True
                    self._push(0xAA00)
                self._pump()
                continue
            if p[7] != 10:
                self.errors.append('wrong session %d' % p[7])
            msgid, params = A.parse_control_message(p[9:-1])
            if msgid == 0xAA01:
                self._push(0xAA02, [(0, list(range(20)))])
            elif msgid == 0xAA03:
                self._push(0xAA05)
                self._push(0x1D00)
            elif msgid == 0x1D01:
                plist = dict(parse_params(p[9 + 6:-1]))
                self.idents.append(plist)
                for k in (0, 1, 2, 3, 4, 5, 6, 7, 12, 13, 16):
                    if k not in plist:
                        self.errors.append('identification lacks parameter %d' % k)
                sent = plist.get(6, [])
                ids = [(sent[i] << 8) | sent[i + 1] for i in range(0, len(sent) - 1, 2)]
                rcv = plist.get(7, [])
                rids = [(rcv[i] << 8) | rcv[i + 1] for i in range(0, len(rcv) - 1, 2)]
                if 0x4301 in ids or 0x4300 in rids:
                    self.errors.append('wired session start declared')
                sub = dict(parse_params(plist.get(16, [])))
                if sorted(sub.keys()) != [0, 1, 2, 3, 4] or sub[3] != [1]:
                    self.errors.append('USB host component wrong: %r' % (sub,))
                if self.reject_first and len(self.idents) == 1:
                    self._push(0x1D03, [(30, [])])
                else:
                    self._push(0x1D02)
                    self._push(0x4E0E, [(0, [0, 1])])
            elif msgid == 0x5000:
                self.playing_start = [(k, dict(parse_params(v))) for k, v in parse_params(p[9 + 6:-1])]
                song = [0, 9, 0, 1] + list(bytearray(b'Song\x00'))
                self._push(0x5001, [(0, song), (1, [0, 5, 0, 0, 1])])
            elif msgid == 0x4154:
                self._push(0x4155, [(1, list(bytearray(b'Mom\x00'))), (2, [2]), (3, [1]), (4, list(bytearray(b'u1\x00')))])
                if IDENTIFIED[0] == 'calls':
                    OUTBOX.append((0x415B, _u8(0, 0)))
            elif msgid == 0x415B:
                self.answered = dict(parse_params(p[9 + 6:-1]))
            elif msgid == 0x5200:
                self.route_start = dict(parse_params(p[9 + 6:-1]))
                # a turn 250 m ahead onto 'Main St' (maneuver index 1, type 2 = right turn)
                self._push(0x5202, [(0, [0, 42]), (1, [0, 1]), (3, [2]),
                                    (4, list(bytearray(b'Main St\x00'))), (5, [0, 0, 0, 250])])
                self._push(0x5201, [(0, [0, 42]), (1, [1]), (2, [2]), (10, [0, 0, 0, 250]),
                                    (12, [2]), (13, [0, 1])])
            self._pump()

    def recv(self, timeout):
        if self.out:
            return list(self.out.pop(0))
        time.sleep(min(timeout, 0.01))
        return []

    def close(self):
        pass


# The phone's _carplay-ctrl answer from the excursion 6 v2 car run (2026-11-16, ncm0.pcap):
# its instance name has a UTF-8 apostrophe, which crashed v2's mDNS thread on Python 2.6.
_CTRL_PKT = (
    '0000840000000005000000030f55736572e2809973206950686f6e650d5f636172706c61792d6374726c045f74637005'
    '6c6f63616c000021800100001194001500000000de110c55736572732d6950686f6e65c02fc00c001080010000119400'
    '251469643d39383a36303a63613a34653a62333a32660f737263766572733d3935302e372e31095f7365727669636573'
    '075f646e732d7364045f756470c02f000c0001000011940002c01cc01c000c0001000011940002c00c0f55736572e280'
    '9973206950686f6e650c5f6465766963652d696e666fc02a0010000100001194000d0c6d6f64656c3d443532674150c0'
    '46001c8001000011940010fe8000000000000000123456789abcdec046002f8001000011940008c046000400000008c0'
    '0c002f8001000011940009c00c00050000800040')


def _FakeNode():
    """An mdns.MDNS without a socket: records what it would send."""
    import mdns
    node = mdns.MDNS.__new__(mdns.MDNS)
    node.services = [{'fq': '_airplay._tcp.local', 'inst': 'CarPlay._airplay._tcp.local', 'port': 5000,
                      'txt': [('a', '1')], 'host': 'g80-headunit.local', 'addr': 'fe80::1'}]
    node.index = 0
    node.sent = []

    class _S(object):
        def sendto(self, msg, dst):
            node.sent.append(('unicast', dst))
    node.sock = _S()
    node.send = lambda msg: node.sent.append(('multicast', None))
    return node


def selftest_mdns_replay():
    """The real phone packet through the v3 handler, logging into a byte-mode file as on the car."""
    import binascii
    import mdns
    ok = True
    pkt = bytearray(binascii.unhexlify(_CTRL_PKT.encode('ascii')))
    resp, qs, recs = mdns.parse(bytes(pkt))
    found, hosts, packets = {}, {}, {'total': 0, 'from_phone': 0}
    path = os.path.join(os.environ.get('TMPDIR', '/tmp'), 'x6_replay_%d.txt' % os.getpid())
    old = A.LOGF
    A.LOGF = open(path, 'w')
    try:
        node = _FakeNode()
        handle_mdns(node, ('fe80::12:3456:789a:bcde', resp, qs, recs), 'fe80::1',
                    '_carplay-ctrl._tcp.local', found, hosts, packets)
        q = mdns.build(questions=[('CarPlay._airplay._tcp.local', mdns.T_TXT)])
        r2, qs2, recs2 = mdns.parse(bytes(q))
        handle_mdns(node, ('fe80::12:3456:789a:bcde', r2, qs2, recs2), 'fe80::1',
                    '_carplay-ctrl._tcp.local', found, hosts, packets)
        A.result('carplay_ctrl', '%r port %d' % (list(found.keys())[0], 56849))
    finally:
        A.LOGF.close()
        A.LOGF = old
    inst = list(found.values())
    if len(inst) != 1 or inst[0].get('port') != 56849:
        print('FAIL replay: found %r' % (found,))
        ok = False
    else:
        cands = sorted(hosts.get(inst[0].get('host', ''), set()))
        if cands != ['fe80::12:3456:789a:bcde']:
            print('FAIL replay: addresses %r' % (cands,))
            ok = False
    if sorted([k for k, _ in node.sent]) != ['multicast', 'unicast']:
        print('FAIL replay: TXT question answered as %r' % (node.sent,))
        ok = False
    if 'carplay-ctrl' not in open(path).read():
        print('FAIL replay: log incomplete')
        ok = False
    os.remove(path)
    return ok


def selftest():
    ok = selftest_mdns_replay()
    global ROUTE_GUIDANCE
    for reject, want in ((False, 'ACCEPTED (full)'), (True, 'ACCEPTED (minimal) after REJECTED params=30')):
        phone = _MockPhone(reject_first=reject)
        st = iap2_session(phone, _MockChip(), [(i * 31 + 7) & 0xFF for i in range(908)], 3.0, {})
        good = (st.get('iap2_authentication') == 'SUCCEEDED' and st.get('identification') == want
                and '0x4e0e' in st.get('phone_messages', '') and not phone.errors
                and not hasattr(phone, 'route_start') and 'route_guidance' not in st)
        if not good:
            print('FAIL reject_first=%s: %r errors %r' % (reject, st, phone.errors))
            ok = False
    # route guidance hook: 0x5200 sent after the full identification, 0x5201/0x5202 handed over, end
    got = []
    ROUTE_GUIDANCE = lambda m, pl: got.append((m, pl))
    try:
        phone = _MockPhone()
        st = iap2_session(phone, _MockChip(), [(i * 31 + 7) & 0xFF for i in range(908)], 3.0, {})
    finally:
        ROUTE_GUIDANCE = None
    kinds = [g[0] for g in got]
    rs = getattr(phone, 'route_start', {})
    if (rs.get(0) != [0, 42] or sorted(rs.keys()) != [0, 1, 2] or kinds != [0x5202, 0x5201, 'end']
            or dict(got[0][1]).get(3) != [2] or st.get('route_guidance') != 'updates' or phone.errors):
        print('FAIL route guidance: start %r got %r state %r errors %r' % (rs, got, st, phone.errors))
        ok = False
    # calls: declared first; rejected -> 'full', and never tried again; the updates and the outbox
    global CALL_STATE, CALL_STATE_BODY, CALL_CONTROL, CALL_TRIED
    for reject, want in ((False, 'ACCEPTED (calls)'), (True, 'ACCEPTED (full) after REJECTED params=30')):
        got, no = [], []
        CALL_STATE, CALL_STATE_BODY = (lambda m, pl: got.append((m, pl))), _p(1, []) + _p(2, [])
        CALL_CONTROL, CALL_TRIED = True, no.append
        try:
            phone = _MockPhone(reject_first=reject)
            st = iap2_session(phone, _MockChip(), [(i * 31 + 7) & 0xFF for i in range(908)], 3.0, {})
        finally:
            CALL_STATE = CALL_STATE_BODY = CALL_TRIED = None
            CALL_CONTROL = False
        ids = [phone.idents[i].get(6, []) for i in range(len(phone.idents))]
        said = [0x5B in x for x in ids]
        if (st.get('identification') != want or [g[0] for g in got] != [0x4155] or no != ['sent', 'rejected'][:1 + int(reject)]
                or said != ([True, False] if reject else [True]) or phone.errors
                or getattr(phone, 'answered', None) != (None if reject else {0: [0]})):
            print('FAIL calls reject=%s: %r got %r errors %r %r' % (reject, st, got, phone.errors, said))
            ok = False
    # now playing hook, next to route guidance: 0x5000 asks, 0x5001 is handed over
    global NOW_PLAYING, NOW_PLAYING_BODY
    got, routes = [], []
    ROUTE_GUIDANCE = lambda m, pl: routes.append(m)
    NOW_PLAYING, NOW_PLAYING_BODY = (lambda m, pl: got.append((m, pl))), _p(0, _p(1, [])) + _p(1, _p(0, []))
    try:
        phone = _MockPhone()
        st = iap2_session(phone, _MockChip(), [(i * 31 + 7) & 0xFF for i in range(908)], 3.0, {})
    finally:
        ROUTE_GUIDANCE = NOW_PLAYING = NOW_PLAYING_BODY = None
    if (getattr(phone, 'playing_start', None) != [(0, {1: []}), (1, {0: []})] or [g[0] for g in got] != [0x5001]
            or st.get('now_playing') != 'updates' or routes != [0x5202, 0x5201, 'end'] or phone.errors):
        print('FAIL now playing: start %r got %r state %r errors %r' % (
            getattr(phone, 'playing_start', None), got, st, phone.errors))
        ok = False
    # connect-out and listener over IPv6 loopback
    state = {}
    tmp = os.path.join(os.environ.get('TMPDIR', '/tmp'), 'x6_selftest_%d' % os.getpid())
    if not os.path.isdir(tmp):
        os.makedirs(tmp)
    try:
        lst = Listener(0, tmp, state)
        lst.port = lst.sock.getsockname()[1]
        lst.start()
        srv = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
        srv.bind(('::1', 0))
        srv.listen(1)
        port = srv.getsockname()[1]

        def fake_phone():
            c, _ = srv.accept()
            req = c.recv(4096)
            if b'GET /ctrl-int/1/connect' not in req:
                print('FAIL connect-out request %r' % req)
            c.sendall(b'HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n')
            c.close()
            r = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
            r.connect(('::1', lst.port))
            r.sendall(b'GET /info RTSP/1.0\r\nCSeq: 0\r\n\r\n')
            r.close()
        th = threading.Thread(target=fake_phone)
        th.start()
        reply = connect_out('::1', port, 0, 0x020000000001)
        th.join()
        t = time.time() + 3
        while time.time() < t and 'first_request' not in state:
            time.sleep(0.05)
        lst.stop()
        if not reply.startswith(b'HTTP/1.1 200') or state.get('first_request') != 'GET /info RTSP/1.0':
            print('FAIL network: reply %r state %r' % (reply, state))
            ok = False
    except socket.error as e:
        print('SKIP network part (no IPv6 loopback): %r' % (e,))
    print('SELFTEST %s' % ('PASS' if ok else 'FAIL'))
    return 0 if ok else 1


if __name__ == '__main__':
    if len(sys.argv) >= 5 and sys.argv[1] == 'run':
        sys.exit(run(sys.argv[2], int(sys.argv[3]), sys.argv[4]))
    if len(sys.argv) >= 2 and sys.argv[1] == 'selftest':
        sys.exit(selftest())
    sys.stderr.write(__doc__)
    sys.exit(2)
