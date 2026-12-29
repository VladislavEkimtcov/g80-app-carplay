#!/usr/bin/env python3
"""Host tests for the CarPlay cartridge app (apps/specs/80_carplay.md section 8).

    python3 apps/carplay/test_carplay.py            all
    python3 apps/carplay/test_carplay.py proto      only the pure parts

1. cp_proto: g80app/1 lines, the key policy, the engine pipe, texts, auto-jump, config whitelist and the
   EngineCore phone/session state machine (no loop after a session, the post-session grace).
2. The engine for real (cp_root.sh -> RAM copy -> cp_engine.py), with fake receiver, role switch, viewer
   and ifconfig and a fake USB bus: plug-in -> session -> picture -> bg/fg reach the viewer -> jog reaches
   the receiver -> unplug -> teardown in the card's order (receiver gone, ncm0 down, THEN switch back) ->
   ended -> idle; stdin EOF mid-session tears down the same way; the excursion 15 card running = refused.
3. The adapter (cp_app.py) on a real fd-3 socketpair, headless, driving the real engine: ready, tile titles,
   BACK = back-handled then park on release, auto-jump (want-fg) after a plug-in while hidden, BACK held =
   the app ends and the engine says bye.
Exit 0 = all pass. Needs nothing from the head unit.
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
G80_PLATFORM = os.environ.get('G80_PLATFORM') or os.path.join(os.path.dirname(HERE), 'g80-platform')
sys.path.insert(0, HERE)
sys.path.insert(1, os.path.join(HERE, 'lib'))
sys.path.insert(2, os.path.join(G80_PLATFORM, 'sdk', 'python', 'g80guide'))
import cp_proto as P  # noqa: E402

try:
    import queue
except ImportError:                     # pragma: no cover
    import Queue as queue

RESULTS = {'pass': 0, 'fail': 0}
# the engine and the adapter run on the unit's Python 2.6: CP_TEST_PY=python2.7 runs them (and the fakes)
# under Python 2 here; default this Python
CHILD_PY = os.environ.get('CP_TEST_PY') or sys.executable


def check(cond, what):
    if cond:
        RESULTS['pass'] += 1
        print('ok   ' + what)
    else:
        RESULTS['fail'] += 1
        print('FAIL ' + what)


# ------------------------------------------------------------------ 1. pure parts
def test_proto():
    L = P.parse_launcher_line
    check(L('hello g80app/1 en 1280 627') == ('hello', 'en', 1280, 627), 'hello parsed')
    check(L('hello g80app/2 en 1280 627') is None and L('hello g80app/1 en x 627') is None, 'bad hello rejected')
    check(L('key jog press -3') == ('key', 'jog', 'press', -3) and L('key back long') == ('key', 'back', 'long', 0),
          'key lines parsed (signed jog, long)')
    check(L('key back pushed') is None and L('ping x') is None and L('') is None, 'bad lines rejected')
    check(L('ping 7') == ('ping', '7') and L('fg') == ('fg',) and L('quit') == ('quit',), 'ping / fg / quit')
    check(L('menu hud-clear') == ('menu', 'hud-clear') and L('menu') is None, 'menu item line (launcher 1.5.0)')

    K = P.key_action
    check(K('back', 'press', 0) == ('engine', 'knob-btn back 1')
          and K('back', 'release', 0) == ('engine', 'knob-btn back 0')
          and K('back', 'cancel', 0) == ('engine', 'knob-btn back 0')
          and K('back', 'long', 0) is None,
          'JOG=knob: BACK goes to the phone as AC Back (never parks)')
    check(K('jog', 'press', 2) == ('engine', 'jog 2') and K('jog', 'press', 99) == ('engine', 'jog 20')
          and K('tune', 'press', -3) == ('engine', 'jog -3'),
          'JOG=knob: jog/tune spin goes to the phone (clamped)')
    check(K('push', 'press', 0) == ('engine', 'knob-btn select 1')
          and K('push', 'release', 0) == ('engine', 'knob-btn select 0')
          and K('tunepush', 'press', 0) == ('engine', 'knob-btn select 1'),
          'JOG=knob: push/tunepush = select')
    check(K('up', 'press', 0) == ('engine', 'knob-tilt 0 -1')
          and K('down', 'press', 0) == ('engine', 'knob-tilt 0 1')
          and K('left', 'press', 0) == ('engine', 'knob-tilt -1 0')
          and K('right', 'press', 0) == ('engine', 'knob-tilt 1 0')
          and K('ul', 'press', 0) == ('engine', 'knob-tilt -1 0')
          and K('dr', 'press', 0) == ('engine', 'knob-tilt 1 0')
          and K('up', 'release', 0) is None,
          'JOG=knob: tilts (including diagonals like Durak) send 4-way nudges on press')
    check(K('seek+', 'press', 0) == ('engine', 'media next 1') and K('seek-', 'release', 0) == ('engine', 'media prev 0'),
          'seek = media next / prev')
    check(K('menu', 'press', 0) is None and K('home', 'press', 0) is None, 'menu / home handled by launcher / UISM')
    check(K('back', 'press', 0, 'none') == ('park',) and K('back', 'long', 0, 'none') is None
          and K('back', 'release', 0, 'none') is None and K('push', 'press', 0, 'none') is None
          and K('up', 'press', 0, 'none') is None and K('back', 'press', 0, 'swipe') == ('park',),
          'JOG=none / swipe fallback: BACK still parks, push/tilts swallowed')
    check(K('back', 'press', 0, 'knob', live=False) == ('park',)
          and K('back', 'release', 0, 'knob', live=False) == ('engine', 'knob-btn back 0')
          and K('back', 'cancel', 0, 'knob', live=False) == ('engine', 'knob-btn back 0')
          and K('back', 'press', 0, 'knob', live=True) == ('engine', 'knob-btn back 1'),
          'JOG=knob without a picture: BACK parks (no dead BACK on plug-in/ended/error); release still sent')

    E = P.parse_engine_line
    check(E('state live') == ('state', 'live', '') and E('state ended The USB link was lost.') ==
          ('state', 'ended', 'The USB link was lost.'), 'engine state lines')
    check(E('state bogus') is None and E('video') == ('video',) and E('bye') == ('bye',), 'engine video / bye / bad')
    A = P.parse_app_line
    check(A('jog -2') == ('jog', -2) and A('media next 1') == ('media', 'next', 1) and A('media up 1') is None,
          'app -> engine lines')
    check(A('knob-btn select 1') == ('knob-btn', 'select', 1) and A('knob-btn back 0') == ('knob-btn', 'back', 0)
          and A('knob-btn reset') == ('knob-btn', 'reset') and A('knob-btn foo 1') is None,
          'app -> engine: knob-btn')
    check(A('knob-tilt -1 0') == ('knob-tilt', -1, 0) and A('knob-tilt 0 0') is None and A('knob-tilt 2 0') is None,
          'app -> engine: knob-tilt')
    check(A('hud-clear') == ('hud-clear',) and A('hud-clear x') is None, 'app -> engine: hud-clear')
    check(P.receiver_key_line(('jog', 3)) == 'J 3' and P.receiver_key_line(('media', 'prev', 0)) == 'K prev 0'
          and P.receiver_key_line(('knob-btn', 'back', 1)) == 'N back 1'
          and P.receiver_key_line(('knob-btn', 'reset')) == 'N reset'
          and P.receiver_key_line(('knob-tilt', 0, -1)) == 'T 0 -1',
          'receiver key lines are the card\'s (x15_live key_loop)')
    check(len(P.title_line('x' * 90)) == len('title ') + 60 and P.title_line('') == 'title', 'title <= 60 chars')
    for w in P.ENGINE_STATES + ('starting',):
        t, main, hint, btn = P.screen_for(w)
        check(len(t) <= 60 and len(main.split()) <= 8 and len(main) <= 60, 'screen text rules for %s' % w)
    check(P.screen_for('ended')[3] == 'Start CarPlay' and P.screen_for('live')[3] is None, 'Start button only when ended')
    check(P.tile_title('live', True) == 'Live - tap to show' and P.tile_title('idle', False) == 'Plug in iPhone',
          'tile state lines')

    a = P.AutoFront(True)
    a.session_started()
    check(a.on_video(False) is True and a.on_video(True) is False, 'jump on the first picture when out of sight')
    a.user_hid()
    check(a.on_video(False) is False, 'never jump after the owner hid CarPlay')
    a.session_started()
    check(a.on_video(False) is True, 'a new plug-in re-arms the jump')
    check(P.AutoFront(False).on_video(False) is False, 'AUTO_FG=0: never')

    notes = []
    c = P.parse_config('PREWARM=0\nJOG = swipe # comment\nMAX_FPS=99\nFOO=1\nDECODER=ffmpeg\nREPORT=1\n', None, notes)
    check(c['PREWARM'] == 0 and c['JOG'] == 'swipe' and c['REPORT'] == 1, 'config values taken')
    check(c['MAX_FPS'] == 30 and c['DECODER'] == 'auto' and len(notes) == 3, 'bad / unknown config values noted, defaults kept')
    c2 = P.parse_config('PREWARM=1', c)
    check(c2['PREWARM'] == 1 and c2['JOG'] == 'swipe', 'a second file overrides the first')


def test_view_shape():
    """The phone is asked for the window's shape, not squashed 720 -> 627 (car photo 2026-12-03)."""
    import cp_view as CV
    cfg = P.parse_config('')
    check(cfg['PHONE_H'] == 0, 'PHONE_H default 0 = the window height')
    check(P.phone_height(0, 720) == 720 and P.phone_height(0, 627) == 624 and P.phone_height(720, 627) == 720
          and P.phone_height(0, 100) == 480, 'phone picture: fullscreen 720 (1:1), under the header 624, PHONE_H wins')
    check(abs(1280.0 / P.phone_height(0, 627) - 1280.0 / 627) / (1280.0 / 627) < 0.01,
          'PHONE_H auto: the phone picture has the window shape (< 1 % stretch)')
    check(P.parse_config('PHONE_H=720\n')['PHONE_H'] == 720 and P.parse_config('PHONE_H=1000\n')['PHONE_H'] == 0,
          'PHONE_H config: 720 allowed, out of range = default')
    lay = CV.hosted_layout(1280, 627, 'scale', 624)
    check(lay.hit(0, 0)[1:] == (0, 0) and lay.hit(1279, 626)[1:] == (1279, 623),
          'touch: window corners reach the 1280x624 phone corners')
    check(lay.hit(640, 313)[1:] == (640, 312), 'touch: the middle is the middle')
    check(CV.prewarm_restart('done', 624, False) and not CV.prewarm_restart('done', 624, True)
          and not CV.prewarm_restart('running', 624, False) and not CV.prewarm_restart('done', 720, False),
          'pre-warm (720 clip): one decoder restart before a 624 stream, none at 720')
    import x14_live as L14
    old = (L14.X8.SCREEN_H, L14.TOUCH_H)
    try:
        L14.X8.SCREEN_H = L14.TOUCH_H = 624
        d = L14.X8.info_plist()['displays'][0]
        check((d['widthPixels'], d['heightPixels'], d['heightPhysical']) == (1280, 624, 100),
              '/info asks the phone for 1280x624 (same px/mm)')
        check(L14.touch_report(True, 1280, 900)[3:5] == bytearray([624 & 0xff, 624 >> 8]),
              'touch HID clamps to 624')
        L14.X8.SCREEN_H = 720
        check(L14.X8.info_plist()['displays'][0]['heightPhysical'] == 115, '/info at 720 unchanged (115 mm)')
    finally:
        L14.X8.SCREEN_H, L14.TOUCH_H = old


def test_cover_text():
    """No pink screen (car photo 2026-12-05): a message over the sink's colour key until the picture is up."""
    import cp_view as CV
    g = CV.PIC_GRACE
    check(CV.cover_text({'state': 'waiting'}, True, None, 100.0) == ('warn', 'Decoder chip warming up'),
          'pre-warm running: "Decoder chip warming up" (owner wording)')
    check(CV.cover_text({'state': 'session'}, False, None, 100.0) == CV.stage_text({'state': 'session'}),
          'after the pre-warm, before any phone frame: the stage text')
    check(CV.cover_text({'state': 'video'}, False, 100.0, 100.0 + g / 2) == ('ok', CV.STARTING_TEXT),
          'first phone frame just arrived: still covered')
    check(CV.cover_text({'state': 'video'}, False, 100.0, 100.0 + g) is None,
          'PIC_GRACE after the first phone frame: the sink owns the window')
    check(CV.cover_text({'state': 'video'}, False, None, 500.0) == ('ok', CV.STARTING_TEXT),
          'video without a start time: covered, never a guess')
    check(CV.cover_text({'state': 'ended'}, False, 100.0, 500.0) == CV.stage_text({'state': 'ended'}),
          'session over: the stage text')
    check(0 < g <= 3 and 0 < CV.COVER_EVERY < 1, 'grace and repaint interval in range')
    check(all([len(t) <= CV.TEXT_MAX for t in (CV.WARMING_TEXT, CV.STARTING_TEXT)]), 'cover texts fit one line')
    src = open(os.path.join(HERE, 'cp_view.py')).read()
    check('cover_text(s, warming, since, now)' in src and "st_['built_t']" in src,
          'the viewer covers on every decoder start (resume window counted)')


