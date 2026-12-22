# -*- coding: utf-8 -*-
"""The "CarPlay" tile in the car's Home > Media menu, in place of the empty Jukebox's (spec 80 section 13).

    python -B cp_tile.py <ram-dir>          started by cp_service.py (meego, session bus); stdin = its life

Nothing of the car is written. The menu (AppHomeMenu) reads its pictures and its text from files; copies in RAM
are laid over them with `mount --bind` (the factory sudoers let meego run /bin/mount and /bin/umount):

* the text file only for the moment it takes: event 8 (language, the one the car has) makes the menu read it
  again; when /proc/<menu>/maps shows our copy, the overlay goes;
* the three Jukebox pictures while the tile is shown (the menu reads them each time it draws the tile).

Event 900 (which media sources there are) shows and hides the tile: the car's own last message with one byte
changed. A tap reaches us as the menu's event 190 to UISM, which ignores it while the Jukebox is empty.

Everything is taken back when the service says so, when its pipe closes (the service or the launcher died, the
card was pulled), on SIGTERM, when the car's Jukebox has music of its own, and when a card update runs: over an
overlay a package cannot replace its file ("Device or resource busy", emulator 2026-12-22). A reboot leaves nothing.

stdin:  want 0|1        stdout: tap | log <text>
Head unit Python 2.6; the pure parts (Tile, template_from_log, ...) also under Python 3 (host tests).
"""
import os
import re
import struct
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
for _p in (os.path.join(HERE, 'lib'), HERE):        # lib/ = in the repository; one folder on the car
    if _p not in sys.path:
        sys.path.insert(0, _p)
import cp_clock  # noqa: E402,F401  (before our other modules: time.time() never jumps)

LABEL = 'CarPlay'
LABEL_ID = 'STR_HOME_AUDIO_JUKEBOX'
MENU = '/app/bin/AppHomeMenu'
QM_DIR = '/app/share/AppHomeMenu/localization'
ICON_DIR = '/app/share/images/AppHome/2dep'
STATES = ('n', 'f', 'p')                  # normal, focused, pressed
ICONS = tuple(['icon_2dep_juke_audio_%s.png' % s for s in STATES])
# LANGUAGE_T -> the text files this firmware has (the others have none: the tile stays away)
LANGS = {1: 'en', 7: 'en', 2: 'ko', 21: 'fr-na', 22: 'es-na'}
TARGETS = tuple([ICON_DIR + '/' + i for i in ICONS]
                + [QM_DIR + '/DHAVN_AppHomeScreen_%s.qm' % x for x in ('en', 'ko', 'fr-na', 'es-na')])
CAR_LOG = '/log_data/log/log.log'

EV_LANGUAGE, EV_AVP, EV_MEDIA = 8, 190, 900
APP_UISM, APP_MENU = 1, 3
CMD_JUKEBOX = 70                          # eAPP_AVP_AUDIO_MODE_JUKEBOX
DISPLAY_COMMON = 5
MEDIA_LEN = 60                            # 20 header + 40 (the debug source says 36: it lacks Sounds of Nature)
JUKEBOX = 28                              # bJukeboxAudio

AUTOPLAY_S = 1.5      # a tile that appears while Media is open makes the menu "tap" it by itself (within 0.6 s)
TAP_GAP_S = 1.0
RESEND_S = 0.3        # after a message of the car's (it hides the tile), ours again
MAPS_S = 2.0          # the menu has this long to take the text file
LOOK_S = 20.0         # between looks for the car's list of sources in its log
MAX_FAILS = 2


# ------------------------------------------------------------------ pure parts
def media_ok(data):
    """The car's event 900 payload as this firmware sends it."""
    return len(data) == MEDIA_LEN and struct.unpack('<3i', bytes(data[:12]))[1:] == (EV_MEDIA, MEDIA_LEN)


def with_tile(data, on):
    b = bytearray(data)
    b[JUKEBOX] = 1 if on else 0
    return bytes(b)


def lang_payload(lang):
    return struct.pack('<6i', APP_MENU, EV_LANGUAGE, 24, 0, 0, lang)


_CONN = {'bUSB1Connected': 20, 'bUSB2Connected': 21, 'bIPod1Connected': 22, 'bIPod2Connected': 23,
         'bDISCInserted': 24, 'bAUX1Connected': 25}
