#!/usr/bin/env python3
"""Host tests for the CarPlay service (apps/carplay/cp_service.py; spec 80 section 10, spec 30 section 10).

    python3 apps/carplay/test_cp_service.py                 all (service children under this Python)
    CP_TEST_PY=python2.7 python3 apps/carplay/test_cp_service.py    the children under Python 2

1. Pure parts: the options (CARPLAY_ON_PLUG, WARM_AT_BOOT; the card's Documents copy wins), the port check
   on a fake sysfs (only the console port 1-1 counts, vendor 05ac), the plug-in decisions (PlugWatch: a
   plug-in opens; a phone already there at a restart, or coming back while / right after the engine ran, does
   not), the bounded log.
2. The real bin/carplay-service -> cp_service.py on a real fd-3 socketpair, this test playing the launcher:
   both options 0 = exit 0 at once with no line and no file (so the launcher does not restart it); the
   phone plugged in = "open" (+ the log written inside an rw ... ro window); a busy answer is logged, not
   retried in a loop; a restarted service with the phone there opens nothing; quit = exit 0; WARM_AT_BOOT
   alone logs "not supported yet" and exits 0.
Exit 0 = all pass.
"""
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import cp_service as S  # noqa: E402

RESULTS = {'pass': 0, 'fail': 0}
PY = os.environ.get('CP_TEST_PY') or sys.executable


def check(name, cond, detail=''):
    if cond:
        RESULTS['pass'] += 1
        print('ok   %s' % name)
    else:
        RESULTS['fail'] += 1
        print('FAIL %s %s' % (name, detail))


def write(path, text):
    d = os.path.dirname(path)
    if not os.path.isdir(d):
        os.makedirs(d)
    open(path, 'w').write(text)


def plug(usb, name, vendor='05ac'):
    write(os.path.join(usb, name, 'idVendor'), vendor + '\n')


def unplug(usb, name):
    shutil.rmtree(os.path.join(usb, name), ignore_errors=True)


# ------------------------------------------------------------------ 1. pure parts
def test_play(tmp):
    """After a tap on the tile the receiver hears "M play <nonce>" until its 40 s are over."""
    import socket
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(('127.0.0.1', 0))
    s.settimeout(1.0)
    keep, S.PORT_KEYS = S.PORT_KEYS, s.getsockname()[1]
    try:
        check('tile: the port is the receiver\'s', '\nPORT_KEYS = %d\n' % keep in open(os.path.join(HERE, 'cp_engine.py')).read())
        sv = S.Service.__new__(S.Service)
        sv.play = sv.play_sock = None
        sv.tell_play(10.0)
        check('tile: nothing is said before a tap', sv.play_sock is None)
        sv.play = ['123', 10.0 + S.TILE_PLAY_S]
        sv.tell_play(11.0)
        sv.tell_play(12.0)
        check('tile: said again and again, the same tap', [s.recv(99), s.recv(99)] == [b'M play 123'] * 2)
        sv.tell_play(10.0 + S.TILE_PLAY_S + 1)
        check('tile: and then no more', sv.play is None)
        sv.play_sock.close()
    finally:
        S.PORT_KEYS = keep
        s.close()