def test_port_pure():
    """docs/47: the port power switch, the quiet gate before the switch back, the auto reconnect."""
    import ucs
    import roleswitch as RS

    class FakeIO(object):
        def __init__(self, mode, stuck=False):
            self.regs = {0x00: 0x05, 0x10: 0, 0x14: 0x11, 0x17: mode}
            self.writes = []
            self.stuck = stuck

        def read(self, r):
            return self.regs[r]

        def write(self, r, v):
            self.writes.append((r, v))
            if not (self.stuck and v == 0xbe):
                self.regs[r] = v
    io = FakeIO(0xbe)
    slept = []
    res = ucs.power_cycle(io, 1.0, sleep=slept.append)
    check(io.writes == [(0x17, 0xbc), (0x17, 0xbe)] and res['ok'] and slept[0] == 1.0,
          'ucs: the factory toggle (0x17 ^ 0x02 = 0xbc), off 1 s, the same mode back (%r)' % (io.writes,))
    io = FakeIO(0x00)
    res = ucs.power_cycle(io, 1.0, sleep=slept.append)
    check(io.writes == [] and not res['ok'] and 'refused' in res, 'ucs: an unknown switch value is never touched')
    io = FakeIO(0xbe, stuck=True)
    res = ucs.power_cycle(io, 0.1, sleep=slept.append)
    check(not res['ok'] and len([w for w in io.writes if w == (0x17, 0xbe)]) == 5, 'ucs: a failed restore is retried and reported')
    check(ucs.read_regs(FakeIO(0xbe)) == {'0x00': '0x05', '0x10': '0x00', '0x14': '0x11', '0x17': '0xbe'}, 'ucs: register dump')
    pi = os.path.join(tempfile.mkdtemp(), 'interrupts')
    open(pi, 'w').write('           CPU0       CPU1\n 19:     120      30   IO-APIC-fasteoi   ehci_hcd:usb1, pch_udc\n'
                        ' 20:  5 6 IO-APIC-fasteoi  eth0\n')
    check(RS.udc_irqs(pi)[0] == 150 and 'pch_udc' in RS.udc_irqs(pi)[1], 'quiet gate: pch_udc interrupts summed over CPUs')
    check(RS.udc_irqs(pi + '.none') == (None, ''), 'quiet gate: no /proc/interrupts -> None')
    clock = [0.0]

    def tick(dt):
        clock[0] += dt

    def irqs_busy_then(n_busy):
        def f():
            t = clock[0]
            return (int(t * 500) if t < n_busy else int(n_busy * 500 + (t - n_busy))), 'x pch_udc'
        return f
    g = RS.quiet_gate(8, 25, irqs=irqs_busy_then(12), clock=lambda: clock[0], sleep=tick)
    check(g['quiet'] and 12 <= g['waited'] <= 16, 'quiet gate: waits out a busy link, then switches (%r)' % (g,))
    clock[0] = 0.0
    g = RS.quiet_gate(8, 25, irqs=irqs_busy_then(1000), clock=lambda: clock[0], sleep=tick)
    check(not g['quiet'] and 24.8 <= g['waited'] <= 27, 'quiet gate: still busy at MAX -> not quiet (%r)' % (g,))
    clock[0] = 0.0
    g = RS.quiet_gate(8, 25, irqs=lambda: (None, ''), clock=lambda: clock[0], sleep=tick)
    check(g['quiet'] and 8 <= g['waited'] < 9, 'quiet gate: no interrupt line -> the minimum wait only')
    old = RS.otg_mode
    try:
        RS.otg_mode = lambda: 'device'
        r = RS.run_cycle({})
        check(not r['ok'] and 'refused' in r, 'cycle: refused unless the port is a plain host port')
    finally:
        RS.otg_mode = old
    # auto reconnect (EngineCore)
    c = P.EngineCore(plug_settle=4, auto=True, auto_max=3)
    c.state = 'session'
    c.session_over(100.0, 'link-lost')
    check(c.tick(100.5, True) is None and c.tick(104.0, True) is None and c.tick(104.6, True) == 'start',
          'auto: a lost link, the phone there 4 s -> a new session')
    starts = 1
    for k in range(5):
        c.session_over(200.0 + k * 20, 'link-lost')
        c.tick(201.0 + k * 20, True)
        if c.tick(206.0 + k * 20, True) == 'start':
            starts += 1
    check(starts == 3, 'auto: at most AUTO_MAX (3) in 10 minutes, then the Start button (%d)' % starts)
    c = P.EngineCore(plug_settle=4, auto=True)
    c.state = 'session'
    c.session_over(100.0, 'app-closed')
    check(c.tick(105.0, True) is None and c.tick(130.0, True) is None, 'auto: never after the owner closed it')
    c = P.EngineCore(plug_settle=4, auto=True)
    c.state = 'session'
    c.session_over(100.0, 'link-lost')
    for t in range(101, 125):
        c.tick(float(t), False)
    check(c.state == 'idle' and c.word() == 'replug', 'auto: the phone never came back -> "plug in again"')
    c.tick(130.0, True)
    check(c.state == 'settle' and not c.replug, 'replug: the phone back on the bus -> connecting as a plug-in')
    c = P.EngineCore(plug_settle=4, auto=False)
    c.state = 'session'
    c.session_over(100.0, 'link-lost')
    check(c.tick(105.0, True) is None and c.tick(110.0, True) is None, 'AUTO_RECONNECT=0: the old rule (tap Start)')
    check(P.screen_for('replug')[1] == 'Plug in the iPhone again', 'replug screen text')
    import cp_view as CV
    # parking (docs/47 section 5): park only with a running, phone-fed decoder and the camera surely down
    check(CV.park_choice(True, 'running', True, True, False) == 'park', 'park: running decoder, camera down')
    check([CV.park_choice(*a) for a in ((False, 'running', True, True, False), (True, 'idle', True, True, False),
                                         (True, 'running', False, True, False), (True, 'running', True, False, False),
                                         (True, 'running', True, True, True), (True, 'running', True, True, None))]
          == ['stop'] * 6, 'park: off / no decoder / no window / no picture yet / camera up / camera unknown -> stop')
    class FakeX(object):
        def __init__(self, wins):
            self.wins = wins

        def children(self):
            return sorted(self.wins)

        def attrs(self, w):
            state = self.wins[w][1]
            return type('A', (object,), {'map_state': state}) if state is not None else None

        def name(self, w):
            return self.wins[w][0]
    fx = FakeX({1: ('x', 2), 2: ('AppCamera', 0), 3: ('AppCamera', None)})
    check(CV.camera_viewable(fx) is False, 'camera: only a viewable AppCamera window counts')
    fx.wins[4] = ('', 2)
    first = CV.camera_viewable(fx)
    fx.wins[4] = ('AppCamera', 2)
    check(first is False and CV.camera_viewable(fx) is True, 'camera: a window named after it appeared is seen')
    fx.wins = {1: ('AppCamera', 2)}
    check(CV.camera_viewable(fx) is True, 'camera: a window that got the id of another one is seen')
    # docs/47 section 10: after reverse the window is moved out of CP_WID and back once the camera is gone
    R = CV.camera_refresh_due
    check(R(True, True, True, 'running', False) is True, 'after reverse: refresh once in front, decoder running, camera gone')
    check([R(*a) for a in ((False, True, True, 'running', False), (True, False, True, 'running', False),
                           (True, True, False, 'running', False), (True, True, True, 'idle', False),
                           (True, True, True, 'running', True), (True, True, True, 'running', None))]
          == [False] * 6, 'after reverse: no refresh without a camera / hidden / no window / no decoder / camera up / unknown')
    # docs/47 sections 6-8: parking and the delimiter on by default (car-proven); the resume timing a test switch
    check(P.CONFIG['PARK'][0] == 1 and P.CONFIG['NATIVE_AUD'][0] == 1 and P.CONFIG['PIC_COUNT'][0] == 0,
          'defaults: PARK 1, NATIVE_AUD 1, PIC_COUNT 0')
    src_e = open(os.path.join(HERE, 'cp_engine.py')).read()
    check("'PHONE_H': P.phone_height(self.cfg['PHONE_H'], self.h)" in src_e, 'engine: the phone height follows the window')
    import json
    aj = json.load(open(os.path.join(HERE, 'app.json')))
    check(aj.get('fullscreen') is True and aj.get('close_label') == 'Stop CarPlay' and aj.get('resident') is True,
          'app.json: fullscreen, resident, menu item Stop CarPlay (spec 30 section 5.2)')
    check(P.parse_app_line('set RIDE_OUT 0') == ('set', 'RIDE_OUT', 0), 'app line: set RIDE_OUT 0')
    check(P.parse_app_line('set WARM_AT_BOOT 1') == ('set', 'WARM_AT_BOOT', 1), 'app line: set WARM_AT_BOOT 1')
    check(P.parse_app_line('set UNKNOWN 1') is None, 'app line: unknown set rejected')
    check(P.parse_app_line('set RIDE_OUT 2') is None, 'app line: invalid set value rejected')
    check(P.menu_toggle_label('ride-out', True) == 'Bad cable guard: On', 'menu_toggle_label on')
    check(P.menu_toggle_label('ride-out', False) == 'Bad cable guard: Off', 'menu_toggle_label off')
    check(P.menu_toggle_label('nope', True) is None, 'menu_toggle_label: unknown id')
    old = []
    check(P.menu_toggle_label('jukebox', True) is None and 'JUKEBOX_TILE' not in P.parse_config('JUKEBOX_TILE=1\n', notes=old)
          and old == [], 'the tile goes with the audio relay; an old card\'s JUKEBOX_TILE is passed over in silence')
    def note(key, **kw):
        return P.menu_notice(key, dict(P.parse_config(''), **kw))
    check(note('MUSIC', MUSIC=1) and note('SIRI', SIRI=1) and note('RIDE_OUT') and note('MUSIC') is None
          and note('NAVI_VOICE') is None and note('WARM_AT_BOOT') is None and note('CARPLAY_ON_PLUG', CARPLAY_ON_PLUG=0) is None
          and note('CARPLAY_ON_PLUG', WARM_AT_BOOT=0, SIRI=0)          # the only one on: the boot service had ended
          and len(P.RESTART_NOTICE) <= 60 and set([k for k, _ in P.NOT_AT_ONCE]) <= set(P.TOGGLE_KEYS),
          'the restart pop-up: only for what a running session does not take up at once')
    upd = P.update_config_text('# keep\nRIDE_OUT=1 # note\nFOO=bar\n', {'RIDE_OUT': 0, 'WARM_AT_BOOT': 1})
    check('# keep\n' in upd and 'RIDE_OUT=0 # note' in upd and 'FOO=bar\n' in upd and 'WARM_AT_BOOT=1\n' in upd,
          'update_config_text keeps comments and appends missing keys: %r' % (upd,))
    check(aj.get('menu_item') == {'id': 'hud-clear', 'label': 'Clear navi arrow'},
          'app.json: MENU item Clear navi arrow (launcher 1.5.0)')
    check([it['id'] for it in aj['menu_items']] == ['hud-clear', 'ride-out', 'on-plug', 'music', 'navi', 'siri']
          and [it['id'] for it in aj['menu_more']] == ['voice', 'siri-level', 'navi-level', 'warm-boot'],
          'app.json: 6 menu_items (launchers before 1.9.0 drop an app with more), the rest in menu_more')
    labels = dict([(it['id'], it['label']) for it in aj['menu_items'][1:] + aj['menu_more']])
    check(labels == dict([(m, P.menu_toggle_label(m, P.CONFIG[k][0] == 1)) for m, k, _ in P.MENU_TOGGLES] +
                         [(m, P.menu_level_label(m, P.CONFIG[k][0])) for m, k, _ in P.MENU_LEVELS]),
          'app.json: the labels say the defaults')
    check(P.CONFIG['MUSIC'][0] == 0, 'music through the car stays off until the car has proven it')
    check(P.menu_toggle_label('music', True) == 'Enable audio relay: On' and 'MUSIC_TITLE' not in P.CONFIG
          and P.parse_app_line('set MUSIC 1') == ('set', 'MUSIC', 1), 'one switch for the sound and the song')
    check("self.udp_key('M %d' % val)" in src_e and "len(parts) == 2 and parts[0] == 'M'"
          in open(os.path.join(HERE, 'lib', 'x15_live.py')).read(), 'the switch: the engine and the receiver agree')
    check("self.udp_key('S %d' % val)" in src_e and "parts[0] == 'S' and parts[1] in ('0', '1')"
          in open(os.path.join(HERE, 'lib', 'x15_live.py')).read(), 'the same for Siri\'s switch')
    check("self.udp_key('V voice %d' % val)" in src_e and "parts[:2] == ['V', 'voice']"
          in open(os.path.join(HERE, 'lib', 'x15_live.py')).read(), 'the same for CarPlay\'s own directions')
    check(all([len(P.menu_toggle_label(mid, v)) <= 30 for mid, _, _ in P.MENU_TOGGLES for v in (True, False)]),
          'app.json: all toggle menu labels fit within 30 chars')
    check(all([len(P.menu_level_label(m, db)) <= 30 for m, _, _ in P.MENU_LEVELS for db in range(-12, 13)]), 'the volumes\' too')
    seen = [0]
    for _ in P.LEVEL_STEPS:
        seen.append(P.next_level(seen[-1]))
    check([it.get('range') for it in aj['menu_more']] == [None, P.LEVEL_RANGE, P.LEVEL_RANGE, None] and P.CONFIG['NAVI_LEVEL'][2:] == tuple(P.LEVEL_RANGE[:2]),
          'app.json: the volumes open the launcher\'s adjuster (launcher 1.12.0)')
    check(P.parse_launcher_line('menu navi-level -4') == ('menu', 'navi-level', -4) and P.parse_launcher_line('menu navi-level') == ('menu', 'navi-level')
          and P.parse_launcher_line('menu navi-level x') is None and P.parse_launcher_line('menu a 1 2') is None, 'its line')
    check([P.parse_config(P.update_config_text('', {'NAVI_LEVEL': db}))['NAVI_LEVEL'] for db in range(-12, 13)] == list(range(-12, 13))
          and P.parse_config('NAVI_LEVEL=-13\n')['NAVI_LEVEL'] == 0 and P.parse_config('MUSIC=-1\n')['MUSIC'] == 0
          and P.parse_config('NAVI_LEVEL=--6\n')['NAVI_LEVEL'] == 0, 'every volume saved is read again, also below 0')
    check(P.menu_level_label('navi-level', 0) == 'Directions volume: Normal' and P.menu_level_label('navi-level', -4) == 'Directions volume: -4 dB', 'its words')
    check(seen == [0, 6, 10, -6, 0] and P.next_level(3) == 6 and P.next_level(12) == -6, 'volume: louder, then from the start: %r' % seen)
    check(P.parse_app_line('set SIRI_LEVEL -6') == ('set', 'SIRI_LEVEL', -6) and P.parse_app_line('set NAVI_LEVEL 13') is None
          and P.parse_app_line('set MUSIC 6') is None and P.parse_config('SIRI_LEVEL=40\n')['SIRI_LEVEL'] == 0, 'volume: checked')
    check("'%s level %d' % (key[0] if key[0] == 'S' else 'V', val)" in src_e and "parts[1] == 'level'"
          in open(os.path.join(HERE, 'lib', 'x15_live.py')).read(), 'volume: the engine and the receiver agree')
    check("'HUD_DUMP': self.data_dir or ''" in src_e, 'engine: the relay dumps into Documents/carplay')
    src = open(os.path.join(HERE, 'cp_engine.py')).read()
    check("'NATIVE_AUD': self.cfg['NATIVE_AUD']" in src and "'PIC_COUNT': self.cfg['PIC_COUNT']" in src,
          'engine: NATIVE_AUD and PIC_COUNT reach the receiver and the viewer')
    shipped = open(os.path.join(HERE, 'config.txt')).read()
    check('\nPARK=1\n' in shipped and '\nNATIVE_AUD=1\n' in shipped and '\nPHONE_H=0\n' in shipped,
          'config.txt: PARK=1, NATIVE_AUD=1, PHONE_H=0')
    check(P.TRIAL_STEPS[-1][0] == 'park' and 4 + 14 + 14 <= P.TRIAL_STEPS[-1][2], 'test 3: last step, two keys of time')
    # the test run's table (AGENTS.md: one instruction, <= 8 words, <= 60 characters, every step timed)
    for sid, text, secs in P.TRIAL_STEPS:
        check(len(text.split()) <= 8 and len(text) <= 60 and 4 <= secs <= 180, 'test step %s: %r fits the rules' % (sid, text))
    for sid, text, secs in P.X25_STEPS:
        check(len(text.split()) <= 8 and len(text) <= 60 and 4 <= secs <= 180, 'check step %s: %r fits the rules' % (sid, text))
    t, main, hint, btn = P.screen_for('test', P.x25_text(0, 89.5))
    check(main == P.X25_STEPS[0][1] and hint.startswith('Step 1 of 1') and hint.endswith('90 s') and btn is None,
          'Excursion 25 screen: instruction, Step 1 of 1, live countdown (%r)' % (hint,))
    check(P.parse_config('')['X25'] == 0 and '\nX25=' not in shipped, 'X25 off by default and in the shipped config')
    t, main, hint, btn = P.screen_for('test', P.trial_text(1, 41.2))
    check(main == P.TRIAL_STEPS[1][1] and hint.startswith('Step 2 of 4') and hint.endswith('42 s') and btn is None,
          'test screen: instruction, Step n of N, live countdown (%r)' % (hint,))
    check(P.parse_engine_line('state test %s' % P.trial_text(0, 8))[1] == 'test'
          and P.parse_engine_line('state replug')[1] == 'replug', 'engine lines: test / replug words accepted')