# menu source number: (audio, video, photo) bytes
_SRC = {1: (28, 29, 30), 15: (31, 32, 33), 16: (34, 35, 36), 17: (37, None, None), 18: (38, None, None),
        9: (41, 42, None), 3: (45, None, None)}
_DISC = {19: 1, 20: 2, 11: 3, 10: 4, 12: 5}               # source number: ucDiscType
_APPS = {'PANDORA1': 46, 'PANDORA2': 47, 'AHA1': 49, 'AHA2': 50}
_RE_SRC = re.compile(r'\[MEDIA\] nSource = (\d+) .*bDeviceConnected = (\d) bVideo = (\d) bPhoto = (\d) bAudio = (\d)')
_RE_CONN = re.compile(r'tMediaEnable\.(\w+) = (\d)')
_RE_APP = re.compile(r':: (PANDORA1|PANDORA2|AHA1|AHA2) = (\d)')


def template_from_log(text, pid):
    """The menu writes each event 900 it gets to the car's log, field by field: the newest one of this menu
    process as a payload, or None when anything needed is missing (then the car's next message is waited for)."""
    lines = [x for x in text.splitlines() if 'AppHomeMenu[%d]' % pid in x]
    ends = [i for i, x in enumerate(lines) if 'm_nConnectedDevice = ' in x]
    if not ends:
        return None
    end = ends[-1]
    start = [i for i in range(end) if '[MEDIA] nSource = 1 ' in lines[i]]
    if not start:
        return None
    d = bytearray(MEDIA_LEN)
    struct.pack_into('<3i', d, 0, 3, EV_MEDIA, MEDIA_LEN)
    seen, apps, nature = set(), set(), False
    for x in lines[start[-1]:end]:
        m = _RE_SRC.search(x)
        if m:
            n, conn, video, photo, audio = [int(v) for v in m.groups()]
            if not conn:
                continue
            if n in _SRC:
                for at, v in zip(_SRC[n], (audio, video, photo)):
                    if at is not None:
                        d[at] = v
                if n == 3:
                    d[27] = 1
            elif n in _DISC:
                struct.pack_into('<i', d, 56, _DISC[n])
            continue
        m = _RE_CONN.search(x)
        if m and m.group(1) in _CONN:
            d[_CONN[m.group(1)]] = int(m.group(2))
            seen.add(m.group(1))
        elif 'bNatureAudio = ' in x:
            d[52] = int(x.split('bNatureAudio = ', 1)[1][:1] == '1')
            nature = True
        else:
            m = _RE_APP.search(x)
            if m:
                d[_APPS[m.group(1)]] = int(m.group(2))
                apps.add(m.group(1))
    if len(seen) != len(_CONN) or not nature:
        return None
    if (d[22] and not ('PANDORA1' in apps and 'AHA1' in apps)) \
            or (d[23] and not ('PANDORA2' in apps and 'AHA2' in apps)):
        return None                       # an iPod whose Pandora / Aha tiles the log does not tell
    return bytes(d)


def mounted_targets(text):
    """Our targets that something is mounted on, from /proc/mounts (the factory mounts nothing there)."""
    return [p for p in [x.split(' ')[1] for x in text.splitlines() if x.count(' ') >= 2] if p in TARGETS]


