# -*- coding: utf-8 -*-
"""What a whole drive piles up (no phone, no capture needed): the receiver as cp_engine starts it, and the
iPhone's own stream of type 101 per spoken direction.

1. the RAM report must not grow with the sound, and no thread, socket or note may stay behind per stream
2. cpstream ends when its receiver is killed, so the next receiver can bind the same ports
3. a Python 2.6 child gets only the descriptor it is meant to get (keep_only)
"""
import os
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time

here = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, here)
FAILS = []


def check(ok, what, info=''):
    print('%s %s %s' % ('ok  ' if ok else 'FAIL', what, info))
    if not ok:
        FAILS.append(what)


def wait(fn, secs):
    end = time.time() + secs
    while time.time() < end and not fn():
        time.sleep(0.05)
    return fn()


def directions(tmp, n):
    out, t = os.path.join(tmp, 'out'), os.path.join(tmp, 't')
    os.makedirs(out)
    os.makedirs(t)
    for k, v in {'TMP': t, 'LOG_UNTIL': 1, 'NATIVE_SAVE_KB': 0, 'GUIDE': 0, 'PREFLIGHT': 0, 'STRIP_H': 0, 'NET_ROOT': tmp,
                 'LINK_IFACE': '-', 'PERSIST': 1}.items():
        os.environ['X15_' + k] = str(v)
    import x15_live as L
    X, C = L.X8, L.X8.C
    X.A.LOGF = open(os.path.join(out, 'x8_receiver.txt'), 'a')
    rx = L.Live15(out, X.Store(os.path.join(tmp, 'state')), X._MockChip(), [7] * 908, 0, touch_port=0, keys_port=0)
    rx.start()
    ph = X._Phone(rx.port)

    def ask(method, plist):
        st, b = ph.req(method, 'rtsp://x/1', X.BP.dumps(plist), 'application/x-apple-binary-plist')
        return X.BP.loads(b) if st == 200 and b else {}

    def disk():
        return sum([os.path.getsize(os.path.join(d, f)) for d, _s, fs in os.walk(tmp) for f in fs])
    ask('SETUP', {'keepAliveLowPower': True})
    u = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
    pcm = b'\1\2' * 600
    time.sleep(0.5)
    before = disk(), threading.active_count(), len(rx.socks), len(rx.state)
    for i in range(1, n + 1):
        port = ask('SETUP', {'streams': [{'type': 101, 'streamConnectionID': i, 'audioFormat': 0x8000}]})['streams'][0]['dataPort']
        key = X.stream_keys(rx.shared or bytearray(32), i)[0]
        for k in range(12):
            h, nn = bytearray(struct.pack('>BBHII', 0x80, 0x60, k, k * 960, 1)), struct.pack('<Q', k)
            ct = bytes(bytearray(C.aead_encrypt(bytearray(key), bytearray(4) + bytearray(nn), pcm, h[4:12]))) if i < 3 else pcm
            u.sendto(bytes(h) + ct + nn, ('::1', port))
        ask('TEARDOWN', {'streams': [{'type': 101, 'streamConnectionID': i}]})
    check(wait(lambda: threading.active_count() <= before[1] and len(rx.socks) <= before[2], 5),
          '%d directions leave no thread and no socket' % n,
          'threads %d -> %d, sockets %d -> %d' % (before[1], threading.active_count(), before[2], len(rx.socks)))
    check(disk() - before[0] < 4096, 'and no sound in the RAM report', '%+d bytes of %d' % (disk() - before[0], n * 12 * 1200))
    a = ask('SETUP', {'streams': [{'type': 101, 'streamConnectionID': 900}]})
    b = ask('SETUP', {'streams': [{'type': 100, 'streamConnectionID': 901}]})
    ask('TEARDOWN', {'streams': [{'type': 101, 'streamConnectionID': 900}]})
    time.sleep(0.8)
    left = [m[1] for m in rx.open_streams if m[0] in (100, 101)]
    check(a.get('streams') and b.get('streams') and left == [901], 'only the stream that was closed ends', repr(left))
    ask('TEARDOWN', {'streams': [{'type': 100}]})
    check(not [m for m in rx.open_streams if m[0] in (100, 101)], 'a teardown without an id ends all of its type')
    rx.begin_exit('test')
    wait(lambda: rx.x15_stopped, 5)
    X.A.LOGF.close()