def test_guards():
    """What only a long drive shows: the RAM disk, a pid that belongs to somebody else now."""
    import cp_engine as CE
    tmp = tempfile.mkdtemp(prefix='cpguard')
    saved = P.PROC, CE.GUARD_FREE
    try:
        P.PROC = os.path.join(tmp, 'proc')
        me = os.path.join(P.PROC, '%d' % os.getpid())
        os.makedirs(me)
        os.makedirs(os.path.join(P.PROC, 'self'))
        got = []
        for cmd in (b'python\0/tmp/g80carplay/run.5/lib/cp_engine.py\0', b'/app/bin/AppMediaPlayer\0',
                    b'/bin/bash\0/tmp/AppUpgrade\0g80carplay\0/navi/g80apps/carplay\0'):
            with open(os.path.join(me, 'cmdline'), 'wb') as f:
                f.write(cmd)
            got.append(P.engine_running(os.getpid()))
        os.remove(os.path.join(me, 'cmdline'))
        check(got == [True, False, True] and not P.engine_running(os.getpid()) and not P.engine_running(0),
              'engine pid: only a CarPlay engine counts, a reused pid does not' + ': %r' % (got,))
        e = object.__new__(CE.Engine)
        e.run_dir, e.t, e.out = tmp, os.path.join(tmp, 't'), os.path.join(tmp, 'out')
        os.makedirs(e.t)
        os.makedirs(os.path.join(e.out, 'streams'))
        e.cfg, e.guard_t, e.guard_low, lines = {'REPORT': 0}, 0, False, []
        e.log = lines.append
        big, small = os.path.join(e.out, 'streams', 'x.pcm'), os.path.join(e.t, 'status')
        log = open(big, 'ab')
        log.write(b'x' * (CE.GUARD_CAP + 1))
        log.flush()
        open(small, 'w').write('video\n')
        os.mkfifo(os.path.join(e.t, 'video.fifo'))
        e.ram_guard(1000.0)
        log.write(b'next line')
        log.close()
        check(os.path.getsize(big) == 9 and os.path.getsize(small) == 6 and len(lines) == 1 and 'x.pcm' in lines[0],
              'ram guard: a file over the cap is emptied, its writer goes on, the others stay' + ': %r' % (lines,))
        with open(big, 'wb') as f:
            f.write(b'x' * (CE.GUARD_CAP + 1))
        e.ram_guard(1001.0)
        check(os.path.getsize(big) > CE.GUARD_CAP, 'ram guard: looks every 30 s, not at every tick')
        e.cfg['REPORT'] = 1
        e.ram_guard(1100.0)
        check(os.path.getsize(big) > CE.GUARD_CAP, 'ram guard: a report being made may be larger')
        CE.GUARD_FREE = 1 << 62
        del lines[:]
        e.ram_guard(1200.0)
        e.ram_guard(1300.0)
        check(len(lines) == 1 and 'free in /tmp' in lines[0], 'ram guard: little space is logged once' + ': %r' % (lines,))
    finally:
        P.PROC, CE.GUARD_FREE = saved
        shutil.rmtree(tmp, ignore_errors=True)


def test_speedup_pure():
    """docs/38: the faster start's defaults, the timing line, the pre-warm's picture counter."""
    cfg = P.parse_config('')
    check(cfg['PREWARM_SETTLE'] == 1 and cfg['PREWARM_PICS'] == 5 and cfg['OVERLAP'] == 1 and cfg['PREWARM_SECS'] == 4,
          'speed-up defaults: settle 1 s, pre-warm ends on 5 pictures (4 s ceiling), receiver alongside')
    c = P.parse_config('PREWARM_SETTLE=8\nPREWARM_PICS=0\nOVERLAP=0\n')
    check(c['PREWARM_SETTLE'] == 8 and c['PREWARM_PICS'] == 0 and c['OVERLAP'] == 0,
          'speed-up: every part can be turned back off in Documents/carplay/config.txt')
    shipped = P.parse_config(open(os.path.join(HERE, 'config.txt')).read())
    check(all([shipped[k] == cfg[k] for k in ('PREWARM_SETTLE', 'PREWARM_PICS', 'OVERLAP')]),
          'data/config.txt carries the same speed-up values as the defaults')
    core = P.EngineCore(plug_settle=4)
    core.tick(100.0, True)
    check(core.plug_at == 100.0 and core.tick(104.1, True) == 'start', 'EngineCore remembers the plug-in time')
    t = P.StartupTimes(core.plug_at, 104.1, True)
    t.mark('viewer', 105.0)
    check(not t.mark('viewer', 106.0), 'a stage is timed once')
    t.mark('switch', 107.0)
    t.carrier(None, 107.2)
    t.carrier(True, 108.4)
    t.mark('picture', 112.25)
    t.carrier(False, 113.0)
    t.carrier(True, 114.0)
    line = t.line('end link-lost')
    check(line.startswith('startup: plug 0.0 settle 4.1 viewer 5.0 switch 7.0 carrier 8.4 picture 12.2'),
          'timing line: seconds after the plug-in, in stage order (%s)' % line)
    check('carrier_lost 13.0' in line and 'carrier_drops 1' in line and 'front 1' in line
          and line.endswith('end link-lost'), 'timing line: carrier drop (H1), in front, end reason')
    check(P.StartupTimes(None, 50.0, False).line() == 'startup: plug 0.0 settle 0.0 front 0 carrier_drops 0',
          'timing line without a plug-in time (Start tap)')
    import cp_view as CV
    cmd = ['gst-launch-0.10', '-v', 'fdsrc', '!', 'identity', 'name=cnt', 'silent=true', '!', 'MixVideoSink']
    cc = CV.counting_cmd(cmd)
    check(cc is not None and 'silent=false' in cc and 'silent=true' in cmd, 'pre-warm decoder: its counter unsilenced (copy)')
    check(CV.counting_cmd(['gst-launch-0.10', 'fakesink']) is None, 'no counter in the pipeline: timer only')
    check(CV.prewarm_restart('done', 720, False, True) and not CV.prewarm_restart('done', 720, True, True),
          'a counting pre-warm decoder is always replaced by a silent one (also at 720)')
    pic = '/GstPipeline:pipeline0/GstIdentity:cnt: last-message = "chain   ******* (cnt:sink) (115200 bytes)"'
    check(CV.is_picture_line(pic) and not CV.is_picture_line('/GstPipeline:pipeline0/GstIdentity:cnt.GstPad:src: caps = x')
          and not CV.is_picture_line('Setting pipeline to PLAYING ...'), 'picture lines told from caps lines')
    r, w = os.pipe()
    kept = []
    pc = CV.PicCounter(r, kept.append, keep_n=3)
    pc.start()
    os.write(w, ('Setting pipeline to PLAYING ...\r\n' + (pic + '\r\n') * 3 + pic[:20]).encode())
    time.sleep(0.2)
    n_mid = pc.pics
    os.write(w, (pic[20:] + '\n').encode())
    os.close(w)
    pc.join(2)
    check(n_mid == 3 and pc.pics == 4 and pc.first_t is not None and not pc.is_alive(),
          'PicCounter: counts as lines arrive, joins a split line, ends on EOF (%d, %d)' % (n_mid, pc.pics))
    check(len(kept) == 3 and kept[0] == 'Setting pipeline to PLAYING ...', 'PicCounter keeps the first lines for the log')


