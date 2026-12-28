# -*- coding: utf-8 -*-
"""Host test for excursion 15 (Python 3 on the Mac; no hardware). docs/31 section 6.

    python3 tools/excursion15/test_x15.py [x8-report-dir]

Sections: 1 common, 2 keys, 3 live, 4 view logic, 5 shared-file hooks, 6 make_sd, 7 lint,
8 guide / preflight / osd / questionnaire. Last line "test_x15 PASS" (what make_sd.sh greps).
"""
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time

here = os.path.dirname(os.path.abspath(__file__))
root = os.path.dirname(here)
platform = os.environ.get('G80_PLATFORM') or os.path.join(os.path.dirname(root), 'g80-platform')
guide_dir = os.path.join(platform, 'sdk', 'python', 'g80guide')
sys.path.insert(0, here)
sys.path.insert(1, guide_dir)
import x15_common as common  # noqa: E402
import x15_keys as K  # noqa: E402
import x15_guide as G  # noqa: E402
import x15_view as V  # noqa: E402
import x15_osd as O  # noqa: E402
import x15_ask as Q  # noqa: E402
try:
    import x15_preflight as P  # noqa: E402
except ImportError:
    P = None

DEFAULT_REPORT = os.environ.get('G80X8_REPORT', '')
LABEL = 'stream110_C1_10'


def build_chacha_lib():
    out = os.path.join(tempfile.mkdtemp(prefix='x14lib'), 'libcpchacha.so')
    subprocess.check_call(['cc', '-O2', '-shared', '-fPIC', '-Wall', '-Werror', '-o', out,
                           os.path.join(here, 'cpchacha.c')])
    return out


def make_simdir(rep, d):
    import x8_receiver as X8
    shared = scid = okey = None
    for line in open(os.path.join(rep, 'keys.txt')):
        p = line.split()
        if p[1:3] == ['pair-verify', 'shared']:
            shared = p[3]
        if p and p[0] == LABEL:
            scid = int(p[p.index('scid') + 1])
            okey = p[p.index('output_key') + 1]
    assert X8.hx(X8.stream_keys(bytearray.fromhex(shared), scid)[0]) == okey, 'v2 key derivation'
    shutil.copy(os.path.join(rep, 'streams', 'screen_%s.bin' % LABEL), os.path.join(d, 'stream.bin'))
    open(os.path.join(d, 'shared.hex'), 'w').write(shared + '\n')
    open(os.path.join(d, 'scid'), 'w').write('%d\n' % scid)


class FifoReader(threading.Thread):
    def __init__(self, path):
        threading.Thread.__init__(self)
        self.daemon = True
        self.path, self.data, self.quit = path, bytearray(), False

    def run(self):
        import select
        fd = os.open(self.path, os.O_RDONLY | os.O_NONBLOCK)
        while not self.quit:
            if not select.select([fd], [], [], 0.05)[0]:
                continue
            try:
                d = os.read(fd, 65536)
            except BlockingIOError:
                continue
            if d:
                self.data += d
            else:
                time.sleep(0.01)
        os.close(fd)
FAILS = []
X15_ENV = [k for k in os.environ if k.startswith('X15_')]
for _k in X15_ENV:
    del os.environ[_k]


def check(cond, what, detail=''):
    if cond:
        return True
    print('FAIL %s %s' % (what, detail))
    FAILS.append(what)
    return False


def wait(cond, secs, step=0.05):
    end = time.time() + secs
    while time.time() < end and not cond():
        time.sleep(step)
    return cond()


class FakeClock(object):
    def __init__(self, t=1000.0):
        self.t = t
        self.hooks = []           # (time, fn) run when the clock passes them

    def __call__(self):
        return self.t

    def sleep(self, d):
        self.t += d
        for h in list(self.hooks):
            if self.t >= h[0]:
                self.hooks.remove(h)
                h[1]()


def ev(ty, code, value):
    return struct.pack(K.EVFMT, 0, 0, ty, code, value)


# ------------------------------------------------------------------ 1 common
def test_common():
    d = {'state': 'video', 'a': 1, 'b': 'x y'}
    txt = common.format_kv(d, ['state'])
    check(txt.startswith('state=video\n') and common.parse_kv(txt) == {'state': 'video', 'a': '1', 'b': 'x y'},
          'kv round trip', repr(txt))
    check(common.parse_kv('# c\n\n a = 1 \nnoeq\na=2\n') == {'a': '2'}, 'parse_kv rules')
    tmp = tempfile.mkdtemp(prefix='x15c')
    try:
        check(common.read_kv(os.path.join(tmp, 'none')) == {}, 'read_kv missing')
        check(common.write_atomic(os.path.join(tmp, 's'), 'x=1\n') and common.read_kv(os.path.join(tmp, 's')) == {'x': '1'},
              'write_atomic')
        check(common.write_atomic(os.path.join(tmp, 'no', 'dir'), 'x') is False, 'write_atomic error -> False')
        a = common.request_exit(tmp, 'key:ccp_back', 'keys')
        b = common.request_exit(tmp, 'button', 'viewer')
        lines = open(os.path.join(tmp, 'exit_reasons.txt')).read().splitlines()
        check(a is True and b is False and common.exit_reason(tmp) == 'key:ccp_back' and len(lines) == 2
              and lines[1].endswith('button viewer') and not [f for f in os.listdir(tmp) if f.startswith('exit_request.')],
              'request_exit first writer wins', '%r %r %r' % (a, b, lines))
        check(common.exit_reason(os.path.join(tmp, 'x')) is None, 'exit_reason none')
        # a full tmpfs: the reason cannot be written, the exit still must be (e2e E10, 2026-11-29)
        td_full = os.path.join(tmp, 'full')
        os.mkdir(td_full)
        real_open = common.__builtins__['open'] if isinstance(common.__builtins__, dict) else common.__builtins__.open
        def full_open(path, mode='r', *a):
            if 'exit_request.' in str(path) and 'w' in mode:
                raise IOError(28, 'No space left on device')
            return real_open(path, mode, *a)
        common.open = full_open
        try:
            c = common.request_exit(td_full, 'key:ccp_back', 'keys')
            d = common.request_exit(td_full, 'button', 'viewer')
        finally:
            del common.open
        check(c is True and d is False and os.path.exists(os.path.join(td_full, 'exit_request')),
              'request_exit with a full tmpfs: an empty exit_request still ends the run', '%r %r' % (c, d))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    os.environ['X15_T1'] = '7'
    os.environ['X15_T2'] = 'zz'
    check(common.env_int('T1', 3) == 7 and common.env_int('T1', 3, 0, 5) == 3 and common.env_int('T2', 3) == 3
          and common.env_float('T1', 1.0) == 7.0 and common.env_str('NOPE', 'd') == 'd', 'env helpers')
    del os.environ['X15_T1'], os.environ['X15_T2']
    check('hello' in common.run_cmd('echo hello') and 'killed' in common.run_cmd('sleep 5', 0.3), 'run_cmd')
    check(common.kuptime() >= 0.0, 'kuptime')
    L = common.Layout()
    for m in ('scale', 'crop'):
        L = common.Layout(map_mode=m)
        check(L.hit(0, 0) == ('video', 0, 0) and L.hit(1280, 0) == (None, 0, 0) and L.hit(10, 672) == ('strip', 10, 0)
              and L.hit(10, 720) == (None, 0, 0) and L.hit(-1, 5) == (None, 0, 0), 'layout edges ' + m)
    check(common.Layout().hit(1279, 671) == ('video', 1279, 719), 'layout scale corner', repr(common.Layout().hit(1279, 671)))
    check(common.Layout(map_mode='crop').hit(1279, 671) == ('video', 1279, 671), 'layout crop corner')
    check(common.Layout().hit(640, 336) == ('video', 640, 360), 'layout scale middle')
    check(L.video_rect() == (0, 0, 1280, 672) and L.strip_rect() == (0, 672, 1280, 48), 'layout rects')
    check(L.is_exit_button(0, 0) and L.is_exit_button(219, 47) and not L.is_exit_button(220, 0), 'exit button')
    ds = common.describe_status
    check(ds({}) ['level'] == 'warn', 'describe empty')
    check(ds({'state': 'video', 'exit': 'button'})['text'] == 'Leaving CarPlay (button)', 'describe rule 1')
    check(ds({'state': 'ended'})['text'] == 'Session over', 'describe rule 1b')
    r = ds({'state': 'video', 'link': 'down', 'link_down_s': '3', 't_left': '75'})
    check(r['level'] == 'bad' and '(3s)' in r['text'] and r['countdown'] == '1:15', 'describe rule 2', repr(r))
    check(ds({'state': 'video', 'phone': 'silent', 'feedback_age': '9.5'})['text'] == 'Phone is not answering (9s)', 'describe rule 3')
    r = ds({'state': 'video', 'guide_state': 'prompt', 'guide_step': '2/7', 'guide_text': 'Tap the TOP-LEFT corner', 'guide_left': '12'})
    check(r == {'level': 'warn', 'text': 'Step 2/7  Tap the TOP-LEFT corner  12 s', 'countdown': ''}, 'describe 3b prompt', repr(r))
    r = ds({'state': 'video', 'guide_state': 'ok', 'guide_step': '2/7', 'guide_text': 'OK', 'guide_left': '0'})
    check(r['level'] == 'ok' and r['text'] == 'Step 2/7  OK', 'describe 3b ok', repr(r))
    check(ds({'state': 'video', 'guide_state': 'timeout', 'guide_step': '2/7', 'guide_text': 'No response - moving on'})['text']
          == 'Step 2/7  No response - moving on', 'describe 3b timeout')
    check(ds({'state': 'video', 'link': 'down', 'guide_state': 'prompt'})['level'] == 'bad', 'link beats guide')
    check(ds({'state': 'waiting'})['text'].startswith('Waiting for the iPhone'), 'describe rule 4')
    check(ds({'state': 'session'})['text'].startswith('Connected'), 'describe rule 5')
    check(ds({'state': 'video', 'frame_age': '0.25'})['text'] == 'CarPlay  link OK',
          'describe rule 6: no last-picture timer (2026-11-29)')
    check(ds({'state': 'video', 'frame_age': '-1'})['text'] == 'CarPlay  link OK', 'describe rule 6 no age')
    check(ds({'state': 'odd', 't_left': 'x'}) == {'level': 'warn', 'text': 'odd', 'countdown': ''}, 'describe rule 7')
    sp = common.swipe_points(2)
    check(len(sp) == 5 and sp[0] == (1, 640, 360) and sp[-1][0] == 0 and sp[-1][2] == 280 and all([p[1] == 640 for p in sp]),
          'swipe v positive', repr(sp))
    check(common.swipe_points(-1, axis='h')[-1] == (0, 680, 360), 'swipe h negative')
    check(common.swipe_points(10, cx=10, cy=10)[-1] == (0, 10, 0), 'swipe clamp + k cap')
    check(common.swipe_points(0) == [], 'swipe zero')


# ------------------------------------------------------------------ 2 keys
class ScriptedDev(K.InputDev):
    """A pipe device whose pressed() is scripted (key-up discipline tests) and whose grab works."""

    def __init__(self, fd, script, role='buttons'):
        K.InputDev.__init__(self, fd=fd, role=role)
        self.script = list(script)
        self.calls = []

    def pressed(self):
        self.calls.append('pressed')
        return set(self.script.pop(0)) if self.script else set()

    def _grab(self, on):
        self.calls.append('grab%d' % on)
        return 'ok'


