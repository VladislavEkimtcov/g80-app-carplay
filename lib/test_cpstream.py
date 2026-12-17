#!/usr/bin/env python3
"""Host tests for cpstream.c, the native screen-stream data plane (docs/13 section 20.5).

    python3 tools/excursion15/test_cpstream.py [v2-report-dir]

1. file mode on real iPhone captures (excursion 8 v2, and the excursion 15 car run when its results
   are on this Mac): Annex-B output byte-identical to the Python reference (dcard + libcpchacha)
2. live mode over a socket into a FIFO with a fast reader: every frame written in order, no drops
3. live mode with a stalled decoder: the queue never passes its cap, the stall is reported (KF),
   after the stall the stream restarts at SPS/PPS + IDR, and the reader never waits on the decoder
4. SIGTERM ends it promptly with state=ended in the stats file
5. the i686 cross build (the car's objects) compiles with -Werror
"""
import binascii
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time

here = os.path.dirname(os.path.abspath(__file__))
repo = os.path.dirname(os.path.dirname(here))
for p in ('excursion8', 'decodecard', 'excursion14'):
    sys.path.insert(0, os.path.join(repo, 'tools', p))
import dcard  # noqa: E402

DEFAULT_REPORT = os.path.join(repo, 'excursion8', 'x8_20261117_122818')
CAR_REPORT = os.path.expanduser('~/Downloads/NaU/x15_results_20261126/x15_20261126_230252')
LABEL = 'stream110_C1_10'
FAILS = []


def check(cond, what):
    print('%s %s' % ('ok  ' if cond else 'FAIL', what))
    if not cond:
        FAILS.append(what)


def build(tmp):
    exe = os.path.join(tmp, 'cpstream')
    subprocess.check_call(['cc', '-O2', '-Wall', '-Wextra', '-Werror', '-o', exe, os.path.join(here, 'cpstream.c'),
                           os.path.join(repo, 'tools', 'decodecard', 'cpchacha.c'), '-lpthread'])
    lib = os.path.join(tmp, 'libcpchacha.so')
    subprocess.check_call(['cc', '-O2', '-shared', '-fPIC', '-o', lib,
                           os.path.join(repo, 'tools', 'decodecard', 'cpchacha.c')])
    return exe, lib


def report_key(rep):
    for line in open(os.path.join(rep, 'keys.txt')):
        p = line.split()
        if p and p[0] == LABEL:
            return p[p.index('output_key') + 1]
    return None


def nal_units(annexb):
    """[(type, start)] of every NAL in an Annex-B stream (4-byte start codes)."""
    out, i = [], annexb.find(b'\x00\x00\x00\x01')
    while i >= 0 and i + 4 < len(annexb):
        out.append((annexb[i + 4] & 0x1f, i))
        i = annexb.find(b'\x00\x00\x00\x01', i + 4)
    return out


def file_mode(exe, lib, rep, name):
    cap = os.path.join(rep, 'streams', 'screen_%s.bin' % LABEL)
    key = report_key(rep)
    if not os.path.exists(cap) or not key:
        print('skip %s: no capture' % name)
        return None
    out = os.path.join(TMP, name + '.h264')
    r = subprocess.run([exe, '--file', cap, '--key', key, '--out', out], capture_output=True, text=True)
    check(r.returncode == 0, '%s: file mode exits 0 (%s)' % (name, r.stdout.strip().replace('\n', ' | ')))
    ref, st = dcard.decrypt_to_annexb(open(cap, 'rb').read(), binascii.unhexlify(key), dcard.Native(lib).decrypt)
    got = open(out, 'rb').read()
    check(st['bad'] == 0 and st['frames'] > 100, '%s: reference decrypts %d frames, %d bad' % (name, st['frames'], st['bad']))
    check(got == ref, '%s: native Annex-B == Python reference (%d bytes)' % (name, len(got)))
    return cap, key, ref


class FifoReader(threading.Thread):
    """The decoder stand-in. stall_s: sleep that long after the first read (a stuck decoder)."""

    def __init__(self, path, stall_s=0.0, stall_after_s=0.0):
        threading.Thread.__init__(self)
        self.daemon = True
        self.path, self.stall_s, self.data, self.quit = path, stall_s, bytearray(), False
        self.stall_after_s = stall_after_s

    def run(self):
        fd = os.open(self.path, os.O_RDONLY)
        first = True
        t0 = None
        while not self.quit:
            d = os.read(fd, 65536)
            if not d:
                break
            t0 = t0 or time.time()
            self.data += d
            if first and self.stall_s and time.time() - t0 >= self.stall_after_s:
                first = False
                time.sleep(self.stall_s)
        os.close(fd)