def test_pure(tmp):
    app = os.path.join(tmp, 'app')
    data = os.path.join(tmp, 'Documents', 'carplay')
    write(os.path.join(app, 'data', 'config.txt'), 'CARPLAY_ON_PLUG=0\nWARM_AT_BOOT=0\n')
    cfg = S.load_config(app, data)
    check('options: defaults off', cfg['CARPLAY_ON_PLUG'] == 0 and cfg['WARM_AT_BOOT'] == 0)
    write(os.path.join(data, 'config.txt'), 'CARPLAY_ON_PLUG=1\nWARM_AT_BOOT=7\n')
    notes = []
    cfg = S.load_config(app, data, notes)
    check('options: the Documents copy wins', cfg['CARPLAY_ON_PLUG'] == 1)
    check('options: a bad value keeps the default, with a note',
          cfg['WARM_AT_BOOT'] == 0 and any(['WARM_AT_BOOT' in n for n in notes]), repr(notes))
    check('options: no file at all = defaults (on since 1.3.0)',
          S.load_config(os.path.join(tmp, 'none'), '')['CARPLAY_ON_PLUG'] == 1)
    shipped = open(os.path.join(HERE, 'config.txt')).read()
    cfg = S.P.parse_config(shipped)
    check('options: the shipped config.txt has both, on', cfg['CARPLAY_ON_PLUG'] == 1 and cfg['WARM_AT_BOOT'] == 1
          and cfg['RIDE_OUT'] == 1)

    # the car's power state (MICOM AskSysLastStatus: byte 2 bit 0 ACC, byte 1 bit 1 IGN)
    check('power: the car reply 03 23 0b = on', S.parse_last_status([0x03, 0x23, 0x0b]) == 'on')
    check('power: ACC alone = on', S.parse_last_status([0, 0, 0x01]) == 'on')
    check('power: IGN alone = on', S.parse_last_status([0, 0x02, 0]) == 'on')
    check('power: neither = off (booted on the battery)', S.parse_last_status([0, 0x20, 0x08]) == 'off')
    check('power: short reply = none', S.parse_last_status([1]) is None and S.parse_last_status(None) is None)
    pf = os.path.join(tmp, 'power')
    lg = S.SvcLog('')
    old = os.environ.get('CP_POWER_FILE')
    os.environ['CP_POWER_FILE'] = pf
    try:
        g = S.PowerGate(lg)
        write(pf, 'off\n')
        check('power gate: off', g.tick(0.0) == 'off' and not g.on() and g.changed == ('unknown', 'off'))
        write(pf, 'on\n')
        check('power gate: polled again only after 5 s while off', g.tick(1.0) == 'off')
        check('power gate: on', g.tick(6.0) == 'on' and g.on() and g.changed == ('off', 'on'))
        write(pf, '??\n')
        check('power gate: no answer = unknown, treated as on', g.tick(20.0) == 'unknown' and g.on())
        check('power gate: logged', any(['car off' in l for l in lg.pending]) and
              any(['unknown' in l for l in lg.pending]), repr(lg.pending))
    finally:
        if old is None:
            del os.environ['CP_POWER_FILE']
        else:
            os.environ['CP_POWER_FILE'] = old
    env_bus = os.environ.pop('DBUS_SESSION_BUS_ADDRESS', None)
    try:
        g = S.PowerGate(S.SvcLog(''))
        check('power gate: no session bus address = unknown, no bus started', g.tick(0.0) == 'unknown'
              and 'no session bus' in g.why)
    finally:
        if env_bus is not None:
            os.environ['DBUS_SESSION_BUS_ADDRESS'] = env_bus

    # a USB stick on the console port cancels the port prime
    su = os.path.join(tmp, 'usb_storage')
    write(os.path.join(su, '1-1', 'idVendor'), '0781\n')
    write(os.path.join(su, '1-1:1.0', 'bInterfaceClass'), '08\n')
    check('storage: a stick on 1-1', S.storage_on_port(su))
    shutil.rmtree(su)
    write(os.path.join(su, '1-1', 'bDeviceClass'), '09\n')
    write(os.path.join(su, '1-1.2:1.0', 'bInterfaceClass'), '08\n')
    check('storage: a stick behind a hub on 1-1', S.storage_on_port(su))
    shutil.rmtree(su)
    write(os.path.join(su, '1-1:1.0', 'bInterfaceClass'), '01\n')    # the iPhone's audio interface
    write(os.path.join(su, '2-1:1.0', 'bInterfaceClass'), '08\n')    # a stick on the rear port
    check('storage: none on the console port', not S.storage_on_port(su))

    usb = os.path.join(tmp, 'usb')
    os.makedirs(usb)
    check('port: empty bus', not S.phone_on_port(usb))
    check('port: no sysfs at all', not S.phone_on_port(os.path.join(tmp, 'nosys')))
    plug(usb, '2-2')
    plug(usb, '1-1:1.0')
    check('port: an iPhone on another port does not count', not S.phone_on_port(usb))
    plug(usb, '1-1', '0781')
    check('port: a USB stick on the console port does not count', not S.phone_on_port(usb))
    plug(usb, '1-1')
    check('port: an iPhone on 1-1 counts', S.phone_on_port(usb))
    unplug(usb, '1-1')
    plug(usb, '1-1.2', '05AC')
    check('port: an iPhone behind a hub on 1-1 counts', S.phone_on_port(usb))
    plug(usb, '1-10')
    unplug(usb, '1-1.2')
    check('port: 1-10 is not 1-1', not S.phone_on_port(usb))

    w = S.PlugWatch(restarted=False, quiet_s=10)
    check('watch: nothing there', w.step(False, False, 0) is None)
    check('watch: plug-in opens', (w.step(True, False, 1) or ('',))[0] == 'open')
    check('watch: still there = nothing more', w.step(True, False, 2) is None)
    check('watch: the engine takes the phone (role switch)', (w.step(False, True, 3) or ('',))[0] == 'note')
    check('watch: back while the engine runs: no open', (w.step(True, True, 60) or ('',))[0] == 'note')
    w.step(False, True, 61)
    check('watch: back 9 s after the engine ended (Stop CarPlay): no open',
          (w.step(True, False, 70) or ('',))[0] == 'note')
    w.step(False, False, 80)
    check('watch: a real plug-in later opens again', (w.step(True, False, 95) or ('',))[0] == 'open')
    w = S.PlugWatch(restarted=False)
    check('watch: phone there at the first start (boot) opens', (w.step(True, False, 0) or ('',))[0] == 'open')
    w = S.PlugWatch(restarted=True)
    check('watch: phone there at a restart: no open', (w.step(True, False, 0) or ('',))[0] == 'note')
    check('watch: ... and no open on the next look', w.step(True, False, 1) is None)

    lg = S.SvcLog(os.path.join(tmp, 'logdir'))
    for i in range(S.LOG_KEEP + 5):
        lg.add('line %d' % i)
    check('log: bounded in memory', len(lg.pending) == S.LOG_KEEP and lg.dropped == 5)
    check('log: written', lg.write() and lg.pending == [])
    text = open(os.path.join(tmp, 'logdir', 'service.log')).read()
    check('log: the drop is noted', '5 older lines were dropped' in text and 'line 204' in text)
    write(os.path.join(tmp, 'logdir', 'service.log'), 'x' * (S.LOG_CAP + 1))
    lg.add('after cap')
    lg.write()
    check('log: rotated at the cap', os.path.exists(os.path.join(tmp, 'logdir', 'service.log.1')) and
          os.path.getsize(os.path.join(tmp, 'logdir', 'service.log')) < 1000)