def test_keys():
    tmp = tempfile.mkdtemp(prefix='x15k')
    try:
        # find_device over a fake tree
        dev, sysr = os.path.join(tmp, 'dev'), os.path.join(tmp, 'sys')
        for n, prod in (('event3', '0001'), ('event5', '0002'), ('event7', '0003')):
            os.makedirs(os.path.join(sysr, n, 'device', 'id'))
            open(os.path.join(sysr, n, 'device', 'id', 'vendor'), 'w').write('016e\n')
            open(os.path.join(sysr, n, 'device', 'id', 'product'), 'w').write(prod + '\n')
            os.makedirs(dev, exist_ok=True)
            open(os.path.join(dev, n), 'w').close()
        check(K.find_device('buttons', dev, sysr) == os.path.join(dev, 'event5') and
              K.find_device('encoders', dev, sysr) == os.path.join(dev, 'event7') and
              K.find_device('touch', dev, sysr) == os.path.join(dev, 'event3'), 'find_device sysfs')
        os.makedirs(os.path.join(dev, 'micom'))
        os.symlink(os.path.join(dev, 'event7'), os.path.join(dev, 'micom', 'buttons'))
        check(K.find_device('buttons', dev, sysr) == os.path.join(dev, 'micom', 'buttons'), 'find_device udev link first')
        check(K.find_device('buttons', os.path.join(tmp, 'x'), os.path.join(tmp, 'y')) is None, 'find_device none')
        check(K.DEFAULT_KEYMAP['ccp_back'] == 36 and K.DEFAULT_KEYMAP['ccp_push'] == 82 and K.code_name(16) == 'hu_seek_next'
              and K.code_name(999) == 'code999', 'keymap names')
        # partial reads
        r, w = os.pipe()
        d = K.InputDev(fd=r, role='buttons')
        os.set_blocking(r, False)
        data = ev(1, 36, 1) + ev(0, 0, 0)
        os.write(w, data[:K.EVSZ + 5])
        a = d.read_events()
        os.write(w, data[K.EVSZ + 5:])
        b = d.read_events()
        check(a == [(1, 36, 1)] and b == [(0, 0, 0)] and d.read_events() == [], 'partial read reassembly', repr((a, b)))
        check(d.pressed() is None and d.grab() == 'unsupported', 'pipe: pressed None, grab unsupported')
        # policy
        pol = K.default_policy()
        check(pol.classify(36) == 'exit' and pol.classify(16) == 'media:next' and pol.classify(82) == 'swallow'
              and pol.classify(200) == 'exit', 'default policy (unknown exits)')
        km = os.path.join(tmp, 'keymap.txt')
        open(km, 'w').write('# x\nexit 120\nmedia next 121\nmedia prev 36\nswallow 122\nstrict 1\nbogus line\n')
        pol = K.load_keymap(km)
        check(pol.classify(120) == 'exit' and pol.classify(121) == 'media:next' and pol.classify(122) == 'swallow'
              and pol.classify(200) == 'swallow' and pol.classify(36) == 'exit' and pol.classify(16) == 'media:next',
              'learned keymap', pol.describe())
        check(K.load_keymap(os.path.join(tmp, 'none')).strict is False, 'missing keymap -> default')
        # watcher: exit key, listen-only on a pipe, waits for the release
        sent = []
        td = os.path.join(tmp, 't1')
        os.makedirs(td)
        r, w = os.pipe()
        os.set_blocking(r, False)
        sd = ScriptedDev(r, [[], [36], [36], []])
        wt = K.Watcher(td, K.default_policy(), grab=True, send=sent.append, log=lambda m: None,
                       devices={'buttons': sd}, keys_path=os.path.join(td, 'keys.txt'))
        st = wt.engage()
        check(st['buttons'] == 'ok' and sd.calls[:2] == ['pressed', 'grab1'], 'engage grabs when nothing held', repr(sd.calls))
        os.write(w, ev(1, 16, 1) + ev(1, 16, 0) + ev(1, 36, 1))
        more = wt.step(0.1)
        check(common.exit_reason(td) == 'key:ccp_back', 'exit press -> exit_request in one step')
        check(more is False and wt.result == 'exit-key', 'step ends after the exit')
        i_ungrab = sd.calls.index('grab0') if 'grab0' in sd.calls else -1
        check(i_ungrab > 0 and sd.calls[1:i_ungrab].count('pressed') >= 3, 'release waits for key-up before ungrab', repr(sd.calls))
        check(sent[:3] == ['K next 1', 'E media 16 hu_seek_next', 'K next 0'] and 'E exit 36 ccp_back' in sent,
              'media K lines + E lines', repr(sent))
        lines = open(os.path.join(td, 'keys.txt')).read()
        check('code=36 name=ccp_back value=1 class=exit' in lines and 'class=media:next' in lines, 'keys.txt lines')
        # engage waits for a held key (held twice, then free)
        r2, w2 = os.pipe()
        os.set_blocking(r2, False)
        sd2 = ScriptedDev(r2, [[37], [37], []])
        wt2 = K.Watcher(os.path.join(tmp), K.default_policy(), devices={'buttons': sd2}, log=lambda m: None,
                        keys_path=os.path.join(tmp, 'k2.txt'))
        wt2.engage()
        check(sd2.calls == ['pressed', 'pressed', 'pressed', 'grab1'], 'engage waits for key-up', repr(sd2.calls))
        wt2.release()
        # strict swallows unknown; pipe listen-only; external exit; rotation lines
        td3 = os.path.join(tmp, 't3')
        os.makedirs(td3)
        r3, w3 = os.pipe()
        os.set_blocking(r3, False)
        r4, w4 = os.pipe()
        os.set_blocking(r4, False)
        sent3 = []
        pol = K.default_policy()
        pol.strict = True
        wt3 = K.Watcher(td3, pol, grab=True, send=sent3.append, jog='swipe', log=lambda m: None,
                        devices={'buttons': K.InputDev(fd=r3, role='buttons'), 'encoders': K.InputDev(fd=r4, role='encoders')},
                        keys_path=os.path.join(td3, 'keys.txt'))
        st = wt3.engage()
        check(st == {'buttons': 'unsupported', 'encoders': 'unsupported'}, 'pipe grab unsupported -> listen-only', repr(st))
        os.write(w3, ev(1, 200, 1) + ev(1, 200, 0))
        os.write(w4, ev(2, 1, -2) + ev(2, 0, 1))
        wt3.step(0.1)
        wt3.step(0.1)
        check(common.exit_reason(td3) is None and 'E swallow 200 code200' in sent3, 'strict: unknown key swallowed', repr(sent3))
        check('J -2' in sent3 and 'R 1 -2' in sent3 and 'R 0 1' in sent3 and 'J 1' not in sent3, 'jog J/R lines', repr(sent3))
        common.request_exit(td3, 'button', 'viewer')
        check(wt3.step(0.1) is False and wt3.result == 'external', 'external exit -> released')
        # unknown exits in non-strict
        td4 = os.path.join(tmp, 't4')
        os.makedirs(td4)
        r5, w5 = os.pipe()
        os.set_blocking(r5, False)
        wt4 = K.Watcher(td4, K.default_policy(), devices={'buttons': K.InputDev(fd=r5, role='buttons')}, log=lambda m: None,
                        keys_path=os.path.join(td4, 'keys.txt'))
        os.write(w5, ev(1, 200, 1))
        res = []
        th = threading.Thread(target=lambda: res.append(wt4.run(5)))
        th.start()
        th.join(5)
        check(res == ['exit-key'] and common.exit_reason(td4) == 'key:code200', 'non-strict unknown key exits', repr(res))
        # a crash in handle_key still releases
        td5 = os.path.join(tmp, 't5')
        os.makedirs(td5)
        r6, w6 = os.pipe()
        os.set_blocking(r6, False)
        sd6 = ScriptedDev(r6, [])
        wt5 = K.Watcher(td5, K.default_policy(), devices={'buttons': sd6}, log=lambda m: None,
                        keys_path=os.path.join(td5, 'keys.txt'))

        def boom(*a):
            raise RuntimeError('bug')
        wt5.handle_key = boom
        os.write(w6, ev(1, 36, 1))
        r = wt5.run(3)
        check(r == 'error' and 'grab0' in sd6.calls, 'crash in handle_key still releases', repr((r, sd6.calls)))
        # no devices
        check(K.Watcher(td5, K.default_policy(), devices={}, log=lambda m: None).run(1) == 'no-devices', 'no devices')
        for f in (w, w2, w3, w4, w5, w6):
            os.close(f)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ------------------------------------------------------------------ 3 live
class LiveRig(object):
    """A Live15 with a simulated phone, a FIFO reader and a fake net dir."""

    def __init__(self, rep, lib, env, seconds=30.0, die_after=None, fps=250.0, loops=1, net=False):
        import x15_live as L
        self.L = L
        self.tmp = tempfile.mkdtemp(prefix='x15l')
        self.saved = dict(os.environ)
        if net:
            env = dict(env)
            env['X15_LINK_IFACE'] = 'ncm0'
            env['X15_NET_ROOT'] = os.path.join(self.tmp, 'net')
        os.environ.update(env)
        self.simdir = os.path.join(self.tmp, 'sim')
        os.makedirs(self.simdir)
        make_simdir(rep, self.simdir)
        self.out = os.path.join(self.tmp, 'out')
        os.makedirs(self.out)
        self.t = os.path.join(self.tmp, 't')
        os.makedirs(self.t)
        self.net = os.path.join(self.tmp, 'net', 'ncm0')
        os.makedirs(os.path.join(self.net, 'statistics'))
        self.carrier(None)
        L.A.LOGF = open(os.path.join(self.out, 'x8_receiver.txt'), 'w')
        self.fifo = os.path.join(self.tmp, 'video.fifo')
        os.mkfifo(self.fifo)
        self.reader = FifoReader(self.fifo)
        self.reader.start()
        store = L.X8.Store(os.path.join(self.tmp, 'state'))
        self.rx = L.Live15(self.out, store, None, None, port=0, lib=lib, tmpdir=self.t, fifo=self.fifo,
                           status=os.path.join(self.t, 'status'), touch_port=0, keys_port=0)
        self.rx.start()
        self.ph = L.SimPhone15(self.rx, self.simdir, self.out, seconds, fps=fps, loops=loops, die_after=die_after,
                               encrypt=L.dcard.Native(lib).encrypt)
        self.th = threading.Thread(target=self.ph.run)
        self.th.daemon = True
        self.th.start()
        self.u = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)

    def carrier(self, v):
        for f, val in (('carrier', v), ('operstate', 'up' if v == '1' else 'down')):
            if val is None:
                continue
            open(os.path.join(self.net, f + '.new'), 'w').write(val + '\n')
            os.rename(os.path.join(self.net, f + '.new'), os.path.join(self.net, f))
        for f in ('rx_bytes', 'tx_bytes'):
            open(os.path.join(self.net, 'statistics', f), 'w').write('100\n')

    def status(self):
        return common.read_kv(os.path.join(self.t, 'status'))

    def touch(self, line):
        self.u.sendto(line.encode('ascii'), ('127.0.0.1', self.rx.touch_port))

    def key(self, line):
        self.u.sendto(line.encode('ascii'), ('127.0.0.1', self.rx.keys_port))

    def hid(self, uid):
        return [r for (ty, u, r) in self.ph.events if ty == 'hidSendReport' and u == uid]

    def close(self):
        self.rx.stop()
        self.ph.quit = True
        self.th.join(10)
        self.reader.quit = True
        self.reader.join(2)
        try:
            self.L.A.LOGF.close()
        except Exception:
            pass
        self.L.A.LOGF = None
        os.environ.clear()
        os.environ.update(self.saved)
        shutil.rmtree(self.tmp, ignore_errors=True)


def base_env(rig_net=None, **kw):
    e = {'X15_LINK_IFACE': '-', 'X15_GUIDE': '0', 'X15_JOG': 'none'}
    for k, v in kw.items():
        e['X15_' + k] = str(v)
    return e


# ------------------------------------------------------------------ 3b stream keys: the scid sign (findings.md F18)
# Real first op-0 screen records saved on the car 2026-11-27. The phone picks the
# streamConnectionID at random as an unsigned 64-bit value and writes it as an 8-byte
# two's-complement int, so a value >= 2^63 arrives NEGATIVE from bplist ('>q'); the
# HKDF salt must use the unsigned form. The 'bad' run decrypted 0 of 212 frames on the
# car (its key came from the signed scid) and the phone dropped the USB link 20 s in;
# its saved stream decrypts 79/79 with the fixed key (verified offline, F18).
CAR_STREAMS = [
    ('73ee0ed050f1fa0757dde9b30998d8b5ebbef3f998a8bd52aa85c27ccd2b4f47', -8769591668680537158,
     # x15_20261127_145828: scid has the top bit set; 0 frames decrypted on the car
     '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'),
    ('981b648b001716855d02e3a4a9049d9e17d1d66d4108d060ec1bf1cdc8efb530', 562535608780604465,
     # x15_20261127_145446: positive scid; 2432/2432 frames decrypted on the car
     '4gAAAAAQAAA77u4e+s4FAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA'
     'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA'
     'AAAAAAAAAAAAAAAAAADegxMEWnWrTWDfhYjDLUIOFtCiwa9tOtdL2/YYjz2pp0GdKgaLcNDqNHBd'
     'z+al/9pKGfmD0os5kOUpaVZxyAnM57cVHZG7YO1QywE5PujqBE22WqXO6iQxNFqkBQ25YbZ8nERc'
     'Ty/PQNjQj8PGUl0C6J3Ot7BOM8zXA0XVJoNsIu7nKmETWmkwLshGtpKTRombOdUf4pcLKAWcCHpl'
     'R0sf44/HM3Z2Vcip4Fd9iteDuFb3cWVWYxvCrNWNPPW942oRLpx4gDQ80YK3vk/5y1MY82/Zui4B'
     '0auAAgTpHU38VmrL'),
]


