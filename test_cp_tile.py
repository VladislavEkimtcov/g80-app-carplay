#!/usr/bin/env python3
"""Host tests of the CarPlay tile in Home > Media (cp_tile.py and its supervisor in cp_service.py; spec 80 section 13).

    python3 test_cp_tile.py             CP_TEST_PY=python2.7: the helper's stand-in under Python 2

The menu, the bus and mount are stand-ins; tile_emulator_e2e.sh runs the real ones. Exit 0 = all pass.
"""
import os
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import cp_service as S  # noqa: E402
import cp_tile as T  # noqa: E402

PY = os.environ.get('CP_TEST_PY') or sys.executable
N = {'ok': 0, 'bad': 0}


def check(name, cond, detail=''):
    N['ok' if cond else 'bad'] += 1
    print('%s %s%s' % ('ok  ' if cond else 'FAIL', name, '' if cond else ' ' + str(detail)))


def media(jukebox=0, **at):
    d = bytearray(60)
    struct.pack_into('<5i', d, 0, 3, 900, 60, -1080057120, -1080057120)      # as the emulator's UISM sends it
    d[28], d[52] = jukebox, 1
    for k, v in at.items():
        d[int(k[1:])] = v
    return bytes(d)


class FakeCar(object):
    def __init__(self):
        self.did, self.on, self.upd, self.who = [], set(), False, (450, 7)
        self.known, self.fail, self.text, self.looks = None, None, 'factory', 0

    def updating(self):
        return self.upd

    def menu(self):
        return self.who

    def save(self, m):
        self.did.append('save')

    def known_media(self):
        self.looks += 1
        return self.known

    def event(self, eid, data):
        self.did.append('%d:%d' % (eid, bytearray(data)[28]))

    def lay_label(self, who):
        self.did.append('label')
        self.t += 2                       # the menu takes its time
        if self.fail != 'label':
            self.text = 'ours'
        return 'no' if self.fail == 'label' else None

    def lay_icons(self):
        self.did.append('icons')
        self.on = set(T.ICONS)
        return 'no' if self.fail == 'icons' else None

    def lift(self):
        self.on = set()
        self.did.append('lift')

    def label_left(self):
        return self.text != 'factory'

    def factory_label(self):
        self.text = 'factory'
        self.did.append('factory')

    def take(self):
        d, self.did = self.did, []
        return d


def new(known=None):
    car, said = FakeCar(), []
    car.known = known
    t = T.Tile(car, said.append, lambda: car.t)
    step = t.step

    def at(now):
        car.t = now
        step(now)
    t.step = at
    return car, said, t