# ------------------------------------------------------------------ 2. the real service, we are the launcher
FAKE_PRIME = r'''
import os, sys, time
base = os.environ['CP_PRIME_BASE']
st = os.path.join(base, 'stage')
if not os.path.isdir(st):
    os.makedirs(st)
open(os.path.join(base, 'prime_args'), 'a').write(' '.join(sys.argv[1:]) + '\n')
time.sleep(0.3)
port = 'cancelled' if '--no-port' in sys.argv else 'ready'
open(os.path.join(st, 'prime.txt'), 'w').write('state=done\nport=%s\nchip_cert=1000 bytes\n' % port)
'''


class Launcher(object):
    def __init__(self, tmp, cfg_text, run=1, docs_cfg=None, env_extra=None):
        self.tmp = tmp
        self.app = os.path.join(tmp, 'card', 'g80apps', 'carplay')
        self.data = os.path.join(tmp, 'card', 'Documents', 'carplay')
        self.usb = os.path.join(tmp, 'usb')
        if not os.path.isdir(self.usb):
            os.makedirs(self.usb)
        os.makedirs(os.path.join(self.app, 'bin'))
        os.makedirs(os.path.join(self.app, 'lib'))
        shutil.copy(os.path.join(HERE, 'carplay_service.sh'), os.path.join(self.app, 'bin', 'carplay-service'))
        for f in ('cp_service.py', 'cp_proto.py'):
            shutil.copy(os.path.join(HERE, f), os.path.join(self.app, 'lib', f))
        shutil.copy(os.path.join(HERE, 'lib', 'cp_clock.py'), os.path.join(self.app, 'lib'))
        write(os.path.join(self.app, 'data', 'config.txt'), cfg_text)
        if docs_cfg is not None:
            write(os.path.join(self.data, 'config.txt'), docs_cfg)
        a, b = socket.socketpair()
        env = dict(os.environ)
        env.update({'G80_APP_DIR': self.app, 'G80_DATA_DIR': self.data, 'G80_SERVICE': '1',
                    'G80_SERVICE_RUN': str(run), 'CP_PYTHON': PY, 'CP_USB_ROOT': self.usb,
                    'CP_ENGINE_PID': os.path.join(tmp, 'engine.pid'), 'CP_SVC_POLL': '0.1', 'CP_SVC_QUIET': '1'})
        fake_prime = os.path.join(tmp, 'fake_prime.py')
        write(fake_prime, FAKE_PRIME)
        env.update({'CP_PRIME_CMD': '%s %s' % (PY, fake_prime), 'CP_PRIME_BASE': os.path.join(tmp, 'base')})
        env.update(env_extra or {})
        fd = b.fileno()

        def child():
            os.dup2(fd, 3)
            os.chdir('/')
        self.err = open(os.path.join(tmp, 'stderr.txt'), 'w')
        self.p = subprocess.Popen(['/bin/sh', os.path.join(self.app, 'bin', 'carplay-service')], env=env,
                                  preexec_fn=child, pass_fds=(3,), stdout=self.err, stderr=self.err)
        b.close()
        self.sock = a
        self.sock.settimeout(0.1)
        self.buf = b''
        self.got = []
        self.send('hello g80svc/1 %d' % run)

    def send(self, line):
        try:
            self.sock.sendall((line + '\n').encode())
        except socket.error:
            pass

    def read(self, timeout):
        end = time.time() + timeout
        while time.time() < end:
            if b'\n' in self.buf:
                line, self.buf = self.buf.split(b'\n', 1)
                line = line.decode()
                self.got.append(line)
                return line
            try:
                data = self.sock.recv(4096)
            except socket.timeout:
                continue
            except socket.error:
                return None
            if not data:
                return None
            self.buf += data
        return None

    def serve(self, answers, timeout):
        """Answer requests for timeout s: answers = {request: reply}; rw/ro always granted."""
        end = time.time() + timeout
        while time.time() < end:
            line = self.read(end - time.time())
            if line is None:
                continue
            if line == 'rw':
                self.send('rw-ok')
            elif line == 'ro':
                self.send('ro-ok')
            elif line in answers:
                self.send(answers[line])

    def wait_exit(self, timeout):
        end = time.time() + timeout
        while time.time() < end and self.p.poll() is None:
            self.serve({}, 0.1)
        return self.p.poll()

    def done(self):
        if self.p.poll() is None:
            self.p.kill()
            self.p.wait()
        self.sock.close()
        self.err.close()

    def log(self):
        try:
            return open(os.path.join(self.data, 'service.log')).read()
        except IOError:
            return ''