class Tile(object):
    """What to do when. car: the doing (class Car, or a fake in the host tests)."""

    def __init__(self, car, say, clock=time.time):
        self.car, self.say, self.clock = car, say, clock
        self.want = False
        self.media = None                 # the car's own last event 900
        self.shown = False
        self.dirty = False                # the car sent one since: the tile is hidden
        self.sent_t = 0.0
        self.tap_t = -1e9
        self.label = None                 # (menu pid, language) that has our text
        self.fails = 0
        self.updating = False
        self.look_t = -1e9
        self.note = None

    def tell(self, text):
        if text != self.note:
            self.note = text
            self.say('log ' + text)

    def real(self):
        return self.media is not None and bytearray(self.media)[JUKEBOX] != 0

    def on_media(self, data):
        if not media_ok(data):
            self.tell('the car sent a list of sources of another kind (%d bytes): left alone' % len(data))
            return
        self.media = bytes(data)
        self.dirty = True
        self.car.save(self.media)

    def on_language(self):
        """The car changed the language: the menu has read a factory text file again."""
        self.label = None
        self.dirty = True

    def on_tap(self, now):
        if not self.shown or now - self.sent_t < AUTOPLAY_S or now - self.tap_t < TAP_GAP_S:
            return
        self.tap_t = now
        self.say('tap')

    def step(self, now):
        updating = self.car.updating()
        if updating:
            if self.shown or not self.updating:
                self.clear()
                self.tell('a card update is running: nothing is laid over the car')
            self.updating = True
            return
        self.updating = False
        if self.want and self.media is None:
            if now - self.look_t < LOOK_S:
                return
            self.look_t = now
            self.media = self.car.known_media()
            if self.media is None:
                self.tell('waiting for the car\'s list of media sources')
                return
        if self.real():
            if self.shown or self.label:
                self.clear(hide=False)
            if self.want:
                self.tell('the Jukebox has music of its own: its tile stays')
            return
        go = self.want and self.fails < MAX_FAILS
        if go and not self.shown:
            self.show()
        elif self.shown and not go:
            self.hide()
            self.tell('hidden')
        elif self.shown and self.dirty and now - self.sent_t >= RESEND_S:
            if self.label != self.car.menu():
                self.show()
            else:
                self.send()

    def send(self):
        self.car.event(EV_MEDIA, with_tile(self.media, True))
        self.sent_t, self.dirty = self.clock(), False     # now, not when the step began: laying the text takes a while

    def show(self):
        who = self.car.menu()             # (pid, language)
        if who is None or who[1] not in LANGS:
            self.tell('no menu, or a language without a text file (%r)' % (who,))
            return
        why = None
        self.car.lift()                   # a new menu process while shown
        if self.label != who:
            why = self.car.lay_label(who)
            if why is None:
                self.label = who
        why = why or self.car.lay_icons()
        if why is None and self.car.updating():
            why = 'a card update started'
        if why:
            self.fails += 1
            self.clear()
            self.tell('not shown: %s' % why)
            return
        self.send()
        self.shown = True
        self.tell('shown')

    def hide(self):
        self.car.lift()
        if self.media is not None:
            self.car.event(EV_MEDIA, with_tile(self.media, False))
        self.shown = False

    def clear(self, hide=True):
        """Everything back: the overlays first (a card update may be about to write), then tile and text."""
        self.car.lift()
        if hide and self.shown and self.media is not None:
            self.car.event(EV_MEDIA, with_tile(self.media, False))
        self.shown = False
        if self.label or self.car.label_left():
            self.car.factory_label()
        self.label = None


# ------------------------------------------------------------------ the car
def say(line):
    """To the service. It may be dead already, and the clean-up must go on: never an error."""
    try:
        os.write(1, (line + '\n').encode('ascii', 'replace'))
    except (IOError, OSError):
        pass                              # stdin ends us


def sudo(args):
    """`sudo -n <args>`: None, or what it said. CP_TILE_SUDO: host tests only."""
    pre = os.environ.get('CP_TILE_SUDO')
    try:
        p = subprocess.Popen((pre.split() if pre else ['sudo', '-n']) + args, stdin=open(os.devnull),
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, close_fds=True)
        out = p.communicate()[0]
    except (IOError, OSError) as e:
        return '%s: %r' % (args[0], e)
    if p.returncode == 0:
        return None
    return ' '.join(out.decode('utf-8', 'replace').split())[:160] or '%s: exit %d' % (args[0], p.returncode)


def mounts():
    try:
        return mounted_targets(open(os.environ.get('CP_TILE_MOUNTS') or '/proc/mounts').read())
    except (IOError, OSError):
        return []


def lift(only=None):
    """Take every overlay off our targets (lazy: the menu may still have the text file open). The paths left."""
    for _ in range(4):                    # a target can carry more than one
        there = [p for p in mounts() if only is None or p in only]
        if not there:
            return []
        for p in there:
            sudo(['/bin/umount', '-n', '-l', p])
    return [p for p in mounts() if only is None or p in only]