def test_stream_keys_car():
    import base64 as b64mod
    import binascii
    import x15_live as L
    for shared_hex, scid, rec_b64 in CAR_STREAMS:
        rec = b64mod.b64decode(rec_b64)
        hdr, body = rec[:128], rec[128:]
        shared = bytearray(binascii.unhexlify(shared_hex))
        key = L.X8.stream_keys(shared, scid)[0]
        pt = L.X8.C.aead_decrypt(key, b'\x00' * 4 + struct.pack('<Q', 0), bytes(body), bytes(hdr))
        nal_len = struct.unpack('>I', pt[:4])[0] if pt else -1
        check(pt is not None and nal_len <= len(pt) - 4 and (pt[4] & 0x1f) == 5,
              'stream_keys decrypts the car record (scid %d)' % scid,
              'pt %s' % (pt[:8].hex() if pt else None))
        if scid < 0:
            salt = ('DataStream-Salt%d' % scid).encode('ascii')
            wrong = L.X8.C.hkdf_sha512(shared, salt, b'DataStream-Output-Encryption-Key')
            check(L.X8.C.aead_decrypt(wrong, b'\x00' * 4 + struct.pack('<Q', 0), bytes(body), bytes(hdr)) is None,
                  'the pre-fix signed salt must NOT decrypt (regression guard, findings.md F18)')


def test_native(rep, lib):
    """The receiver hands the screen stream to cpstream (docs/13 section 20.5): same bytes in the FIFO
    as the Python path, counters fed from cpstream's stats, maxFPS 30 in /info, clean stop."""
    import binascii
    import x15_live as L
    exe = os.path.join(tempfile.mkdtemp(prefix='cps'), 'cpstream')
    subprocess.check_call(['cc', '-O2', '-Wall', '-Werror', '-o', exe, os.path.join(here, 'cpstream.c'),
                           os.path.join(here, 'cpchacha.c'), '-lpthread'])
    rig = LiveRig(rep, lib, base_env(CPSTREAM=exe, NATIVE_QUEUE=300), fps=120.0)
    try:
        check(rig.rx.state.get('x15_data_plane', '').startswith('native'), 'data plane native',
              repr(rig.rx.state.get('x15_data_plane')))
        check(L.X8.info_plist()['displays'][0]['maxFPS'] == 30, 'maxFPS 30 in /info')
        check(rig.rx.state.get('x15_channel_crypto') == 'native' and L.X8.AEAD is not None, 'channel crypto native')
        k1, k2 = bytes(range(32)), bytes(range(32, 64))
        a, b = L.X8.Channel(k2, k1), L.X8.Channel(k1, k2)
        msg = b'POST /command RTSP/1.0\r\n' + b'x' * 1500       # two frames (1024-byte chunks)
        sealed = a.seal(msg)
        saved_aead, L.X8.AEAD = L.X8.AEAD, None
        try:
            ref = L.X8.Channel(k2, k1).seal(msg)
            plain = b.feed(sealed)
        finally:
            L.X8.AEAD = saved_aead
        check(bytes(sealed) == bytes(ref) and bytes(plain) == msg, 'native channel seal == pure Python, interoperable')
        check(wait(lambda: rig.status().get('state') == 'video', 10), 'native: status video', repr(rig.status()))
        check(wait(lambda: rig.rx.frames_total >= 431, 15), 'native: all frames counted from stats',
              '%d' % rig.rx.frames_total)
        check(rig.rx.last_frame_t is not None and rig.rx.frame_bytes > 6000000, 'native: frame time and bytes',
              '%r %d' % (rig.rx.last_frame_t, rig.rx.frame_bytes))
        cap = open(os.path.join(rig.simdir, 'stream.bin'), 'rb').read()
        key = L.X8.stream_keys(bytearray(binascii.unhexlify(open(os.path.join(rig.simdir, 'shared.hex')).read().strip())),
                               int(open(os.path.join(rig.simdir, 'scid')).read()))[0]
        ref, _st = L.dcard.decrypt_to_annexb(cap, bytes(key), L.dcard.Native(lib).decrypt)
        check(wait(lambda: len(rig.reader.data) >= len(ref), 10) and bytes(rig.reader.data[:len(ref)]) == ref,
              'native: FIFO bytes == Python reference', '%d vs %d' % (len(rig.reader.data), len(ref)))
        saved = os.path.join(rig.out, 'streams', 'screen_stream110_C1_10.bin')
        check(not os.path.exists(saved) or os.path.getsize(saved) <= 3072 * 1024 + 300000, 'native: capture bounded')
        n1 = len(rig.hid('1'))
        rig.touch('S 1200 700')
        tpath = os.path.join(rig.out, 'touch.txt')
        check(wait(lambda: 'S 1200 700 -> strip (not sent)' in open(tpath).read(), 2) and len(rig.hid('1')) == n1,
              'strip press logged in touch.txt, nothing to the phone')
        rig.rx.begin_exit('button')
        check(wait(lambda: rig.rx.x15_stopped, 5), 'native: receiver stops')
        check(rig.rx.native is not None and rig.rx.native.poll() is not None, 'native: cpstream gone after stop')
        check('frames 431 bad 0' in rig.rx.state.get('x15_native', ''), 'native: summary note',
              repr(rig.rx.state.get('x15_native')))
    finally:
        rig.close()


def test_live(rep, lib):
    # A: status, counters, feedback, media keys, jog swipe, finger-down rule, begin_exit
    rig = LiveRig(rep, lib, base_env(JOG='swipe'))
    try:
        check(wait(lambda: rig.status().get('state') == 'video', 10), 'status video', repr(rig.status()))
        check(wait(lambda: rig.rx.frames_total >= 431, 15), 'all frames counted', '%d' % rig.rx.frames_total)
        check(wait(lambda: rig.rx.fb_n >= 2, 6), 'feedback counted', '%d' % rig.rx.fb_n)
        s = rig.status()
        for k in ('state', 'link', 'link_down_s', 'phone', 'feedback_age', 'frame_age', 'frames', 'kbytes', 'ev_ok',
                  'ev_fail', 't_left', 'exit', 'queue', 'stalls', 'last_touch', 'guide_state', 'guide_step', 'guide_text',
                  'guide_left'):
            check(k in s, 'status key ' + k)
        check(s.get('phone') == 'ok' and float(s.get('feedback_age', '99')) < 3 and s.get('link') == 'unknown'
              and s.get('guide_state') == 'none', 'status values', repr(s))
        rig.key('K next 1')
        time.sleep(0.15)
        rig.key('K next 0')
        rig.key('K prev 1')
        time.sleep(0.15)
        rig.key('K prev 0')
        check(wait(lambda: len(rig.hid('2')) >= 4, 3) and rig.hid('2')[:4] == [bytearray([4]), bytearray([0]), bytearray([5]),
                                                                                bytearray([0])],
              'media K -> uuid 2', repr(rig.hid('2')))
        rig.key('J 2')
        check(wait(lambda: len(rig.hid('1')) >= 5, 3), 'jog swipe sent')
        want = [bytearray(L) for L in [rig.L.L14.touch_report(dn, x, y) for (dn, x, y) in common.swipe_points(2)]]
        check(rig.hid('1')[:5] == want, 'jog swipe = swipe_points', repr(rig.hid('1')))
        rig.touch('D 640 360')
        wait(lambda: rig.rx.touch_down is not None, 2)
        time.sleep(0.2)
        n1 = len(rig.hid('1'))
        rig.key('J 1')
        time.sleep(0.5)
        check(len(rig.hid('1')) == n1, 'jog ignored while a finger is down')
        rig.touch('U 640 360')
        check(wait(lambda: rig.status().get('last_touch') == '>640,360', 2), 'last_touch in status')
        inp = open(os.path.join(rig.out, 'input.txt')).read()
        check('K next 1 -> sent' in inp and 'ignored (finger down)' in inp, 'input.txt', inp[-300:])
        t0 = time.time()
        a = rig.rx.begin_exit('button')
        b = rig.rx.begin_exit('timeout')
        check(a is True and b is False, 'begin_exit idempotent')
        check(wait(lambda: rig.rx.x15_stopped and rig.rx.quit, 3), 'begin_exit ends the receiver within 3 s',
              '%.1f' % (time.time() - t0))
        check(wait(lambda: rig.status().get('state') == 'ended', 2) and rig.status().get('exit') == 'button'
              and common.exit_reason(rig.t) == 'button', 'status ended with exit button', repr(rig.status()))
        check(rig.rx.state.get('x15_exit') == 'button' and 'x15_frames' in rig.rx.state, 'x15 notes')
        hc = open(os.path.join(rig.out, 'health.csv')).read().splitlines()
        check(hc[0] == rig.L.CSV_HEAD and len(hc) >= 3, 'health.csv rows', '%d' % len(hc))
    finally:
        rig.close()

    # B: JOG=none produces nothing; link: drop shorter than the grace -> no exit; then link-lost
    rig = None
    try:
        rig = LiveRig(rep, lib, base_env(LINK_GRACE='3'), net=True)
        rig.key('J 3')
        time.sleep(0.5)
        check(rig.hid('1') == [], 'JOG=none: J sends nothing')
        rig.carrier('1')
        check(wait(lambda: rig.status().get('link') == 'up', 3), 'link up seen', repr(rig.status()))
        rig.carrier('0')
        check(wait(lambda: rig.status().get('link') == 'down', 2.5), 'link down within 2 s')
        time.sleep(1.0)
        rig.carrier('1')
        check(wait(lambda: rig.status().get('link') == 'up', 2.5), 'link back up')
        time.sleep(3.5)
        check(common.exit_reason(rig.t) is None and not rig.rx.exiting, 'short drop: no exit')
        t0 = time.time()
        rig.carrier('0')
        check(wait(lambda: common.exit_reason(rig.t) == 'link-lost', 8), 'link-lost after the grace')
        el = time.time() - t0
        check(2.5 <= el <= 6, 'link-lost timing', '%.1f s' % el)
        check(wait(lambda: rig.rx.x15_stopped, 3), 'receiver stopped after link-lost')
        check(wait(lambda: [f for f in os.listdir(rig.out) if f.startswith('forensics_1_')], 8), 'forensics_1 written')
        check('down(carrier0)' in rig.rx.state.get('x15_link', ''), 'link transitions noted', rig.rx.state.get('x15_link'))
    finally:
        if rig:
            rig.close()

    # B1b: JOG=knob sends knob HID reports on uuid 3 (wheel, back, nudge)
    rig = None
    try:
        rig = LiveRig(rep, lib, base_env(JOG='knob'))
        check(wait(lambda: rig.status().get('state') == 'video', 10), 'knob: status video')
        rig.key('J 2')
        rig.key('N back 1')
        rig.key('N back 0')
        rig.key('T 1 0')
        check(wait(lambda: len(rig.hid('3')) >= 6, 3), 'knob: reports sent on uuid 3', repr(rig.hid('3')))
        check(rig.hid('3')[:6] == [bytearray([0, 0, 0, 2]), bytearray([0, 0, 0, 0]),
                                   bytearray([4, 0, 0, 0]), bytearray([0, 0, 0, 0]),
                                   bytearray([0, 127, 0, 0]), bytearray([0, 0, 0, 0])],
              'knob: wheel + back + nudge sequence', repr(rig.hid('3')))
    finally:
        if rig:
            rig.close()

    # B2: RIDE_OUT=1 (owner, 2026-12-16): the lost link leaves link_lost, no exit request, status link-down
    rig = None
    try:
        rig = LiveRig(rep, lib, base_env(LINK_GRACE='2', RIDE_OUT='1'), net=True)
        rig.carrier('1')
        check(wait(lambda: rig.status().get('link') == 'up', 3), 'ride: link up seen', repr(rig.status()))
        rig.carrier('0')
        check(wait(lambda: os.path.exists(os.path.join(rig.t, 'link_lost')), 8), 'ride: link_lost after the grace')
        check(wait(lambda: rig.rx.x15_stopped, 3), 'ride: receiver stopped')
        check(common.exit_reason(rig.t) is None, 'ride: no exit request (the session stays)', repr(common.exit_reason(rig.t)))
        check(rig.status().get('state') == 'link-down', 'ride: status link-down, not ended', repr(rig.status().get('state')))
        check(common.describe_status(rig.status())['text'] == 'Cable connection lost - reconnecting...', 'ride: screen text')
    finally:
        if rig:
            rig.close()

    # C: a dead phone -> phone-silent
    rig = LiveRig(rep, lib, base_env(PHONE_SILENT_WARN='2', PHONE_SILENT_EXIT='4'), die_after=4.0, loops=0, fps=60.0)
    try:
        check(wait(lambda: rig.rx.fb_n >= 1, 5), 'feedback before death')
        check(wait(lambda: rig.status().get('phone') == 'silent', 9), 'phone silent warning')
        check(wait(lambda: common.exit_reason(rig.t) == 'phone-silent', 9), 'phone-silent exit', repr(common.exit_reason(rig.t)))
    finally:
        rig.close()

    # C2: RIDE_OUT=1 (2026-12-21): a silent phone is ridden out too: link_lost (phone-silent), no exit request
    rig = LiveRig(rep, lib, base_env(PHONE_SILENT_WARN='2', PHONE_SILENT_EXIT='4', RIDE_OUT='1'), die_after=4.0, loops=0,
                  fps=60.0)
    try:
        check(wait(lambda: os.path.exists(os.path.join(rig.t, 'link_lost')), 14), 'ride silent: link_lost')
        check('phone-silent' in open(os.path.join(rig.t, 'link_lost')).read(), 'ride silent: the reason in the marker')
        check(wait(lambda: rig.rx.x15_stopped, 3) and common.exit_reason(rig.t) is None,
              'ride silent: receiver ended, no exit request (the viewer stays)', repr(common.exit_reason(rig.t)))
        check(rig.status().get('state') == 'link-down', 'ride silent: status link-down', repr(rig.status().get('state')))
    finally:
        rig.close()

    # D: guide fed by touch, E and R lines; status carries guide_*
    rig = LiveRig(rep, lib, base_env(GUIDE='1', GUIDE_CAPS='seeknext,rotation', EXIT_TEST='back', FREE_USE_SECS='0',
                                     TIME_SCALE='0.25'), seconds=40)
    try:
        check(wait(lambda: rig.status().get('guide_state') == 'prompt', 8), 'guide starts after the picture',
              repr(rig.status()))
        steps = []

        def do(line, port, sid):
            check(wait(lambda: rig.status().get('guide_state') == 'prompt' and
                       rig.status().get('guide_text') == G.TEXTS[sid], 6), 'guide at ' + sid, repr(rig.status()))
            for ln in line:
                (rig.touch if port == 't' else rig.key)(ln)
            ok = wait(lambda: rig.status().get('guide_state') == 'ok', 2)
            steps.append((sid, ok))
            check(ok, 'guide detects ' + sid, repr(rig.status()))
        do(['D 640 300', 'U 640 300'], 't', 'tap_any')
        check(wait(lambda: rig.status().get('guide_text') == G.TEXTS['tap_tl'], 6), 'guide at tap_tl')
        rig.touch('D 1200 700')
        rig.touch('U 1200 700')
        time.sleep(0.4)
        check(rig.status().get('guide_state') == 'prompt', 'wrong corner not accepted', repr(rig.status()))
        do(['D 100 100', 'U 100 100'], 't', 'tap_tl')
        do(['D 1200 700', 'U 1200 700'], 't', 'tap_br')
        do(['K next 1', 'E media 16 hu_seek_next', 'K next 0'], 'k', 'seek')
        do(['R 1 1'], 'k', 'jog_turn')
        do(['E exit 36 ccp_back'], 'k', 'exit_back')
        check(rig.status().get('guide_step') == '6/6', 'guide counts N without omitted steps', repr(rig.status()))
    finally:
        rig.close()

    # E: unattended guide -> guide-end
    rig = LiveRig(rep, lib, base_env(GUIDE='1', GUIDE_CAPS='', EXIT_TEST='back', FREE_USE_SECS='20', TIME_SCALE='0.05'),
                  seconds=40)
    try:
        g = rig.rx.guide
        tot = g.total_unattended()
        check(abs(tot - (16 * 3 + 20 + 29 + 2 * 4) * 0.05) < 1e-6, 'unattended total', repr(tot))
        check(wait(lambda: common.exit_reason(rig.t) == 'guide-end', 25), 'unattended run ends with guide-end',
              repr((common.exit_reason(rig.t), rig.status())))
        check(wait(lambda: rig.rx.x15_stopped, 3), 'stopped after guide-end')
        gt = open(os.path.join(rig.out, 'guide.txt')).read().splitlines()
        check(len(gt) == 5 and all([' timeout ' in l for l in gt]), 'guide.txt all timeout', repr(gt))
    finally:
        rig.close()