def test_tile():
    car, said, t = new()
    t.step(0)
    check('nothing wanted: nothing done', car.take() == [])
    t.want = True
    t.step(1), t.step(2), t.step(3)
    check('no list of sources yet: nothing done, the log read once', car.take() == [] and car.looks == 1, car.looks)
    t.step(1 + T.LOOK_S)
    check('and again later', car.looks == 2)
    t.on_media(media())
    t.step(30)
    check('shown: text, pictures, then the car\'s own list with one byte changed',
          car.take() == ['save', 'lift', 'label', 'icons', '900:1'] and t.shown and said[-1] == 'log shown', said)
    t.on_tap(32.5)
    check('the menu\'s own "tap" right after the tile appears is not the owner\'s', 'tap' not in said)
    t.on_tap(34)
    t.on_tap(34.4)
    check('a tap is told once', said.count('tap') == 1)
    t.on_media(media(a22=1))
    t.step(34.5)
    check('the car sent its list again: ours after it, with its new content', car.take() == ['save', '900:1']
          and bytearray(t.media)[22] == 1)
    t.on_media(media())
    t.step(34.6)
    check('not faster than RESEND_S', car.take() == ['save'])
    t.step(35)
    check('then sent', car.take() == ['900:1'])
    t.on_tap(35.5)
    check('no tap is believed right after a resend', said.count('tap') == 1)
    t.on_language()
    car.who = (450, 22)
    t.step(40)
    check('another language: text laid again', car.take() == ['lift', 'label', 'icons', '900:1'] and t.label == (450, 22))
    t.want = False
    t.step(41)
    check('iPhone gone: pictures off, tile hidden, no text reload', car.take() == ['lift', '900:0'] and not car.on)
    t.want = True
    t.step(42)
    check('back: the text is still there', car.take() == ['lift', 'icons', '900:1'])
    car.upd = True
    t.step(43)
    check('card update: overlays off FIRST, then tile and text back', car.take() == ['lift', '900:0', 'factory'] and not car.on)
    t.step(44)
    check('nothing while it runs', car.take() == [])
    car.upd = False
    t.step(45)
    check('shown again after it', car.take() == ['lift', 'label', 'icons', '900:1'])
    t.on_media(media(1))
    t.step(46)
    check('music on the Jukebox: all given back, its tile not hidden', car.take() == ['save', 'lift', 'factory'] and not t.shown)
    t.step(47)
    t.on_tap(50)
    check('and it stays the car\'s', car.take() == [] and said.count('tap') == 1)
    t.on_media(media())
    t.step(51)
    check('Jukebox emptied: ours again', car.take()[-1] == '900:1')
    t.clear()
    check('the end: everything back', car.take() == ['lift', '900:0', 'factory'])

    for what in ('label', 'icons'):
        car, said, t = new(media())
        t.want, car.fail = True, what
        t.step(0)
        check('%s fails: nothing stays, no tile' % what, not car.on and car.text == 'factory' and not t.shown
              and '900:1' not in car.take(), said)
        t.step(1), t.step(2), t.step(3)
        check('%s fails: given up after %d' % (what, T.MAX_FAILS), t.fails == T.MAX_FAILS)
    car, said, t = new(media())
    t.want, car.who = True, (450, 12)
    t.step(0)
    check('a language without a text file: no tile', not t.shown and car.take() == ['lift'][:0], said)
    car.who = None
    t.step(1)
    check('no menu: no tile', not t.shown)
    t.on_media(b'\0' * 56)
    check('a list of another size is never used', t.media == media())
    car, said, t = new(media())
    t.want, car.upd = True, True
    t.step(0)
    check('never shown during a card update', '900:1' not in car.take() and not car.on)


LINE = 'Dec 22 07:04:25 localhost AppHomeMenu[%d]:  High      :: %s'


def block(pid, juke=0, ipod=0, disc=0, pandora=None, nature=1):
    s = lambda n, dev, v, p, a: 'SetMediaContentStatus :: [MEDIA] nSource = %d Device = %s Device = 9 ' \
        'bDeviceConnected = 1 bVideo = %d bPhoto = %d bAudio = %d' % (n, dev, v, p, a)
    u = 'updateMediaMenuIcons :: pData->tMediaEnable.%s = %d'
    out = ['updateMediaMenuIcons :: --->', s(6, 'FM', 0, 0, 1), s(1, 'Jukebox', 0, 0, juke),
           'updateMediaMenuIcons :: ---bNatureAudio = %d (Compiled at 03:02:07 Jul  6 2023)' % nature,
           u % ('bUSB1Connected', 1), s(15, 'USB1', 1, 0, 1), u % ('bUSB2Connected', 0), u % ('bIPod1Connected', ipod)]
    out += [s(17, 'IPOD1', 0, 0, 1)] * ipod
    out += ['updateMediaMenuIcons :: PANDORA1 = %d' % pandora, 'updateMediaMenuIcons :: AHA1 = 1'] if pandora is not None else []
    out += [u % ('bIPod2Connected', 0), u % ('bDISCInserted', disc)] + [s(20, 'DVD Video', 1, 0, 0)] * disc
    out += [u % ('bAUX1Connected', 0), s(3, 'Bluetooth', 0, 0, 1),
            'updateMediaMenuIcons :: m_nConnectedDevice = 0, m_nAutoplayAppID = -1, frontViewName = Home']
    return '\n'.join([LINE % (pid, x) for x in out]) + '\n'


