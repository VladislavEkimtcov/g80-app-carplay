# -*- coding: utf-8 -*-
"""CarPlay cartridge app: the part the Apps launcher hosts (spec apps/specs/80_carplay.md).

    started by g80launcher as bin/carplay (meego, cwd = <card>/g80apps/carplay, fd 3 = g80app/1)

Runs as meego. It speaks g80app/1 with the launcher, draws CarPlay's own screens (plug in, connecting,
ended, not available) into the launcher's app window G80_WID, and starts the engine (cp_engine.py), which
needs root for the USB role switch and the MFi chip: through the factory sudoers route of spec 70 section
10 item 7 (sudo -n /bin/cp cp_root.sh /tmp/AppUpgrade; sudo -n /tmp/AppUpgrade ...). The engine talks
to this process over its stdin/stdout; it outlives us only to tear the session down safely.

Keys (cp_proto.key_action): with JOG=knob (default), CarPlay takes over the jog dial (rotation, push,
tilts) and, while the picture is up, BACK (AC Back on the phone; on the plug-in / ended / error screens
BACK parks as in every mode); MENU opens the launcher's menu (Minimize / Clear navi arrow / settings / Stop
CarPlay; Stop = the launcher's quit, the iPhone is let go) and HOME sends CarPlay to the background while
keeping the phone connected. With JOG=none or swipe, BACK hides CarPlay behind the Apps grid ("park").
BACK held does nothing more than BACK (it never arrived from UISM on the car). MAP, the app keys, volume
and the steering wheel stay with the car (UISM).
Without a launcher that knows "park" (older than 1.2.0) BACK only answers back-handled: HOME still works.

Test hooks: CP_ENGINE_CMD (the engine command, instead of the sudo route), G80_HEADLESS (no screen).

The route is shared with the car: UISM copies a card's AppUpgrade to /tmp/AppUpgrade when it FINDS the card
(boot or insert) and runs that copy only when the owner presses OK or Update, minutes later. take_route()
sets such a staged update aside (/tmp/g80carplay_staged_AppUpgrade) and cp_root.sh puts it back as its first
act, so CarPlay never leaves the owner's Update button with nothing to run (car 2026-12-21: the boot prime
replaced the staged installer and UISM's OK ran nothing, exitCode=1). One use at a time (/tmp lock file).
"""
import errno
import fcntl
import os
import select
import signal
import socket
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
for _p in (os.path.join(HERE, 'lib'), HERE):        # lib/ = in the repository; one folder on the car
    if _p not in sys.path:
        sys.path.insert(0, _p)
import cp_clock  # noqa: E402,F401  (before our other modules: time.time() never jumps)
import cp_proto as P  # noqa: E402

QUIT_WAIT_S = 1.5          # the launcher TERMs us 2 s after "quit"
ENGINE_RESTARTS = 3


def nonblock(fd):
    fl = fcntl.fcntl(fd, fcntl.F_GETFL)
    fcntl.fcntl(fd, fcntl.F_SETFL, fl | os.O_NONBLOCK)


class Lines(object):
    """Line splitter for a non-blocking fd (bounded: a line over 4 KB is dropped)."""

    def __init__(self, fd):
        self.fd = fd
        self.buf = b''
        self.eof = False

    def read(self):
        out = []
        try:
            data = os.read(self.fd, 8192)
        except OSError as e:
            if e.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EINTR):
                return out
            data = b''
        if not data:
            self.eof = True
            return out
        self.buf += data
        while b'\n' in self.buf:
            line, self.buf = self.buf.split(b'\n', 1)
            if len(line) <= 4096:
                out.append(line.decode('utf-8', 'replace'))
        if len(self.buf) > 4096:
            self.buf = b''
        return out


def _cmdlines():
    try:
        pids = [p for p in os.listdir('/proc') if p.isdigit()]
    except OSError:
        return
    for p in pids:
        try:
            yield open('/proc/%s/cmdline' % p, 'rb').read().split(b'\0')
        except Exception:
            continue


def update_running():
    """True while a card update (UISM's /tmp/AppUpgrade) runs: never overwrite it then. Our own uses of
    the route (the engine, the boot prime: 'g80carplay...' arguments) are not an update."""
    for cmd in _cmdlines():
        if any([c.endswith(b'AppUpgrade') for c in cmd[:3]]) and not any([c.startswith(b'g80carplay') for c in cmd]):
            return True
    return False