# ------------------------------------------------------------------ 4 view logic
class FakeProc(object):
    def __init__(self, clock, life=None, ignore_int=False, pid=100):
        self.clock, self.life, self.ignore_int, self.pid = clock, life, ignore_int, pid
        self.t0 = clock()
        self.returncode = None
        self.signals = []

    def poll(self):
        if self.returncode is None and self.life is not None and self.clock() - self.t0 >= self.life:
            self.returncode = 1
        return self.returncode

    def send_signal(self, s):
        self.signals.append('INT' if s == 2 else s)
        if not self.ignore_int:
            self.returncode = -2

    def kill(self):
        self.signals.append('KILL')
        self.returncode = -9


def test_view(rep, lib):
    # decoder_rungs (findings.md F18 + SHIMS.md R1/R6): on the car the ladder never
    # falls back to software; the emulator guest (marker /etc/g80emu-shim) keeps it.
    check(V.decoder_rungs('auto', False) == ['mix'], 'car auto -> mix only, no software fallback')
    check(V.decoder_rungs('mix', False) == ['mix'], 'car mix -> mix only')
    check(V.decoder_rungs('xv', False) == ['xv'], 'car manual xv -> xv only (no fall to x)')
    check(V.decoder_rungs('auto', True) == ['mix', 'xv', 'x'], 'emulator auto -> full ladder')
    check(V.decoder_rungs('xv', True) == ['xv', 'x'], 'emulator xv -> xv then x')
    check(V.decoder_rungs('bogus', False) == ['mix'] and V.decoder_rungs('bogus', True) == ['mix', 'xv', 'x'],
          'unknown DECODER behaves as auto')
    # StepShots (jog-leak probe): grabs while the watched step runs, one fade grab after
    ss = V.StepShots(['jog_turn'], every=1.0, max_n=3, after_s=2.0)
    check(ss.tick('', 0.0) is None, 'shots idle before the step')
    check(ss.tick('jog_turn', 0.5) == 'jog_turn_00.xwd.gz', 'first grab at step entry')
    check(ss.tick('jog_turn', 1.0) is None, 'inside every: no grab')
    check(ss.tick('jog_turn', 1.6) == 'jog_turn_01.xwd.gz', 'second grab')
    check(ss.tick('jog_turn', 2.6) == 'jog_turn_02.xwd.gz', 'third grab')
    check(ss.tick('jog_turn', 3.6) is None, 'max_n reached: no more grabs')
    check(ss.tick('free', 4.0) is None, 'step left: fade grab not yet')
    check(ss.tick('free', 6.1) == 'jog_turn_after.xwd.gz', 'fade grab after the step')
    check(ss.tick('free', 7.0) is None, 'fade done')
    check(ss.tick('jog_turn', 8.0) == 'jog_turn_00.xwd.gz', 're-entry resets')
    ss2 = V.StepShots(['jog_turn'])
    gv = G.Guide([s for s in G.session_script(1, ('rotation',), 'back', 0) if s.id == 'jog_turn'], clock=lambda: 0.0)
    gv.start(0.0)
    check(ss2.tick(gv.view(0.0).get('id', ''), 0.0) == 'jog_turn_00.xwd.gz',
          'shots wired to the guide view id (e2e E11 regression)')
    out = []
    exits = []
    L = common.Layout()
    pr = V.PointerRouter(L, out.append, exits.append)
    pr.press(0, 0, 0.0)                         # sentinel
    pr.press(640, 336, 1.0)
    pr.motion(650, 340, 1.005)                 # coalesced (pending)
    pr.motion(660, 346, 1.010)
    pr.flush(1.030)
    pr.motion(700, 900, 1.050)                 # drags into the strip: clamped to the last video row
    pr.release(700, 900, 1.060)
    check(out == ['D 640 360', 'M 660 371', 'M 700 719', 'U 700 719'] and not exits, 'router drag/clamp', repr(out))
    check(pr.last_touch == '640,336>640,360' and pr.n['ignored'] == 1, 'router last_touch/sentinel', pr.last_touch)
    out[:] = []
    pr.press(100, 700, 2.0)                     # EXIT button
    pr.motion(110, 705, 2.1)
    pr.release(110, 705, 2.2)
    pr.press(100, 700, 3.0)
    pr.release(100, 700, 3.1)
    check([l for l in out if not l.startswith('S ')] == [] and exits == ['button'],
          'exit button once, nothing to the phone', repr((out, exits)))
    check(out == ['S 100 700', 'S 100 700'], 'strip presses reported as S lines (logged, never sent)', repr(out))
    pr2 = V.PointerRouter(L, out.append, exits.append)
    pr2.press(300, 690, 0)                      # strip but not the button
    pr2.release(100, 700, 0.1)
    check(pr2.exited is False and len(exits) == 1, 'strip press outside the button: no exit')
    pr2.press(100, 690, 0)
    pr2.release(600, 700, 0.1)                  # released outside the button: disarmed
    check(pr2.exited is False, 'release outside the button disarms')
    out[:] = []
    pr3 = V.PointerRouter(common.Layout(map_mode='crop'), out.append, exits.append)
    pr3.press(100, 600, 0)
    pr3.close()
    check(out == ['D 100 600', 'U 100 600'], 'crop mapping + lift at close', repr(out))
    # gst commands
    m = V.gst_cmd('mix', 0x1234, 1280, 672)
    xv = ' '.join(V.gst_cmd('xv', 1, 1280, 672))
    x = ' '.join(V.gst_cmd('x', 1, 1280, 672))
    check(m[-1] == 'WID=4660' and 'MixVideoDecoderH264' in m and 'videoscale' not in m, 'gst mix')
    check('ffdec_h264 ! identity name=cnt silent=true ! videoscale ! video/x-raw-yuv,width=1280,height=672 ! xvimagesink sync=false' in xv,
          'gst xv', xv)
    check(x.endswith('videoscale ! video/x-raw-yuv,width=1280,height=672 ! ffmpegcolorspace ! ximagesink sync=false'), 'gst x', x)
    # DecoderManager
    clk = FakeClock()
    r, w = os.pipe()
    spawned = []
    life = {'mix': 1.0, 'xv': 20.0, 'x': None}
    sent = []

    def spawn(rung, n, fd):
        p = FakeProc(clk, life[rung], ignore_int=(rung == 'xv'))
        spawned.append((rung, n, p))
        return p
    dm = V.DecoderManager(lambda: r, spawn, ['mix', 'xv', 'x'], sent.append, lambda m: None, clock=clk, sleep=clk.sleep)
    dm.start()
    clk.sleep(2)
    os.write(w, b'stale data')
    dm.watchdog()
    check([s[0] for s in spawned] == ['mix', 'xv'] and sent == ['K'] and dm.rungs == ['xv', 'x'], 'fast fail drops the rung',
          repr((spawned, sent, dm.rungs)))
    check(V.drain_fd(r) == 0, 'restart drained the FIFO')
    # the data plane is told first, then the FIFO is drained (docs/47 section 8): what the writer still
    # had in flight goes with the drain, and the new decoder starts on SPS/PPS + IDR
    order = []
    rk, wk = os.pipe()

    def kick():
        order.append(('kick', len(order)))
        os.write(wk, b'in flight')
        return True
    dmk = V.DecoderManager(lambda: rk, lambda rung, n, fd: FakeProc(clk, None), ['mix'], order.append,
                           lambda m: None, clock=clk, sleep=clk.sleep, kick=kick)
    dmk.start()
    t0 = clk()
    dmk.restart()
    check(order[:2] == [('kick', 0), 'K'] and V.drain_fd(rk) == 0 and clk() - t0 >= V.KICK_SETTLE_S - 1e-6,
          'restart: kick, settle, drain, then K', repr(order))
    check(V.kick_cpstream('/nonexistent') is False, 'kick_cpstream without a pid file: False')
    clk.sleep(25)
    dm.watchdog()
    check(spawned[-1][0] == 'xv' and dm.rungs == ['xv', 'x'], 'long run restarts the same rung', repr(spawned))
    for _ in range(10):
        clk.sleep(25)
        dm.watchdog()
    check(dm.starts == 6 and dm.state == 'none', 'six-start cap', '%d %s' % (dm.starts, dm.state))
    dm2 = V.DecoderManager(lambda: r, spawn, ['xv'], sent.append, lambda m: None, clock=clk, sleep=clk.sleep)
    dm2.start()
    p = dm2.proc
    t = clk()
    dm2.stop()
    check(p.signals == ['INT', 'KILL'] and clk() - t >= 3.0, 'SIGINT then SIGKILL after 3 s', repr(p.signals))
    life['x'] = None
    dm3 = V.DecoderManager(lambda: r, spawn, ['x'], sent.append, lambda m: None, clock=clk, sleep=clk.sleep)
    dm3.start()
    p = dm3.proc
    dm3.stop()
    check(p.signals == ['INT'], 'SIGINT enough', repr(p.signals))
    # stalled decoder (road trip 2026-11-29): restart() = stop + same rung, FIFO drained, K, budget reset
    sent[:] = []
    dm4 = V.DecoderManager(lambda: r, spawn, ['x'], sent.append, lambda m: None, clock=clk, sleep=clk.sleep)
    dm4.start()
    for _ in range(12):
        old = dm4.proc
        os.write(w, b'stuck bytes')
        check(dm4.restart() and old.returncode is not None and dm4.state == 'running', 'stall restart stops and starts')
        check(V.drain_fd(r) == 0, 'stall restart drained the FIFO')
    check(dm4.starts <= 2 and sent.count('K') == 12 and dm4.rung == 'x', 'stall restarts: K each, no start budget leak',
          repr((dm4.starts, sent.count('K'))))
    dm4.stop()
    check(dm4.restart() is False, 'no restart of a stopped decoder')
    ds_ = V.DecoderStall(stall_s=4.0, settle_s=8.0, gap_s=20.0)
    check(not ds_.check(100.0, 5.0, 9.0), 'stall: not in the first settle_s of a decoder')
    check(not ds_.check(100.0, 30.0, 3.9), 'stall: a slow write (< 4 s) is not a stall')
    check(not ds_.check(100.0, 30.0, 0.0), 'stall: idle writer is fine')
    check(ds_.check(100.0, 30.0, 4.0) and ds_.count == 1, 'stall: stuck 4 s -> restart')
    check(not ds_.check(110.0, 30.0, 9.0), 'stall: no second restart within gap_s')
    check(ds_.check(121.0, 30.0, 5.0) and ds_.count == 2, 'stall: again after gap_s')
    # no strip (normal use): the whole screen is video, nothing is the strip
    lay0 = common.Layout(strip_h=0)
    check(lay0.video_h == 720 and lay0.hit(1279, 719)[0] == 'video' and lay0.hit(10, 720)[0] is None,
          'strip 0: video area is 1280x720, no strip region', repr(lay0.hit(1279, 719)))
    check(lay0.to_phone(1280, 720) == (common.PHONE_W, common.PHONE_H), 'strip 0: corners map to the phone corners')
    ex = []
    rt0 = V.PointerRouter(lay0, lambda l: None, ex.append)
    rt0.press(100, 715, 0.0)
    rt0.release(100, 715, 0.1)
    check(not ex and rt0.n['D'] == 1 and rt0.n['strip'] == 0, 'strip 0: bottom rows are video, never an exit')
    os.close(r)
    os.close(w)
    # split_annexb_units and Prewarm
    tmp = tempfile.mkdtemp(prefix='x15v')
    try:
        clip = os.path.join(tmp, 'prewarm.h264')
        rc = subprocess.call([sys.executable, os.path.join(here, 'make_prewarm.py'), 'build', rep, clip],
                             stdout=open(os.path.join(tmp, 'pw.txt'), 'w'))
        check(rc == 0, 'prewarm clip builds and passes its checks', open(os.path.join(tmp, 'pw.txt')).read())
        units = V.split_annexb_units(open(clip, 'rb').read())
        check(len(units) == 33 and units[0].startswith(b'\x00\x00\x00\x01\x27') or (len(units) == 33 and (units[0][4] & 0x1f) == 7),
              'clip = 33 units starting with SPS', '%d' % len(units))
        ref = open(os.path.join(rep, 'streams', 'screen_stream110_C1_10.h264'), 'rb').read()
        check(len(V.split_annexb_units(ref)) == 431, 'v2 capture: units = frames', '%d' % len(V.split_annexb_units(ref)))
        r, w = os.pipe()
        got = bytearray()

        def rd():
            while True:
                d = os.read(r, 65536)
                if not d:
                    break
                got.extend(d)
        th = threading.Thread(target=rd)
        th.daemon = True
        th.start()
        logs = []
        pw = V.Prewarm(w, clip, 1.0, logs.append)
        pw.start()
        pw.join(5)
        os.close(w)
        th.join(2)
        check(pw.state == 'done' and 25 <= pw.units_written <= 35 and bytes(got).startswith(units[0]), 'prewarm feeds ~30/s',
              '%s %d %d' % (pw.state, pw.units_written, len(got)))
        pw2 = V.Prewarm(9999, clip, 1.0, logs.append)
        pw2.run()
        check(pw2.state == 'done' and pw2.error, 'prewarm write error ends it quietly')
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ------------------------------------------------------------------ 5 shared-file hooks
def test_hooks():
    import roleswitch as RS
    import x6_carplay as X6
    import x8_receiver as X8
    tmp = tempfile.mkdtemp(prefix='x15h')
    try:
        sf = os.path.join(tmp, 'switch_back')
        check(RS.stop_requested({}) is False and RS.stop_requested({'stop_file': sf}) is False, 'stop_requested no file')
        open(sf, 'w').close()
        check(RS.stop_requested({'stop_file': sf}) is True, 'stop_requested file')
        hlp = subprocess.run([sys.executable, os.path.join(here, 'roleswitch.py'), '--help'],
                             stdout=subprocess.PIPE).stdout.decode()
        check('--stop-file' in hlp, 'roleswitch --help lists --stop-file')
        # x6 iap2_session ends early
        t_set = time.time() + 1.0
        X6.STOP_REQUESTED = lambda: time.time() > t_set
        old = X6.A.LOGF
        X6.A.LOGF = open(os.path.join(tmp, 'x6.txt'), 'w')
        t0 = time.time()
        st = X6.iap2_session(X6._MockPhone(), X6._MockChip(), [(i * 31 + 7) & 0xFF for i in range(908)], 20.0, {})
        el = time.time() - t0
        check(el < 4 and st.get('iap2_authentication') == 'SUCCEEDED', 'x6 iap2_session leaves early', '%.1f %r' % (el, st))
        # x6 _net_phase ends early (hardware calls replaced)
        import mdns
        saved = (os.path.isdir, os.system, mdns.wait_link, mdns.MDNS, X6.LISTENER_FACTORY)
        node = X6._FakeNode()
        node.recv = lambda t: (time.sleep(t), None)[1]
        node.announce = lambda: None
        node.query = lambda *a: None
        node.register = lambda *a: None
        node.close = lambda: None

        class _Sock(object):
            def setsockopt(self, *a):
                pass
        node.sock = _Sock()

        class _Lst(object):
            count = 0

            def start(self):
                pass

            def stop(self):
                pass
        try:
            real_isdir = os.path.isdir
            os.path.isdir = lambda p: True if p.startswith('/sys/class/net/') else real_isdir(p)
            os.system = lambda c: 0
            mdns.wait_link = lambda i, t: 'fe80::1'
            mdns.MDNS = lambda i: node
            X6.LISTENER_FACTORY = lambda port, od, st: _Lst()
            X6.DEVICE_ID = '02:00:00:00:00:01'
            t_set = time.time() + 1.0
            t0 = time.time()
            stn = {}
            X6._net_phase(tmp, 20, stn, None)
            el = time.time() - t0
            check(el < 4, 'x6 _net_phase leaves early', '%.1f %r' % (el, stn))
        finally:
            os.path.isdir, os.system, mdns.wait_link, mdns.MDNS, X6.LISTENER_FACTORY = saved
            X6.DEVICE_ID = None
            X6.STOP_REQUESTED = None
        X6.A.LOGF.close()
        X6.A.LOGF = old
        # x8: request_hook and run() wiring of STOP_REQUESTED
        X8.A.LOGF = open(os.path.join(tmp, 'x8.txt'), 'w')
        rx = X8.Receiver(os.path.join(tmp, 'out'), X8.Store(os.path.join(tmp, 'st')), None, None, port=0)
        seen = []

        def hook(m, p, pl):
            seen.append((m, p))
            raise RuntimeError('hook bug must not matter')
        rx.request_hook = hook
        rx.start()
        ph = X8._Phone(rx.port)
        stc, b = ph.req('POST', '/feedback')
        stc2, b2 = ph.req('GET', '/info')
        check(seen == [('POST', '/feedback'), ('GET', '/info')] and stc == 200 and stc2 == 200, 'x8 request_hook', repr(seen))
        ph.s.close()
        rx.stop()
        ok = X8.selftest_run_wiring()
        check(ok and callable(X6.STOP_REQUESTED) and X6.STOP_REQUESTED() is True, 'x8 run() sets STOP_REQUESTED = rx.quit')
        X6.STOP_REQUESTED = None
        X8.A.LOGF = None
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ------------------------------------------------------------------ 6 make_sd
def test_make_sd(rep):
    tmp = tempfile.mkdtemp(prefix='x15sd')
    try:
        card = os.path.join(tmp, 'card')
        env = dict(os.environ)
        env['X15_IN_TEST'] = '1'
        r = subprocess.run(['bash', os.path.join(here, 'make_sd.sh'), card, '--simulate'], stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, env=env)
        check(r.returncode == 0, 'make_sd --simulate', r.stdout.decode()[-800:])
        d = os.path.join(card, 'g80x15')
        need = ['x15_common.py', 'x15_keys.py', 'x15_live.py', 'x15_view.py', 'x15_guide.py', 'x15_osd.py', 'x15_preflight.py',
                'x15_ask.py', 'x14_live.py', 'x8_receiver.py', 'x6_carplay.py', 'cp_crypto.py', 'bplist.py', 'x8_offline.py',
                'iap2auth.py', 'osd.py', 'dcard.py', 'xraise.py', 'cpchacha.c', 'cpchacha.o', 'cpstream.o', 'roleswitch.py', 'g80usb.py',
                'mdns.py', 'config.txt', 'keymap_car.txt', 'learned_car.txt', 'prewarm.h264', 'SIMULATE', 'sim/stream.bin', 'sim/shared.hex', 'sim/scid',
                'state/setup_codes.txt']
        miss = [f for f in need if not os.path.exists(os.path.join(d, f))]
        miss += [f for f in ('AppUpgrade', '.lge.upgrade.xml', '2017_G80_9_2_in_touch_USA.ver') if not os.path.exists(os.path.join(card, f))]
        check(not miss, 'card files', repr(miss))
        check(subprocess.call(['bash', '-n', os.path.join(card, 'AppUpgrade')]) == 0, 'bash -n AppUpgrade')
        check(subprocess.call([sys.executable, os.path.join(here, 'make_prewarm.py'), 'check', os.path.join(d, 'prewarm.h264')],
                              stdout=subprocess.DEVNULL) == 0, 'card prewarm clip checks')
        cc = subprocess.run(['bash', os.path.join(here, 'config_check.sh'), os.path.join(d, 'config.txt'),
                             os.path.join(card, 'AppUpgrade')], stdout=subprocess.PIPE).stdout.decode()
        eff = common.parse_kv(cc)
        want = {'X15_HOLD': '300', 'X15_PREFLIGHT': '1', 'X15_PREWARM': '1', 'X15_PREWARM_SECS': '4', 'X15_PREWARM_SETTLE': '8',
                'X15_DECODER': 'auto', 'X15_STRIP_H': '48', 'X15_VIDEO_MAP': 'scale', 'X15_JOG': 'none', 'X15_JOG_AXIS': 'v',
                'X15_KEYS_GRAB': '1', 'X15_LINK_GRACE': '6', 'X15_PHONE_SILENT_WARN': '8', 'X15_PHONE_SILENT_EXIT': '25',
                'X15_GUIDE': '1', 'X15_FREE_USE_SECS': '20', 'X15_EXIT_TEST': 'rotate', 'X15_ASK': '1', 'X15_TIME_SCALE': '1.0',
                'X15_JOG_EXIT': 'auto', 'X15_JOG_EXIT_DETENTS': '10', 'X15_NATIVE': '1', 'X15_NATIVE_QUEUE': '4',
                'X15_MAX_FPS': '30', 'X15_STRIP_ARGB': '0', 'X15_MODE': 'normal', 'X15_MODE_DEFAULT': 'normal',
                'X15_NORMAL_HOLD': '0', 'X15_LOG_SECS': '600', 'X15_PERSIST': '1', 'X15_KEYS_PASS': 'listen'}
        check(all([eff.get(k) == v for k, v in want.items()]) and 'note:' not in cc, 'config.txt defaults via the launcher loop',
              cc)
        bad = os.path.join(tmp, 'bad.txt')
        open(bad, 'w').write('HOLD=5000\nTIME_SCALE=0.05\nDECODER=gpu\nGUIDE=0\nSTRIP_H=64\nEVIL=$(reboot)\n')
        cc = subprocess.run(['bash', os.path.join(here, 'config_check.sh'), bad], stdout=subprocess.PIPE).stdout.decode()
        eff = common.parse_kv(cc.replace('note: ', '#'))
        check(eff.get('X15_HOLD') == '300' and eff.get('X15_TIME_SCALE') == '1.0' and eff.get('X15_DECODER') == 'auto'
              and eff.get('X15_GUIDE') == '0' and eff.get('X15_STRIP_H') == '64' and "unknown key 'EVIL'" in cc,
              'config invalid values fall back', cc)
        r = subprocess.run(['bash', os.path.join(here, 'make_sd.sh'), os.path.join(repo, 'build', 'images', 'excursion15_sd'),
                            '--simulate'], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env)
        check(r.returncode != 0 and b'refusing' in r.stdout, 'make_sd refuses --simulate into the car folder')
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ------------------------------------------------------------------ 7 lint
def test_lint():
    import py26_lint
    bad = ("x = {1, 2}\ny = {k: 1 for k in x}\nz = {k for k in x}\nwith open('a') as f, open('b') as g:\n    pass\n"
           "s = '{} {}'.format(1, 2)\nimport argparse\nfrom collections import OrderedDict\nm = memoryview(b'')\n"
           "h = b'x'.hex()\nq = f'{x}'\nfrom subprocess import check_output\n"
           "def f():\n    v = 1\n    def g():\n        nonlocal v\n    return g\n")
    found = [m for (ln, m) in py26_lint.check_source(bad)]
    for want in ('set literal', 'dict comprehension', 'set comprehension', 'with with several', "auto-numbered",
                 'argparse', 'OrderedDict', 'memoryview', '.hex()', 'f-string', 'check_output', 'nonlocal'):
        check([f for f in found if want in f], 'lint finds ' + want, repr(found))
    check(py26_lint.check_source("s = '{0} {1}'.format(1, 2)\nt = '%s' % 1\n") == [], 'lint accepts 2.6 code')
    tmp = tempfile.mkdtemp(prefix='x15lint')
    try:
        p = os.path.join(tmp, 'bad.py')
        open(p, 'w').write(bad)
        rc = subprocess.call([sys.executable, os.path.join(guide_dir, 'py26_lint.py'), p], stdout=subprocess.DEVNULL)
        check(rc != 0, 'lint fails a bad sample')
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    on_car = [os.path.join(root, f) for f in ('cp_proto.py', 'cp_app.py', 'cp_engine.py', 'cp_view.py',
                                              'cp_hud.py', 'cp_can.py', 'cp_tp.py', 'cp_service.py')]
    on_car += [os.path.join(here, f) for f in ('x15_live.py', 'x15_view.py', 'x8_receiver.py', 'x6_carplay.py',
                                              'roleswitch.py', 'bplist.py', 'cp_crypto.py', 'dcard.py',
                                              'g80usb.py', 'iap2auth.py', 'mdns.py', 'osd.py', 'ucs.py', 'xraise.py')]
    r = subprocess.run([sys.executable, os.path.join(guide_dir, 'py26_lint.py')] + on_car, stdout=subprocess.PIPE)
    last = r.stdout.decode().strip().splitlines()[-1]
    check(r.returncode == 0 and 'PASS' in last, 'lint green on the on-car files', r.stdout.decode()[-600:])