def test_log():
    t = T.template_from_log
    d = bytearray(t(block(450) + 'x\n' + block(450, disc=1), 450) or b'')
    want = dict([(20, 1), (24, 1), (27, 1), (31, 1), (32, 1), (45, 1), (52, 1), (56, 2)])
    check('the newest list in the log, byte by byte', len(d) == 60 and dict([(i, d[i]) for i in range(20, 60) if d[i]]) == want,
          dict([(i, v) for i, v in enumerate(d) if v]))
    check('it is one we would take', T.media_ok(bytes(d)))
    check('another menu process (an earlier boot): not used', t(block(450), 451) is None)
    check('cut off at its end: the one before', bytearray(t(block(450) + block(450, juke=1)[:-120], 450))[28] == 0)
    check('nothing there', t('', 450) is None)
    check('iPod without its Pandora / Aha words: not guessed', t(block(450, ipod=1), 450) is None)
    d = bytearray(t(block(450, ipod=1, pandora=1), 450))
    check('iPod with them', (d[22], d[37], d[46], d[49]) == (1, 1, 1, 1))
    check('one line missing: not used', t(block(450).replace('bAUX1Connected', 'x'), 450) is None)
    check('music on the Jukebox is seen', bytearray(t(block(450, juke=1), 450))[28] == 1)


MOUNT = r'''import os, sys
p = os.environ['CP_TILE_MOUNTS']
a = [x for x in sys.argv[2:] if not x.startswith('-')]
L = open(p).read().splitlines()
if sys.argv[1] == '/bin/mount':
    L.append('tmpfs %s tmpfs rw 0 0' % a[1])
else:
    i = max([k for k, x in enumerate(L) if x.split()[1] == a[0]])
    del L[i]
open(p, 'w').write('\n'.join(L) + '\n')
'''
HELPER = r'''import os, sys, subprocess
sys.path.insert(0, sys.argv[1])
import cp_tile as T
say = T.say
say('log up %d %s' % (os.getpid(), ' '.join(sorted(x for x in os.listdir(sys.argv[1]) if x[-4:] != '.pyc'))))
while 1:
    l = sys.stdin.readline()
    if not l: break
    say('log got ' + l.strip())
    if l == 'want 1\n':
        T.sudo(['/bin/mount', '-n', '--bind', 'x', T.TARGETS[0]]); say('tap')
    if l == 'want 0\n': T.lift()
if not os.path.exists(sys.argv[1] + '/../hang'): T.lift()
else:
    import time; time.sleep(60)
'''