def test_core():
    c = P.EngineCore(plug_settle=4)
    check(c.tick(0, False) is None and c.word() == 'idle', 'no phone: idle')
    c.tick(1, True)
    check(c.state == 'settle' and c.word() == 'connecting', 'plug-in: settle (iPod check first)')
    check(c.tick(3, True) is None and c.tick(5.1, True) == 'start', 'session after PLUG_SETTLE')
    c = P.EngineCore(plug_settle=4)
    c.tick(0, True)
    c.tick(1, False)
    check(c.state == 'idle', 'unplugged while settling: idle again')
    c = P.EngineCore(plug_settle=1)
    c.tick(0, True)
    c.tick(2, True)
    c.session_over(10, 'link-lost')
    check(c.word() == 'ended', 'session over with the phone attached: ended')
    # the role switch puts the phone back on the bus after a few seconds: no restart, no idle
    seq = [c.tick(10 + t, t > 4) for t in range(0, 40)]
    check('start' not in seq and c.state == 'ended', 'no session loop while the phone stays attached')
    c.tick(50, False)
    c.tick(51, False)
    check(c.state == 'ended', 'unplug needs GONE_S of absence')
    c.tick(53.5, False)
    check(c.state == 'idle', 'unplugged: idle')
    c.tick(54, True)
    check(c.tick(56, True) == 'start', 'plug in again: a new session')
    c = P.EngineCore(plug_settle=1)
    c.session_over(0, 'x')
    c.tick(5, False)
    check(c.state == 'ended', 'bus ignored during the post-session grace')
    c.request_start()
    check(c.tick(6, True) == 'start', 'Start tap: a new session at once')
    c = P.EngineCore()
    c.fail('card')
    check(c.tick(1, True) is None and c.word() == 'error', 'error stays until Start')


# ------------------------------------------------------------------ 2./3. engine and adapter with fakes
FAKE_RECEIVER = r'''
import os, socket, sys, time
log = os.environ['CP_TEST_LOG']
def ev(s):
    f = open(os.path.join(log, 'events.txt'), 'a'); f.write('%.3f receiver %s\n' % (time.time(), s)); f.close()
t = os.environ['X15_TMP']; status = os.environ['X15_STATUS']
if sys.argv[1] == 'run':
    open(sys.argv[4], 'w').write(os.environ.get('CP_TEST_READY', 'ok'))
    sd = sys.argv[5]
    if os.environ.get('CP_TEST_PAIR') == '1' and not os.path.exists(os.path.join(sd, 'identity_seed.hex')):
        if not os.path.isdir(sd):
            os.makedirs(sd)
        open(os.path.join(sd, 'device_id.txt'), 'w').write('86:12:34:56:78:9A\n')
        open(os.path.join(sd, 'identity_seed.hex'), 'w').write('ab' * 32 + '\n')
        open(os.path.join(sd, 'setup_attempts.txt'), 'a').write('20261213_120000 3939 ok\n')
        open(os.path.join(sd, 'peers.txt'), 'a').write('aa bb 20261213_120000\n')
ev('start %s, audio %s wheel %s' % (sys.argv[1], os.environ.get('X15_AUDIO'), os.environ.get('X15_WHEEL')))
u = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
u.bind(('127.0.0.1', int(os.environ['X15_KEYS_PORT'])))
u.settimeout(0.1)
def st(w):
    open(status + '.n', 'w').write('state=%s\n' % w); os.rename(status + '.n', status)
st('session'); t0 = time.time(); vid = False
while True:
    if os.path.exists(os.path.join(t, 'exit_request')):
        st('ended'); ev('exit seen'); time.sleep(0.3); break
    if not vid and time.time() - t0 > 0.6 and os.environ.get('CP_TEST_NOVIDEO') != '1' and not (
            os.environ.get('CP_TEST_RIDE_NOVIDEO') == '1' and os.path.exists(os.path.join(log, 'rode'))):
        st('video'); vid = True
    if os.path.exists(os.path.join(log, 'droplink_ride')) and os.environ.get('X15_RIDE_OUT') == '1':
        os.remove(os.path.join(log, 'droplink_ride')); open(os.path.join(log, 'rode'), 'w').close()
        st('link-down'); open(os.path.join(t, 'link_lost.n'), 'w').write('1\n')
        os.rename(os.path.join(t, 'link_lost.n'), os.path.join(t, 'link_lost')); ev('ride out'); break
    if os.path.exists(os.path.join(log, 'unplug')):
        open(os.path.join(t, 'exit_request'), 'w').write('phone-teardown\n')
    if os.path.exists(os.path.join(log, 'droplink')):
        os.remove(os.path.join(log, 'droplink'))
        open(os.path.join(t, 'exit_request'), 'w').write('link-lost\n')
    try:
        ev('key ' + u.recv(100).decode())
    except socket.timeout:
        pass
ev('end')
'''
FAKE_ROLESWITCH = r'''
import os, sys, time
log = os.environ['CP_TEST_LOG']
def ev(s):
    f = open(os.path.join(log, 'events.txt'), 'a'); f.write('%.3f roleswitch %s\n' % (time.time(), s)); f.close()
ev(' '.join(sys.argv[1:]))
lp = sys.argv[sys.argv.index('--log') + 1] if '--log' in sys.argv else None
def result(**kw):
    if lp:
        f = open(lp, 'a')
        for k in sorted(kw):
            f.write('[   1.00] RESULT %s=%s\n' % (k, kw[k]))
        f.close()
if sys.argv[1] == 'session':
    stop = sys.argv[sys.argv.index('--stop-file') + 1]
    while not os.path.exists(stop):
        time.sleep(0.05)
    ev('switch back')
    if os.environ.get('CP_TEST_LEAVE') == '1':
        result(quiet='False', quiet_waited='25.0', left_device='True')
    else:
        result(quiet='True', quiet_waited='8.0', quiet_irqs='3', restored_host='True',
               phone_back_as_device=os.environ.get('CP_TEST_BACK', 'True'), phone_back_s='2.0')
elif sys.argv[1] == 'cycle':
    result(ok='True', phone_back='True', phone_back_s='3.5', ucs_mode='0xbe', ucs_restored='0xbe')
elif sys.argv[1] == 'host':
    result(quiet='True', restored_host='True')
'''
FAKE_VIEWER = r'''
import os, select, sys, time
log = os.environ['CP_TEST_LOG']
def ev(s):
    f = open(os.path.join(log, 'events.txt'), 'a'); f.write('%.3f viewer %s\n' % (time.time(), s)); f.close()
ev('start %s %sx%s wid %s' % (os.environ.get('CP_START'), os.environ.get('CP_W'), os.environ.get('CP_H'), os.environ.get('CP_WID')))
t = os.environ['X15_TMP']
t0 = time.time(); warm = os.environ.get('X15_PREWARM_CLIP'); pw_after = float(os.environ.get('CP_TEST_PREWARM_S', '0.5'))
def vs(pw):
    open(os.path.join(t, 'view_status.n'), 'w').write('rung=mix\ndecoder_pid=99\nprewarm=%s\npw_pics=%s\n' % (
        pw, os.environ.get('CP_TEST_PW_PICS', '5')))
    os.rename(os.path.join(t, 'view_status.n'), os.path.join(t, 'view_status'))
vs('running' if warm else 'off')
if warm:
    ev('prewarm clip %s' % os.path.basename(warm))
while True:
    if warm and time.time() - t0 > pw_after:
        vs('done'); ev('prewarm done'); warm = None
    r = select.select([0], [], [], 0.1)[0]
    if r:
        line = os.read(0, 100).decode()
        if not line:
            ev('eof'); break
        for c in line.split():
            ev(c)
        if 'quit' in line.split():
            break
    if os.path.exists(os.path.join(t, 'exit_request')):
        ev('exit seen'); break
'''
FAKE_IFCONFIG = '#!/bin/sh\necho "$(python3 -c "import time; print(\'%.3f\' % time.time())") ifconfig $*" >> "$CP_TEST_LOG/events.txt"\n'


class Rig(object):
    def __init__(self, extra_config='', base_config='PLUG_SETTLE=1\nPREWARM=0\n'):
        self.tmp = tempfile.mkdtemp(prefix='cpapp')
        self.app = os.path.join(self.tmp, 'sd', 'g80apps', 'carplay')
        self.data = os.path.join(self.tmp, 'sd', 'Documents', 'carplay')
        for d in ('bin', 'lib', 'data'):
            os.makedirs(os.path.join(self.app, d))
        os.makedirs(self.data)
        for f in ('cp_proto.py', 'cp_engine.py', 'cp_app.py', 'cp_warm.py'):
            shutil.copy(os.path.join(HERE, f), os.path.join(self.app, 'lib', f))
        shutil.copy(os.path.join(HERE, 'lib', 'cp_clock.py'), os.path.join(self.app, 'lib'))
        shutil.copy(os.path.join(G80_PLATFORM, 'sdk', 'python', 'g80guide', 'x15_common.py'),
                    os.path.join(self.app, 'lib'))
        shutil.copy(os.path.join(HERE, 'cp_root.sh'), os.path.join(self.app, 'bin', 'cp_root.sh'))
        shutil.copy(os.path.join(HERE, 'config.txt'), os.path.join(self.app, 'data', 'config.txt'))
        open(os.path.join(self.data, 'config.txt'), 'w').write(base_config + extra_config)
        self.fake = os.path.join(self.tmp, 'fake')
        self.log = os.path.join(self.tmp, 'log')
        self.usb = os.path.join(self.tmp, 'usb')
        self.net = os.path.join(self.tmp, 'net')
        self.base = os.path.join(self.tmp, 'base')
        for d in (self.fake, self.log, self.usb, os.path.join(self.net, 'ncm0')):
            os.makedirs(d)
        for name, src in (('x15_live.py', FAKE_RECEIVER), ('roleswitch.py', FAKE_ROLESWITCH),
                          ('cp_view.py', FAKE_VIEWER)):
            open(os.path.join(self.fake, name), 'w').write(src)
        ifc = os.path.join(self.fake, 'ifconfig')
        open(ifc, 'w').write(FAKE_IFCONFIG)
        syn = os.path.join(self.fake, 'sync')        # the real one waits for every disk, a network drive too (40 s seen)
        open(syn, 'w').write('#!/bin/sh\nexit 0\n')
        for f in (ifc, syn):
            os.chmod(f, 0o755)
        self.env = dict(os.environ)
        self.env.update({'CP_FAKE_BIN': self.fake, 'CP_USB_ROOT': self.usb, 'CP_NET_ROOT': self.net,
                         'CP_IFCONFIG': ifc, 'CP_SYNC': syn, 'CP_RUN_BASE': self.base, 'CP_PYTHON': CHILD_PY,
                         'CP_TEST_LOG': self.log, 'CP_TEST_GRACE': '1.5',
                         'CP_X15_PID': os.path.join(self.tmp, 'x15.pid')})
        self.q = queue.Queue()
        self.seen = []

    def plug(self, on=True):
        d = os.path.join(self.usb, '1-1')
        if on:
            os.makedirs(d)
            open(os.path.join(d, 'idVendor'), 'w').write('05ac\n')
        else:
            shutil.rmtree(d, ignore_errors=True)

    def events(self):
        try:
            return [l.split(' ', 1)[1].strip() for l in open(os.path.join(self.log, 'events.txt')).read().splitlines()]
        except IOError:
            return []

    def wait_event(self, text, timeout=10.0):
        end = time.time() + timeout
        while time.time() < end:
            if any([text in e for e in self.events()]):
                return True
            time.sleep(0.05)
        return False

    def start_engine(self):
        self.p = subprocess.Popen(['bash', os.path.join(self.app, 'bin', 'cp_root.sh'), 'g80carplay', self.app,
                                   self.data, '4242', '1280', '627'], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, env=self.env)
        threading.Thread(target=self._read, args=(self.p.stdout,)).start()

    def _read(self, f):
        for line in iter(f.readline, b''):
            self.q.put(line.decode().strip())
        self.q.put(None)

    def send(self, line):
        self.p.stdin.write((line + '\n').encode())
        self.p.stdin.flush()

    def expect(self, want, timeout=10.0):
        """Wait for an engine line that starts with want; True if seen."""
        end = time.time() + timeout
        while time.time() < end:
            try:
                line = self.q.get(timeout=0.1)
            except queue.Empty:
                continue
            if line is None:
                return False
            self.seen.append(line)
            if line.startswith(want):
                return True
        return False

    def t_dir(self):
        import glob
        runs = glob.glob(os.path.join(self.base, 'run.*', 't'))
        return runs[0] if runs else self.base

    def carplay_log(self):
        try:
            return open(os.path.join(self.data, 'carplay.log')).read()
        except IOError:
            return ''

    def done(self):
        try:
            self.p.kill()
        except Exception:
            pass
        shutil.rmtree(self.tmp, ignore_errors=True)