class Car(object):
    def __init__(self, ram, bus):
        self.ram, self.bus = ram, bus
        self.lang = None                  # (menu pid, language) from an event of this run
        self.n = 0

    # -- the menu
    def menu_pid(self):
        for p in os.listdir('/proc'):
            if p.isdigit():
                try:
                    if open('/proc/%s/cmdline' % p).read().split('\0')[0] == MENU:
                        return int(p)
                except (IOError, OSError):
                    continue
        return None

    def maps(self, pid):
        try:
            return [x.split() for x in open('/proc/%d/maps' % pid).read().splitlines()]
        except (IOError, OSError):
            return []

    def menu(self):
        """(pid, LANGUAGE_T): the last language event, else the text file it has open, else its own -l:<n>."""
        pid = self.menu_pid()
        if pid is None:
            return None
        if self.lang is not None and self.lang[0] == pid:
            return self.lang
        arg = 0
        try:
            for a in open('/proc/%d/cmdline' % pid).read().split('\0'):
                if a.startswith('-l:') and a[3:].isdigit():
                    arg = int(a[3:])
        except (IOError, OSError):
            return None
        for f in self.maps(pid):
            name = os.path.basename(f[-1])
            if len(f) > 5 and name.startswith('DHAVN_AppHomeScreen_') and name.endswith('.qm'):
                tag = name[len('DHAVN_AppHomeScreen_'):-3]
                if LANGS.get(arg) != tag:
                    arg = ([k for k in sorted(LANGS, reverse=True) if LANGS[k] == tag] or [0])[0]
        return (pid, arg)

    def has_file(self, pid, path):
        """The menu has this very file open (its inode; the name is gone once the overlay is)."""
        try:
            st = os.stat(path)
        except OSError:
            return False
        dev = '%02x:%02x' % (os.major(st.st_dev), os.minor(st.st_dev))
        return any([len(f) > 4 and f[4] == str(st.st_ino) and f[3] == dev for f in self.maps(pid)])

    def updating(self):
        import cp_app
        return cp_app.update_running()

    # -- the overlays
    def lay(self, src, dst):
        if dst not in TARGETS or not os.path.isfile(dst) or os.path.islink(dst):
            return 'no such factory file: %s' % dst
        if dst in mounts():
            return 'something is mounted on %s' % dst
        why = sudo(['/bin/mount', '-n', '--bind', src, dst])
        if why is None and dst not in mounts():
            why = 'the overlay did not hold'
        return why

    def lay_icons(self):
        for i in ICONS:
            why = self.lay(os.path.join(self.ram, i), ICON_DIR + '/' + i)
            if why:
                return why
        return None

    def lift(self):
        left = lift()
        if left:
            say('log could not take off: %s' % ' '.join(left))

    def qm(self, who):
        return QM_DIR + '/DHAVN_AppHomeScreen_%s.qm' % LANGS[who[1]]

    def lay_label(self, who):
        """The menu's text file with one text changed (the file it has now: the Apps tile's text stays)."""
        import qm_patch
        dst = self.qm(who)
        # a new file each time, never changed after: the menu keeps it mapped
        self.n += 1
        src = os.path.join(self.ram, 'text_%d_%d.qm' % (os.getpid(), self.n))
        try:
            data = qm_patch.patch(open(dst, 'rb').read(), LABEL_ID, LABEL)
            f = open(src, 'wb')
            f.write(data)
            f.close()
        except (IOError, OSError, qm_patch.QmError) as e:
            return 'text file: %s' % e
        why = self.lay(src, dst)
        if why is None:
            self.event(EV_LANGUAGE, lang_payload(who[1]))
            why = self.wait_file(who[0], src)
        lift([dst])
        return why

    def wait_file(self, pid, path):
        end = time.time() + MAPS_S
        while time.time() < end:
            if self.has_file(pid, path):
                return None
            time.sleep(0.05)
        return 'the menu did not take the text file'

    def label_left(self):
        """A menu that still has the text of an earlier run of ours."""
        who = self.menu()
        return who is not None and who[1] in LANGS and not self.has_file(who[0], self.qm(who))

    def factory_label(self):
        who = self.menu()
        if who is not None and who[1] in LANGS:
            self.event(EV_LANGUAGE, lang_payload(who[1]))
            self.wait_file(who[0], self.qm(who))

    # -- the car's list of sources
    def save(self, media):
        """For the next run of this helper: from the log it could not tell our own messages from the car's."""
        try:
            f = open(os.path.join(self.ram, '..', 'media.new'), 'w')
            f.write('%s %s\n' % (self.menu_pid(), ''.join(['%02x' % b for b in bytearray(media)])))
            f.close()
            os.rename(os.path.join(self.ram, '..', 'media.new'), os.path.join(self.ram, '..', 'media'))
        except (IOError, OSError):
            pass

    def known_media(self):
        pid = self.menu_pid()
        if pid is None:
            return None
        try:
            p, h = open(os.path.join(self.ram, '..', 'media')).read().split()
            data = bytes(bytearray([int(h[i:i + 2], 16) for i in range(0, len(h), 2)]))
            if p == str(pid) and media_ok(data):
                return data
        except (IOError, OSError, ValueError):
            pass
        try:
            f = open(CAR_LOG, 'rb')
            try:
                f.seek(0, 2)
                f.seek(max(0, f.tell() - 4 * 1024 * 1024))
                text = f.read().decode('utf-8', 'replace')
            finally:
                f.close()
        except (IOError, OSError):
            return None
        return template_from_log(text, pid)

    def event(self, eid, data):
        import dbus
        ev = dbus.Struct((dbus.Int32(eid), dbus.Int32(APP_UISM), dbus.Int32(APP_MENU), dbus.Int32(-1),
                          dbus.ByteArray(data)), signature='iiiiay')
        try:
            self.bus.call_async('com.lge.car.afw.app3', '/event', 'com.lge.car.afw.iface', 'ReceiveEvent',
                                '(iiiiay)i', (ev, dbus.Int32(DISPLAY_COMMON)), None, None)
            self.bus.flush()
        except Exception as e:
            say('log event %d not sent: %s' % (eid, str(e)[:80]))