def test_service():
    d = tempfile.mkdtemp()
    mounts, app = os.path.join(d, 'mounts'), os.path.join(d, 'app')
    os.makedirs(app + '/lib'), os.makedirs(app + '/data/tile')
    for f in ('cp_tile.py', 'cp_app.py', 'cp_proto.py'):
        shutil.copy(os.path.join(HERE, f), app + '/lib')
    shutil.copy(os.path.join(HERE, 'lib', 'cp_clock.py'), app + '/lib')
    open(app + '/lib/qm_patch.py', 'w').close()
    for i in T.ICONS:
        open(app + '/data/tile/' + i, 'w').close()
    base = 'rootfs / rootfs rw 0 0\ntmpfs /tmp tmpfs rw 0 0\n'
    open(mounts, 'w').write(base)
    open(d + '/m.py', 'w').write(MOUNT)
    open(d + '/h.py', 'w').write(HELPER)
    os.environ['CP_TILE_MOUNTS'], os.environ['CP_TILE_SUDO'] = mounts, '%s %s/m.py' % (PY, d)
    log = S.SvcLog('')
    text = lambda: '\n'.join(log.pending)

    def run(sup, secs, until, *a):
        end, tapped = time.time() + secs, False
        while time.time() < end:
            tapped = sup.tick(time.time(), *a) or tapped
            if until():
                return tapped
            time.sleep(0.02)
        return tapped
    try:
        open(mounts, 'a').write('tmpfs %s tmpfs rw 0 0\n' % T.TARGETS[1])
        sup = S.TileSupervisor(app, d + '/ram', log, '%s %s/h.py' % (PY, d))
        sup.tick(0, False, False, False)
        check('first look: overlays of a killed run are taken off, even with the switch off', T.mounts() == [], T.mounts())
        check('switch off: no helper', sup.proc is None)
        run(sup, 5, lambda: 'got want' in text(), True, False, False)
        check('switch on, no iPhone: the helper runs from RAM and is told so', 'got want 0' in text()
              and 'cp_app.py cp_clock.py cp_proto.py cp_tile.py icon_2dep_juke_audio_f.png' in text(), text())
        tapped = run(sup, 5, lambda: T.mounts(), True, True, False)
        tapped = run(sup, 5, lambda: tapped, True, True, False) or tapped
        check('iPhone there: shown, and a tap comes through', T.mounts() == [T.TARGETS[0]] and tapped)
        now = time.time()
        sup.tick(now + S.TILE_HIDE_S - 2, True, False, False)
        check('iPhone away for a moment (CarPlay starts or ends): it stays', sup.sent is True)
        sup.tick(now + S.TILE_HIDE_S + 2, True, False, False)
        check('away for good: hidden', sup.sent is False)
        run(sup, 5, lambda: T.mounts(), True, True, False)
        t0 = time.time()
        sup.tick(time.time(), True, True, True)
        check('card update: the helper has ended and nothing is laid over the car, in %.1f s' % (time.time() - t0),
              sup.proc is None and T.mounts() == [] and time.time() - t0 < 2)
        run(sup, 0.3, lambda: False, True, True, True)
        check('none while it runs', sup.proc is None)
        run(sup, 5, lambda: T.mounts(), True, True, False)
        check('back after it', T.mounts() == [T.TARGETS[0]])
        os.kill(sup.proc.pid, signal.SIGKILL)
        run(sup, 5, lambda: sup.proc is None, True, True, False)
        check('the helper killed: its overlays are taken off here', T.mounts() == [] and sup.fails == 1, T.mounts())
        sup.retry_at = 0
        run(sup, 5, lambda: T.mounts(), True, True, False)
        open(d + '/ram/hang', 'w').close()
        S.TILE_STOP_S = 0.3
        sup.stop('test')
        check('a helper that hangs is stopped and cleaned up after', T.mounts() == [] and sup.proc is None)
        os.remove(d + '/ram/hang')
        shutil.rmtree(app + '/data/tile')
        sup.fails = 0
        for _ in range(8):
            sup.retry_at = 0
            sup.tick(time.time(), True, True, False)
        check('cannot start: three tries, then off', sup.fails == S.TILE_MAX_FAILS and sup.proc is None)

        # the service killed as the launcher does it when the card is pulled: its whole process group
        os.makedirs(app + '/data/tile')
        open(d + '/svc.py', 'w').write(
            "import sys, time, os\nos.setpgid(0, 0)\nsys.path.insert(0, %r)\nimport cp_service as S\n"
            "s = S.TileSupervisor(%r, %r, S.SvcLog(''), %r)\nwhile 1: s.tick(time.time(), True, True, False); time.sleep(0.05)\n"
            % (app + '/lib', app, d + '/ram2', '%s %s/h.py' % (PY, d)))
        shutil.copy(os.path.join(HERE, 'cp_service.py'), app + '/lib')
        p = subprocess.Popen([PY, d + '/svc.py'])
        end = time.time() + 5
        while time.time() < end and not T.mounts():
            time.sleep(0.02)
        up = T.mounts()
        os.killpg(p.pid, signal.SIGKILL)
        p.wait()
        end = time.time() + 5
        while time.time() < end and T.mounts():
            time.sleep(0.02)
        check('card pulled (the service\'s group killed): the helper lives on to put everything back', up and T.mounts() == [],
              (up, T.mounts()))
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_say():
    # the service dies while the helper still has something to say: the clean-up behind it must run
    code = ("import sys, time; sys.path.insert(0, %r); import cp_tile as T; time.sleep(0.5)\n"
            "class D(object):\n    def __getattr__(self, n): return lambda *a, **k: None\nsys.modules['dbus'] = D()\n"
            "T.lift = lambda *a: ['x']\nc = T.Car('/', None)      # no bus: the event fails, and says so\n"
            "c.lift()\nc.event(8, b'')\nT.say('log x')\n"
            "sys.stderr.write('went on')" % HERE)
    p = subprocess.Popen([PY, '-c', code], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    p.stdout.close()
    err = p.stderr.read().decode()
    p.wait()
    check('nobody listens any more: the clean-up goes on', err == 'went on' and p.returncode == 0, err)


def test_files():
    src = open(os.path.join(HERE, 'cp_tile.py')).read()
    check('only the seven menu files can ever be covered', len(T.TARGETS) == 7
          and all([p.startswith(('/app/share/images/AppHome/2dep/icon_2dep_juke_audio_', '/app/share/AppHomeMenu/localization/'))
                   for p in T.TARGETS]))
    check('no remount and no write to a factory path in the helper', 'remount' not in src and "open(dst, 'w" not in src)
    check('mounted_targets: ours only', T.mounted_targets('a / b\ntmpfs %s tmpfs rw 0 0\nx /app/share y\n' % T.TARGETS[2]) == [T.TARGETS[2]])
    check('language event: 24 bytes, the language at 20', T.lang_payload(22)[20:] == b'\x16\0\0\0' and len(T.lang_payload(7)) == 24)


def test_picture():
    """The play mark lies in the turned front: measured in the finished picture, not in the code that draws it."""
    try:
        from PIL import Image, ImageChops, ImageDraw
    except ImportError:
        print('skip the picture: no Pillow for this Python')
        return
    import make_icon as M
    k = 3                                                # the 109 px state, three times as large
    x0, y0, x1, y1 = box = [k * v for v in (21, 20, 82, 89)]
    im = M.tile(109 * k, box, M.BLUE).convert('RGB')
    white = ImageChops.darker(ImageChops.darker(*im.split()[:2]), im.split()[2]).point(lambda v: 255 if v > 150 else 0)
    ImageDraw.floodfill(white, (int(x0 + 0.5 * (x1 - x0)), (y0 + y1) // 2), 128)      # the play mark, without the ring
    px = white.load()
    pts = [(x, y) for x in range(im.size[0]) for y in range(im.size[1]) if px[x, y] == 128]
    left, right = min(pts)[0], max(pts)[0]
    col = lambda x: [q[1] for q in pts if q[0] == x]
    top, low = min([q[1] for q in pts]), max([q[1] for q in pts])
    high = low - top + 1.0
    # an equal-sided mark with these round corners, then made narrower as the front itself is at that place
    flat = (M.PLAY_H * 3 ** 0.5 + 2 * M.PLAY_R) / (2 * M.PLAY_H + 2 * M.PLAY_R)
    turn = M.TURN * (x1 - x0) / float(y1 - y0) / (1 - 0.5 * 1.75 * M.LEAN)
    ratio = (right - left + 1) / high
    check('the play mark is as much narrower as the turned front is', abs(ratio / (flat * turn) - 1) < 0.045,
          (ratio, flat * turn))
    check('and clearly narrower than one that faces the viewer', ratio < 0.88 * flat, (ratio, flat))
    rows = range(int(top + 0.2 * high), int(low - 0.2 * high))                         # without the round corners
    edge = [min([q[0] for q in pts if q[1] == y]) for y in rows]
    check('its left edge is parallel to the front\'s upright edges', max(edge) - min(edge) <= 1, edge)
    tip = sum(col(right)) / float(len(col(right)))
    mid = sum(col(left)) / float(len(col(left)))
    slope = (tip - mid) / (right - left)
    up, down = -M.LEAN * (y1 - y0) / (x1 - x0), 0.75 * M.LEAN * (y1 - y0) / (x1 - x0)
    check('its axis runs between the front\'s top and bottom edges', up < slope < down, (up, slope, down))
    far = 1 - 1.75 * M.LEAN
    seen = lambda u: x0 + (x1 - x0) * u * far / (u * far + 1 - u)      # a place across the flat front, in perspective
    ring = [x for x in range(int(x0 + 0.08 * (x1 - x0)), left) if px[x, int(mid)] == 255][0]
    want = seen(M.MARK_X - 0.315 * M.TURN)
    check('the ring is a circle made narrower with the front', abs(ring - want) <= k, (ring, want))
    check('the front gets smaller to the far side as the car\'s icons do', 0.83 < far < 0.89, far)


test_files()
test_picture()
test_say()
test_tile()
test_log()
test_service()
print('%d checks, %d failed' % (N['ok'] + N['bad'], N['bad']))
sys.exit(1 if N['bad'] else 0)