def test_engine():
    r = Rig()
    try:
        r.start_engine()
        r.send('fg')
        check(r.expect('state idle'), 'engine: no phone -> state idle')
        runs = [d for d in os.listdir(r.base) if d.startswith('run.')]
        check(len(runs) == 1 and os.path.exists(os.path.join(r.base, runs[0], 'lib', 'cp_engine.py')),
              'cp_root.sh: the engine runs from a RAM copy')
        check(os.path.exists(os.path.join(r.base, 'engine.pid')), 'engine pid file written')
        r.plug()
        check(r.expect('state connecting'), 'plug-in -> connecting')
        check(r.wait_event('viewer start active 1280x627 wid 4242'), 'viewer started in front, in the app window')
        check(r.wait_event('roleswitch session'), 'role switch started after the receiver was ready')
        check(r.expect('video') and r.expect('state live'), 'first picture -> video + state live')
        check(r.wait_event('ifconfig ncm0 up'), 'ncm0 brought up when it appeared')
        r.send('bg')
        check(r.wait_event('viewer suspend'), 'bg reaches the viewer in memory (suspend)')
        r.send('fg')
        check(r.wait_event('viewer resume'), 'fg -> resume')
        r.send('jog -2')
        check(r.wait_event('receiver key J -2'), 'jog reaches the receiver as the card\'s J line')
        r.send('knob-btn select 1')
        check(r.wait_event('receiver key N select 1'), 'knob-btn select reaches the receiver as N select 1')
        r.send('knob-tilt -1 0')
        check(r.wait_event('receiver key T -1 0'), 'knob-tilt reaches the receiver as T -1 0')
        r.send('bg')
        check(r.wait_event('receiver key N reset'), 'bg sends N reset so no held knob button sticks')
        r.send('fg')
        check(r.wait_event('viewer resume'), 'fg after reset -> resume')
        r.send('media next 1')
        check(r.wait_event('receiver key K next 1'), 'seek reaches the receiver as K next')
        r.send('hud-clear')
        check(r.wait_event('receiver key H clear'), 'Clear navi arrow reaches the receiver as H clear')
        open(os.path.join(r.log, 'unplug'), 'w').close()
        r.plug(False)
        check(r.expect('state closing'), 'unplug -> closing')
        check(r.expect('state ended') or any(s.startswith('state idle') for s in r.seen), 'session over -> ended')
        r.wait_event('roleswitch switch back', 20)       # the last of the three; on a busy computer after the word
        ev = r.events()

        def at(text):
            for i, e in enumerate(ev):
                if text in e:
                    return i
            return -1
        order = [at('receiver end'), at('ifconfig ncm0 down'), at('roleswitch switch back')]
        check(-1 not in order and order == sorted(order),
              'teardown order: receiver gone, ncm0 down, then the switch back (%r)' % (order,))
        check(at('viewer exit seen') >= 0 or at('viewer quit') >= 0, 'viewer ended with the session')
        os.remove(os.path.join(r.log, 'unplug'))
        check(r.expect('state idle', 8), 'phone gone after the grace: idle (no restart loop)')
        r.send('quit')
        check(r.expect('bye', 10), 'quit -> bye')
        r.p.wait()
        check(r.p.returncode == 0 and not os.path.exists(os.path.join(r.base, 'engine.pid')),
              'engine exits 0 and removes its pid file')
    finally:
        r.done()

    r = Rig()
    try:
        r.plug()
        r.start_engine()
        r.send('bg')
        check(r.wait_event('viewer start suspended'), 'session starting out of sight: viewer without a window')
        check(r.expect('state live'), 'live while out of sight')
        r.p.stdin.close()                    # cp_app.py gone (killed with the card pulled, crashed)
        check(r.expect('bye', 15), 'stdin EOF mid-session -> teardown -> bye')
        ev = r.events()
        check(any('roleswitch switch back' in e for e in ev) and any('ifconfig ncm0 down' in e for e in ev),
              'EOF teardown switched back to host with ncm0 down')
    finally:
        r.done()

    r = Rig()
    try:
        open(r.env['CP_X15_PID'], 'w').write('%d\n' % os.getpid())   # the excursion 15 card "runs"
        r.plug()
        r.start_engine()
        check(r.expect('state error The CarPlay card is running.'), 'card running: refused with a reason')
        time.sleep(2)
        check(not r.wait_event('receiver start', 0.5), 'card running: no session')
        os.remove(r.env['CP_X15_PID'])
        r.send('start')
        check(r.expect('state live', 15), 'card gone + Start tap: session')
        r.send('quit')
        check(r.expect('bye', 15), 'quit mid-session -> bye')
    finally:
        r.done()


def test_engine_speedup():
    """docs/38: pre-warm with the receiver alongside, the role switch on pre-warm done + ready, the
    timing line; the early receiver's fall-backs (certificate read failed once, waited too long)."""
    warm = 'PLUG_SETTLE=1\nPREWARM=1\nPREWARM_SETTLE=0\n'
    r = Rig(base_config=warm)
    try:
        r.env['CP_TEST_PREWARM_S'] = '1.0'
        r.start_engine()
        r.send('fg')
        r.plug()
        check(r.wait_event('prewarm clip'), 'speed-up: in front, the viewer pre-warms')
        check(r.wait_event('receiver start run'), 'speed-up: the receiver starts during the pre-warm')
        ev = r.events()
        rx_i = [i for i, e in enumerate(ev) if 'receiver start run' in e]
        done_i = [i for i, e in enumerate(ev) if 'prewarm done' in e]
        check(rx_i and (not done_i or rx_i[0] < done_i[0]), 'speed-up: receiver started before the pre-warm ended')
        check(r.wait_event('roleswitch session'), 'role switch once the pre-warm is done and the receiver ready')
        ev = r.events()
        at = lambda text: min([i for i, e in enumerate(ev) if text in e] or [-1])
        check(-1 < at('prewarm done') < at('roleswitch session'), 'H1 kept: the decoder started before the role switch')
        check(r.expect('state live'), 'speed-up session: live')
        time.sleep(0.5)
        lg = r.carplay_log()
        line = [l for l in lg.splitlines() if 'startup: plug 0.0' in l]
        check(line and all([(' %s ' % k) in line[0] for k in ('settle', 'viewer', 'decoder', 'prewarm', 'rx_start',
                                                               'rx_ready', 'switch', 'picture')]),
              'carplay.log: a startup timing line at the first picture (%s)' % (line[0] if line else lg[-300:]))
        check('receiver started alongside' in lg and 'decoded pictures counted' in lg, 'carplay.log: the pre-warm told')
        r.send('quit')
        check(r.expect('bye', 15), 'speed-up session: quit -> bye')
        check(len([l for l in r.carplay_log().splitlines() if 'startup: plug 0.0' in l and 'end app-closed' in l]) == 1,
              'carplay.log: the timing line again at the end, with the end reason')
    finally:
        r.done()

    r = Rig(base_config=warm)
    try:
        r.env['CP_TEST_READY'] = 'nocert'
        r.start_engine()
        r.send('fg')
        r.plug()
        check(r.expect('state error The car did not answer', 20), 'certificate never read: the error as before')
        n = len([e for e in r.events() if 'receiver start run' in e])
        check(n == 2, 'an early receiver without the certificate is tried once more, serially (%d starts)' % n)
        check('once more in 2 s' in r.carplay_log(), 'carplay.log: the retry told')
        r.send('quit')
        check(r.expect('bye', 15), 'quit after the error -> bye')
    finally:
        r.done()

    r = Rig(base_config=warm)
    try:
        r.env['CP_TEST_PREWARM_S'] = '2.0'
        r.env['CP_TEST_RX_FRESH'] = '0.5'
        r.start_engine()
        r.send('fg')
        r.plug()
        check(r.expect('state live', 20), 'slow pre-warm: still live')
        n = len([e for e in r.events() if 'receiver start run' in e])
        check(n == 2 and 'stale: starting a fresh one' in r.carplay_log(),
              'a receiver that waited past RX_FRESH_S is replaced before the role switch (%d starts)' % n)
        r.send('quit')
        check(r.expect('bye', 15), 'quit -> bye')
    finally:
        r.done()

    r = Rig(base_config=warm + 'OVERLAP=0\n')
    try:
        r.start_engine()
        r.send('fg')
        r.plug()
        check(r.wait_event('roleswitch session', 20), 'OVERLAP=0: the serial order still works')
        ev = r.events()
        at = lambda text: min([i for i, e in enumerate(ev) if text in e] or [-1])
        check(-1 < at('prewarm done') < at('receiver start run'), 'OVERLAP=0: receiver after the pre-warm (as the card)')
        r.send('quit')
        check(r.expect('bye', 15), 'quit -> bye')
    finally:
        r.done()


def test_engine_port():
    """docs/47 end to end with the fakes: quiet-gate results logged, auto reconnect, left device mode,
    the Excursion 19 test run (restart, power cycle, report once)."""
    r = Rig(extra_config='RIDE_OUT=0\n')         # the old way: a drop ends the session (docs/47)
    try:
        r.plug()
        r.start_engine()
        r.send('fg')
        check(r.expect('state live', 15), 'port: live')
        check(r.wait_event('roleswitch session') and any('--quiet 8,25 --busy-leave' in e for e in r.events()),
              'port: the role switch runs with the quiet gate (8 s .. 25 s) and busy-leave')
        open(os.path.join(r.log, 'droplink'), 'w').close()
        check(r.expect('state closing', 10), 'port: lost link -> closing')
        n0 = len([e for e in r.events() if 'roleswitch session' in e])
        check(r.expect('state live', 20), 'port: AUTO_RECONNECT: live again without a tap')
        n1 = len([e for e in r.events() if 'roleswitch session' in e])
        lg = r.carplay_log()
        check(n1 == n0 + 1 and 'switch back: quiet True after 8.0 s (last window 3 irqs), host True, phone back True' in lg,
              'port: the switch-back gate result in carplay.log, one new session (%d -> %d)' % (n0, n1))
        r.send('quit')
        check(r.expect('bye', 20), 'port: quit -> bye')
    finally:
        r.done()

    r = Rig(extra_config='RIDE_OUT=0\n')         # the old way: a drop ends the session (docs/47)
    try:
        r.env['CP_TEST_LEAVE'] = '1'
        r.plug()
        r.start_engine()
        r.send('fg')
        check(r.expect('state live', 15), 'leave: live')
        open(os.path.join(r.log, 'droplink'), 'w').close()
        check(r.expect('state replug', 20), 'leave: port left in device mode -> "plug in again", no new session')
        check('LEFT IN DEVICE MODE' in r.carplay_log() and 'stays in device mode' in r.carplay_log(),
              'leave: told in carplay.log')
        r.send('quit')
        check(r.expect('bye', 20), 'leave: quit -> bye')
    finally:
        r.done()

    r = Rig(extra_config='TRIAL=1\n')
    try:
        r.env['CP_TEST_TRIAL_LIVE'] = '1.0'
        r.plug()
        r.start_engine()
        r.send('fg')
        check(r.expect('state live', 15), 'trial: live')
        check(r.expect('state test CarPlay test', 10), 'trial: step 1 on the screen after the picture')
        check(r.expect('state test Test 1:', 20), 'trial: step 2 (restart)')
        check(r.expect('state test Test 2:', 40), 'trial: restart OK -> step 3 (power cycle)')
        check(r.wait_event('roleswitch cycle --off-ms 1000', 40), 'trial: the port power-cycled after the second session')
        check(r.expect('state test Test 3:', 40), 'trial: power cycle OK -> step 4 (HOME, then Apps)')
        r.send('bg')
        time.sleep(1.0)
        r.send('fg')
        check(r.expect('state live', 20), 'trial: back to live after the test')
        tdir = os.path.join(r.data, 'trial')
        rep_ = [f for f in os.listdir(tdir) if f.startswith('x19_')]
        txt = open(os.path.join(tdir, rep_[0])).read() if rep_ else ''
        check(os.path.exists(os.path.join(tdir, 'DONE')) and 'result: complete' in txt and 'restart: OK' in txt
              and 'cycle: OK' in txt and 'phone_back=True' in txt and 'park: HOME seen' in txt
              and 'park: Apps seen' in txt, 'trial: report written, DONE (%s)' % txt[-300:])
        r.send('quit')
        check(r.expect('bye', 20), 'trial: quit -> bye')
    finally:
        r.done()