def warm_dir_b(t):
    return os.path.join(t, 'warm')


def test_live(base):
    # both options 0: nothing at all, exit 0 (the launcher does not restart an exit 0)
    t = tempfile.mkdtemp(dir=base)
    L = Launcher(t, 'CARPLAY_ON_PLUG=0\nWARM_AT_BOOT=0\n')
    rc = L.wait_exit(10)
    check('off: exit 0 at once', rc == 0, 'rc=%r stderr=%s' % (rc, open(os.path.join(t, 'stderr.txt')).read()))
    check('off: not one line to the launcher', L.got == [], repr(L.got))
    check('off: no file written', not os.path.exists(L.data), repr(os.listdir(os.path.dirname(L.data))
                                                                  if os.path.isdir(os.path.dirname(L.data)) else ''))
    L.done()

    # WARM_AT_BOOT alone: starts fake warmer, stays alive supervising it, reloads config, stops cleanly on quit
    t = tempfile.mkdtemp(dir=base)
    warm_dir = os.path.join(t, 'warm')
    fake_warm = os.path.join(t, 'fake_warm.py')
    write(fake_warm,
          'import os, signal, sys, time\n'
          'd = sys.argv[1]\n'
          'if not os.path.isdir(d): os.makedirs(d)\n'
          'st = os.path.join(d, "status")\n'
          'open(st, "w").write("state=warm\\npid=%d\\ndecoder_pid=0\\nrung=mix\\npics=5\\nwid=42\\n" % os.getpid())\n'
          'quit = [False]\n'
          'def bye(s, f): quit[0] = True\n'
          'signal.signal(signal.SIGTERM, bye)\n'
          'while not quit[0] and not os.path.exists(os.path.join(d, "release")): time.sleep(0.05)\n'
          'why = "released" if os.path.exists(os.path.join(d, "release")) else "stopped"\n'
          'open(st, "w").write("state=%s\\npid=%d\\nreason=test\\n" % (why, os.getpid()))\n')
    L = Launcher(t, 'WARM_AT_BOOT=1\nCARPLAY_ON_PLUG=0\n',
                 env_extra={'CP_WARM_DIR': warm_dir, 'CP_WARM_CMD': '%s %s' % (PY, fake_warm)})
    L.serve({}, S.FLUSH_GAP_S + 0.8)
    check('warm: service stayed alive with WARM_AT_BOOT=1', L.p.poll() is None)
    check('warm: ready logged', 'boot warm ready (rung=mix pics=5 wid=42)' in L.log(), L.log())
    check('warm: rear-display half noted', 'rear-display half' in L.log(), L.log())
    # live reload: flipping WARM_AT_BOOT to 0 stops the warmer and exits cleanly (since CARPLAY_ON_PLUG=0)
    time.sleep(0.05)
    write(os.path.join(L.data, 'config.txt'), 'WARM_AT_BOOT=0\nCARPLAY_ON_PLUG=0\n')
    os.utime(os.path.join(L.data, 'config.txt'), (time.time() + 2, time.time() + 2))
    rc = L.wait_exit(10)
    check('warm: live reload to 0/0 exits 0', rc == 0, 'rc=%r log=%s' % (rc, L.log()))
    check('warm: warmer stopped on toggle off', 'boot warm stopped (disabled)' in L.log(), L.log())
    L.done()

    # WARM_AT_BOOT pure tests (cp_warm.py helpers)
    import cp_warm as CW
    check('warm_action: keep', CW.warm_action(False, False, False) == 'keep')
    check('warm_action: camera yields', CW.warm_action(True, False, False) == 'camera-yield')
    check('warm_action: camera error yields (fail safe)', CW.warm_action(None, False, False) == 'camera-yield')
    check('warm_action: release', CW.warm_action(False, True, False) == 'release')
    check('warm_action: stop wins', CW.warm_action(False, True, True) == 'stop')
    check('orphaned: only when init is the parent', CW.orphaned(lambda: 1) and not CW.orphaned(lambda: 812))
    wd = tempfile.mkdtemp(dir=base)
    CW.write_warm_status(wd, 'stopped', reason='x')
    check('release_boot_warm: stopped -> none', CW.release_boot_warm(wd) == 'none')
    # a stale status naming a live process that is NOT a warmer (pid reused): root must not signal it
    other = subprocess.Popen([PY, '-c', 'import time; time.sleep(10)'])
    try:
        CW.write_warm_status(wd, 'warm', rung='mix', pics=5, wid=7)
        txt = open(CW.status_path(wd)).read().replace('pid=%d' % os.getpid(), 'pid=%d' % other.pid)
        write(CW.status_path(wd), txt)
        res = CW.release_boot_warm(wd, wait_s=0.5)
        time.sleep(0.2)
        check('release_boot_warm: stale pid of another process -> none, not signalled',
              res == 'none' and other.poll() is None, 'res=%r rc=%r' % (res, other.poll()))
    finally:
        if other.poll() is None:
            other.kill()
            other.wait()
    # an orphaned decoder (its warmer died) is killed; a non-gst pid in decoder_pid is left alone
    dec = subprocess.Popen([PY, '-c', 'import time; time.sleep(10)', 'gst-launch-0.10'])
    other = subprocess.Popen([PY, '-c', 'import time; time.sleep(10)'])
    try:
        CW.write_warm_status(wd, 'warm', decoder_pid=other.pid)
        check('kill_orphan_decoder: non-gst pid left alone', CW.kill_orphan_decoder(wd) is False and other.poll() is None)
        CW.write_warm_status(wd, 'warm', decoder_pid=dec.pid)
        killed = CW.kill_orphan_decoder(wd)
        time.sleep(0.2)
        check('kill_orphan_decoder: gst decoder killed', killed is True and dec.poll() is not None,
              'killed=%r rc=%r' % (killed, dec.poll()))
    finally:
        for p_ in (dec, other):
            if p_.poll() is None:
                p_.kill()
                p_.wait()
    proc = subprocess.Popen([PY, '-c', 'import time; time.sleep(10)', 'cp_warm.py'])
    try:
        CW.write_warm_status(wd, 'warm', rung='mix', pics=5, wid=7)
        # overwrite pid with the live child pid so release_boot_warm actually terminates it
        txt = open(CW.status_path(wd)).read().replace('pid=%d' % os.getpid(), 'pid=%d' % proc.pid)
        write(CW.status_path(wd), txt)
        res = CW.release_boot_warm(wd, wait_s=3.0)
        check('release_boot_warm: warm -> warm and stops proc', res == 'warm' and proc.poll() is not None,
              'res=%r rc=%r' % (res, proc.poll()))
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()

    # supervisor: reverse engaged at boot (camera up when the warmer starts) is not a failure; after the
    # decoder started, camera yields are capped (WARM_MAX_RETRIES)
    class _Log(object):
        def __init__(self):
            self.lines = []

        def add(self, l):
            self.lines.append(l)

    class _Done(object):
        pid = 1

        def poll(self):
            return 0
    sup = S.WarmSupervisor(base, wd, _Log())
    for i in range(S.WARM_MAX_RETRIES + 3):
        CW.write_warm_status(wd, 'camera-yield', reason='camera-at-start')
        sup.proc = _Done()
        sup.tick(1000.0 + i * 10, True, True, {})
    check('supervisor: camera at start never gives up early', not sup.failed and sup.idle_yields == S.WARM_MAX_RETRIES + 3,
          'failed=%r idle=%r' % (sup.failed, sup.idle_yields))
    for i in range(S.WARM_MAX_RETRIES + 1):
        CW.write_warm_status(wd, 'camera-yield', reason='camera-up')
        sup.proc = _Done()
        sup.tick(2000.0 + i * 10, True, True, {})
    check('supervisor: camera yields while warm are capped', sup.failed, repr(sup.log.lines[-3:]))

    # CARPLAY_ON_PLUG=1 (from the Documents copy): plug-in = open; busy logged, not looped; quit = exit 0
    t = tempfile.mkdtemp(dir=base)
    L = Launcher(t, 'CARPLAY_ON_PLUG=0\nWARM_AT_BOOT=0\n', docs_cfg='CARPLAY_ON_PLUG=1\nWARM_AT_BOOT=0\n')
    L.serve({}, 3.0)                       # a loaded host: the service's Python start can take over 1 s
    check('plug: nothing asked without a phone', 'open' not in L.got, repr(L.got))
    check('plug: the start was logged inside rw ... ro', L.got[:2] == ['rw', 'ro'] and
          'watching the console port 1-1' in L.log(), repr(L.got))
    plug(L.usb, '2-2')
    L.serve({'open': 'ok opened'}, 0.6)
    check('plug: an iPhone on another port opens nothing', 'open' not in L.got, repr(L.got))
    plug(L.usb, '1-1')
    L.serve({'open': 'ok opened'}, 1.0)
    check('plug: iPhone on 1-1 = one open', L.got.count('open') == 1, repr(L.got))
    L.serve({'open': 'ok opened'}, 6.0)
    check('plug: still one open while it stays plugged in', L.got.count('open') == 1, repr(L.got))
    check('plug: logged', 'iPhone plugged in: asked to open CarPlay: ok opened' in L.log(), L.log())
    # the engine takes the port (role switch), then it ends and the phone is back: not a plug-in
    eng = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)', 'cp_engine.py'])
    write(os.path.join(t, 'engine.pid'), '%d\n' % eng.pid)
    unplug(L.usb, '1-1')
    L.serve({'open': 'ok opened'}, 0.5)
    plug(L.usb, '1-1')
    L.serve({'open': 'ok opened'}, 0.5)
    os.remove(os.path.join(t, 'engine.pid'))
    eng.kill()
    eng.wait()
    unplug(L.usb, '1-1')
    L.serve({'open': 'ok opened'}, 0.3)
    plug(L.usb, '1-1')
    L.serve({'open': 'ok opened'}, 0.5)
    check('plug: back during / right after the engine: no open', L.got.count('open') == 1, repr(L.got))
    # a real unplug + plug-in later, while another app is open: busy, logged, not asked again in a loop
    unplug(L.usb, '1-1')
    L.serve({}, 1.5)
    plug(L.usb, '1-1')
    L.serve({'open': 'busy app durak'}, 4.0)
    check('plug: busy = asked once, dropped', L.got.count('open') == 2, repr(L.got))
    L.serve({}, 6.0)
    check('plug: busy logged', 'asked to open CarPlay: busy app durak' in L.log(), L.log())
    # a transient busy (too soon) is asked again, a bounded number of times
    unplug(L.usb, '1-1')
    L.serve({}, 1.5)
    n0 = L.got.count('open')
    plug(L.usb, '1-1')
    L.serve({'open': 'busy too-soon'}, 12.0)
    check('plug: too-soon asked again at most twice', L.got.count('open') - n0 == 1 + S.OPEN_RETRIES,
          repr(L.got[-12:]))
    L.send('quit')
    rc = L.wait_exit(10)
    check('quit: exit 0', rc == 0, 'rc=%r' % rc)
    check('quit: logged', 'service end (quit)' in L.log(), L.log()[-300:])
    L.done()

    # the battery guard: car off (the unit booted on the battery) = no prime, no warm, no open; car on =
    # the prime (once), the warm-up and the iPhone already there opens CarPlay; car off again = released
    t = tempfile.mkdtemp(dir=base)
    os.makedirs(os.path.join(t, 'usb'))
    plug(os.path.join(t, 'usb'), '1-1')
    pf = os.path.join(t, 'power')
    write(pf, 'off\n')
    L = Launcher(t, '', env_extra={'CP_POWER_FILE': pf, 'CP_WARM_DIR': warm_dir_b(t),
                                   'CP_WARM_CMD': '%s %s' % (PY, fake_warm)})
    L.serve({'open': 'ok opened'}, S.FLUSH_GAP_S + 1.0)
    check('battery: car off = no open', 'open' not in L.got, repr(L.got))
    check('battery: car off = no prime', not os.path.exists(os.path.join(t, 'base', 'prime_args')))
    check('battery: car off = no warm-up', 'boot warm started' not in L.log(), L.log())
    write(pf, 'on\n')
    L.serve({'open': 'ok opened'}, S.POWER_POLL_OFF_S + S.FLUSH_GAP_S + 3.0)
    check('battery: car on = the iPhone already there opens CarPlay once', L.got.count('open') == 1, repr(L.got))
    check('battery: car on = the prime ran once', open(os.path.join(t, 'base', 'prime_args')).read().count('g80carplay-prime') == 1)
    check('battery: car on = warm-up', 'boot warm started' in L.log() and 'boot prime ended' in L.log(), L.log())
    write(pf, 'off\n')
    L.serve({'open': 'ok opened'}, S.POWER_POLL_ON_S + S.FLUSH_GAP_S + 1.0)
    check('battery: car off again = the warm decoder released', 'boot warm stopped (disabled)' in L.log()
          and 'car off: boot warm released' in L.log(), L.log())
    L.send('quit')
    check('battery: quit = exit 0', L.wait_exit(10) == 0)
    L.done()

    # a USB stick on the console port at boot: the prime runs without its port part
    t = tempfile.mkdtemp(dir=base)
    os.makedirs(os.path.join(t, 'usb'))
    write(os.path.join(t, 'usb', '1-1', 'idVendor'), '0781\n')
    write(os.path.join(t, 'usb', '1-1:1.0', 'bInterfaceClass'), '08\n')
    L = Launcher(t, '', env_extra={'CP_WARM_DIR': warm_dir_b(t), 'CP_WARM_CMD': '%s %s' % (PY, fake_warm)})
    L.serve({'open': 'ok opened'}, S.FLUSH_GAP_S + 1.5)
    check('stick: prime with --no-port', '--no-port' in open(os.path.join(t, 'base', 'prime_args')).read())
    check('stick: logged', 'USB storage device is on the console port' in L.log(), L.log())
    check('stick: no open', 'open' not in L.got, repr(L.got))
    L.send('quit')
    check('stick: quit = exit 0', L.wait_exit(10) == 0)
    L.done()

    # a card update (install / restore card) runs: no rw/ro (the launcher would remount the card under the
    # installer: emulator E9 2026-12-21), no open; when it is over the log is written and the open asked
    t = tempfile.mkdtemp(dir=base)
    os.makedirs(os.path.join(t, 'usb'))
    plug(os.path.join(t, 'usb'), '1-1')
    upd = os.path.join(t, 'updating')
    write(upd, '1\n')
    L = Launcher(t, 'CARPLAY_ON_PLUG=1\nWARM_AT_BOOT=0\n', env_extra={'CP_UPDATE_FILE': upd})
    L.serve({'open': 'ok opened'}, S.FLUSH_GAP_S + 2.0)
    check('update: no rw/ro and no open while a card update runs', L.got == [], repr(L.got))
    os.remove(upd)
    L.serve({'open': 'ok opened'}, S.FLUSH_GAP_S + 2.0)
    check('update over: the log written (rw ... ro) and the open asked', 'rw' in L.got and 'open' in L.got, repr(L.got))
    check('update: logged', 'a card update is running: paused' in L.log() and 'the card update is over' in L.log(), L.log())
    L.send('quit')
    check('update: quit = exit 0', L.wait_exit(10) == 0)
    L.done()

    # a restarted service (run 2) with the phone already there opens nothing; launcher gone = exit 0
    t = tempfile.mkdtemp(dir=base)
    os.makedirs(os.path.join(t, 'usb'))
    plug(os.path.join(t, 'usb'), '1-1')
    L = Launcher(t, 'CARPLAY_ON_PLUG=1\nWARM_AT_BOOT=0\n', run=2)
    L.serve({'open': 'ok opened'}, S.FLUSH_GAP_S + 1.5)   # the note is written with the next batch
    check('restart: phone already there = no open', 'open' not in L.got, repr(L.got))
    check('restart: noted', 'already on the console port at a service restart' in L.log(), L.log())
    L.sock.close()
    end = time.time() + 10
    while time.time() < end and L.p.poll() is None:
        time.sleep(0.1)
    check('launcher gone: exit 0', L.p.poll() == 0, 'rc=%r' % L.p.poll())
    L.done()

    # the first start (boot) with the phone already plugged in opens CarPlay
    t = tempfile.mkdtemp(dir=base)
    os.makedirs(os.path.join(t, 'usb'))
    plug(os.path.join(t, 'usb'), '1-1')
    L = Launcher(t, 'CARPLAY_ON_PLUG=1\nWARM_AT_BOOT=0\n', run=1)
    L.serve({'open': 'ok opened'}, 1.5)
    check('boot: phone already there = one open', L.got.count('open') == 1, repr(L.got))
    L.send('quit')
    check('boot: quit = exit 0', L.wait_exit(10) == 0)
    L.done()