def prime_running():
    """True while the service's boot prime (cp_root.sh g80carplay-prime, then cp_prime.py) runs."""
    for cmd in _cmdlines():
        if b'g80carplay-prime' in cmd or any([c.endswith(b'cp_prime.py') for c in cmd[:3]]):
            return True
    return False


def run_short(cmd, timeout=5.0):
    try:
        p = subprocess.Popen(cmd, stdin=open(os.devnull), stdout=open(os.devnull, 'w'),
                             stderr=subprocess.STDOUT, close_fds=True)
    except Exception:
        return -1
    end = time.time() + timeout
    while p.poll() is None and time.time() < end:
        time.sleep(0.05)
    if p.poll() is None:
        try:
            p.kill()
        except Exception:
            pass
        return -1
    return p.returncode


ROUTE = '/tmp/AppUpgrade'                          # the factory sudoers' root path (spec 70 section 10 item 7)
ROUTE_KEEP = '/tmp/g80carplay_staged_AppUpgrade'    # a card update UISM staged there; cp_root.sh puts it back
ROUTE_LOCK = '/tmp/g80carplay_route.lock'
ROUTE_MARK = b'# CarPlay app root helper'           # cp_root.sh's second line
_route_fd = [None]


def route_is_ours(path=None):
    """True when the route holds cp_root.sh (ours), False when it is missing or anything else."""
    try:
        f = open(path or ROUTE, 'rb')
        try:
            head = f.read(256)
        finally:
            f.close()
    except (IOError, OSError):
        return False
    return ROUTE_MARK in head


def take_route(root_sh, wait=10.0):
    """Put cp_root.sh at the route for ONE `sudo -n /tmp/AppUpgrade ...`; then call release_route().
    A card update UISM staged there is copied aside first (never overwritten: no copy, no route).
    Returns None, or the reason the route cannot be used now."""
    try:
        fd = os.open(ROUTE_LOCK, os.O_RDWR | os.O_CREAT, 0o666)
    except OSError as e:
        return 'no route lock (%s)' % (e,)
    end = time.time() + wait
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except (IOError, OSError):
            if time.time() >= end:
                os.close(fd)
                return 'the route is busy'
            time.sleep(0.05)
    _route_fd[0] = fd
    if os.path.lexists(ROUTE) and not route_is_ours():
        if not settled(ROUTE):
            release_route(0)
            return 'a card update is being staged right now'
        if run_short(['sudo', '-n', '/bin/cp', '-p', ROUTE, ROUTE_KEEP]) != 0 or not same_file(ROUTE, ROUTE_KEEP):
            release_route(0)
            return 'a card update is waiting in the route'
    if run_short(['sudo', '-n', '/bin/cp', root_sh, ROUTE]) != 0:
        if os.path.exists(ROUTE_KEEP) and not os.path.lexists(ROUTE):
            run_short(['sudo', '-n', '/bin/cp', '-p', ROUTE_KEEP, ROUTE])
        release_route(0)
        return 'the route is not available'
    if not route_is_ours():                        # UISM staged a card in between: run nothing of it
        release_route(0)
        return 'a card update was staged just now'
    return None


def release_route(wait=5.0):
    """After the sudo child started (or did not): wait until cp_root.sh gave the name back (removed, or the
    staged update restored), then unlock. Safe to call when nothing is held."""
    fd = _route_fd[0]
    if fd is None:
        return
    end = time.time() + wait
    while route_is_ours() and time.time() < end:
        time.sleep(0.05)
    _route_fd[0] = None
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def settled(path, still=0.5, wait=5.0):
    """True once the file has not changed in two looks `still` seconds apart, twice in a row: UISM copies a card's update there in pieces,
    and half of one must not be put aside and brought back as the whole."""
    def look():
        try:
            st = os.stat(path)
            return st.st_size, st.st_mtime, st.st_ino
        except OSError:
            return None
    end = time.time() + wait
    last, same = look(), 0
    while time.time() < end:
        time.sleep(still)
        cur = look()
        if cur is None:
            return False
        same = same + 1 if cur == last else 0
        if same == 2:
            return True
        last = cur
    return False


def same_file(a, b):
    try:
        fa, fb = open(a, 'rb'), open(b, 'rb')
        try:
            return fa.read() == fb.read()
        finally:
            fa.close()
            fb.close()
    except (IOError, OSError):
        return False