def x25_rig(env=None, old_state=True):
    r = Rig(base_config='PLUG_SETTLE=1\nPREWARM=1\nPREWARM_SETTLE=0\nRIDE_OUT=0\n', extra_config='X25=1\n')
    open(os.path.join(r.app, 'data', 'prewarm_phone.h264'), 'w').write('phone')
    if old_state:
        st = os.path.join(r.data, 'state')
        os.makedirs(st)
        open(os.path.join(st, 'identity_seed.hex'), 'w').write('11' * 32 + '\n')
        open(os.path.join(st, 'setup_codes.txt'), 'w').write('3939\n')
        open(os.path.join(st, 'peers.txt'), 'w').write('old peer\n')
    r.env['CP_TEST_X25_HOLD'] = '1.5'
    r.env.update(env or {})
    return r


def x25_report(r):
    d = os.path.join(r.data, 'trial')
    reps = sorted([f for f in os.listdir(d) if f.startswith('x25_2')]) if os.path.isdir(d) else []
    return open(os.path.join(d, reps[-1])).read() if reps else ''


def wait_file(path, timeout=20.0):
    end = time.time() + timeout
    while time.time() < end:
        if os.path.exists(path):
            return True
        time.sleep(0.1)
    return False


def test_engine_ride_out():
    """RIDE_OUT=1 (owner, 2026-12-16): a lost link keeps the port, the viewer and the decoder; a fresh
    receiver waits for the iPhone. Back in time: no switch back, no second role switch, no pre-warm."""
    def count(r, text):
        return len([e for e in r.events() if text in e])
    r = Rig(extra_config='RIDE_OUT_SECS=5\n')
    try:
        r.plug()
        r.start_engine()
        r.send('fg')
        check(r.expect('state live', 15), 'ride: live')
        n_view = count(r, 'viewer start')
        open(os.path.join(r.log, 'droplink_ride'), 'w').close()
        check(r.wait_event('receiver ride out', 10), 'ride: the receiver leaves link_lost')
        check(r.expect('state live', 15), 'ride: live again')
        end = time.time() + 5
        while time.time() < end and 'ride out 1: picture back' not in r.carplay_log():
            time.sleep(0.1)
        lg = r.carplay_log()
        check('ride out 1 (link-lost): port kept in CarPlay mode for 5 s' in lg and 'ride out 1: picture back' in lg,
              'ride: logged (lost, picture back)')
        check(count(r, 'receiver start run') == 2, 'ride: a fresh receiver (%d starts)' % count(r, 'receiver start run'))
        check(count(r, 'roleswitch session') == 1 and count(r, 'switch back') == 0,
              'ride: the same role switch, no switch back')
        check(count(r, 'viewer start') == n_view and not any(l.startswith('state closing') for l in r.seen),
              'ride: the viewer (warm decoder) kept, the session never closed')
        r.send('quit')
        check(r.expect('bye', 20), 'ride: quit -> bye')
        check(count(r, 'switch back') == 1, 'ride: quit still hands the port back')
    finally:
        r.done()
    # the iPhone does not come back in CarPlay mode: no end, a re-acquire (owner 2026-12-21: never give up
    # the port): switch back to host, the iPhone seen again, the role switch again; the viewer is kept
    r = Rig(extra_config='RIDE_OUT_SECS=5\n')
    try:
        r.env['CP_TEST_RIDE_NOVIDEO'] = '1'
        r.plug()
        r.start_engine()
        r.send('fg')
        check(r.expect('state live', 15), 'ride gone: live')
        n_view = count(r, 'viewer start')
        t_drop = time.time()
        open(os.path.join(r.log, 'droplink_ride'), 'w').close()
        check(r.wait_event('switch back', 15), 'ride gone: switch back to host for a re-acquire')
        took = time.time() - t_drop
        check(4.5 <= took <= 10, 'ride gone: after RIDE_OUT_SECS (%.1f s)' % took)
        end = time.time() + 15
        while time.time() < end and count(r, 'roleswitch session') < 2:
            time.sleep(0.1)
        check(count(r, 'roleswitch session') == 2, 'ride gone: the role switch again (%d)' % count(r, 'roleswitch session'))
        lg = r.carplay_log()
        check('re-acquiring it' in lg and 're-acquire 1: the iPhone is on the bus' in lg, 'ride gone: logged')
        check(not any(l.startswith('state closing') for l in r.seen) and count(r, 'viewer start') == n_view,
              'ride gone: never closing, the viewer (warm decoder) kept')
        os.remove(os.path.join(r.log, 'rode'))            # the next receiver gets a picture
        open(os.path.join(r.t_dir(), 'exit_request'), 'w').write('phone-silent\n')
        end = time.time() + 20
        while time.time() < end and 'picture back' not in r.carplay_log():
            time.sleep(0.1)
        check('picture back' in r.carplay_log(), 'ride gone: phone-silent ridden out too, picture back')
        r.send('quit')
        check(r.expect('bye', 20), 'ride gone: quit -> bye')
        check(r.wait_event('switch back', 10), 'ride gone: quit hands the port back')
    finally:
        r.done()
    # the iPhone stays away in host mode: port power cycles (backoff), none while a USB stick is on the port
    r = Rig(extra_config='RIDE_OUT_SECS=5\n')
    try:
        r.env['CP_TEST_RIDE_NOVIDEO'] = '1'
        r.env['CP_TEST_RA_BACKOFF'] = '1,2'
        r.plug()
        r.start_engine()
        r.send('fg')
        check(r.expect('state live', 15), 'ride cycle: live')
        open(os.path.join(r.log, 'droplink_ride'), 'w').close()
        r.plug(False)
        check(r.wait_event('roleswitch cycle', 25), 'ride cycle: the port power-cycled with no iPhone')
        check(r.expect('state replug', 15), 'ride cycle: "plug in again" after the second cycle')
        d = os.path.join(r.usb, '1-1')
        os.makedirs(d)
        open(os.path.join(d, 'idVendor'), 'w').write('0781\n')         # a USB stick
        time.sleep(1.0)
        n = count(r, 'roleswitch cycle')
        time.sleep(4.0)
        check(count(r, 'roleswitch cycle') == n and 'another USB device is on the console port' in r.carplay_log(),
              'ride cycle: no power cycle with a stick on the port')
        check(not any(l.startswith('state closing') for l in r.seen), 'ride cycle: still not giving up')
        r.send('quit')
        check(r.expect('bye', 20), 'ride cycle: quit -> bye')
    finally:
        r.done()
    # the owner's end is never ridden out
    r = Rig(extra_config='RIDE_OUT_SECS=5\n')
    try:
        r.plug()
        r.start_engine()
        r.send('fg')
        check(r.expect('state live', 15), 'ride owner: live')
        open(os.path.join(r.log, 'unplug'), 'w').close()                # the phone's TEARDOWN
        check(r.expect('state closing', 15) or r.expect('state ended', 15), 'ride owner: TEARDOWN ends the session')
        r.send('quit')
        check(r.expect('bye', 20), 'ride owner: quit -> bye')
    finally:
        r.done()
    # RIDE_OUT=0: the receiver is not told to ride out (X15_RIDE_OUT=0): the old way
    r = Rig(extra_config='RIDE_OUT=0\n')
    try:
        r.plug()
        r.start_engine()
        r.send('fg')
        check(r.expect('state live', 15), 'ride off: live')
        open(os.path.join(r.log, 'droplink_ride'), 'w').close()
        time.sleep(1.5)
        check(count(r, 'receiver ride out') == 0, 'ride off: X15_RIDE_OUT=0, the receiver does not ride out')
        r.send('quit')
        check(r.expect('bye', 20), 'ride off: quit -> bye')
    finally:
        r.done()


def test_engine_x25():
    """Excursion 25 (docs/53) with the fakes: arm, pass, the old pairing kept aside; a picture without a
    new identity and two sessions without a picture put it back; a restart during a session too."""
    r = x25_rig({'CP_TEST_PAIR': '1'})
    try:
        r.plug()
        r.start_engine()
        r.send('fg')
        check(r.expect('state test CarPlay check: new pairing', 15), 'x25: the check step on the screen after connecting')
        check(r.expect('state live', 15), 'x25: live after the step')
        done = os.path.join(r.data, 'trial', 'x25_DONE')
        check(wait_file(done), 'x25: DONE after the hold')
        txt = x25_report(r)
        st, old = os.path.join(r.data, 'state'), os.path.join(r.data, 'state_x8')
        check('result: identity pass, clip pass' in txt and 'device id 86:12:34:56:78:9A' in txt
              and 'pair-setup ok with code 3939' in txt and 'link held' in txt
              and 'prewarm.h264: done, 5 decoded pictures counted' in txt, 'x25: report says pass (%s)' % txt[-600:])
        check(open(os.path.join(old, 'identity_seed.hex')).read().startswith('1111')
              and open(os.path.join(old, 'peers.txt')).read() == 'old peer\n'
              and open(os.path.join(st, 'identity_seed.hex')).read().startswith('abab')
              and open(os.path.join(st, 'setup_codes.txt')).read() == '3939\n',
              'x25: the old pairing kept in state_x8, the new one in state (setup codes carried over)')
        r.send('quit')
        check(r.expect('bye', 20), 'x25: quit -> bye')
        r.p.wait()
        time.sleep(0.5)                 # the old reader's end marker must not land in the new queue
        r.q = queue.Queue()
        r.start_engine()
        r.send('fg')
        check(r.expect('state live', 20) and 'check (Excursion 25)' not in r.carplay_log().split('engine end')[-1],
              'x25: once per card (DONE: not armed again)')
        check(os.path.exists(os.path.join(st, 'device_id.txt')), 'x25: the new identity stays after the check')
        r.send('quit')
        r.expect('bye', 20)
    finally:
        r.done()

    r = x25_rig()                  # the receiver makes no new identity: a picture without one = fail
    try:
        r.plug()
        r.start_engine()
        r.send('fg')
        check(wait_file(os.path.join(r.data, 'trial', 'x25_DONE')), 'x25 no-identity: DONE')
        txt = x25_report(r)
        st = os.path.join(r.data, 'state')
        kept = [d for d in os.listdir(r.data) if d.startswith('state_x25_')]
        check('identity: FAIL (a picture, but no new identity' in txt and 'old pairing state put back' in txt
              and open(os.path.join(st, 'identity_seed.hex')).read().startswith('1111') and len(kept) == 1
              and not os.path.exists(os.path.join(r.data, 'state_x8')),
              'x25 no-identity: FAIL, old pairing back in state, the tried one kept (%s)' % txt[-500:])
        r.send('quit')
        r.expect('bye', 20)
    finally:
        r.done()

    r = x25_rig({'CP_TEST_NOVIDEO': '1', 'CP_TEST_PW_PICS': '2', 'CP_TEST_PAIR': '1'})
    try:
        r.plug()
        r.start_engine()
        r.send('fg')
        check(r.wait_event('prewarm clip prewarm.h264', 15), 'x25 no-picture: first session pre-warms the made-up clip')
        check(wait_file(os.path.join(r.data, 'trial', 'x25_RUNNING')), 'x25 no-picture: RUNNING after the role switch')
        open(os.path.join(r.log, 'droplink'), 'w').close()
        check(r.wait_event('prewarm clip prewarm_phone.h264', 40),
              'x25 no-picture: clip failed (2 < 5 pictures) -> the next session uses prewarm_phone.h264')
        check(r.expect('state test CarPlay check: new pairing', 20), 'x25 no-picture: the step again for the second session')
        check(wait_file(os.path.join(r.data, 'trial', 'x25_RUNNING')), 'x25 no-picture: second session switched')
        open(os.path.join(r.log, 'droplink'), 'w').close()
        check(wait_file(os.path.join(r.data, 'trial', 'x25_DONE'), 40), 'x25 no-picture: DONE after two sessions')
        txt = x25_report(r)
        check('result: identity fail, clip fail' in txt and 'two sessions with no picture' in txt
              and open(os.path.join(r.data, 'state', 'identity_seed.hex')).read().startswith('1111'),
              'x25 no-picture: FAIL, old pairing back (%s)' % txt[-500:])
        check(not os.path.exists(os.path.join(r.data, 'trial', 'x25_RUNNING')), 'x25 no-picture: RUNNING cleared')
        r.send('quit')
        r.expect('bye', 20)
    finally:
        r.done()

    r = x25_rig()                  # a unit restart during a check session, identity not judged yet
    try:
        d = os.path.join(r.data, 'trial')
        os.makedirs(d)
        os.rename(os.path.join(r.data, 'state'), os.path.join(r.data, 'state_x8'))
        os.makedirs(os.path.join(r.data, 'state'))
        open(os.path.join(r.data, 'state', 'identity_seed.hex'), 'w').write('cd' * 32 + '\n')
        open(os.path.join(d, 'x25_state'), 'w').write('backup=state_x8\nclip=pending\nfails=0\nident=pending\n')
        open(os.path.join(d, 'x25_RUNNING'), 'w').write('session started 12:00:00\n')
        r.start_engine()
        r.send('fg')
        check(r.expect('state idle', 15), 'x25 restart: engine up')
        txt = x25_report(r)
        check('result: interrupted (unit restart)' in txt and 'old pairing state put back' in txt
              and open(os.path.join(r.data, 'state', 'identity_seed.hex')).read().startswith('1111')
              and os.path.exists(os.path.join(d, 'x25_DONE')) and not os.path.exists(os.path.join(d, 'x25_RUNNING')),
              'x25 restart: reported, old pairing back, not repeated (%s)' % txt[-400:])
        r.send('quit')
        r.expect('bye', 20)
    finally:
        r.done()