def stats(path):
    d = {}
    try:
        for line in open(path):
            k, _, v = line.strip().partition('=')
            d[k] = v
    except IOError:
        pass
    return d


def avcc_types(pt):
    """NAL unit types of one AVCC frame (4-byte lengths)."""
    out, i = [], 0
    pt = bytearray(pt)
    while i + 5 <= len(pt):
        ln = int.from_bytes(bytes(pt[i:i + 4]), 'big')
        out.append(pt[i + 4] & 0x1f)
        i += 4 + ln
    return out


def make_stream(cap, keyhex, lib, idr_at):
    """The capture re-encrypted with one more copy of its first IDR picture after op-0 frame idr_at:
    a phone that answers a key-frame request at that moment."""
    import struct
    key = binascii.unhexlify(keyhex)
    nat = dcard.Native(lib)
    plain, ctr, idr = [], 0, None
    for hdr, op, body in dcard.frames(open(cap, 'rb').read()):
        if op == 0 and len(body) >= 16:
            pt = nat.decrypt(key, dcard.nonce_counter(ctr), body, hdr)
            ctr += 1
            if idr is None and 5 in avcc_types(pt):
                idr = (hdr, pt)
            plain.append((hdr, 0, pt))
        else:
            plain.append((hdr, op, body))
    assert idr is not None, 'no IDR in the capture'
    out, ctr, n0 = bytearray(), 0, 0
    for hdr, op, body in plain:
        if op == 0:
            out += hdr + nat.encrypt(key, dcard.nonce_counter(ctr), body, hdr)
            ctr += 1
            n0 += 1
            if n0 == idr_at:
                h, pt = idr
                h = struct.pack('<I', len(pt) + 16) + h[4:]
                out += h + nat.encrypt(key, dcard.nonce_counter(ctr), pt, h)
                ctr += 1
        else:
            out += hdr + body
    path = os.path.join(TMP, 'idr_at_%d.bin' % idr_at)
    open(path, 'wb').write(bytes(out))
    return path


def live(exe, cap, key, stall_s, max_queue, pace_s=0.0, probe=1, stall_after_s=0.0, kick_s=0.0):
    fifo = os.path.join(TMP, 'video.fifo')
    if os.path.exists(fifo):
        os.unlink(fifo)
    os.mkfifo(fifo)
    st_path = os.path.join(TMP, 'stats_%s.txt' % stall_s)
    a, b = socket.socketpair()
    p = subprocess.Popen([exe, '--fd', str(b.fileno()), '--key', key, '--fifo', fifo, '--stats', st_path,
                          '--max-queue', str(max_queue), '--kf-probe', str(probe)], pass_fds=(b.fileno(),),
                         stdout=subprocess.PIPE, text=True)
    b.close()
    rd = FifoReader(fifo, stall_s, stall_after_s)
    rd.start()
    data = open(cap, 'rb').read()
    t = time.time()
    if kick_s:                                          # the viewer starting a new decoder (SIGUSR1)
        kt = threading.Timer(kick_s, lambda: p.send_signal(signal.SIGUSR1))
        kt.daemon = True
        kt.start()
    if pace_s:
        for k, (hdr, _op, body) in enumerate(dcard.frames(data)):
            a.sendall(hdr + body)
            delay = t + (k + 1) * pace_s - time.time()     # absolute schedule: sleep overshoot does not add up
            if delay > 0:
                time.sleep(delay)
    else:
        a.sendall(data)
    send_s = time.time() - t
    a.shutdown(socket.SHUT_WR)
    out, _ = p.communicate(timeout=30)
    a.close()
    rd.join(10)
    return p.returncode, out, stats(st_path), bytes(rd.data), send_s