# ------------------------------------------------------------------ 8 guide, preflight, osd, questionnaire
def test_mode():
    """Start screen: trial or normal use (MVP)."""
    import x15_ask as Q
    q = Q.MODE_QUESTION
    check(q['id'] == 'mode' and q['options'] == [G.TEXTS['mode_test'], G.TEXTS['mode_use']], 'mode question from TEXTS')
    vals = [Q.answer_value(o) for o in q['options']]
    check([Q.mode_of(v) for v in vals] == ['trial', 'normal'], 'mode answers map to trial / normal', repr(vals))
    check(Q.mode_of('no-answer') == 'normal' and Q.mode_of('', 'trial') == 'trial', 'no answer -> configured default')
    check(Q.MODE_SECS == 16.0, 'mode screen 16 s (4 s reading + 12 s touch)')
    if os.path.exists(os.path.join(here, 'AppUpgrade')):
        pol = K.load_keymap(os.path.join(here, 'keymap_car.txt'))
        check(pol.strict and {36, 37} <= pol.exit_codes and pol.media.get(16) == 'next' and pol.media.get(17) == 'prev'
              and 82 in pol.swallow, 'car keymap: BACK/HOME exit, SEEK media, push 82 swallowed, strict',
              repr((pol.exit_codes, pol.media, pol.swallow, pol.strict)))
        learned = common.parse_kv(open(os.path.join(here, 'learned_car.txt')).read())
        check(learned.get('result') == 'ok' and learned.get('push') == '82' and learned.get('back') == '36', 'car learned.txt')
        app = open(os.path.join(here, 'AppUpgrade')).read()
        check('x15_ask.py mode' in app and 'keymap_ok.txt' in app and 'X15_NORMAL_HOLD' in app, 'launcher has the mode screen')
    else:
        print('skip lab card mode checks: no AppUpgrade')