def test_adapter():
    r = Rig()
    a, b = socket.socketpair()
    try:
        env = dict(r.env)
        env.update({'G80_HEADLESS': '1', 'G80_APP_DIR': r.app, 'G80_DATA_DIR': r.data, 'G80_WID': '4242',
                    # the factory's sudoers has "Defaults env_reset": nothing the launcher set gets through sudo
                    'G80_AUDIO': '1', 'G80_KEYS': '1',
                    'CP_ENGINE_CMD': 'env -u G80_AUDIO -u G80_KEYS bash %s' % os.path.join(r.app, 'bin', 'cp_root.sh')})

        def child():
            os.dup2(b.fileno(), 3)
        p = subprocess.Popen([CHILD_PY, os.path.join(r.app, 'lib', 'cp_app.py')], env=env,
                             preexec_fn=child, close_fds=False)
        b.close()
        a.settimeout(0.1)
        got = []
        buf = [b'']

        def lines(want, timeout=10.0):
            end = time.time() + timeout
            while time.time() < end:
                while b'\n' in buf[0]:
                    l, buf[0] = buf[0].split(b'\n', 1)
                    got.append(l.decode())
                    if l.decode().startswith(want):
                        return True
                try:
                    d = a.recv(4096)
                    if not d:
                        return False
                    buf[0] += d
                except socket.timeout:
                    pass
            return False

        def say(line):
            a.sendall((line + '\n').encode())
        say('hello g80app/1 en 1280 720')       # fullscreen (launcher 1.4.0)
        check(lines('ready', 3), 'adapter: ready right after hello')
        check(lines('menu-label ride-out Bad cable guard: On', 2), 'adapter: sends initial ride-out label')
        check(lines('menu-label on-plug Auto-start on plug: On', 2), 'adapter: sends initial on-plug label (on by default)')
        check(lines('menu-label music Enable audio relay: Off', 2), 'adapter: sends the audio relay label (off by default)')
        check(lines('menu-label navi Directions over radio: Off', 2), 'adapter: sends the directions label (off by default)')
        check(lines('menu-label voice CarPlay directions: On', 2), 'adapter: sends the label of CarPlay\'s directions (on by default)')
        check(lines('menu-label warm-boot Prewarm at boot: On', 2), 'adapter: sends initial warm-boot label (on by default)')
        check(lines('title Plug in iPhone'), 'adapter: tile says Plug in iPhone')
        say('ping 5')
        check(lines('pong 5', 2), 'adapter: ping answered')
        say('key back press')                  # JOG=knob, no picture yet: BACK hides CarPlay (never a dead key)
        check(lines('back-handled', 1) and lines('park', 2),
              'adapter (JOG=knob): BACK on the plug-in screen parks')
        say('key back release')
        say('bg')                              # HOME before the plug-in (the launcher's answer to park)
        r.plug()
        check(lines('title Connecting'), 'adapter: Connecting')
        check(lines('want-fg', 10), 'adapter: first picture after a plug-in while out of sight -> want-fg')
        check(lines('title Live'), 'adapter: tile says Live')
        check(r.wait_event('receiver start run, audio 1 wheel 1'), 'the receiver knows that the launcher shares out sound and buttons, '
              'though sudo drops its G80_AUDIO and G80_KEYS: %r' % [e for e in r.events() if 'receiver start' in e])
        say('fg')
        check(r.wait_event('viewer resume'), 'adapter fg -> engine -> viewer resume')
        say('key back press')
        check(lines('back-handled', 1), 'adapter: BACK answered at once (launcher 150 ms rule)')
        check(r.wait_event('receiver key N back 1'), 'adapter (JOG=knob): BACK press -> AC Back on the phone')
        say('key back release')
        check(r.wait_event('receiver key N back 0'), 'adapter (JOG=knob): BACK release -> AC Back up')
        say('key push press')
        check(r.wait_event('receiver key N select 1'), 'adapter (JOG=knob): push press -> select down')
        say('key push release')
        check(r.wait_event('receiver key N select 0'), 'adapter (JOG=knob): push release -> select up')
        say('key up press')
        check(r.wait_event('receiver key T 0 -1'), 'adapter (JOG=knob): tilt up -> T 0 -1')
        say('key jog press 3')
        check(r.wait_event('receiver key J 3'), 'adapter: jog -> engine -> receiver')
        say('bg')                              # HOME or MENU -> Minimize keeps CarPlay alive in background
        check(r.wait_event('viewer suspend'), 'HOME / bg -> picture off (viewer suspend)')
        check(r.wait_event('receiver key N reset'), 'HOME / bg -> knob reset')
        say('fg')                              # the tile: launcher unparks and sends fg
        say('menu hud-clear')                  # MENU > Clear navi arrow (launcher 1.5.0)
        check(r.wait_event('receiver key H clear'), 'adapter: menu hud-clear -> engine -> receiver H clear')
        say('menu ride-out')                   # MENU > Bad cable guard toggle (launcher 1.7.0)
        check(lines('menu-label ride-out Bad cable guard: Off', 2), 'adapter: ride-out toggled Off')
        time.sleep(0.3)
        check('setting: RIDE_OUT=0' in r.carplay_log(), 'adapter: engine got set RIDE_OUT 0')
        cfg_txt = open(os.path.join(r.data, 'config.txt')).read()
        check('RIDE_OUT=0' in cfg_txt, 'adapter: RIDE_OUT=0 saved to Documents/carplay/config.txt')
        say('menu voice')
        check(lines('menu-label voice CarPlay directions: Off', 2), 'adapter: CarPlay\'s directions toggled Off')
        check('NAVI_VOICE=0' in open(os.path.join(r.data, 'config.txt')).read(), 'adapter: NAVI_VOICE=0 saved')
        say('menu navi-level')
        check(lines('menu-label navi-level Directions volume: +6 dB', 2) and r.wait_event('receiver key V level 6'), 'adapter: the directions\' volume, to the receiver')
        say('menu siri-level')
        check(lines('menu-label siri-level Siri and call volume: +6 dB', 2) and r.wait_event('receiver key S level 6'), 'adapter: Siri\'s')
        for db in (4, 2, 0, -2, -4):           # the launcher's adjuster (1.12.0): the knob turned down
            say('menu navi-level %d' % db)
        check(lines('menu-label navi-level Directions volume: -4 dB', 2) and r.wait_event('receiver key V level -4'), 'adapter: turned down, heard at each click')
        saved = lambda: open(os.path.join(r.data, 'config.txt')).read()
        end = time.time() + 5
        while time.time() < end and 'NAVI_LEVEL=-4' not in saved():
            time.sleep(0.05)
        check('SIRI_LEVEL=6' in saved() and P.parse_config(saved())['NAVI_LEVEL'] == -4, 'adapter: saved once the knob is still')
        check(not lines('notice ', 0.3), 'adapter: no restart pop-up for a switch that works at once')
        say('menu music')
        check(lines('menu-label music Enable audio relay: On', 2), 'adapter: audio relay toggled On')
        check(lines('notice Restart the car to apply this change fully.', 2), 'adapter: the restart pop-up for the relay')
        check('MUSIC=1' in open(os.path.join(r.data, 'config.txt')).read(), 'adapter: MUSIC=1 saved')
        say('menu warm-boot')
        check(lines('menu-label warm-boot Prewarm at boot: Off', 2), 'adapter: warm-boot toggled Off')
        cfg_txt = open(os.path.join(r.data, 'config.txt')).read()
        check('WARM_AT_BOOT=0' in cfg_txt, 'adapter: WARM_AT_BOOT=0 saved to Documents/carplay/config.txt')
        say('key back long')                   # held BACK: nothing (it parks on the press only)
        say('quit')                            # the launcher menu's Stop CarPlay
        check(r.wait_event('roleswitch switch back', 15), 'Stop CarPlay (quit): the session is torn down')
        p.wait()
        check(p.returncode == 0, 'Stop CarPlay: the app exits 0 (the launcher shows the grid, no crash toast)')
    finally:
        try:
            p.kill()
        except Exception:
            pass
        a.close()
        time.sleep(0.5)
        r.done()


def test_engine_boot_warm():
    """WARM_AT_BOOT handoff: when cp_warm is warm at session start, engine releases it and skips prewarm."""
    wdir = tempfile.mkdtemp(prefix='cp_warm_test.')
    wp = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(10)', 'cp_warm.py'])
    r = Rig('PREWARM=1\nOVERLAP=1\n')
    try:
        import cp_warm as CW
        CW.write_warm_status(wdir, 'warm', rung='mix', pics=5, wid=99)
        txt = open(CW.status_path(wdir)).read().replace('pid=%d' % os.getpid(), 'pid=%d' % wp.pid)
        open(CW.status_path(wdir), 'w').write(txt)
        r.env['CP_WARM_DIR'] = wdir
        r.plug()
        r.start_engine()
        r.send('fg')
        check(r.expect('state live', 15), 'boot warm: session goes live')
        check(wp.poll() is not None, 'boot warm: warmer process released')
        log = r.carplay_log()
        check('chip already warmed at boot' in log, 'boot warm: engine logged boot-warm handoff')
        check('pre-warm: the decoder starts before the role switch' not in log,
              'boot warm: redundant in-session prewarm skipped')
        r.send('quit')
        check(r.expect('bye', 15), 'boot warm: quit -> bye')
    finally:
        if wp.poll() is None:
            wp.kill()
            wp.wait()
        r.done()
        shutil.rmtree(wdir, ignore_errors=True)


def fake_cert(n=600):
    body = [0x30, 0x82, (n - 4) >> 8, (n - 4) & 0xff] + [0x5a] * (n - 4)
    return bytes(bytearray(body))