def shared():
    """What the launcher shares out (spec 30 sections 11, 12), for cp_root.sh's last argument: sudo drops our environment (the
    factory's sudoers: env_reset), so until 1.12.0 the engine in the car never knew and never asked the launcher."""
    return ','.join([w for w, k in (('audio', 'G80_AUDIO'), ('keys', 'G80_KEYS')) if os.environ.get(k) == '1']) or '-'


def engine_command(app_dir, args):
    """(argv, None) to start the engine, or (None, reason shown on the screen). With the sudo route the
    caller calls release_route() right after starting argv (or failing to)."""
    test = os.environ.get('CP_ENGINE_CMD', '')
    if test:
        return test.split() + args, None
    root_sh = os.path.join(app_dir, 'bin', 'cp_root.sh')
    if os.getuid() == 0:                          # already root (a test run as root)
        return ['/bin/bash', root_sh] + args, None
    if update_running():
        return None, 'A card update is running. Try again after it.'
    why = take_route(root_sh)
    if why == 'the route is not available':
        return None, 'This car does not let CarPlay start here.'
    if why:
        return None, 'A card update is waiting. Try again in a moment.'
    return ['sudo', '-n', ROUTE] + args, None


# ------------------------------------------------------------------ the screen (GTK, inside G80_WID)
class Screen(object):
    """CarPlay's own page: title, one big line, a hint and maybe one big button. The engine's viewer
    window (the picture) is created later in the same parent and so lies above this one."""
    BTN_W, BTN_H = 420, 110

    def __init__(self, wid, w, h, on_button, footer='BACK hides CarPlay. MENU to stop it.'):
        import gtk
        self.gtk = gtk
        self.w, self.h = w, h
        self.on_button = on_button
        self.footer = footer
        self.content = ('Starting', '', None)
        win = gtk.Window(gtk.WINDOW_POPUP)
        win.set_default_size(w, h)
        area = gtk.DrawingArea()
        area.set_size_request(w, h)
        area.add_events(gtk.gdk.BUTTON_PRESS_MASK | gtk.gdk.BUTTON_RELEASE_MASK)
        area.connect('expose-event', self.expose)
        area.connect('button-release-event', self.release)
        win.add(area)
        win.realize()
        parent = None
        if wid:
            try:
                parent = gtk.gdk.window_foreign_new(wid)
            except Exception:
                parent = None
        if parent is not None:
            win.window.reparent(parent, 0, 0)
        else:
            win.move(0, 720 - h)
        win.show_all()
        self.win, self.area = win, area

    def set(self, main, hint, button):
        if (main, hint, button) != self.content:
            self.content = (main, hint, button)
            self.area.queue_draw()

    def btn_rect(self):
        return ((self.w - self.BTN_W) // 2, self.h - self.BTN_H - 70, self.BTN_W, self.BTN_H)

    def expose(self, widget, event):
        cr = widget.window.cairo_create()
        cr.set_source_rgb(0.024, 0.063, 0.102)        # #06101a, the Apps background
        cr.paint()
        main, hint, button = self.content

        def centre(text, y, size, rgb, bold):
            cr.select_font_face('Sans', 0, 1 if bold else 0)
            cr.set_font_size(size)
            ext = cr.text_extents(text)
            cr.set_source_rgb(*rgb)
            cr.move_to(max(10, (self.w - ext[2]) / 2.0 - ext[0]), y)
            cr.show_text(text)
        centre('Apple CarPlay', 150, 44, (1, 1, 1), True)
        centre(main, 260, 40, (1, 1, 1), True)
        if hint:
            centre(hint, 330, 30, (0.62, 0.70, 0.78), False)
        if button:
            x, y, w, h = self.btn_rect()
            cr.set_source_rgb(0.247, 0.663, 0.961)    # #3fa9f5 accent
            cr.rectangle(x, y, w, h)
            cr.fill()
            cr.set_source_rgb(1, 1, 1)
            cr.select_font_face('Sans', 0, 1)
            cr.set_font_size(36)
            ext = cr.text_extents(button)
            cr.move_to(x + (w - ext[2]) / 2.0 - ext[0], y + h / 2.0 + 13)
            cr.show_text(button)
        centre(self.footer, self.h - 25, 24, (0.62, 0.70, 0.78), False)
        return True

    def release(self, widget, event):
        if self.content[2]:
            x, y, w, h = self.btn_rect()
            if x <= event.x < x + w and y <= event.y < y + h:
                self.on_button()
        return True

    def pump(self):
        n = 0
        while self.gtk.events_pending() and n < 50:
            self.gtk.main_iteration(False)
            n += 1


class NoScreen(object):
    """Headless (launcher host tests): the same calls, nothing drawn."""

    def __init__(self, *a):
        self.content = ('Starting', '', None)

    def set(self, main, hint, button):
        self.content = (main, hint, button)

    def pump(self):
        pass


# ------------------------------------------------------------------ the app
class App(object):
    def __init__(self):
        self.ch = socket.fromfd(3, socket.AF_UNIX, socket.SOCK_STREAM)
        os.close(3)
        self.ch.setblocking(False)
        self.ch_lines = Lines(self.ch.fileno())
        self.out = b''
        self.app_dir = os.environ.get('G80_APP_DIR') or os.path.dirname(HERE)
        self.data_dir = os.environ.get('G80_DATA_DIR') or os.path.join(self.app_dir, 'data')
        try:
            self.wid = int(os.environ.get('G80_WID', '0'))
        except ValueError:
            self.wid = 0
        self.w, self.h = 1280, 627
        self.screen = None
        self.eng = None
        self.eng_lines = None
        self.eng_starts = 0
        self.eng_wait_look = 0.0
        self.eng_wait_until = None       # a boot prime is using the root route: start the engine after it
        self.word, self.text = 'starting', ''
        self.in_front = True             # the launcher maps us in front after ready
        self.parked = False
        cfg = None
        for p in (os.path.join(self.app_dir, 'data', 'config.txt'), os.path.join(self.data_dir, 'config.txt')):
            try:
                cfg = P.parse_config(open(p).read(), cfg)
            except Exception:
                pass
        self.cfg = cfg or P.parse_config('')
        self.auto = P.AutoFront(self.cfg['AUTO_FG'] == 1)
        self.quit_at = None
        self.title_sent = None
        self.unsaved = {}                # volumes set and not in config.txt yet
        self.save_at = None

    # -- to the launcher
    def send(self, line):
        self.out += (line + '\n').encode('utf-8')
        self.flush()

    def flush(self):
        while self.out:
            try:
                n = self.ch.send(self.out)
            except socket.error as e:
                if e.args and e.args[0] in (errno.EAGAIN, errno.EWOULDBLOCK):
                    return
                self.out = b''
                return
            self.out = self.out[n:]

    def log(self, text):
        self.send('log carplay: %s' % text[:300])

    # -- the engine
    def start_engine(self):
        if not os.environ.get('CP_ENGINE_CMD') and prime_running():
            # the service's boot prime uses the same /tmp/AppUpgrade route (<= 20 s): start right after it,
            # never alongside (the loop keeps answering the launcher meanwhile)
            now = time.time()
            if self.eng_wait_until is None:
                self.eng_wait_until = now + 25
                self.log('engine start waits for the boot prime')
            if now < self.eng_wait_until:
                return
        self.eng_wait_until = None
        args = ['g80carplay', self.app_dir, self.data_dir, str(self.wid), str(self.w), str(self.h), shared()]
        cmd, why = engine_command(self.app_dir, args)
        if cmd is None:
            self.log('engine not started: %s' % why)
            self.show('error', why)
            return
        self.eng_starts += 1
        try:
            self.eng = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=open(os.devnull, 'w'), close_fds=True)
        except Exception as e:
            release_route(0)
            self.log('engine start failed: %r' % (e,))
            self.show('error', 'CarPlay could not start.')
            self.eng = None
            return
        release_route()
        nonblock(self.eng.stdout.fileno())
        self.eng_lines = Lines(self.eng.stdout.fileno())
        self.log('engine pid %d (%s)' % (self.eng.pid, cmd[0]))
        self.to_engine('fg' if self.in_front and not self.parked else 'bg')

    def to_engine(self, line):
        if self.eng is None:
            return
        try:
            self.eng.stdin.write((line + '\n').encode('ascii'))
            self.eng.stdin.flush()
        except Exception:
            pass

    def engine_gone(self):
        self.eng = None
        self.eng_lines = None
        if self.quit_at is None:
            self.log('engine ended by itself')
            self.show('error', 'CarPlay stopped.', button='Start CarPlay')

    # -- state on screen and tile
    def show(self, word, text='', button=None):
        self.word, self.text = word, text
        title, main, hint, btn = P.screen_for(word, text)
        if button is not None:
            btn = button
        if self.screen is not None:
            self.screen.set(main, hint, btn)
        self.send_title()

    def send_title(self):
        t = P.title_line(P.tile_title(self.word, self.parked or not self.in_front))
        if t != self.title_sent:
            self.title_sent = t
            self.send(t)

    def on_button(self):
        if self.eng is None:
            if self.eng_starts < 1 + ENGINE_RESTARTS:
                self.show('connecting', 'Starting')
                self.start_engine()
        else:
            self.to_engine('start')

    # -- protocol
    def on_launcher(self, line):
        m = P.parse_launcher_line(line)
        if m is None:
            return
        c = m[0]
        if c == 'hello':
            self.w, self.h = m[2], m[3]
            if not os.environ.get('G80_HEADLESS'):
                try:
                    # only seen while there is no picture, where BACK hides CarPlay in every JOG mode
                    self.screen = Screen(self.wid, self.w, self.h, self.on_button)
                except Exception as e:
                    self.log('no screen: %r' % (e,))
                    self.screen = NoScreen()
            else:
                self.screen = NoScreen()
            self.send('ready')
            self.send_menu_labels()
            self.show('starting')
            self.start_engine()
        elif c == 'ping':
            self.send('pong %s' % m[1])
        elif c == 'fg':
            self.in_front = True
            self.parked = False
            self.to_engine('fg')
            self.send_title()
        elif c == 'bg':
            self.in_front = False
            self.auto.user_hid()
            self.to_engine('bg')
            self.send_title()
        elif c == 'quit':
            self.begin_quit('launcher')
        elif c == 'key':
            self.on_key(m[1], m[2], m[3])
        elif c == 'menu':
            if m[1] == 'hud-clear':             # MENU > Clear navi arrow (app.json menu_item, launcher 1.5.0)
                self.log('menu: clear navi arrow')
                self.to_engine('hud-clear')
            elif m[1] in P.TOGGLE_BY_ID:
                self.toggle_setting(m[1])
            elif m[1] in P.LEVEL_BY_ID:
                self.set_level(m[1], m[2] if len(m) == 3 else None)
            else:
                self.log('menu: unknown item %s' % m[1])

    def send_menu_labels(self):
        for mid, key, _ in P.MENU_TOGGLES:
            label = P.menu_toggle_label(mid, self.cfg.get(key, 0) == 1)
            if label:
                self.send('menu-label %s %s' % (mid, label))
        for mid, key, _ in P.MENU_LEVELS:
            self.send('menu-label %s %s' % (mid, P.menu_level_label(mid, self.cfg.get(key, 0))))
            self.send('menu-value %s %d' % (mid, self.cfg.get(key, 0)))      # launcher 1.12.0: its adjuster

    def save_config_updates(self, updates):
        path = os.path.join(self.data_dir, 'config.txt')
        try:
            text = open(path).read() if os.path.exists(path) else ''
        except (IOError, OSError):
            text = ''
        new_text = P.update_config_text(text, updates)
        try:
            if not os.path.isdir(self.data_dir):
                os.makedirs(self.data_dir)
            tmp = path + '.tmp'
            f = open(tmp, 'w')
            try:
                f.write(new_text)
                f.flush()
                os.fsync(f.fileno())
            finally:
                f.close()
            os.rename(tmp, path)
            return True
        except (IOError, OSError) as e:
            self.log('config save failed: %r' % (e,))
            return False

    def toggle_setting(self, menu_id):
        mid, key, _ = P.TOGGLE_BY_ID[menu_id]
        new_val = 0 if self.cfg.get(key, 0) == 1 else 1
        self.cfg[key] = new_val
        ok = self.save_config_updates({key: new_val})
        label = P.menu_toggle_label(mid, new_val == 1)
        if label:
            self.send('menu-label %s %s' % (mid, label))
        self.to_engine('set %s %d' % (key, new_val))
        note = P.menu_notice(key, self.cfg)
        if note:
            self.send('notice %s' % note)
        self.log('menu: %s=%d (%s)' % (key, new_val, 'saved' if ok else 'not saved'))

    def set_level(self, menu_id, db=None):
        """A volume: heard at once, saved when the knob is still. db None = an older launcher's tap: the next step."""
        key = P.LEVEL_BY_ID[menu_id][1]
        if db is None:
            db = P.next_level(self.cfg.get(key, 0))
        db = self.cfg[key] = max(P.LEVEL_RANGE[0], min(P.LEVEL_RANGE[1], db))
        self.send('menu-label %s %s' % (menu_id, P.menu_level_label(menu_id, db)))
        self.to_engine('set %s %d' % (key, db))
        self.unsaved[key] = db
        self.save_at = time.time() + P.LEVEL_SAVE_S

    def save_levels(self):
        todo, self.unsaved, self.save_at = self.unsaved, {}, None
        if todo:
            ok = self.save_config_updates(todo)
            self.log('menu: %s (%s)' % (' '.join(['%s=%d' % kv for kv in sorted(todo.items())]), 'saved' if ok else 'not saved'))

    def on_key(self, name, status, n):
        act = P.key_action(name, status, n, self.cfg.get('JOG', 'knob'), live=self.word == 'live')
        if name == 'back' and status == 'press':
            self.send('back-handled')           # within the launcher's 150 ms
        if act is not None and act[0] == 'park':
            self.park()
        elif act is not None and act[0] == 'engine':
            self.to_engine(act[1])

    def park(self):
        self.parked = True
        self.in_front = False
        self.auto.user_hid()
        self.to_engine('bg')                    # the picture goes at once; the launcher's "bg" follows
        self.send('park')
        self.send_title()

    def on_engine(self, line):
        m = P.parse_engine_line(line)
        if m is None:
            return
        if m[0] == 'state':
            if m[1] == 'connecting' and self.word in ('idle', 'ended', 'starting', 'error', 'replug'):
                self.auto.session_started()
            self.show(m[1], m[2])
        elif m[0] == 'video':
            if self.auto.on_video(self.in_front and not self.parked):
                self.log('first picture after a plug-in: asking for the front')
                self.send('want-fg')
        elif m[0] == 'log':
            self.log(m[1])
        elif m[0] == 'bye':
            if self.quit_at is None:
                self.log('engine said bye')

    def begin_quit(self, why):
        if self.quit_at is not None:
            return
        self.quit_at = time.time() + QUIT_WAIT_S
        self.save_levels()
        if self.screen is not None:
            self.show('closing')
        self.to_engine('quit')
        if self.eng is not None:
            try:
                self.eng.stdin.close()          # EOF: the engine tears down even if the line was lost
            except Exception:
                pass

    # -- loop
    def run(self):
        signal.signal(signal.SIGTERM, lambda s, f: self.begin_quit('SIGTERM'))
        signal.signal(signal.SIGPIPE, signal.SIG_IGN)
        while True:
            now = time.time()
            if self.quit_at is not None and now >= self.quit_at:
                break
            if self.save_at is not None and not 0 <= self.save_at - now <= P.LEVEL_SAVE_S:     # also when the clock jumped
                self.save_levels()
            fds = [self.ch.fileno()]
            if self.eng_lines is not None:
                fds.append(self.eng_lines.fd)
            wfds = [self.ch.fileno()] if self.out else []
            try:
                r, w, _ = select.select(fds, wfds, [], 0.05)
            except select.error:
                r, w = [], []
            if w:
                self.flush()
            if self.ch.fileno() in r:
                for line in self.ch_lines.read():
                    self.on_launcher(line)
                if self.ch_lines.eof:            # the launcher is gone
                    self.begin_quit('launcher gone')
                    break
            if self.eng_lines is not None and self.eng_lines.fd in r:
                for line in self.eng_lines.read():
                    self.on_engine(line)
                if self.eng_lines.eof:
                    self.engine_gone()
            if self.eng_wait_until is not None and self.eng is None and now - self.eng_wait_look >= 0.5:
                self.eng_wait_look = now
                self.start_engine()
            if self.screen is not None:
                self.screen.pump()
        self.flush()
        return 0


def main():
    try:
        os.fstat(3)
    except OSError:
        sys.stderr.write('cp_app.py: no launcher socket on fd 3 (start it from the Apps launcher)\n')
        return 2
    return App().run()


if __name__ == '__main__':
    sys.exit(main())