def test_log_window():
    """Normal use never ends; only the first LOG_SECS are logged (X15_LOG_UNTIL)."""
    import x15_live as L
    A = L.A
    saved = dict(os.environ)
    tmp = tempfile.mkdtemp(prefix='x15w')
    try:
        os.environ.pop('X15_LOG_UNTIL', None)
        check(common.log_until() is None and common.log_open(), 'no window: log forever')
        os.environ['X15_LOG_UNTIL'] = '%.0f' % (time.time() + 100)
        check(common.log_open() and not common.log_open(time.time() + 200), 'window: open before, closed after')
        os.environ['X15_LOG_UNTIL'] = '%.0f' % (time.time() - 1)
        p = os.path.join(tmp, 'k.txt')
        check(common.append_log(p, 'x\n') is False and not os.path.exists(p), 'append_log drops after the window')
        check(common.append_line(p, 'x\n') and os.path.exists(p), 'append_line (control files) still writes')
        logp = os.path.join(tmp, 'log.txt')
        old = (A.LOGF, A.LOG_UNTIL, A.LOG_FORCE, A._window_noted[0])
        A.LOGF = open(logp, 'w')
        A.LOG_UNTIL, A.LOG_FORCE, A._window_noted[0] = time.time() - 1, False, False
        try:
            A.log('chatter 1')
            A.log('chatter 2')
            A.log('RESULT x8_frames=5')
            A.LOG_FORCE = True
            A.log('EXIT: key:ccp_back')
        finally:
            A.LOGF.close()
            A.LOGF, A.LOG_UNTIL, A.LOG_FORCE, A._window_noted[0] = old
        t = open(logp).read()
        check('chatter' not in t and t.count('logging window over') == 1 and 'RESULT x8_frames=5' in t and 'EXIT: key' in t,
              'logger after the window: one note, RESULT and exit kept, chatter dropped', t)
        rx = L.X8.Receiver.__new__(L.X8.Receiver)
        rx.outdir, rx.state = tmp, {}
        import threading as th
        rx.lock = th.Lock()
        os.makedirs(os.path.join(tmp, 'rtsp'))
        force = A.LOG_FORCE
        A.LOG_UNTIL, A.LOG_FORCE = time.time() - 1, False
        try:
            rx.save('rtsp', 'a.bin', b'x')
            rx.add_list('k', 'v')
        finally:
            A.LOG_UNTIL, A.LOG_FORCE = None, force
        check(os.listdir(os.path.join(tmp, 'rtsp')) == [] and 'k' not in rx.state, 'receiver: no message files or lists after')
        rx.save('rtsp', 'b.bin', b'x')
        check(os.listdir(os.path.join(tmp, 'rtsp')) == ['b.bin'], 'receiver: saves without a window')
    finally:
        os.environ.clear()
        os.environ.update(saved)
        shutil.rmtree(tmp, ignore_errors=True)


def test_guide():
    for k, t in G.TEXTS.items():
        check(len(t) <= 60 and len(t.split()) <= 8, 'R1 text %s' % k, t)
    m = G.matches
    check(m('touch', {'kind': 'touch', 'px': 5, 'py': 5}) and not m('touch', {'kind': 'key'}), 'detect touch')
    check(m('touch_top_left', {'kind': 'touch', 'px': 100, 'py': 100}) and
          not m('touch_top_left', {'kind': 'touch', 'px': 640, 'py': 360}), 'detect top-left (centre rejected)')
    check(m('touch_bottom_right', {'kind': 'touch', 'px': 1200, 'py': 700}) and
          not m('touch_bottom_right', {'kind': 'touch', 'px': 640, 'py': 360}), 'detect bottom-right')
    check(m('key_exit', {'kind': 'key', 'class': 'exit'}) and not m('key_exit', {'kind': 'key', 'class': 'swallow'})
          and m('key_exit', {'kind': 'exit', 'reason': 'key:ccp_back'}) and not m('key_exit', {'kind': 'exit', 'reason': 'button'}),
          'detect key_exit')
    check(m('key_media_next', {'kind': 'key', 'class': 'media', 'media': 'next'}) and
          not m('key_media_next', {'kind': 'key', 'class': 'media', 'media': 'prev'}), 'detect media next')
    check(m('key_swallow', {'kind': 'key', 'class': 'swallow'}) and m('rotation', {'kind': 'rel'}) and
          m('exit_done', {'kind': 'exit', 'reason': 'button'}) and not m('none', {'kind': 'touch'}), 'detect others')
    clk = FakeClock(0.0)
    steps = G.session_script(True, ('jogpush', 'seeknext', 'rotation'), 'back', 20)
    check([s.id for s in steps] == ['tap_any', 'tap_tl', 'tap_br', 'jog_push', 'seek', 'jog_turn', 'free', 'exit_back'],
          'full script')
    check([s.id for s in G.session_script(False, ('jogpush',), 'button', 0)] == ['tap_any', 'tap_tl', 'tap_br', 'exit_button'],
          'omitted steps')
    check(G.session_script(False, (), 'timeout', 5)[-1].secs is None, 'timeout exit test unbounded')
    g = G.Guide(G.session_script(False, (), 'back', 20), clock=clk)
    g.start(0.0)
    v = g.view(0.0)
    check(v == {'state': 'prompt', 'step': '1/5', 'id': 'tap_any', 'text': G.TEXTS['tap_any'], 'left': 16}, 'view prompt', repr(v))
    check(g.view(3.2)['left'] == 13, 'countdown falls', repr(g.view(3.2)))
    g.feed({'kind': 'touch', 'px': 1, 'py': 1}, 4.0)
    check(g.view(4.1)['state'] == 'ok' and g.view(4.1)['text'] == 'OK', 'ok shown')
    g.tick(5.4)
    check(g.view(5.4)['state'] == 'ok', 'ok lasts 1.5 s')
    g.tick(5.6)
    check(g.view(5.6)['step'] == '2/5' and g.view(5.6)['id'] == 'tap_tl' and g.view(5.6)['state'] == 'prompt',
          'advance after OK')
    g.tick(5.6 + 16.0)
    check(g.view(21.7)['state'] == 'timeout' and g.view(21.7)['text'] == G.TEXTS['skip'], 'timeout shown')
    g.tick(23.4)                                # step 2 started at 5.5 (exact OK edge), timed out at 21.5
    check(g.view(23.4)['state'] == 'timeout', 'skip lasts 2 s')
    g.tick(23.6)
    check(g.view(23.6)['step'] == '3/5' and g.res[2]['shown_at'] == 23.5, 'advance after skip (exact edge)')
    r = g.results()
    check(r[0]['outcome'] == 'detected' and r[0]['secs'] == 4.0 and r[1]['outcome'] == 'timeout' and r[2]['outcome'] == 'skipped',
          'results', repr(r[:3]))
    # unattended: exactly the sum of the step times + the skip displays
    for scale in (1.0, 0.2):
        g = G.Guide(G.session_script(False, ('rotation',), 'back', 20), time_scale=scale)
        t = 0.0
        g.start(t)
        while not g.done and t < 1000:
            t = round(t + 0.05, 2)
            g.tick(t)
        want = (16 * 3 + 14 + 20 + 29 + 2.0 * 5) * scale
        check(abs(t - want) < 0.06 and abs(g.total_unattended() - want) < 1e-6, 'unattended reaches done in the sum (scale %s)' % scale,
              '%.2f vs %.2f' % (t, want))
        check(all([x['outcome'] == 'timeout' for x in g.results()]), 'unattended all timeout')
    check('exit_back timeout shown_at=' in G.format_results(g.results()), 'format_results')
    # OSD
    pm = O.parse_message('Step 3 of 7\nPress HOME\nOK  HOME = code 37\nsmall\n')
    check(pm['header'] == 'Step 3 of 7' and pm['big'] == 'Press HOME' and pm['tone'] == 'ok' and pm['extra'] == ['small']
          and not pm['quit'], 'osd parse ok tone')
    check(O.parse_message('a\nb\nNo response - moving on\n')['tone'] == 'warn' and O.parse_message('a\nb\n12 s')['tone'] == 'dark'
          and O.parse_message('QUIT\n')['quit'] and O.parse_message('')['quit'], 'osd tones / quit')
    # questionnaire
    qs = Q.build_questions({})
    check([q['id'] for q in qs] == ['exit'], 'questions: nothing shown -> exit only')
    qs = Q.build_questions({'video_shown': '1'})
    check([q['id'] for q in qs] == ['strip', 'picture', 'exit'], 'questions: video only')
    qs = Q.build_questions({'video_shown': '1', 'touch_detected': '1', 'swallow_step': '1', 'seek_step': '1', 'exit_reason': 'x'})
    check([q['id'] for q in qs] == ['strip', 'picture', 'touch', 'swallow', 'seek', 'exit'] and len(qs) <= 6
          and len(qs) * Q.Q_SECS <= 75, 'questions: all apply, <= 6, <= 75 s')
    tmp = tempfile.mkdtemp(prefix='x15q')
    try:
        ap = os.path.join(tmp, 'answers.txt')
        clk = FakeClock(0.0)
        qz = Q.Quiz(qs, ap, clock=clk)
        qz.answer(0, 3.0)
        clk.t = 3.5
        qz.tick()
        check(qz.i == 0 and qz.phase == 'ok', 'answer shows OK for 1 s')
        clk.t = 4.1
        qz.tick()
        check(qz.i == 1 and qz.left(4.1) == 12, 'next question after OK')
        while qz.tick():
            clk.t += 0.5
        check(open(ap).read() == 'strip=yes\npicture=no-answer\ntouch=no-answer\nswallow=no-answer\nseek=no-answer\nexit=no-answer\n'
              and not os.path.exists(ap + '.new'), 'answers file (atomic, no-answer)', open(ap).read())
        check(clk.t <= 4.1 + 5 * 12 + 1, 'questionnaire timing')
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    # jog-leak probe (2026-11-27): the volume question, and the receiver's HMI log window
    qs = Q.build_questions({'video_shown': '1', 'jog_turn_step': '1'})
    check([q['id'] for q in qs] == ['strip', 'picture', 'volume', 'exit'], 'questions: volume after the jog probe')
    qs = Q.build_questions({'video_shown': '1', 'touch_detected': '1', 'swallow_step': '1', 'seek_step': '1',
                            'jog_turn_step': '1', 'exit_reason': 'x'})
    check([q['id'] for q in qs] == ['strip', 'picture', 'touch', 'swallow', 'volume', 'exit']
          and len(qs) * Q.Q_SECS <= 75, 'questions: probe on -> seek dropped, <= 6, <= 75 s')
    import x15_live as L15
    jtmp = tempfile.mkdtemp(prefix='x15jog')
    try:
        hmi = os.path.join(jtmp, 'log.log')

        class FakeLive(object):
            def __init__(self):
                self.hmi_log, self.outdir, self.jog_log_off, self.notes = hmi, jtmp, None, []

            def note(self, k, v):
                self.notes.append('%s=%s' % (k, v))
        fl = FakeLive()
        with open(hmi, 'wb') as f:
            f.write(b'before\n' * 100)
        g = G.Guide(G.session_script(0, (), 'back', 0), clock=lambda: 0.0)
        g.start(0.0)
        L15.Live15.jog_probe(fl, g, 0.0)
        check(fl.jog_log_off is None, 'jog probe: quiet before the jog_turn step')
        g2 = G.Guide([s for s in G.session_script(0, ('rotation',), 'back', 0) if s.id == 'jog_turn'],
                     clock=lambda: 0.0)
        g2.start(0.0)
        L15.Live15.jog_probe(fl, g2, 0.0)
        L15.Live15.jog_probe(fl, g2, 0.1)
        check(fl.jog_log_off is not None and fl.jog_log_off[0] == 700, 'jog probe: offset at the step, once')
        window = b'window\n' * 50          # the HMI writes while the step runs
        with open(hmi, 'ab') as f:
            f.write(window)
        L15.Live15.jog_probe_cut(fl)
        got = open(os.path.join(jtmp, 'hmi_jog_turn.txt'), 'rb').read()
        check(got == window, 'jog probe: the HMI log window from the offset', repr(got[:40]))
        check(fl.jog_log_off is None and not os.path.exists(os.path.join(jtmp, 'hmi_jog_turn.txt') + '.new'),
              'jog probe: cut once, atomic')
        L15.Live15.jog_probe_cut(fl)
    finally:
        shutil.rmtree(jtmp, ignore_errors=True)