def test_prime():
    """The boot prime (cp_root.sh g80carplay-prime -> cp_prime.py; spec 80 section 10.3) and the engine's
    start from its RAM stage; the receiver's use of the cached certificate."""
    import x8_receiver as X8
    check(X8.valid_certificate(fake_cert()) is not None, 'cert: a whole DER certificate is valid')
    check(X8.valid_certificate(fake_cert()[:-1]) is None, 'cert: a cut one is not')
    check(X8.valid_certificate(b'\x31\x82' + fake_cert()[2:]) is None, 'cert: not a SEQUENCE is not')
    check(X8.valid_certificate(b'') is None and X8.valid_certificate(None) is None, 'cert: nothing is not')
    tmp = tempfile.mkdtemp(prefix='cpprime')
    try:
        cp = os.path.join(tmp, 'c.der')
        open(cp, 'wb').write(fake_cert())
        os.chmod(cp, 0o600)
        check(X8.cached_certificate(cp) is not None, 'cert cache: 0600 own file used')
        os.chmod(cp, 0o644)
        check(X8.cached_certificate(cp) is None, 'cert cache: readable by others = ignored (read the chip)')
        check(X8.cached_certificate(os.path.join(tmp, 'none')) is None and X8.cached_certificate('') is None,
              'cert cache: no file = read the chip')

        build = os.path.join(HERE, 'build', 'carplay')
        if not os.path.isfile(os.path.join(build, 'lib', 'cp_prime.py')):
            print('skip prime with the built app (run ./build.sh first)')
            return
        app = os.path.join(tmp, 'sd', 'g80apps', 'carplay')
        shutil.copytree(build, app)
        shutil.copy(os.path.join(HERE, 'cp_prime.py'), os.path.join(app, 'lib', 'cp_prime.py'))
        shutil.copy(os.path.join(HERE, 'lib', 'x8_receiver.py'), os.path.join(app, 'lib', 'x8_receiver.py'))
        shutil.copy(os.path.join(HERE, 'cp_root.sh'), os.path.join(app, 'bin', 'cp_root.sh'))
        base = os.path.join(tmp, 'base')
        usb = os.path.join(tmp, 'usb')
        os.makedirs(usb)
        chip = os.path.join(tmp, 'chip.der')
        open(chip, 'wb').write(fake_cert(812))
        mfd = os.path.join(tmp, 'mfd-iap2')
        open(mfd, 'w').close()
        env = dict(os.environ)
        env.update({'CP_RUN_BASE': base, 'CP_PYTHON': CHILD_PY, 'CP_USB_ROOT': usb, 'CP_PRIME_FAKE_CHIP': chip,
                    'CP_MFD': mfd, 'CP_PRIME_NO_NETLINK': '1'})

        def prime(*extra):
            t0 = time.time()
            rc = subprocess.call(['bash', os.path.join(app, 'bin', 'cp_root.sh'), 'g80carplay-prime', app] + list(extra),
                                 env=env, stdout=open(os.devnull, 'w'), stderr=subprocess.STDOUT)
            st = {}
            try:
                for line in open(os.path.join(base, 'stage', 'prime.txt')).read().splitlines():
                    k, _, v = line.partition('=')
                    st[k] = v
            except IOError:
                pass
            return rc, st, time.time() - t0
        rc, st, took = prime()
        stage = os.path.join(base, 'stage')
        check(rc == 0 and st.get('state') == 'done' and st.get('port') == 'ready', 'prime: done, port ready (%r)' % st)
        check(st.get('chip_cert') == '812 bytes' and oct(os.stat(os.path.join(stage, 'chip_cert.der')).st_mode & 0o777) == oct(0o600),
              'prime: the chip certificate saved once, 0600')
        check(os.path.isfile(os.path.join(stage, 'lib', 'cp_engine.py')) and os.path.isfile(os.path.join(stage, 'stamp'))
              and os.path.isfile(os.path.join(stage, 'data', 'prewarm.h264')), 'prime: the engine staged in RAM')
        compiled = [f for f in os.listdir(os.path.join(stage, 'lib')) if f.endswith('.pyc')] + \
            (os.listdir(os.path.join(stage, 'lib', '__pycache__')) if os.path.isdir(os.path.join(stage, 'lib', '__pycache__')) else [])
        check(len(compiled) >= 10, 'prime: compiled once (%d files)' % len(compiled))
        check(took < 20, 'prime: quick (%.1f s)' % took)
        open(chip, 'wb').write(b'junk')                  # a second run keeps the first read (one read per boot)
        rc, st, _ = prime()
        check(st.get('chip_cert') == 'kept', 'prime again: the certificate kept, the chip not read twice (%r)' % st)
        shutil.rmtree(base)
        rc, st, _ = prime()
        check(st.get('chip_cert', '').startswith('invalid') and not os.path.exists(os.path.join(stage, 'chip_cert.der')),
              'prime: a bad read is not saved (%r)' % st)
        open(chip, 'wb').write(fake_cert(812))
        shutil.rmtree(base)
        os.makedirs(os.path.join(usb, '1-1'))
        open(os.path.join(usb, '1-1', 'idVendor'), 'w').write('05ac\n')
        rc, st, _ = prime()
        check(st.get('port') == 'phone-on-port' and not os.path.exists(os.path.join(stage, 'chip_cert.der')),
              'prime: an iPhone on the bus = the chip is not read (%r)' % st)
        shutil.rmtree(base)
        shutil.rmtree(os.path.join(usb, '1-1'))
        rc, st, _ = prime('--no-port')
        check(st.get('port', '').startswith('cancelled') and 'chip_cert' not in st and
              os.path.isfile(os.path.join(stage, 'lib', 'cp_engine.py')),
              'prime --no-port (a stick): no port part, the stage still made (%r)' % st)
        rc = subprocess.call(['bash', os.path.join(app, 'bin', 'cp_root.sh'), 'g80carplay-prime', '/tmp/evil'], env=env,
                             stdout=open(os.devnull, 'w'), stderr=subprocess.STDOUT)
        check(rc == 2, 'prime: refuses a folder that is not g80apps/carplay')

        # the engine starts from the stage when it matches the card; a changed card = from the card
        def engine_from():
            data = os.path.join(tmp, 'sd', 'Documents', 'carplay')
            if not os.path.isdir(data):
                os.makedirs(data)
            open(os.path.join(data, 'config.txt'), 'w').write('SIMULATE=0\n')
            e2 = dict(env)
            e2.update({'CP_FAKE_BIN': os.path.join(tmp, 'nofake'), 'CP_NO_VIEW': '1', 'CP_X15_PID': os.path.join(tmp, 'x.pid')})
            p = subprocess.Popen(['bash', os.path.join(app, 'bin', 'cp_root.sh'), 'g80carplay', app, data, '1', '1280', '720'],
                                 env=e2, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            end = time.time() + 15
            lg = ''
            while time.time() < end and 'engine start' not in lg:
                time.sleep(0.1)
                try:
                    lg = open(os.path.join(data, 'carplay.log')).read()
                except IOError:
                    pass
            p.kill()
            p.wait()
            os.remove(os.path.join(data, 'carplay.log'))
            return lg
        prime()
        lg = engine_from()
        check('from the boot RAM stage' in lg, 'engine: started from the RAM stage (%s)' % lg[-200:])
        check('from the boot read' in lg, 'engine: hands the cached certificate to the receiver')
        open(os.path.join(app, 'lib', 'cp_proto.pyc'), 'wb').write(b'stray')   # left by an older bin/carplay
        lg = engine_from()
        check('from the boot RAM stage' in lg, 'engine: a stray .pyc on the card does not make the stage stale')
        with open(os.path.join(app, 'lib', 'cp_hud.py'), 'a') as f:
            f.write('\n# changed on the card\n')
        lg = engine_from()
        check('from the card' in lg, 'engine: a changed card = copied from the card, not the stale stage')
    finally:
        subprocess.call(['pkill', '-9', '-f', tmp])
        shutil.rmtree(tmp, ignore_errors=True)


def _hid_walk(desc):
    size = count = total = depth = i = 0
    while i < len(desc):
        prefix = desc[i]
        ln = 4 if (prefix & 0x03) == 3 else (prefix & 0x03)
        val = 0
        for b in reversed(desc[i + 1:i + 1 + ln]):
            val = (val << 8) | b
        tag = prefix & 0xFC
        if tag == 0x74:
            size = val
        elif tag == 0x94:
            count = val
        elif tag == 0x80:
            total += size * count
        elif tag == 0xA0:
            depth += 1
        elif tag == 0xC0:
            depth -= 1
        i += 1 + ln
    return total, depth == 0


def test_knob_hid():
    """Knob HID descriptor validity, /info gating, and Live15 knob report state machine."""
    import x8_receiver as X8
    import x15_live as L15
    import threading
    bits, bal = _hid_walk(X8.KNOB_DESCRIPTOR)
    check(bits == 32 and bal, 'knob HID descriptor: 32 input bits (4 bytes), balanced collections (%d, %s)' % (bits, bal))
    check(X8.knob_report() == bytearray([0, 0, 0, 0]), 'knob report rest')
    check(X8.knob_report(select=True, back=True, wheel=-1) == bytearray([0x05, 0, 0, 0xFF]),
          'knob report select+back+wheel -1')
    check(X8.knob_report(home=True, x=-200, y=200, wheel=200) == bytearray([0x02, 0x81, 0x7F, 0x7F]),
          'knob report clamps to -127..127 and sets home bit')

    old = (X8.KNOB_HID, X8.PRIMARY_INPUT)
    try:
        X8.KNOB_HID, X8.PRIMARY_INPUT = False, 0
        info_off = X8.info_plist()
        check(len(info_off['hidDevices']) == 2 and info_off['displays'][0]['primaryInputDevice'] == 0,
              '/info with KNOB_HID=False keeps exact 2-device layout')
        X8.KNOB_HID, X8.PRIMARY_INPUT = True, 1
        info_on = X8.info_plist()
        hids = info_on['hidDevices']
        check(len(hids) == 3 and hids[2]['uuid'] == '3' and hids[2]['name'] == 'Knob'
              and hids[2]['displayUUID'] == X8.DISPLAY_UUID
              and info_on['displays'][0]['primaryInputDevice'] == 1
              and info_on['displays'][0]['features'] == 0x0A,
              '/info with KNOB_HID=True adds Knob uuid 3 and sets primaryInputDevice=1')
    finally:
        X8.KNOB_HID, X8.PRIMARY_INPUT = old

    # Drive Live15's knob methods directly with send_hid stubbed out (no phone capture needed).
    sent = []
    rx = object.__new__(L15.Live15)
    rx.quit = False
    rx.knob_lock = threading.Lock()
    rx.knob_select = False
    rx.knob_home = False
    rx.knob_back = False
    rx.knob_tilt = (0, 0)
    rx.knob_tilt_gen = 0
    rx.send_hid = lambda uid, rep: (sent.append((uid, bytes(rep))), True)[1]
    rx.knob_wheel(2)
    check(sent == [(3, b'\x00\x00\x00\x02'), (3, b'\x00\x00\x00\x00')], 'knob_wheel emits delta then rest')
    del sent[:]
    rx.knob_button('select', True)
    rx.knob_button('back', True)
    rx.knob_wheel(-1)
    rx.knob_nudge(-1, 0)
    check(sent == [(3, b'\x01\x00\x00\x00'), (3, b'\x05\x00\x00\x00'),
                   (3, b'\x05\x00\x00\xff'), (3, b'\x05\x00\x00\x00'),
                   (3, b'\x05\x81\x00\x00')], 'knob button + wheel + nudge combine cleanly: %r' % (sent,))
    del sent[:]
    end = time.time() + 2.0               # the 80 ms timer, with room for a busy CI runner
    while not sent and time.time() < end:
        time.sleep(0.02)
    time.sleep(0.05)
    check(sent == [(3, b'\x05\x00\x00\x00')], 'knob nudge auto-centres after 80 ms keeping held buttons: %r' % (sent,))
    del sent[:]
    rx.knob_reset()
    check(sent == [(3, b'\x00\x00\x00\x00')], 'knob_reset clears held buttons')
    del sent[:]
    rx.knob_reset()
    check(sent == [], 'knob_reset is a no-op when already at rest')
    # A superseding nudge invalidates the earlier timer. The timers are captured and fired by hand (a 30 ms
    # sleep against the 80 ms timer raced on a busy CI runner): the new one first, then the stale one late.
    timers = []

    class FakeTimer(object):
        def __init__(self, delay, fn, args=()):
            self.fn, self.args, self.daemon = fn, args, False
            timers.append(self)

        def start(self):
            pass

        def fire(self):
            self.fn(*self.args)
    real_timer = L15.threading.Timer
    L15.threading.Timer = FakeTimer
    try:
        rx.knob_nudge(0, -1)
        rx.knob_nudge(0, 1)
    finally:
        L15.threading.Timer = real_timer
    check(len(timers) == 2, 'each nudge arms one centre timer')
    timers[1].fire()
    timers[0].fire()                      # the superseded timer, firing after the newer one: must do nothing
    check(sent == [(3, b'\x00\x00\x81\x00'), (3, b'\x00\x00\x7f\x00'), (3, b'\x00\x00\x00\x00')],
          'superseding nudge cancels earlier centre timer: %r' % (sent,))
    del sent[:]
    rx.knob_nudge(1, 0)
    rx.knob_tilt_gen += 1                 # as a newer nudge would: the pending real timer is stale now
    time.sleep(0.15)
    check(sent == [(3, b'\x00\x7f\x00\x00')], 'a stale real timer leaves the tilt alone: %r' % (sent,))
    rx.knob_reset()


def main(argv):
    test_proto()
    test_knob_hid()
    test_view_shape()
    test_cover_text()
    test_port_pure()
    test_speedup_pure()
    test_guards()
    test_core()
    if 'proto' not in argv:
        test_engine()
        test_engine_speedup()
        test_engine_port()
        test_engine_ride_out()
        test_prime()
        test_engine_boot_warm()
        test_engine_x25()
        test_adapter()
    print('\ntest_carplay: %d passed, %d failed' % (RESULTS['pass'], RESULTS['fail']))
    print('test_carplay %s' % ('PASS' if RESULTS['fail'] == 0 else 'FAIL'))
    return 0 if RESULTS['fail'] == 0 else 1


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
