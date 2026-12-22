#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Minimal mDNS / DNS-SD over IPv6 for one network interface.

Replaces the `mdnsd` the factory image expects but does not ship. Runs on the
head unit (Python 2.6; also valid Python 3). Link-local IPv6 only, which is
what the CarPlay NCM link uses.

  mdns.py ifinfo <iface>                         wait for the link, print addresses
  mdns.py dump   <iface> [seconds]               print every mDNS record seen
  mdns.py browse <iface> <service> [seconds]     e.g. _carplay-ctrl._tcp
  mdns.py announce <iface> <instance> <service> <port> [key=value ...]
  mdns.py selftest                               encode/decode checks, no network

Library use: MDNS(iface).browse(service) and .register(...) + .serve(seconds).
"""
import cp_clock  # noqa: F401  (first: time.time() never jumps)
import os
import select
import socket
import struct
import sys
import time

MDNS_GROUP = 'ff02::fb'
MDNS_PORT = 5353
T_A, T_PTR, T_TXT, T_AAAA, T_SRV, T_ANY = 1, 12, 16, 28, 33, 255
TYPE_NAMES = {T_A: 'A', T_PTR: 'PTR', T_TXT: 'TXT', T_AAAA: 'AAAA', T_SRV: 'SRV'}
CLASS_IN = 1
FLUSH = 0x8000


def _b(s):
    return s if isinstance(s, bytes) else s.encode('utf-8')


def _s(b):
    return b if isinstance(b, str) else bytes(b).decode('utf-8', 'replace')


# ------------------------------------------------------------------ wire format
def enc_name(name):
    out = bytearray()
    for label in name.rstrip('.').split('.'):
        lb = _b(label)
        out.append(len(lb))
        out.extend(bytearray(lb))
    out.append(0)
    return out


def dec_name(buf, off):
    """Decode a possibly compressed name. Returns (name, offset after it)."""
    labels, end, hops = [], None, 0
    while True:
        n = buf[off]
        if n & 0xC0 == 0xC0:
            if end is None:
                end = off + 2
            off = ((n & 0x3F) << 8) | buf[off + 1]
            hops += 1
            if hops > 20:
                raise ValueError('compression loop')
            continue
        off += 1
        if n == 0:
            break
        labels.append(_s(buf[off:off + n]))
        off += n
    return '.'.join(labels), (end if end is not None else off)


def enc_txt(pairs):
    out = bytearray()
    for k, v in pairs:
        item = _b('%s=%s' % (k, v))[:255]
        out.append(len(item))
        out.extend(bytearray(item))
    if not out:
        out.append(0)
    return out


def dec_txt(rd):
    out, i = [], 0
    while i < len(rd):
        n = rd[i]
        item = _s(rd[i + 1:i + 1 + n])
        if item:
            k, _, v = item.partition('=')
            out.append((k, v))
        i += 1 + n
    return out


def build(questions=(), answers=(), response=False):
    """questions: [(name, qtype)]; answers: [(name, rtype, ttl, rdata bytearray, flush)]"""
    msg = bytearray(struct.pack('>HHHHHH', 0, 0x8400 if response else 0,
                                len(questions), len(answers), 0, 0))
    for name, qtype in questions:
        msg.extend(enc_name(name))
        msg.extend(bytearray(struct.pack('>HH', qtype, CLASS_IN)))
    for name, rtype, ttl, rdata, flush in answers:
        msg.extend(enc_name(name))
        msg.extend(bytearray(struct.pack('>HHIH', rtype, CLASS_IN | (FLUSH if flush else 0),
                                         ttl, len(rdata))))
        msg.extend(rdata)
    return msg


def parse(data):
    """Returns (is_response, questions [(name, qtype)], records [dict])."""
    buf = bytearray(data)
    _id, flags, qd, an, ns, ar = struct.unpack('>HHHHHH', bytes(buf[:12]))
    off = 12
    questions, records = [], []
    for _ in range(qd):
        name, off = dec_name(buf, off)
        qtype, _qc = struct.unpack('>HH', bytes(buf[off:off + 4]))
        off += 4
        questions.append((name, qtype))
    for _ in range(an + ns + ar):
        name, off = dec_name(buf, off)
        rtype, rclass, ttl, rdlen = struct.unpack('>HHIH', bytes(buf[off:off + 10]))
        off += 10
        rd = buf[off:off + rdlen]
        rec = {'name': name, 'type': rtype, 'ttl': ttl}
        if rtype == T_PTR:
            rec['target'] = dec_name(buf, off)[0]
        elif rtype == T_SRV:
            pri, wt, port = struct.unpack('>HHH', bytes(rd[:6]))
            rec.update({'port': port, 'target': dec_name(buf, off + 6)[0]})
        elif rtype == T_TXT:
            rec['txt'] = dec_txt(rd)
        elif rtype == T_AAAA and rdlen == 16:
            rec['addr'] = socket.inet_ntop(socket.AF_INET6, bytes(rd))
        elif rtype == T_A and rdlen == 4:
            rec['addr'] = socket.inet_ntoa(bytes(rd))
        else:
            rec['raw'] = ' '.join(['%02x' % x for x in rd])
        records.append(rec)
        off += rdlen
    return bool(flags & 0x8000), questions, records


# ------------------------------------------------------------------ interface
def if_index(iface):
    f = open('/sys/class/net/%s/ifindex' % iface)
    try:
        return int(f.read().strip())
    finally:
        f.close()


def if_addrs6(iface):
    """IPv6 addresses of an interface from /proc/net/if_inet6:
    [(address, scope, flags)] with scope 0x20 = link-local, flag 0x40 = tentative."""
    out = []
    try:
        f = open('/proc/net/if_inet6')
    except IOError:
        return out
    for line in f:
        p = line.split()
        if len(p) >= 6 and p[5] == iface:
            raw = bytearray([int(p[0][i:i + 2], 16) for i in range(0, 32, 2)])
            out.append((socket.inet_ntop(socket.AF_INET6, bytes(raw)), int(p[3], 16), int(p[4], 16)))
    f.close()
    return out


def link_local(iface):
    for addr, scope, flags in if_addrs6(iface):
        if scope == 0x20 and not flags & 0x40:
            return addr
    return None


def wait_link(iface, seconds=15):
    """Wait until the interface exists, is up, and has a usable link-local
    address. Returns the address or None."""
    end = time.time() + seconds
    tried_up = False
    while time.time() < end:
        if os.path.exists('/sys/class/net/%s' % iface):
            addr = link_local(iface)
            if addr:
                return addr
            if not tried_up:
                tried_up = True      # udev normally does this; harmless to repeat
                os.system('/sbin/ifconfig %s up >/dev/null 2>&1' % iface)
        time.sleep(0.25)
    return None


# ------------------------------------------------------------------ mDNS node
class MDNS(object):
    def __init__(self, iface, loop=False):
        self.iface = iface
        self.index = if_index(iface)
        self.services = []           # registered local services
        s = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if hasattr(socket, 'SO_REUSEPORT'):
            try:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            except socket.error:
                pass
        s.bind(('::', MDNS_PORT))
        group = socket.inet_pton(socket.AF_INET6, MDNS_GROUP)
        s.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_JOIN_GROUP,
                     group + struct.pack('@I', self.index))
        s.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_MULTICAST_IF, struct.pack('@I', self.index))
        s.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_MULTICAST_HOPS, 255)
        s.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_MULTICAST_LOOP, 1 if loop else 0)
        self.sock = s

    def close(self):
        self.sock.close()

    def send(self, msg):
        self.sock.sendto(bytes(msg), (MDNS_GROUP, MDNS_PORT, 0, self.index))

    def query(self, name, qtype=T_PTR):
        self.send(build(questions=[(name, qtype)]))

    def recv(self, timeout):
        """One packet: (source address, is_response, questions, records) or None."""
        r, _, _ = select.select([self.sock], [], [], timeout)
        if not r:
            return None
        data, src = self.sock.recvfrom(9000)
        try:
            resp, qs, recs = parse(data)
        except Exception:
            return None
        return src[0].split('%')[0], resp, qs, recs

    # ---- browsing ------------------------------------------------------------
    def browse(self, service, seconds=5.0):
        """Find instances of e.g. '_carplay-ctrl._tcp'. Returns
        {instance name: {'host', 'port', 'txt', 'addrs', 'src'}}."""
        fq = service.rstrip('.') + '.local'
        found, hosts = {}, {}
        end = time.time() + seconds
        next_q = 0
        while time.time() < end:
            if time.time() >= next_q:
                self.query(fq, T_PTR)
                next_q = time.time() + 1.0
            pkt = self.recv(0.25)
            if not pkt:
                continue
            src, resp, _qs, recs = pkt
            if resp:
                self._collect(fq, src, recs, found, hosts)
        for inst in found.values():
            inst['addrs'] = sorted(hosts.get(inst.get('host', ''), set()))
        return found

    @staticmethod
    def _collect(fq, src, recs, found, hosts):
        for r in recs:
            if r['type'] == T_PTR and r['name'].lower() == fq.lower():
                found.setdefault(r['target'], {'src': src})
            elif r['type'] == T_AAAA or r['type'] == T_A:
                hosts.setdefault(r['name'], set()).add(r['addr'])
        for r in recs:
            if r['name'] in found:
                if r['type'] == T_SRV:
                    found[r['name']].update({'host': r['target'], 'port': r['port']})
                elif r['type'] == T_TXT:
                    found[r['name']]['txt'] = dict(r['txt'])

    # ---- responding ----------------------------------------------------------
    def register(self, instance, service, port, txt=(), hostname='g80-headunit'):
        """Advertise a service on this interface. txt: list of (key, value)."""
        addr = link_local(self.iface)
        if addr is None:
            raise RuntimeError('%s has no link-local address' % self.iface)
        fq = service.rstrip('.') + '.local'
        self.services.append({'fq': fq, 'inst': '%s.%s' % (instance, fq), 'port': port,
                              'txt': list(txt), 'host': hostname + '.local', 'addr': addr})

    def _answers(self, svc):
        srv = bytearray(struct.pack('>HHH', 0, 0, svc['port'])) + enc_name(svc['host'])
        return [
            (svc['fq'], T_PTR, 4500, enc_name(svc['inst']), False),
            ('_services._dns-sd._udp.local', T_PTR, 4500, enc_name(svc['fq']), False),
            (svc['inst'], T_SRV, 120, srv, True),
            (svc['inst'], T_TXT, 4500, enc_txt(svc['txt']), True),
            (svc['host'], T_AAAA, 120,
             bytearray(socket.inet_pton(socket.AF_INET6, svc['addr'])), True),
        ]

    def announce(self):
        for svc in self.services:
            self.send(build(answers=self._answers(svc), response=True))

    def _wanted(self, qname, qtype, svc):
        q = qname.lower()
        names = {svc['fq'].lower(): T_PTR, svc['inst'].lower(): None,
                 svc['host'].lower(): T_AAAA, '_services._dns-sd._udp.local': T_PTR}
        if q not in names:
            return False
        return qtype == T_ANY or names[q] is None or names[q] == qtype

    def serve(self, seconds, on_packet=None):
        """Announce, then answer queries for the registered services."""
        end = time.time() + seconds
        self.announce()
        next_announce = time.time() + 1.0
        announces = 1
        while time.time() < end:
            if announces < 3 and time.time() >= next_announce:
                self.announce()
                announces += 1
                next_announce = time.time() + 2.0
            pkt = self.recv(0.25)
            if not pkt:
                continue
            if on_packet:
                on_packet(pkt)
            _src, resp, qs, _recs = pkt
            if resp:
                continue
            for svc in self.services:
                if any([self._wanted(n, t, svc) for n, t in qs]):
                    self.send(build(answers=self._answers(svc), response=True))


# ------------------------------------------------------------------ CLI
def fmt_record(r):
    t = TYPE_NAMES.get(r['type'], str(r['type']))
    rest = ' '.join(['%s=%r' % (k, v) for k, v in sorted(r.items()) if k not in ('name', 'type')])
    return '%-5s %s  %s' % (t, r['name'], rest)


def selftest():
    svc = {'fq': '_test._tcp.local', 'inst': 'Unit One._test._tcp.local', 'port': 7000,
           'txt': [('a', '1'), ('model', 'G80')], 'host': 'g80.local', 'addr': 'fe80::1'}
    node = MDNS.__new__(MDNS)
    msg = build(questions=[('_test._tcp.local', T_PTR)], answers=node._answers(svc), response=True)
    resp, qs, recs = parse(msg)
    assert resp and qs == [('_test._tcp.local', T_PTR)], qs
    by = dict([((r['type'], r['name']), r) for r in recs])
    assert by[(T_PTR, '_test._tcp.local')]['target'] == 'Unit One._test._tcp.local'
    assert by[(T_SRV, 'Unit One._test._tcp.local')]['port'] == 7000
    assert by[(T_SRV, 'Unit One._test._tcp.local')]['target'] == 'g80.local'
    assert dict(by[(T_TXT, 'Unit One._test._tcp.local')]['txt']) == {'a': '1', 'model': 'G80'}
    assert by[(T_AAAA, 'g80.local')]['addr'] == 'fe80::1'
    # compressed name: "x.local" then a pointer back to "local"
    raw = bytearray(struct.pack('>HHHHHH', 0, 0x8400, 0, 1, 0, 0))
    raw.extend(enc_name('x.local'))
    raw.extend(bytearray(struct.pack('>HHIH', T_PTR, CLASS_IN, 10, 4)))
    raw.extend(bytearray([1, ord('y'), 0xC0, 14]))
    _, _, recs = parse(raw)
    assert recs[0]['target'] == 'y.local', recs
    found, hosts = {}, {}
    MDNS._collect('_test._tcp.local', 'fe80::2', parse(msg)[2], found, hosts)
    assert found['Unit One._test._tcp.local']['port'] == 7000
    assert hosts['g80.local'] == set(['fe80::1'])
    sys.stdout.write('mdns selftest ok\n')
    return 0


def main(argv):
    if len(argv) < 2 or argv[1] in ('-h', '--help'):
        sys.stdout.write(__doc__)
        return 2
    cmd = argv[1]
    if cmd == 'selftest':
        return selftest()
    if len(argv) < 3:
        sys.stdout.write(__doc__)
        return 2
    iface = argv[2]
    if cmd == 'ifinfo':
        addr = wait_link(iface, 15)
        sys.stdout.write('%s link-local: %s\n' % (iface, addr))
        for a in if_addrs6(iface):
            sys.stdout.write('  %s scope=0x%02x flags=0x%02x\n' % a)
        return 0 if addr else 1
    node = MDNS(iface, loop=bool(os.environ.get('MDNS_LOOP')))
    if cmd == 'dump':
        end = time.time() + float(argv[3] if len(argv) > 3 else 10)
        node.query('_services._dns-sd._udp.local', T_PTR)
        while time.time() < end:
            pkt = node.recv(0.5)
            if pkt:
                src, resp, qs, recs = pkt
                sys.stdout.write('%s %s\n' % ('RESP ' if resp else 'QUERY', src))
                for n, t in qs:
                    sys.stdout.write('   ? %s %s\n' % (TYPE_NAMES.get(t, t), n))
                for r in recs:
                    sys.stdout.write('   ' + fmt_record(r) + '\n')
                sys.stdout.flush()
        return 0
    if cmd == 'browse':
        found = node.browse(argv[3], float(argv[4] if len(argv) > 4 else 5))
        for name, inst in sorted(found.items()):
            sys.stdout.write('%s\n   %r\n' % (name, inst))
        return 0 if found else 1
    if cmd == 'announce':
        txt = [tuple(a.split('=', 1)) for a in argv[6:]]
        node.register(argv[3], argv[4], int(argv[5]), txt)
        sys.stdout.write('announcing %r on %s; Ctrl-C to stop\n' % (node.services[0]['inst'], iface))
        try:
            node.serve(float(os.environ.get('MDNS_SECONDS', 3600)))
        except KeyboardInterrupt:
            pass
        return 0
    sys.stdout.write(__doc__)
    return 2


if __name__ == '__main__':
    sys.exit(main(sys.argv))