def run_preflight(script, scale=1.0):
    """script: [(time, code)] key taps on a pipe device; returns (learned, msgs, keymap, tmp)."""
    tmp = tempfile.mkdtemp(prefix='x15p')
    r, w = os.pipe()
    os.set_blocking(r, False)
    clk = FakeClock(0.0)
    for t, code in script:
        clk.hooks.append((t, (lambda c=code: os.write(w, ev(1, c, 1) + ev(0, 0, 0) + ev(1, c, 0)))))
    msgs = []
    pf = P.Preflight(K.InputDev(fd=r, role='buttons'), msgs.append, clock=clk, sleep=clk.sleep, time_scale=scale)
    learned = pf.run()
    P.write_outputs(tmp, tmp, learned, pf.lines)
    km = open(os.path.join(tmp, 'keymap.txt')).read()
    os.close(w)
    os.close(r)
    return learned, msgs, km, tmp, pf


def test_preflight():
    if P is None:
        print('skip preflight: no x15_preflight (lab-only)')
        return
    # times: prompts start at 0, then each ends at detect + 1.5 s
    learned, msgs, km, tmp, pf = run_preflight([(1, 36), (4, 37), (7, 16), (10, 17), (13, 82), (16, 36)])
    try:
        check(learned == {'back': 36, 'home': 37, 'next': 16, 'prev': 17, 'push': 82, 'confirm': 36, 'result': 'ok'},
              'preflight learns the keys', repr(learned))
        check('exit 36' in km and 'exit 37' in km and 'media next 16' in km and 'media prev 17' in km and 'swallow 82' in km
              and 'strict 1' in km, 'preflight keymap', km)
        check(open(os.path.join(tmp, 'preflight_result')).read().strip() == 'ok' and
              os.path.exists(os.path.join(tmp, 'keymap_learned.txt')) and os.path.exists(os.path.join(tmp, '04_preflight.txt')),
              'preflight outputs')
        pol = K.load_keymap(os.path.join(tmp, 'keymap.txt'))
        check(pol.strict and pol.classify(36) == 'exit' and pol.classify(82) == 'swallow' and pol.classify(99) == 'swallow',
              'learned keymap loads strict')
        first = [m for m in msgs if m.startswith('Step 2 of 7\nPress BACK\n')]
        check(first[0].split('\n')[2] == '18 s' and first[1].split('\n')[2] == '17 s', 'step counter and falling countdown',
              repr(first[:3]))
        check([m for m in msgs if 'OK  BACK = code 36' in m], 'OK confirmation text')
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    learned, msgs, km, tmp, pf = run_preflight([])
    try:
        check(learned['result'] == 'safe' and 'strict 0' in km and [m for m in msgs if 'No response - moving on' in m],
              'preflight: no input -> safe')
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    learned, msgs, km, tmp, pf = run_preflight([(1, 36), (4, 37), (7, 16), (10, 17), (13, 82), (16, 37)])
    try:
        check(learned['result'] == 'safe' and learned['confirm'] == 37, 'preflight: confirm differs -> safe', repr(learned))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    learned, msgs, km, tmp, pf = run_preflight([(1, 36), (4, 36), (6, 37)])
    try:
        check(learned['back'] == 36 and learned['home'] == 37 and [l for l in pf.lines if 'already learned' in l or 'ignored' in l],
              'preflight: reused code ignored', repr((learned, pf.lines)))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    learned, msgs, km, tmp, pf = run_preflight([], scale=0.2)
    try:
        t = [m for m in msgs if m.startswith('Step 2 of 7')][0].split('\n')[2]
        check(t == '4 s', 'TIME_SCALE scales the preflight', t)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    tmp = tempfile.mkdtemp(prefix='x15p0')
    try:
        os.environ['X15_TIME_SCALE'] = '0.01'
        saved = K.find_device
        K.find_device = lambda role, *a: None
        try:
            P.main(tmp, tmp, os.path.join(tmp, 'msg'), sleep=lambda s: None)
        finally:
            K.find_device = saved
            del os.environ['X15_TIME_SCALE']
        check(open(os.path.join(tmp, 'preflight_result')).read().strip() == 'safe' and
              G.TEXTS['no_reader'] in open(os.path.join(tmp, 'msg')).read(), 'preflight: no device -> safe at once')
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ------------------------------------------------------------------ 2b jog-spin fallback (Durak)
def test_jog_fallback():
    tmp = tempfile.mkdtemp(prefix='x15j')
    try:
        # the pure detector
        j = K.JogExit(10, 3.0)
        res = [j.feed(1, 100.0 + i * 0.2) for i in range(10)]
        check(res == [False] * 9 + [True], 'JogExit: 10 detents within 3 s -> True on the 10th', repr(res))
        j = K.JogExit(10, 3.0)
        res = [j.feed(1, 100.0 + i * 0.5) for i in range(10)]
        check(not any(res), 'JogExit: slow turning (0.5 s apart, 4.5 s span) never fires')
        j = K.JogExit(10, 3.0)
        r1 = [j.feed(1, 100.0 + i * 0.1) for i in range(6)] + [j.feed(-1, 100.7)] + [j.feed(1, 100.8 + i * 0.1) for i in range(6)]
        check(not any(r1), 'JogExit: a reversal starts over (6 right, 1 left, 6 right never fires)')
        j = K.JogExit(10, 3.0)
        check(j.feed(10, 5.0) is True and j.feed(0, 5.1) is False, 'JogExit: one event carrying 10 detents fires; 0 is ignored')
        j = K.JogExit(10, 3.0)
        check([j.feed(-1, 50.0 + i * 0.1) for i in range(10)][-1] is True, 'JogExit: left spin fires too')
        # the watcher: encoders on a pipe, jog exit armed
        def rig(jog_exit, jog='none'):
            td = tempfile.mkdtemp(prefix='w', dir=tmp)
            r, w = os.pipe()
            os.set_blocking(r, False)
            sent = []
            wt = K.Watcher(td, K.default_policy(), grab=False, send=sent.append, jog=jog, log=lambda m: None,
                           devices={'encoders': K.InputDev(fd=r, role='encoders')}, keys_path=os.path.join(td, 'k.txt'),
                           jog_exit=jog_exit, jog_exit_detents=10, jog_exit_secs=3.0)
            return td, w, wt, sent
        td, w, wt, sent = rig(True)
        for _ in range(6):
            os.write(w, ev(2, 1, 1))
        wt.step(0.1)
        check(common.exit_reason(td) is None, 'watcher: 6 detents do not exit')
        for _ in range(5):
            os.write(w, ev(2, 1, 1))
        wt.step(0.1)
        check(common.exit_reason(td) == 'key:jog-spin' and wt.result == 'exit-key' or wt.step(0.1) is False,
              'watcher: 11 detents -> exit key:jog-spin', repr(common.exit_reason(td)))
        check(common.exit_reason(td) == 'key:jog-spin' and 'JOG-SPIN-EXIT' in open(os.path.join(td, 'k.txt')).read(),
              'watcher: jog-spin logged')
        td, w, wt, sent = rig(False)
        for _ in range(30):
            os.write(w, ev(2, 1, 1))
        wt.step(0.1)
        check(common.exit_reason(td) is None, 'watcher: jog exit off -> a long spin never exits')
        td, w, wt, sent = rig(True)
        for _ in range(30):
            os.write(w, ev(2, 2, 1))         # RRC dial (code 2), not the CCP jog
        wt.step(0.1)
        check(common.exit_reason(td) is None, 'watcher: only the CCP jog (code 1) exits')
        td, w, wt, sent = rig(True, jog='swipe')
        for _ in range(30):
            os.write(w, ev(2, 1, 1))
        wt.step(0.1)
        check(common.exit_reason(td) is None and wt.jog_exit_on is False, 'watcher: JOG=swipe disables the jog exit')
        # name-based discovery (Durak _candidates): no udev link, no sysfs ids
        dev = os.path.join(tmp, 'dev')
        os.makedirs(dev)
        for n in ('event0', 'event1', 'event2', 'event10'):
            open(os.path.join(dev, n), 'w').close()
        names = {os.path.join(dev, 'event0'): 'AT Translated Set 2 keyboard',
                 os.path.join(dev, 'event1'): 'LGE IVI MICOM Touchscreen',
                 os.path.join(dev, 'event2'): 'LGE IVI MICOM Rotary Encoders',
                 os.path.join(dev, 'event10'): 'LGE IVI MICOM Hard Buttons'}
        nof = lambda p: names.get(p, '')
        empty = os.path.join(tmp, 'nosys')
        check(K.find_device('encoders', dev, empty, nof) == os.path.join(dev, 'event2'), 'find_device by name: encoders ("rotary")')
        check(K.find_device('touch', dev, empty, nof) == os.path.join(dev, 'event1'), 'find_device by name: touchscreen')
        check(K.find_device('buttons', dev, empty, nof) == os.path.join(dev, 'event10'), 'find_device by name: buttons')
        names[os.path.join(dev, 'event10')] = 'LGE IVI MICOM Rotary Buttons'
        check(K.find_device('buttons', dev, empty, nof) is None, 'find_device by name: a rotary device is never "buttons"')
        check(K.find_device('encoders', dev, empty, lambda p: '') is None, 'find_device by name: nothing matches -> None')
        check(common.exit_hint(False) == 'BACK = exit' and 'spin JOG' in common.exit_hint(True), 'strip hint text')
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_persist():
    """2026-11-28: normal use only minimizes; the red EXIT button is the one real exit; keys are
    handed back to the car while minimized and the buttons device is never grabbed (listen)."""
    tmp = tempfile.mkdtemp(prefix='x15p')
    try:
        # classes
        pol = K.default_policy()
        pol.persist = True
        cl = pol.classify
        check(cl(36) == 'minimize' and cl(37) == 'minimize' and cl(38) == 'minimize' and cl(14) == 'minimize',
              'persist: BACK/HOME/MENU minimize', repr([cl(c) for c in (36, 37, 38, 14)]))
        check(cl(K.APP_KEYMAP['ccp_map']) == 'minimize' and cl(K.APP_KEYMAP['ccp_bluelink']) == 'minimize'
              and cl(K.APP_KEYMAP['hu_phone']) == 'minimize', 'persist: app keys minimize')
        check(cl(16) == 'media:next' and cl(64) == 'media:next' and cl(K.SYSTEM_KEYMAP['swrc_mode']) == 'system'
              and cl(K.SYSTEM_KEYMAP['swrc_mute']) == 'system' and cl(K.SYSTEM_KEYMAP['hu_tune']) == 'system',
              'persist: seek is media, steering-wheel mode/mute and tune push are system (no minimize)')
        check(cl(82) == 'jog' and cl(72) == 'jog' and cl(250) == 'minimize', 'persist: jog push/tilt, unknown = minimize')
        codes = list(K.APP_KEYMAP.values()) + list(K.SYSTEM_KEYMAP.values()) + list(K.DEFAULT_KEYMAP.values())
        check(len(codes) == len(set(codes)), 'key code tables do not overlap')
        pol0 = K.default_policy()
        check(pol0.classify(36) == 'exit' and pol0.classify(200) == 'exit', 'trial classes unchanged (persist off)')
        km = os.path.join(tmp, 'km.txt')
        open(km, 'w').write('exit 120\nsystem 121\napp 122\napp 36\nsystem 16\nstrict 1\n')
        pl = K.load_keymap(km)
        pl.persist = True
        check(pl.classify(121) == 'system' and pl.classify(122) == 'minimize' and pl.classify(36) == 'minimize'
              and pl.classify(16) == 'media:next' and pl.classify(120) == 'minimize', 'learned app/system lines',
              pl.describe())
        # ui mode file
        d0 = os.path.join(tmp, 'ui')
        os.makedirs(d0)
        check(common.get_ui_mode(d0) == 'active', 'ui mode defaults to active')
        check(common.set_ui_mode(d0, 'suspended', 'test') and common.get_ui_mode(d0) == 'suspended', 'ui mode suspended')
        check(common.set_ui_mode(d0, 'suspended', 'test') is False, 'ui mode: no change -> False')
        check(common.set_ui_mode(d0, 'active', 'test') and common.get_ui_mode(d0) == 'active', 'ui mode back to active')
        check(common.exit_hint(False, True) == 'BACK/HOME = minimize' and common.exit_hint(False) == 'BACK = exit',
              'persist strip hint')
        # watcher: buttons never grabbed (listen), encoders grabbed only while video shows
        td = os.path.join(tmp, 'w1')
        os.makedirs(td)
        r1, w1 = os.pipe()
        r2, w2 = os.pipe()
        os.set_blocking(r1, False)
        os.set_blocking(r2, False)
        clk = FakeClock()
        sb = ScriptedDev(r1, [], role='buttons')
        se = ScriptedDev(r2, [], role='encoders')
        sent = []
        wt = K.Watcher(td, K.load_keymap(os.path.join(tmp, 'none')), grab=True, send=sent.append, log=lambda m: None,
                       devices={'buttons': sb, 'encoders': se}, keys_path=os.path.join(td, 'k.txt'),
                       persist=True, pass_mode='listen', clock=clk, jog_exit=True, jog_exit_detents=10)
        wt.step(0.05)
        check(not [c for c in sb.calls + se.calls if c.startswith('grab')], 'persist: nothing grabbed before the picture shows')
        os.write(w2, ev(2, 1, 1) * 15)          # jog spin before the picture: the car's, not ours
        wt.step(0.05)
        check(common.get_ui_mode(td) == 'active' and common.exit_reason(td) is None,
              'persist: jog spin while NOT streaming is not a minimize (2026-11-28)')
        common.write_atomic(os.path.join(td, 'status'), 'state=video\n')
        clk.t += 2.0
        wt.step(0.05)
        check(se.calls.count('grab1') == 1 and 'grab1' not in sb.calls, 'persist listen: encoders grabbed at video, buttons never',
              repr((sb.calls, se.calls)))
        os.write(w1, ev(1, 16, 1) + ev(1, 16, 0) + ev(1, K.SYSTEM_KEYMAP['swrc_mode'], 1) + ev(1, 82, 1))
        wt.step(0.05)
        check(common.exit_reason(td) is None and common.get_ui_mode(td) == 'active', 'seek/system/jog keys: no minimize, no exit',
              repr(sent))
        check('K next 1' in sent, 'seek still forwarded to the phone')
        os.write(w1, ev(1, 37, 1) + ev(1, 37, 0))              # HOME
        wt.step(0.05)
        check(common.get_ui_mode(td) == 'suspended' and common.exit_reason(td) is None,
              'HOME minimizes and is never an exit', repr(common.get_ui_mode(td)))
        wt.step(0.05)
        check(se.calls.count('grab0') == 1 and wt.state['encoders'] == 'released', 'minimized: encoders given back',
              repr(se.calls))
        n = len(sent)
        os.write(w1, ev(1, 16, 1) + ev(1, 37, 1))
        os.write(w2, ev(2, 1, 1) * 15)
        wt.step(0.05)
        check(len(sent) == n and common.exit_reason(td) is None, 'minimized: keys and jog ignored', repr(sent[n:]))
        common.set_ui_mode(td, 'active', 'launcher')            # a second Update
        clk.t += 2.0
        wt.step(0.05)
        check(se.calls.count('grab1') == 2 and 'grab1' not in sb.calls, 'resumed: encoders grabbed again', repr(se.calls))
        for _ in range(11):                                     # jog spin minimizes, never exits
            os.write(w2, ev(2, 1, 1))
        wt.step(0.05)
        check(common.get_ui_mode(td) == 'suspended' and common.exit_reason(td) is None, 'jog spin minimizes', repr(sent))
        common.set_ui_mode(td, 'active', 'launcher')
        common.write_atomic(os.path.join(td, 'status'), 'state=waiting\n')
        clk.t += 2.0
        wt.step(0.05)
        wt.step(0.05)
        check(se.calls.count('grab0') == 2 and wt.held is False, 'no picture (state waiting): keys not held')
        common.request_exit(td, 'button', 'viewer')              # the red EXIT button
        check(wt.step(0.05) is False and wt.result == 'external', 'EXIT button request ends the watcher')
        # grab mode (legacy): buttons device is grabbed as well
        td2 = os.path.join(tmp, 'w2')
        os.makedirs(td2)
        r3, w3 = os.pipe()
        os.set_blocking(r3, False)
        sb2 = ScriptedDev(r3, [], role='buttons')
        wt2 = K.Watcher(td2, K.default_policy(), grab=True, log=lambda m: None, devices={'buttons': sb2},
                        keys_path=os.path.join(td2, 'k.txt'), persist=True, pass_mode='grab', clock=clk)
        common.write_atomic(os.path.join(td2, 'status'), 'state=video\n')
        clk.t += 2.0
        wt2.step(0.05)
        check(sb2.calls.count('grab1') == 1, 'persist grab mode: buttons grabbed while the picture shows', repr(sb2.calls))
        wt2.release()
        for f in (w1, w2, w3):
            os.close(f)
        # DecoderManager suspend / resume
        clk2 = FakeClock()
        r, w = os.pipe()
        spawned = []

        def spawn(rung, n, fd):
            p = FakeProc(clk2, None)
            spawned.append((rung, n, p))
            return p
        sk = []
        dm = V.DecoderManager(lambda: r, spawn, ['mix'], sk.append, lambda m: None, clock=clk2, sleep=clk2.sleep)
        dm.start()
        for _ in range(20):                                    # many cycles: the start budget is reset
            dm.suspend()
            os.write(w, b'discard me')
            check(dm.state == 'suspended' and spawned[-1][2].returncode is not None, 'suspend stops the decoder')
            check(V.drain_fd(r) == 10, 'suspended: the FIFO can be drained')
            check(dm.resume() and dm.start(), 'resume starts again')
        check(dm.state == 'running' and dm.starts <= 2 and sk.count('K') == 20, 'resume asks for a keyframe, no start budget leak',
              repr((dm.state, dm.starts, sk.count('K'))))
        dm.suspend()
        dm.suspend()
        check(dm.state == 'suspended', 'suspend twice is harmless')
        dm.stop()
        check(dm.state == 'stopped', 'stop while suspended')
        os.close(r)
        os.close(w)
        # launcher: resume handoff, no logging, RAM report (lab excursion 15 card only)
        if os.path.exists(os.path.join(here, 'AppUpgrade')):
            app = open(os.path.join(here, 'AppUpgrade')).read()
            check('persist_alive' in app and 'ui_mode' in app and 'X15_LOG_UNTIL=1' in app and 'PERSIST:1' in app,
                  'launcher has the persistence handoff and the no-logging switch')
            check(app.index('persist_alive') < app.index('mkdir -p "$OUT"'),
                  'resume handoff runs before any report folder is made')
            check('NORMAL_STRIP:0:int:0:1' in app and 'if [ "$X15_NORMAL_STRIP" != 1 ]; then export X15_STRIP_H=0; fi' in app,
                  'normal use has no strip unless NORMAL_STRIP=1 (2026-11-29)')
            check('else HINT="BACK or HOME hides it. Unplug the iPhone to end."; fi' in app,
                  'the no-strip start hint tells how to end (no red EXIT button to mention)')
        else:
            print('skip lab AppUpgrade persist checks: no AppUpgrade')
        vsrc = open(os.path.join(here, 'x15_view.py')).read()
        sv = vsrc[vsrc.index('    def suspend_view():'):vsrc.index('    def resume_view():')]
        check(sv.index('dec.suspend()') < sv.index('drop_window()'), 'suspend: decoder stopped before the window goes')
        dw = vsrc[vsrc.index('    def drop_window():'):vsrc.index('    def grab():')]
        check('win.destroy()' in dw, 'suspend destroys the window (not only hides it)')
        rv = vsrc[vsrc.index('    def resume_view():'):vsrc.index('    def close_view(')]
        check('build_window()' in rv, 'resume builds a fresh window')
        # the receiver's quiet-picture nudge: forceKeyFrame every 4 s while no frame comes, not minimized
        import x15_live as LV

        class Rx(object):
            pass
        rx = Rx()
        rx.exiting, rx.state_word, rx.last_frame_t, rx.tmpdir, rx.nudge_t, rx.nudges = False, 'video', 100.0, tmp, 0.0, 0
        calls = []
        rx.spawn = lambda fn: calls.append(fn)
        rx.request_keyframe = 'kf'
        common.set_ui_mode(tmp, 'active', 'test')
        LV.Live15.video_nudge(rx, 102.0)
        check(not calls, 'nudge: a picture 2 s old is fine')
        LV.Live15.video_nudge(rx, 105.0)
        LV.Live15.video_nudge(rx, 106.0)
        check(calls == ['kf'], 'nudge: one key frame request after 4 s quiet, not every tick', repr(calls))
        LV.Live15.video_nudge(rx, 109.5)
        check(calls == ['kf', 'kf'], 'nudge: again 4 s later')
        common.set_ui_mode(tmp, 'suspended', 'test')
        LV.Live15.video_nudge(rx, 120.0)
        check(len(calls) == 2, 'nudge: never while minimized')
        src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'x15_live.py')).read()
        check('X8.SCREEN_CAPTURE_MAX = 0' in src and 'self.audio_save_packets = 0' in src
              and src.index('X8.SCREEN_CAPTURE_MAX = 0') > src.index("env_int('NATIVE_SAVE_KB'"),
              'normal use (NATIVE_SAVE_KB=0): the Python stream path saves nothing to the RAM report')
        check(src.count('cloexec(') >= 4, 'sim phone sockets close-on-exec (no leak into cpstream)')
    finally:
        shutil.rmtree(tmp, ignore_errors=True)