ORPHAN = r'''
import os, socket, subprocess, sys, time
sys.path.insert(0, %(here)r)
import x15_live as L
u = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
u.bind(('127.0.0.1', 0))
if hasattr(os, 'set_inheritable'): os.set_inheritable(u.fileno(), True)
fd = int(sys.argv[1])
p = subprocess.Popen([%(exe)r, '--fd', str(fd), '--key', '00' * 32, '--fifo', %(tmp)r + '/f', '--stats', %(tmp)r + '/s'],
                     close_fds=False, preexec_fn=(lambda: L.keep_only(fd)) if sys.argv[2] == '1' else None)
print('%%d %%d' %% (p.pid, u.getsockname()[1]))
sys.stdout.flush()
time.sleep(60)
'''


def orphan(tmp, exe, keep):
    """A receiver killed while cpstream waits for a phone that is gone. Returns (cpstream ended, port free)."""
    a, b = socket.socketpair()
    if hasattr(os, 'set_inheritable'):     # Python 2.6 children inherit everything
        os.set_inheritable(b.fileno(), True)
    p = subprocess.Popen([sys.executable, '-c', ORPHAN % {'here': here, 'exe': exe, 'tmp': tmp}, str(b.fileno()),
                          '1' if keep else '0'], stdout=subprocess.PIPE, close_fds=False)
    pid, port = [int(x) for x in p.stdout.readline().split()]
    time.sleep(0.3)

    def alive():
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False

    def free():
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.bind(('127.0.0.1', port))
            return True
        except (IOError, OSError):
            return False
        finally:
            s.close()
    started = alive()
    p.send_signal(signal.SIGKILL)
    p.wait()
    at_once = free()
    ended = wait(lambda: not alive(), 4)
    if not ended:
        os.kill(pid, signal.SIGKILL)
    a.close()
    b.close()
    return started, at_once, ended


GUARDIAN = r'''
import sys, time
sys.path.insert(0, %r)
import roleswitch as R
R.to_host = lambda: open(sys.argv[1], 'w').close()
print(R.start_guardian(float(sys.argv[2])))
sys.stdout.flush()
time.sleep(60)
''' % here


def guardian(tmp, secs, kill):
    """Returns (host mode was forced, the guardian is gone) after secs + 3."""
    mark = os.path.join(tmp, 'host_%s' % secs)
    p = subprocess.Popen([sys.executable, '-c', GUARDIAN, mark, str(secs)], stdout=subprocess.PIPE)
    pid = int(p.stdout.readline())
    if kill:
        p.kill()
        p.wait()

    def gone():
        try:
            os.kill(pid, 0)
            return p.poll() is None and subprocess.call('ps -p %d -o stat= | grep -q Z' % pid, shell=True) == 0
        except OSError:
            return True
    end = wait(gone, 6)
    if p.poll() is None:
        p.kill()
    p.wait()
    return os.path.exists(mark), end


def main():
    tmp = tempfile.mkdtemp(prefix='cpleaks')
    try:
        directions(tmp, 25)
        exe = os.path.join(tmp, 'cpstream')
        if os.environ.get('CPSTREAM'):         # on the unit: the linked one (its gcc cannot compile)
            shutil.copy(os.environ['CPSTREAM'], exe)
        else:
            subprocess.check_call(['cc', '-O2', '-Wall', '-Werror', '-o', exe, os.path.join(here, 'cpstream.c'),
                                   os.path.join(here, 'cpchacha.c'), '-lpthread'])
        os.mkfifo(os.path.join(tmp, 'f'))
        started, at_once, ended = orphan(tmp, exe, True)
        check(started and at_once, 'killed receiver: its ports are free at once', repr((started, at_once)))
        check(ended, 'killed receiver: cpstream ends by itself')
        import g80usb
        os.mkfifo(os.path.join(tmp, 'hangs'))
        for name, text in (('car', '17\n'), ('old', '0\n')):
            f = open(os.path.join(tmp, name), 'w')
            f.write(text)
            f.close()
        t0 = time.time()
        got = [g80usb._front_port(os.path.join(tmp, n), 0.5) for n in ('car', 'old', 'none', 'hangs')]
        check(got == ['1-1', '2-2', '1-1', '1-1'] and time.time() - t0 < 3,
              'a kernel setting that never answers does not hang us', repr(got))
        got = guardian(tmp, 1, False), guardian(tmp, 4, True)
        check(got == ((True, True), (False, True)),
              'port guardian: acts for a hung role switch, ends with a killed one', repr(got))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print('test_leaks %s' % ('PASS' if not FAILS else 'FAIL %r' % FAILS))
    sys.stdout.flush()
    os._exit(1 if FAILS else 0)


if __name__ == '__main__':
    main()