def main():
    global TMP
    TMP = tempfile.mkdtemp(prefix='cpstream')
    try:
        exe, lib = build(TMP)
        rep = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_REPORT
        base = file_mode(exe, lib, rep, 'v2')
        if os.path.isdir(CAR_REPORT):
            file_mode(exe, lib, CAR_REPORT, 'car_x15')
        else:
            print('skip car_x15: not on this Mac')
        if base is None:
            check(False, 'v2 capture present')
            return
        cap, key, ref = base

        # 1b. --aud 1 (docs/47 section 7): an access unit delimiter after every picture, nothing else changed
        aud = b'\x00\x00\x00\x01\x09\xf0'
        out_aud = os.path.join(TMP, 'v2_aud.h264')
        r = subprocess.run([exe, '--file', cap, '--key', key, '--out', out_aud, '--aud', '1'], capture_output=True, text=True)
        got_aud = open(out_aud, 'rb').read()
        types = [t for t, _ in nal_units(got_aud)]
        pics = len([t for t in types if t in (1, 5)])
        after_pic = all(types[k - 1] in (1, 5) for k, t in enumerate(types) if t == 9)
        check(r.returncode == 0 and got_aud.replace(aud, b'') == ref, '--aud: without the delimiters == reference')
        check(types.count(9) == pics > 100 and after_pic, '--aud: one delimiter after each of %d pictures' % pics)
        check('IDR at frame' in r.stdout, '--aud: the key frame is logged (%s)' % r.stdout.strip().replace('\n', ' | '))

        # 2. fast decoder: everything arrives, in order
        rc, out, st, got, _ = live(exe, cap, key, 0.0, 300)
        check(rc == 0 and 'VIDEO' in out and 'EOF' in out, 'live: VIDEO and EOF lines, rc %d' % rc)
        check(got == ref, 'live fast decoder: FIFO bytes == reference (%d bytes)' % len(got))
        check(st.get('state') == 'ended' and st.get('dropped') == '0', 'live: stats ended, dropped 0 (%r)' % st.get('dropped'))

        # 3. stalled decoder: phone at 60 frames/s, decoder stuck for 1.5 s after its first read
        rc, out, st, got, send_s = live(exe, cap, key, 1.5, 4, pace_s=1 / 60.0, probe=0)
        kf = [l for l in out.splitlines() if l.startswith('KF')]
        check(int(st.get('max_queue', 99)) <= 6, 'stall: queue capped (max_queue %s, cap 4 + config)' % st.get('max_queue'))
        check(len(kf) >= 1 and int(st.get('dropped', 0)) > 0, 'stall: %d KF requests, %s dropped' % (len(kf), st.get('dropped')))
        frames = len([1 for _h, op, _b in dcard.frames(open(cap, 'rb').read()) if op == 0])
        check(send_s < frames / 60.0 + 1.0, 'stall: the phone side never waited on the decoder (%.2f s for %d frames)' % (send_s, frames))
        # after a resync the decoder must see SPS/PPS and then an IDR before any P slice
        types = [t for t, _ in nal_units(got)]
        ok = True
        sps_at = [k for k, t in enumerate(types) if t == 7]
        for k in sps_at[1:]:                               # every SPS after the first one starts a resync
            nxt = [t for t in types[k:] if t in (1, 5)]
            if nxt and nxt[0] != 5:
                ok = False
        # (this capture has one IDR: after the resync nothing more may reach the decoder, not even SPS/PPS)
        check(ok and types.count(5) == 1 and types[-1] != 7,
              'stall: no P slice and no lone SPS/PPS after the restart without an IDR (%d SPS)' % len(sps_at))

        # 3b. key-frame probe ignored (the phone never answers): the tight cap is never armed, nothing dropped
        rc, out, st, got, _ = live(exe, cap, key, 1.5, 4, pace_s=1 / 60.0, stall_after_s=1.2)
        check(st.get('kf_probe') == 'ignored' and st.get('dropped') == '0' and got == ref,
              'probe ignored: cap stays 300, nothing dropped, FIFO == reference (probe %s, dropped %s, max_queue %s)' % (
                  st.get('kf_probe'), st.get('dropped'), st.get('max_queue')))
        check('PROBE ignored' in out and 'KF probe' in out, 'probe ignored: KF probe and PROBE lines')
        # 3c. the phone answers the probe with an IDR 5 frames later: cap armed, a later stall drops to IDR
        cap2 = make_stream(cap, key, lib, 50)
        rc, out, st, got, _ = live(exe, cap2, key, 1.5, 4, pace_s=1 / 60.0, stall_after_s=1.2)
        check(st.get('kf_probe') == 'answered' and 0 <= float(st.get('kf_probe_ms', -1)) < 2500,
              'probe answered (%s ms)' % st.get('kf_probe_ms'))
        check(int(st.get('dropped', 0)) > 0 and int(st.get('max_queue', 99)) <= 6,
              'probe answered: the later stall is capped (dropped %s, max_queue %s)' % (st.get('dropped'), st.get('max_queue')))
        types = [t for t, _ in nal_units(got)]
        sps_at = [k for k, t in enumerate(types) if t == 7]
        ok = all(([t for t in types[k:] if t in (1, 5)] or [5])[0] == 5 for k in sps_at)
        check(ok, 'stall then IDR: after every SPS the next picture is an IDR (%d SPS)' % len(sps_at))

        # 3d. write_busy (2026-11-29 road trip freezes): a decoder that stops reading shows up as the
        # writer stuck in one write(); the viewer restarts the decoder on it. Back to 0 once it reads.
        seen = []
        poll_quit = []

        def poll_busy(path):
            while not poll_quit:
                v = stats(path).get('write_busy')
                if v not in (None, ''):
                    seen.append(float(v))
                time.sleep(0.1)
        pt = threading.Thread(target=poll_busy, args=(os.path.join(TMP, 'stats_3.0.txt'),))
        pt.daemon = True
        pt.start()
        rc, out, st, got, _ = live(exe, cap2, key, 3.0, 4, pace_s=1 / 60.0, stall_after_s=0.3)
        poll_quit.append(1)
        pt.join(2)
        check(seen and max(seen) >= 1.5, 'write_busy: a decoder that stops reading shows (max %.2f s)' % max(seen or [0]))
        check(st.get('write_busy') == '0.00', 'write_busy: 0 again once the decoder reads (%r)' % st.get('write_busy'))

        # 3e. the viewer starts a new decoder on the same FIFO (SIGUSR1, docs/47 section 8): the queue goes,
        # P-frames are dropped until the next IDR, and that IDR goes out behind SPS/PPS
        rc, out, st, got, _ = live(exe, cap2, key, 0.0, 4, pace_s=1 / 60.0, probe=0, kick_s=0.35)
        types = [t for t, _ in nal_units(got)]
        sps_at = [k for k, t in enumerate(types) if t == 7]
        after = [t for t in types[sps_at[1]:] if t in (1, 5, 7, 8)][:4] if len(sps_at) >= 2 else []
        check('KF viewer restarts the decoder' in out, 'kick: logged as a KF line')
        check(rc == 0 and after[:3] == [7, 8, 5] and int(st.get('dropped', 0)) > 0,
              'kick: SPS, PPS, IDR next, P-frames before it dropped (%r, dropped %s)' % (after, st.get('dropped')))
        n_before = len([t for t in types[:sps_at[1]] if t in (1, 5)]) if len(sps_at) >= 2 else -1
        check(0 < n_before < 50, 'kick: the pictures before the kick went out (%d)' % n_before)

        # 4. SIGTERM with the phone still connected
        fifo = os.path.join(TMP, 'video.fifo')
        a, b = socket.socketpair()
        st_path = os.path.join(TMP, 'stats_term.txt')
        p = subprocess.Popen([exe, '--fd', str(b.fileno()), '--key', key, '--fifo', fifo, '--stats', st_path],
                             pass_fds=(b.fileno(),), stdout=subprocess.PIPE, text=True)
        b.close()
        time.sleep(0.3)
        t = time.time()
        p.send_signal(signal.SIGTERM)
        p.communicate(timeout=5)
        check(time.time() - t < 2.0 and stats(st_path).get('state') == 'ended',
              'SIGTERM: ends in %.2f s, stats state=ended' % (time.time() - t))
        a.close()

        # 5. the car's objects
        fw = os.path.expanduser('~/Downloads/NaU/2017_G80_9_2_in_touch_USA_unpacked/rootfs')
        if shutil.which('clang') and os.path.isdir(fw):
            r = subprocess.run(['clang', '--target=i686-linux-gnu', '--sysroot=' + fw, '-march=i686', '-O2', '-fPIC',
                                '-fno-stack-protector', '-Wall', '-Wextra', '-Werror', '-Wa,-mrelax-relocations=no',
                                '-c', '-o', os.path.join(TMP, 'cpstream.o'), os.path.join(here, 'cpstream.c')],
                               capture_output=True, text=True)
            check(r.returncode == 0, 'i686 object builds against the firmware sysroot %s' % r.stderr.strip()[:300])
            # the head unit links with "gcc cpstream.o cpchacha.o -lpthread": every undefined symbol must be
            # in the firmware's libc.so.6 / libpthread.so.0 (glibc 2.15: clock_gettime is in librt, not libc)
            nm = shutil.which('llvm-nm') or 'nm'
            und = set(l.split()[-1] for l in subprocess.check_output([nm, os.path.join(TMP, 'cpstream.o')], text=True)
                      .splitlines() if l.split()[:1] == ['U'] or ' U ' in l)
            have = set(['_GLOBAL_OFFSET_TABLE_', 'cp_aead_decrypt'])
            for lib in ('lib/libc.so.6', 'lib/libpthread.so.0'):
                out = subprocess.check_output([nm, '-D', '--defined-only', os.path.join(fw, lib)], text=True)
                have.update(l.split()[-1].split('@')[0] for l in out.splitlines() if l.strip())
            missing = sorted(und - have)
            check(not missing, 'every symbol cpstream.o needs is in the firmware libc/libpthread %r' % missing)
        else:
            print('skip i686 build: no clang or firmware sysroot')
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
    print('test_cpstream %s' % ('PASS' if not FAILS else 'FAIL (%d)' % len(FAILS)))
    sys.exit(1 if FAILS else 0)


if __name__ == '__main__':
    main()