def test_route(base):
    """The root route is shared with UISM: a card update staged in /tmp/AppUpgrade survives CarPlay's use of
    it (car 2026-12-21: the boot prime replaced the staged installer, the owner's OK then ran nothing)."""
    import fcntl
    import cp_app as A
    d = os.path.join(base, 'route')
    os.makedirs(d)
    route, keep, lock = os.path.join(d, 'AppUpgrade'), os.path.join(d, 'staged'), os.path.join(d, 'lock')
    root_sh = os.path.join(HERE, 'cp_root.sh')
    saved = (A.ROUTE, A.ROUTE_KEEP, A.ROUTE_LOCK, A.run_short)
    A.ROUTE, A.ROUTE_KEEP, A.ROUTE_LOCK = route, keep, lock
    calls = []
    fail_on = []

    def fake_sudo(cmd, timeout=5.0):        # `sudo -n /bin/cp [-p] a b` done here as a plain copy
        calls.append(cmd)
        if cmd[:3] != ['sudo', '-n', '/bin/cp']:
            return 1
        args = [a for a in cmd[3:] if a != '-p']
        if any([f(args) for f in fail_on]) or not os.path.exists(args[0]):
            return 1
        shutil.copyfile(args[0], args[1])
        os.chmod(args[1], 0o755)
        return 0
    A.run_short = fake_sudo

    def run_helper():                        # what `sudo -n /tmp/AppUpgrade g80carplay-prime <bad dir>` does first
        env = dict(os.environ, CP_ROUTE=route, CP_ROUTE_KEEP=keep)
        return subprocess.call(['bash', '-c', 'exec -a "$0" bash "$0" g80carplay-prime /nowhere', route],
                               env=env, stdout=open(os.devnull, 'w'), stderr=open(os.devnull, 'w'))
    try:
        staged = b'#!/bin/bash\n# G80 Apps: checked installer (staged by UISM)\n'
        open(route, 'wb').write(staged)
        why = A.take_route(root_sh)
        check('route: staged update set aside, ours in place', why is None and A.route_is_ours()
              and open(keep, 'rb').read() == staged, repr(why))
        rc = run_helper()
        A.release_route(2)
        check('route: the helper put the staged update back', rc == 2 and open(route, 'rb').read() == staged
              and not os.path.exists(keep), 'rc=%r' % rc)
        check('route: lock released', A._route_fd[0] is None)

        # UISM is still copying the card's update there: wait for the whole of it
        f = open(route, 'wb')
        f.write(staged[:20])
        f.flush()

        def rest():
            time.sleep(0.7)
            f.write(staged[20:])
            f.close()
        th = threading.Thread(target=rest)
        th.start()
        why = A.take_route(root_sh)
        kept = open(keep, 'rb').read() if os.path.exists(keep) else b''
        th.join()
        run_helper()
        A.release_route(2)
        check('route: an update still being copied is taken whole', why is None and kept == staged
              and open(route, 'rb').read() == staged, repr((why, kept)))
        check('route: a file that never settles is left alone', A.settled(os.path.join(d, 'none'), 0.05, 0.2) is False)

        os.unlink(route)
        why = A.take_route(root_sh)
        rc = run_helper()
        A.release_route(2)
        check('route: nothing staged -> the name is freed', why is None and not os.path.lexists(route)
              and not os.path.exists(keep), repr(why))

        open(route, 'wb').write(staged)
        fail_on[:] = [lambda a: a[1] == keep]
        why = A.take_route(root_sh)
        check('route: cannot set the update aside -> refused, update untouched',
              why and open(route, 'rb').read() == staged and A._route_fd[0] is None, repr(why))
        fail_on[:] = []

        fail_on[:] = [lambda a: a[0] == root_sh]
        why = A.take_route(root_sh)
        check('route: our copy fails -> refused, staged update still in place',
              why and open(route, 'rb').read() == staged and A._route_fd[0] is None, repr(why))
        fail_on[:] = []

        def uism_wins(a):                    # UISM stages a card between our copy and our check
            if a[1] == route and a[0] == root_sh:
                open(route, 'wb').write(staged)
                return True
            return False
        A.run_short = lambda cmd, timeout=5.0: (0 if uism_wins([x for x in cmd[3:] if x != '-p'])
                                                 else fake_sudo(cmd, timeout))
        why = A.take_route(root_sh)
        check('route: update staged in between -> nothing runs', why and open(route, 'rb').read() == staged, repr(why))
        A.run_short = fake_sudo

        held = os.open(lock, os.O_RDWR | os.O_CREAT)
        fcntl.flock(held, fcntl.LOCK_EX)
        t0 = time.time()
        why = A.take_route(root_sh, wait=0.3)
        check('route: one use at a time (busy lock -> refused)', why == 'the route is busy'
              and time.time() - t0 < 2 and open(route, 'rb').read() == staged, repr(why))
        os.close(held)

        os.environ['CP_ENGINE_CMD'] = ''
        try:
            cmd, why = A.engine_command(os.path.dirname(os.path.dirname(root_sh)) + '/nope', ['g80carplay'])
        finally:
            del os.environ['CP_ENGINE_CMD']
        check('route: engine_command with a missing helper refuses and keeps the update',
              cmd is None and open(route, 'rb').read() == staged, repr((cmd, why)))
    finally:
        A.ROUTE, A.ROUTE_KEEP, A.ROUTE_LOCK, A.run_short = saved
        A.release_route(0)


def main():
    base = tempfile.mkdtemp(prefix='cp_service_test.')
    try:
        test_pure(base)
        test_play(base)
        test_route(base)
        test_live(base)
    finally:
        shutil.rmtree(base, ignore_errors=True)
    print()
    print('cp_service tests: %d passed, %d failed' % (RESULTS['pass'], RESULTS['fail']))
    return 0 if RESULTS['fail'] == 0 else 1


if __name__ == '__main__':
    sys.exit(main())