# ------------------------------------------------------------------ the process
def main(argv):
    if len(argv) != 2 or not os.path.isdir(argv[1]):
        sys.stderr.write('usage: cp_tile.py <ram-dir>   (cp_service.py starts it)\n')
        return 2
    import signal
    import dbus
    import dbus.lowlevel
    import gobject
    from dbus.mainloop.glib import DBusGMainLoop
    DBusGMainLoop(set_as_default=True)
    lift()                                # nothing of an earlier run

    bus = dbus.SessionBus()
    bus.set_exit_on_disconnect(False)
    car = Car(argv[1], bus)
    tile = Tile(car, say)
    loop = gobject.MainLoop()
    me = bus.get_unique_name()

    def event(msg):
        a = msg.get_args_list(byte_arrays=True)
        if not a or len(a[0]) < 5:
            return
        eid, src, tgt, cmd, data = int(a[0][0]), int(a[0][1]), int(a[0][2]), int(a[0][3]), str(a[0][4])
        if eid == EV_MEDIA and tgt == APP_MENU:
            tile.on_media(data)
            gobject.timeout_add(int(RESEND_S * 1000) + 20, once)
        elif eid == EV_LANGUAGE and src == APP_UISM and len(data) >= 24:
            pid = car.menu_pid()
            car.lang = (pid, struct.unpack('<i', data[20:24])[0]) if pid else None
            tile.on_language()
        elif eid == EV_AVP and src == APP_MENU and cmd == CMD_JUKEBOX:
            tile.on_tap(time.time())

    def on_message(_bus, msg):
        try:
            if msg.get_sender() != me and msg.get_member() in ('ReceiveEvent', 'BroadcastEvent'):
                event(msg)
        except Exception as e:
            say('log event not read: %r' % (e,))
        # a call to somebody else that we only overhear must never get an answer from us
        if msg.get_type() == dbus.lowlevel.MESSAGE_TYPE_METHOD_CALL:
            return dbus.lowlevel.HANDLER_RESULT_HANDLED
        return dbus.lowlevel.HANDLER_RESULT_NOT_YET_HANDLED

    def tick():
        try:
            tile.step(time.time())
        except Exception as e:
            say('log step failed: %r' % (e,))
            tile.fails = MAX_FAILS
            tile.clear()
        return True

    def once():
        tick()
        return False

    def on_stdin(_fd, cond):
        data = '' if cond & (gobject.IO_ERR | gobject.IO_NVAL) else os.read(0, 4096)
        if not data:
            loop.quit()
            return False
        for line in data.split('\n'):
            if line in ('want 0', 'want 1'):
                tile.want = line.endswith('1')
        tick()
        return True

    bus.add_message_filter(on_message)
    for rule in ("destination='com.lge.car.afw.app3'", "destination='com.lge.car.afw.app1'", "type='signal'"):
        bus.add_match_string(rule + ",interface='com.lge.car.afw.iface'")
    for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(s, lambda *_: loop.quit())
    gobject.io_add_watch(0, gobject.IO_IN | gobject.IO_HUP | gobject.IO_ERR | gobject.IO_NVAL, on_stdin)
    gobject.timeout_add(1000, tick)       # also lets Python see the signals
    try:
        loop.run()
    finally:
        try:
            tile.clear()
        finally:
            lift()
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv))