def main():
    rep = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_REPORT
    sections = [('common', test_common), ('keys', test_keys), ('sckeys', test_stream_keys_car),
                ('jogfb', test_jog_fallback), ('persist', test_persist), ('mode', test_mode), ('logwin', test_log_window), ('guide', test_guide), ('preflight', test_preflight),
                ('lint', test_lint), ('hooks', test_hooks)]
    have_rep = bool(rep) and os.path.exists(os.path.join(rep, 'keys.txt'))
    lib = build_chacha_lib() if have_rep else None
    if have_rep:
        sections += [('view', lambda: test_view(rep, lib)), ('live', lambda: test_live(rep, lib)),
                     ('native', lambda: test_native(rep, lib))]
        if os.path.exists(os.path.join(here, 'make_sd.sh')):
            sections.append(('make_sd', lambda: test_make_sd(rep)))
    else:
        print('view/live/native/make_sd: skipped (no phone capture; set G80X8_REPORT)')
    for name, fn in sections:
        n = len(FAILS)
        t = time.time()
        try:
            fn()
        except Exception:
            import traceback
            traceback.print_exc()
            FAILS.append(name + ' crashed')
        print('section %-9s %s (%.1f s)' % (name, 'ok' if len(FAILS) == n else 'FAILED', time.time() - t))
    print('test_x15 %s' % ('PASS' if not FAILS else 'FAIL %r' % FAILS))
    return 1 if FAILS else 0


if __name__ == '__main__':
    sys.exit(main())
