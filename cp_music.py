# -*- coding: utf-8 -*-
"""CarPlay music through the car's speakers as its Jukebox source, with the song on the cluster, and spoken directions
over whatever else the car plays (spec 80 section 11).

    iPhone --type 100/101 PCM--> lib/cpaudio (decrypt, mix, duck) --aplay--> hw:0,1 --S/PDIF--> amplifier
                 directions over the car's own source (switch "navi")  --aplay--> plughw:0,0, MICOM 0x0112 00
    iPhone --iAP2 0x5001------> Relay --"Title - Artist"--> cp_snd.py (meego) --> MICOM --> cluster, TP 0x4E2
                                Relay --main source 0x61--> cp_snd.py (meego) --> MICOM

The Relay takes the car's source when the phone's music makes sound, and gives it back when the music has been
silent for HOLD_S, when the session ends, or when the driver picks another source (then the phone is paused).
What the factory does is read from its MICOM log (/log_data/log/log.log), never guessed.

Pure parts (host tests drive them with a fake clock): NowPlaying, song_line, Scroller, SourceLog, Relay.
Head unit Python 2.6; also Python 3.
"""
import collections
import os
import re
import sys
import threading
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
for _p in (os.path.join(_HERE, 'lib'), _HERE):      # lib/ = in the repository; one folder on the car
    if _p not in sys.path:
        sys.path.append(_p)
import cp_clock  # noqa: E402,F401  (before our other modules: time.time() never jumps)
import cp_snd  # noqa: E402
import cp_tp  # noqa: E402

OURS = cp_snd.OURS
CAR_LOG = '/log_data/log/log.log'
PLAYER = 'exec aplay -q -D %s -t raw -f S16_LE -r 48000 -c 2 --buffer-time=120000 --period-time=20000'
# the launcher's player for stereo music, if the unit has one: it follows the driver's choice in the car's Surround Sound screen
# (g80-platform specs/30_launcher.md section 14). It reads the same sound and ends the same way.
MUSIC_PLAYER = 'g=/usr_data/g80/launcher/g80-sound; [ -x $g ] && exec $g -D %s; ' + PLAYER
VOICE_DEV = 'plughw:0,0'                # where the car's own prompts play
PCM_48K_STEREO = 0x8000                  # the AirPlay audioFormat bit
# sources that speak over the driver's own for a moment and then hand back (TTS, traffic, VR; 0xFE = mute)
TRANSIENT = (0xD3, 0xD4, 0xE0, 0xE1, 0xE2, 0xE3, 0xE5, 0xFE)
# commands of the car's voice recognition that ask for a source, a station or a song (AppVR's COMMAND_ID_T, AV_MODE_*)
VR_SOURCE = frozenset([100, 105, 108, 109, 110, 111, 112, 113, 114, 117, 118, 122, 123, 124, 125, 126, 127])
CLUSTER_ID = 0x114


# ------------------------------------------------------------------ what is playing (iAP2 0x5001)
def params(data):
    """[(id, bytes)] of an iAP2 parameter block; stops at anything malformed."""
    b, i, out = bytearray(data), 0, []
    while i + 4 <= len(b):
        n = (b[i] << 8) | b[i + 1]
        if n < 4 or i + n > len(b):
            break
        out.append(((b[i + 2] << 8) | b[i + 3], bytes(b[i + 4:i + n])))
        i += n
    return out


def start_body():
    """StartNowPlayingUpdates (0x5000): the attributes wanted, each as an empty parameter. An empty request is
    ignored by iOS. Item: title 1, duration 4, album 6, track number 7, artist 12. Playback: status 0, elapsed 1,
    app 7."""
    def p(pid, body=()):
        n = 4 + len(body)
        return [n >> 8, n & 0xFF, pid >> 8, pid & 0xFF] + list(body)
    item, play = [], []
    for i in (1, 4, 6, 7, 12):
        item += p(i)
    for i in (0, 1, 7):
        play += p(i)
    return p(0, item) + p(1, play)


def _text(raw):
    return bytes(bytearray(raw)).split(b'\x00')[0].decode('utf-8', 'replace')


class NowPlaying(object):
    """The updates are deltas: what is not in a message has not changed."""

    def __init__(self):
        self.title = self.artist = self.album = self.app = u''
        self.status = None               # 0 stopped, 1 playing, 2 paused
        self.track = 0                   # its number on the album, 0 = not known
        self.elapsed = None              # seconds into it at elapsed_at
        self.elapsed_at = 0.0
        self.updates = 0

    def line(self):
        """What the cluster shows: title and artist; a podcast without an artist its show, a video its app."""
        return song_line(self.title or self.app, self.artist or self.album)

    def position(self, now):
        """Whole seconds into the song now, or None. The phone tells it at a change, not every second."""
        if self.elapsed is None:
            return None
        return int(self.elapsed + (max(0.0, now - self.elapsed_at) if self.status == 1 else 0.0))

    def feed(self, plist, now=0.0):
        """plist: [(id, [bytes])] as x6's parser gives it. True when the line changed."""
        self.updates += 1
        old = self.line()
        if self.elapsed is not None:     # a pause stops the clock where it is
            self.elapsed, self.elapsed_at = self.elapsed + (now - self.elapsed_at if self.status == 1 else 0.0), now
        for gid, data in plist:
            for pid, v in params(data):
                if gid == 0 and pid == 1:
                    if _text(v) != self.title:
                        self.track, self.elapsed = 0, None      # another song: its own numbers come with it or later
                    self.title = _text(v)
                elif gid == 0 and pid == 6:
                    self.album = _text(v)
                elif gid == 0 and pid == 12:
                    self.artist = _text(v)
                elif gid == 1 and pid == 0 and v:
                    self.status = bytearray(v)[0]
                elif gid == 1 and pid == 7:
                    self.app = _text(v)
        # after the loop: a message may carry the new title behind the new numbers
        for gid, data in plist:
            for pid, v in params(data):
                n = 0
                for x in bytearray(v):
                    n = (n << 8) | x
                if gid == 0 and pid == 7 and v:
                    self.track = n
                elif gid == 1 and pid == 1 and v:
                    self.elapsed, self.elapsed_at = n / 1000.0, now
        return old != self.line()


def _clean(s):
    """One line the cluster can draw: no control characters, no emoji (surrogates, private use), single spaces."""
    out = []
    for ch in s:
        o = ord(ch)
        if o < 0x20 or 0x7F <= o < 0xA0 or 0x200B <= o <= 0x200F or 0xFE00 <= o <= 0xFE0F:
            ch = u' ' if o < 0x20 else u''
        elif 0xD800 <= o <= 0xF8FF or o > 0xFFFF:
            ch = u''
        out.append(ch)
    return u' '.join(u''.join(out).split())


def song_line(title, artist):
    t, a = _clean(title or u''), _clean(artist or u'')
    return u' \u00b7 '.join([x for x in (t, a) if x])


class Scroller(object):
    """A karaoke machine's line: up to 32 characters stand still; a longer one moves STEP characters every EVERY_S for as long
    as the song is on, its end followed by its start (owner, 2026-12-28). step(now) -> the text to send, or None."""
    WIDTH, EVERY_S, STEP, GAP = 32, 1.0, 3, u'   '

    def __init__(self):
        self.line = None
        self.next_at = None
        self.pos = 0

    def set(self, line, now):
        if line != self.line:
            self.line, self.pos, self.next_at = line, 0, now

    def clear(self):
        self.line = self.next_at = None

    def again(self, now):
        """The display lost it: a line that stands is sent once more, one that moves goes on by itself."""
        if self.line is not None and self.next_at is None:
            self.next_at = now

    def step(self, now):
        if self.next_at is None or now < self.next_at:
            return None
        if len(self.line) <= self.WIDTH:
            self.next_at = None
            return self.line
        loop = self.line + self.GAP
        out = (loop + loop)[self.pos:self.pos + self.WIDTH]
        self.pos = (self.pos + self.STEP) % len(loop)
        self.next_at = now + self.EVERY_S
        return out


def state_frame(op=0x07, track=0, secs=None):
    """The Jukebox's 0x114 for the cluster, as the factory's player sends it (ExternalNotifier). Without a time
    SendClusterData_OpStateOnly: state 7 bits, tuner area 7, preset 1F, track FFFF, time 3F:7F:3F, frequency 0, disc F.
    With one SendClusterData_Progress, once a second: track or FFFF, seconds, minutes, hours, frequency 1FF."""
    if secs is None:
        return bytes(bytearray([op & 0x7F, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xE0, 0x0F]))
    secs = min(max(0, secs), 62 * 3600)
    v = op & 0x7F
    for bits, x in ((3, 0x7), (5, 0x1F), (16, track if 0 < track < 0xFFFF else 0xFFFF), (6, secs % 60),
                    (7, secs % 3600 // 60), (6, secs // 3600), (9, 0x1FF), (4, 0xF)):
        v = (v << bits) | x
    return bytes(bytearray([(v >> (56 - 8 * i)) & 0xFF for i in range(8)]))


class Cluster(object):
    """The Jukebox source on the instrument cluster, for the app that has it: which input plays (0x114), the song's time
    and its line. The cluster shows only the text of the input that 0x114 names, so the state goes out as soon as the
    source is ours, also without a song (car, 2026-12-27: text alone, and the cluster stayed on the old input).

    Another state on the bus is the car's (its radio goes on underneath and writes now and then): ours again after
    REDO_S. Not while the phone app shows a call. put(line): to cp_snd.py. can: CanSocket-like, or what makes one.
    The owner calls tick() about 10 times a second, also when the source is not ours: it keeps the car's last state."""
    OPS = (0x07, 0x0F)                   # Jukebox music, video: another app of ours, never the car's own
    CALL = (0x71, 0x72, 0x74)            # AppBtPhone's table; 0x73 = the call is over (car, 2026-12-23 and -25)
    ENDED = 0x73
    REDO_S, GAP_S, CALL_MAX_S, OPEN_S = 0.5, 0.95, 60.0, 10.0

    def __init__(self, put, can=None, log=None):
        self.put, self.log = put, log or (lambda s: None)
        self.can, self.make = (can, None) if can is None or hasattr(can, 'send') else (None, can)
        self.tried_at = -1e9
        self.scroll = Scroller()
        self.on = self.text_on = False
        self.car = None                  # the car's last state
        self.call_at = None
        self.sent, self.sent_at = None, -1e9
        self.redo_at = None
        self.texts = self.states = 0
        self.told = None

    def show(self, line, now):
        """Our source is on. line: the song, or None while it is not known."""
        if not self.on:
            self.on, self.sent, self.sent_at, self.redo_at = True, None, -1e9, None
            self.scroll.again(now)
        if line:
            self.scroll.set(line, now)

    def again(self, now):
        """The cluster may have forgotten us (the car was off)."""
        self.sent = None
        self.scroll.again(now)

    def off(self, replay=True):
        """Not ours any more. replay: the car's last state goes back; cp_snd.py asks the car's app for a fresh one, too."""
        self.scroll.clear()
        if self.text_on:
            self.text_on = False
            self.put('text %s' % cp_tp.hexs(cp_snd.TP_CLEAR))
        if self.on and self.sent is not None and replay and self.car is not None and self.call_at is None:
            self._send(self.car)
        self.on, self.sent, self.redo_at = False, None, None

    def close(self):
        can, self.can, self.make = self.can, None, None
        if can is not None:
            try:
                can.close()
            except Exception:
                pass

    def _say(self, s):
        if s != self.told:
            self.told = s
            self.log(s)

    def _send(self, data):
        try:
            return self.can is not None and self.can.send(CLUSTER_ID, data)
        except Exception as e:
            self._say('cluster: not sent: %r' % (e,))
            return False

    def _open(self, now):
        if self.can is None and self.make is not None and not 0 <= now - self.tried_at < self.OPEN_S:
            self.tried_at = now
            try:
                self.can = self.make()
            except Exception as e:
                self._say('cluster: no can0 (%r): the text goes out without the state' % (e,))

    def _rx(self, now):
        for _ in range(20):
            try:
                f = self.can.recv() if self.can is not None else None
            except Exception:
                f = None
            if f is None:
                return
            if f[0] != CLUSTER_ID or len(f[1]) != 8:
                continue
            d = bytes(f[1])
            op = bytearray(d)[0] & 0x7F
            if op in self.OPS:
                continue
            if op in self.CALL:
                if self.call_at is None:
                    self.log('cluster: a call')
                self.call_at = now
                continue
            self.call_at = None
            if op != self.ENDED and d != self.car:
                self.car = d
                self.log('factory cluster state %s' % cp_tp.hexs(d))
            if self.on and self.redo_at is None:
                self.redo_at = max(now + self.REDO_S, self.sent_at + 1.0)

    def tick(self, now, track=0, secs=None, quiet=False):
        """quiet: the car talks, or the song is paused: no new time or text, but a lost state is still put right."""
        self._open(now)
        self._rx(now)
        if not self.on:
            return
        if self.call_at is not None:
            if quiet or now - self.call_at < self.CALL_MAX_S:
                return
            self.call_at = None          # we play, so it is over, and its end was missed
            self.redo_at = now
        if self.redo_at is not None:
            if now < self.redo_at:
                return
            self.redo_at = None
            self.again(now)
        if self.can is not None and now - self.sent_at >= self.GAP_S:
            f = state_frame(track=track, secs=secs)
            if self.sent is None or (f != self.sent and not quiet):
                self.sent_at = now
                if self._send(f):
                    if self.sent is None and not self.states:
                        self.log('cluster: Jukebox')
                    self.sent = f
                    self.states += 1
        if quiet:
            return
        t = self.scroll.step(now)
        if t is not None and self.put('text %s' % cp_tp.hexs(cp_snd.tp_line(t))):
            self.text_on = True
            self.texts += 1


# ------------------------------------------------------------------ the factory's MICOM log
class SourceLog(object):
    """New '01 10 SRC MUTE' (main source) and '01 12 CH ON' (mixed channel) lines of the car's log. Our own
    calls are logged by the same process, so they come back here too. ('chose', n, 0): the driver asked the car's voice
    command for a source. The car then sends 01 10 as it also does after a cancelled one; only this line tells (docs/54 §10)."""
    CHOSE = re.compile(br'OnHandleVehicleVRCommand C\[(\d+)\]')
    LINE = re.compile(r'MMus\[\d+\]:.*MW to Micom\(6\) ?: ?01 (10|12) 00 02 ([0-9a-fA-F]{2}) ([0-9a-fA-F]{2})')

    def __init__(self, path=CAR_LOG, back=2 * 1024 * 1024):
        self.path, self.back = path, back
        self.pos = None
        self.ino = None
        self.rest = b''
        self.on = None                   # after start(): the newest source with OURS counted, too

    def _read(self, at):
        f = open(self.path, 'rb')
        try:
            f.seek(at)
            d = f.read(4 * 1024 * 1024)
            self.pos = f.tell()
            return d
        finally:
            f.close()

    def _parse(self, data):
        out = []
        for line in data.split(b'\n'):
            if b'MMus' in line and b' 01 1' in line:
                m = self.LINE.search(line.decode('ascii', 'replace'))
                if m:
                    out.append(('main' if m.group(1) == '10' else 'mix', int(m.group(2), 16), int(m.group(3), 16)))
            elif b'OnHandleVehicleVRCommand C[' in line:
                m = self.CHOSE.search(line)
                if m and int(m.group(1)) in VR_SOURCE:
                    out.append(('chose', int(m.group(1)), 0))
        return out

    def start(self):
        """Look back from the end -> the car's newest real source (src, mute), or None."""
        self.rest, self.on = b'', None
        try:
            st = os.stat(self.path)
            self.ino = st.st_ino
            ev = self._parse(self._read(max(0, st.st_size - self.back)))
        except (IOError, OSError):
            self.pos = None
            return None
        for k, src, mute in reversed(ev):
            if k == 'main' and src not in TRANSIENT and src != 0xFF:
                self.on = self.on or (src, mute)
                if src != OURS:
                    return (src, mute)
        return None

    def poll(self):
        """[(kind, byte, byte)] since the last call."""
        try:
            st = os.stat(self.path)
            if self.pos is None or st.st_ino != self.ino or st.st_size < self.pos:
                self.ino, self.pos, self.rest = st.st_ino, 0, b''     # rotated: from its start
            if st.st_size == self.pos:
                return []
            d = self.rest + self._read(self.pos)
        except (IOError, OSError):
            return []
        cut = d.rfind(b'\n') + 1
        self.rest = d[cut:][-4096:]
        return self._parse(d[:cut])


# ------------------------------------------------------------------ helper processes
class LineProc(object):
    """A helper fed and read by lines. start() may fail: then put() is False and CarPlay goes on without it."""

    def __init__(self, name, cmd, env=None, on_line=None, log=None, errlog=None):
        self.name, self.cmd, self.env = name, cmd, env
        self.on_line = on_line or (lambda s: None)
        self.log = log or (lambda s: None)
        self.errlog = errlog
        self.p = None

    def start(self):
        import subprocess
        try:
            err = open(self.errlog, 'ab') if self.errlog else open(os.devnull, 'wb')
            self.p = subprocess.Popen(self.cmd, env=self.env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                      stderr=err, close_fds=True)
            err.close()
            # the end of its stdin is how it learns that CarPlay is gone: no other child may hold a copy
            # (Python 2.6 children inherit every descriptor)
            import fcntl
            for f in (self.p.stdin, self.p.stdout):
                fcntl.fcntl(f, fcntl.F_SETFD, fcntl.fcntl(f, fcntl.F_GETFD) | fcntl.FD_CLOEXEC)
        except Exception as e:
            self.p = None
            self.log('%s did not start: %r' % (self.name, e))
            return False
        t = threading.Thread(target=self._reader, args=(self.p,))
        t.daemon = True
        t.start()
        return True

    def _reader(self, p):
        try:
            for line in iter(p.stdout.readline, b''):
                self.on_line(line.decode('utf-8', 'replace').strip())
        except Exception as e:
            self.log('%s reader: %r' % (self.name, e))
        self.on_line('gone')

    def alive(self):
        return self.p is not None and self.p.poll() is None

    def put(self, line):
        if not self.alive():
            return False
        try:
            self.p.stdin.write((line + '\n').encode('ascii'))
            self.p.stdin.flush()
            return True
        except Exception:
            return False

    def close(self, wait=4.0):
        p, self.p = self.p, None
        if p is None:
            return
        try:
            p.stdin.close()
        except Exception:
            pass
        end = time.time() + wait
        while p.poll() is None and time.time() < end:
            time.sleep(0.02)
        if p.poll() is None:
            try:
                p.kill()
            except Exception:
                pass


def dump_events(path, events, cap=64 * 1024):
    """This session's events first, then the earlier ones, in one small file."""
    try:
        try:
            f = open(path, 'rb')
            old = f.read(cap)
            f.close()
        except (IOError, OSError):
            old = b''
        new = ('---- %s\n%s\n' % (time.strftime('%Y-%m-%d %H:%M:%S'), '\n'.join(events))).encode('utf-8', 'replace')
        f = open(path + '.new', 'wb')
        f.write((new + old)[:cap].rsplit(b'\n', 1)[0] + b'\n')
        f.close()
        os.rename(path + '.new', path)
    except (IOError, OSError):
        pass


def snd_command(python=None, script=None, address=None):
    """(argv, env) of cp_snd.py: as meego when we are root. None: no session bus."""
    python = python or sys.executable or 'python'
    script = script or os.path.join(os.path.dirname(os.path.abspath(__file__)), 'cp_snd.py')
    addr = address or cp_tp.find_bus_address()
    if not cp_tp.safe_address(addr):
        return None
    if hasattr(os, 'getuid') and os.getuid() == 0:
        return ['su', 'meego', '-c', "DBUS_SESSION_BUS_ADDRESS='%s' exec %s %s serve" % (addr, python, script)], None
    env = dict(os.environ)
    env['DBUS_SESSION_BUS_ADDRESS'] = addr
    return [python, script, 'serve'], env


# ------------------------------------------------------------------ the relay
class Relay(object):
    """snd / audio: LineProc-like (start, put, close, alive). source: SourceLog-like. pause: callable, presses
    Pause on the phone. can: for the Cluster. The owner calls tick() about 10 times a second."""
    CLAIM_S = 0.3                        # after the switch was made, before the first sound
    CLAIM_MAX_S = 5.0                    # no word that it was made: given up
    SEEN_S = 2.0                         # our own source must be in the car's log by then
    AGAIN_S = 0.5                        # refused because somebody speaks: asked again after this
    REASSERT_S = 0.5                     # after VR closed, before the source is taken back
    MIX_CLOSED_S = 1.5
    CHOSE_S = 10.0                       # asked by voice: the source that comes within this is the driver's
    RETRY_S = (1.0, 2.0, 4.0)
    FIGHTS = 6                           # taken back at most so often a minute, then the car wins
    REARM_S = 3.0                        # silence that proves the phone took the pause
    ALERT_S = 3.0                        # after a ringtone the car's own source is back this soon
    SAY_LEAD_S = 0.15                    # the prompt channel is open before the first word (AppVR: 0.2 s)
    SAY_MAX_S = 60.0
    MAP_MAX_S = 90.0                     # the map's voice: its closing line was missed
    KEEP_S = 5.0                         # cp_snd closes the channel 15 s after the last word from here
    SETTLE_S = 0.4                       # title and artist may come in two messages

    def __init__(self, snd, audio, source, pause=None, can=None, log=None, clock=time.time,
                 hold_s=15.0, on=True, navi=False, voice=True, level=0):
        self.snd, self.audio, self.source = snd, audio, source
        self.pause = pause or (lambda: None)
        self.log_out = log or (lambda s: None)
        self.clock = clock
        self.hold_s = self.hold_now = hold_s
        self.on = on
        self.navi = navi                 # directions are heard over the car's own source too
        self.voice = voice               # the menu's switch for CarPlay's own directions; the car's map is not its business
        self.speaking = False            # a direction is being spoken
        self.say = None                  # our prompt over the car's own source: ask, lead, play, end
        self.say_at = self.say_kept = -1e9
        self.say_sent = []               # our own channel lines, still to be seen in the car's log
        self.voice_open = False
        self.lock = threading.RLock()
        self.port_cv = threading.Condition(self.lock)
        self.events = collections.deque(maxlen=400)
        self.t0 = clock()
        self.state = 'idle'              # idle, claim, hold, release, retry
        self.state_at = self.t0
        self.base = None                 # the car's own source (src, mute)
        self.main_at = None              # when cp_snd said that our source is on
        self.asked_at = None             # the 0x0212 question, when the log has no source
        self.watching = False
        self.want = False                # the phone's music makes sound and we do not play it
        self.told = None                 # the last reason not to play, logged once
        self.yielded_at = None           # the driver chose another source; until the phone was quiet
        self.media = False               # a music stream is open
        self.last_sound = None
        self.interrupted = False
        self.seen_ours = True            # our source has been in the car's log since it was taken
        self.again_at = None             # refused because somebody speaks; the wish stays
        self.alert = False               # the stream is a ringtone
        self.map_at = None
        self.chose_at = None             # the driver asked the car's voice command for a source
        self.level = level               # of the directions, dB
        self.mix_open = set()
        self.mix_closed_at = None
        self.reassert_at = None
        self.fights = []
        self.fails = 0
        self.ready_at = None
        self.player = False
        self.ports = {}
        self.np = NowPlaying()
        self.cluster = Cluster(lambda s: self.snd.put(s), can, self.log)
        self.line_at = None              # when the song's new line may go out
        self.stats = {}
        self.stopped = False
        self.siri = False                # Siri is open: the phone has closed its music for it, and will be back
        self.siri_at = -1e9
        self.count = {'claims': 0, 'yields': 0, 'errors': 0, 'says': 0}
        self.note = None                 # shown instead of the song (who is calling)

    def log(self, s):
        self.events.append('%8.2f %s' % (self.clock() - self.t0, s))
        self.log_out('music: %s' % s)

    def go(self, state):
        if state != self.state:
            self.log('%s -> %s' % (self.state, state))
        self.state, self.state_at = state, self.clock()

    # -- from the receiver
    @staticmethod
    def lane(meta):
        """'media' | 'voice' | None (not ours: Siri and calls, 16 kHz, and anything that is not 48 kHz stereo)."""
        if meta.get('audioFormat') != PCM_48K_STEREO or meta.get('input'):
            return None
        if meta.get('type') == 100 and meta.get('audioType') not in ('speechRecognition', 'telephony'):
            return 'media'
        return 'voice' if meta.get('type') == 101 else None

    def open_stream(self, meta, key, timeout=1.0):
        """The phone sets up an audio stream -> the UDP port cpaudio listens on, or None (the receiver drains
        it as before). Called in the RTSP thread."""
        lane = self.lane(meta)
        self.lock.acquire()
        try:
            if lane is None or not (self.on or (self.navi and lane == 'voice')) or self.stopped:
                self.log('stream type %s %s format %s: not played' % (meta.get('type'), meta.get('audioType'),
                                                                     meta.get('audioFormat')))
                return None
            if not self._audio_up():
                return None
            self.ports.pop(lane, None)
            if not self.audio.put('open %s %s' % (lane, cp_tp.hexs(key))):
                return None
            end = time.time() + timeout
            while lane not in self.ports and time.time() < end:
                self.port_cv.wait(0.05)
            port = self.ports.get(lane)
            self.log('%s stream (type %s, %s): port %s' % (lane, meta.get('type'), meta.get('audioType'), port))
            if lane == 'media' and port:
                self.media = True
                self.alert = meta.get('audioType') == 'alert'
                self.hold_now = min(self.hold_s, self.ALERT_S) if self.alert else self.hold_s
                self.last_sound = None
                self.yielded_at = self.told = self.again_at = None
                self.fails = 0
            if lane == 'voice' and port:
                self.voice_open = True
            return port
        finally:
            self.lock.release()

    def _audio_up(self):
        if self.audio.alive():
            return True
        if not self.audio.start():
            return False
        if not self.voice:
            self.audio.put('vmute 1')
        if self.level:
            self.audio.put('level %d' % self.level)
        return True

    def teardown(self, types=None):
        """types: the stream types the phone closed, None = all of them."""
        self.lock.acquire()
        try:
            if types is None or 100 in types:
                self.audio.put('close media')
                self.media = self.want = False
            if types is None or 101 in types:
                self.audio.put('close voice')
                self.voice_open = False
        finally:
            self.lock.release()

    def command(self, plist):
        """The phone's /command: duckAudio before a spoken direction, unduckAudio after it."""
        kind = plist.get('type')
        if kind not in ('duckAudio', 'unduckAudio') or (not self.voice and kind == 'duckAudio'):
            return                               # nothing will be said: the music stays as loud as it is
        p = plist.get('params')
        p = p if isinstance(p, dict) else plist
        try:
            ms = int(p.get('durationMs', 500))
            db = float(p.get('volume', -14.0))
        except (TypeError, ValueError):
            ms, db = 500, -14.0
        ms = max(10, min(5000, ms))
        self.audio.put('duck %d %d' % (int(max(-60.0, min(0.0, db)) * 100), ms) if kind == 'duckAudio'
                       else 'unduck %d' % ms)

    def on_iap2(self, msgid, plist):
        self.lock.acquire()
        try:
            if msgid == 0x5001 and self.np.feed(plist, self.clock()):
                self.line_at = self.clock() + self.SETTLE_S
        finally:
            self.lock.release()

    def set_navi(self, on):
        """The menu's other switch: directions over the car's own source."""
        self.lock.acquire()
        try:
            self.log('directions over the car\'s source switched %s' % ('on' if on else 'off'))
            self.navi = on
            if not on and self.say is not None:
                self._say_stop()
        finally:
            self.lock.release()

    def set_voice(self, on):
        """The menu: CarPlay's spoken directions, over its own music and over the car's source."""
        self.lock.acquire()
        try:
            self.log('CarPlay\'s directions switched %s in the menu' % ('on' if on else 'off'))
            self.voice = on
            if self.audio.alive():
                self.audio.put('vmute %d' % (not on))
            if not on and self.say is not None:
                self._say_stop()
        finally:
            self.lock.release()

    def set_level(self, db):
        """The menu: how loud the directions are, in dB against what the phone sends."""
        self.lock.acquire()
        try:
            self.level = db
            if self.audio.alive():
                self.audio.put('level %d' % db)
        finally:
            self.lock.release()

    def holds(self):
        """Our source is on: SEEK on the wheel is the phone's."""
        return self.state == 'hold' and not self.stopped

    def play(self):
        """The tile in Home > Media was tapped: CarPlay is to be the car's source, whatever was chosen before.
        True when the phone is already playing."""
        self.lock.acquire()
        try:
            self.yielded_at = self.told = None
            sounding = self.media and self.last_sound is not None and self.clock() - self.last_sound < 1.5
            if self.on and self.state == 'idle' and sounding:
                self.want = True
            return bool(sounding)
        finally:
            self.lock.release()

    def let_go(self, why):
        """Another app was chosen: silent, the source back, and Pause on the phone, as after a source of the car."""
        self.lock.acquire()
        try:
            if self.state not in ('claim', 'hold', 'retry'):
                return False
            self.log('let go: %s' % why)
            self.count['yields'] += 1
            self._release()
            self._phone_off(self.clock())
            return True
        finally:
            self.lock.release()

    def _phone_off(self, now):
        """The phone's music is not heard: it waits, too."""
        self.yielded_at = now
        try:
            self.pause()
        except Exception as e:
            self.log('pause: %r' % (e,))

    def show(self, note):
        """A line instead of the song (who is calling), None = the song again."""
        self.lock.acquire()
        try:
            if note != self.note:
                self.note = note
                self.line_at = self.clock()
        finally:
            self.lock.release()

    def set(self, on):
        """The menu's switch. Off gives the source back and clears the song at once; on starts with the next stream."""
        self.lock.acquire()
        try:
            self.log('switched %s' % ('on' if on else 'off'))
            self.on = on
            if not on and self.state in ('claim', 'hold'):
                self._release()
            elif not on:
                self.want = False
        finally:
            self.lock.release()

    def speech(self, on):
        """Siri opens or closes (cp_siri.py): the source is kept meanwhile, whatever the hold time says."""
        self.lock.acquire()
        try:
            self.siri, self.siri_at = on, self.clock()
            if on and self.say is not None:
                self._say_stop()                 # one sound device: the talk comes first
        finally:
            self.lock.release()

    # -- from the helpers
    def on_audio(self, line):
        self.lock.acquire()
        try:
            p = line.split()
            if not p:
                return
            now = self.clock()
            if p[0] == 'st':
                self.stats = dict([kv.split('=', 1) for kv in p[1:] if '=' in kv])
                try:
                    heard = int(self.stats.get('m_heard', '-1'))
                except ValueError:
                    heard = -1
                if heard >= 0:
                    self.last_sound = now - heard / 1000.0
                return
            if p[0] == 'port' and len(p) == 3:
                self.ports[p[1]] = int(p[2])
                self.port_cv.notifyAll() if hasattr(self.port_cv, 'notifyAll') else self.port_cv.notify_all()
                return
            self.log('cpaudio: %s' % line)
            if p == ['audible', 'media']:
                if self.yielded_at is not None and (self.last_sound is None or
                                                    now - self.last_sound < self.REARM_S):
                    self.log('the driver chose another source and the phone was not quiet since: not taken')
                else:
                    self.yielded_at = None
                    self.want = True
                self.last_sound = now
            elif p == ['audible', 'voice']:
                self.speaking = True
            elif p == ['quiet', 'voice']:
                self.speaking = False
                if self.say == 'play':
                    self._say_go('end')
                    self.audio.put('play 0')     # it plays out what it has, then "player end"
                elif self.say is not None and self.say != 'end':
                    self._say_close()
            elif self.say is not None and p[0] == 'player':
                if p[1:2] == ['end']:
                    if self.say != 'end':
                        self.count['errors'] += 1
                        self.speaking = False    # this one is lost; the next may work
                    self._say_close()
            elif p == ['player', 'start']:
                self.player = True
            elif p == ['player', 'ready']:
                self.ready_at = now
            elif p[:2] == ['player', 'end'] or p == ['gone']:
                ran, self.player, self.ready_at = self.player, False, None
                if p == ['gone']:
                    self.speaking = False
                    if self.say is not None:
                        self._say_close()
                # an "end" without a "start" belongs to the player before this one, unless none could be started
                if self.state == 'hold' and not self.stopped and (ran or p[2:] == ['126'] or p == ['gone']):
                    self._player_failed(now)
        finally:
            self.lock.release()

    def on_snd(self, line):
        self.lock.acquire()
        try:
            p = line.split()
            if p[:2] != ['ok', 'text']:
                self.log('cp_snd: %s' % line)
            if p[:3] == ['ok', 'main', '0x%02x' % OURS]:
                self.main_at = self.clock()
            elif p[:1] == ['last'] and self.base is None and len(p) == 2 and p[1] != 'none':
                src = int(p[1], 16)
                if src not in TRANSIENT and src not in (OURS, 0xFF):
                    self.base = (src, 0)
            elif p == ['ok', 'say', '1'] and self.say == 'ask':
                self._say_go('lead')
            elif p[:1] in (['error'], ['refused']):
                self.count['errors'] += 1
                if p[1:2] in (['say'], ['say:']) and self.say in ('ask', 'lead'):
                    self.speaking = False
                    self._say_close()
                if p[1:2] in (['main'], ['main:']) and self.state == 'claim':
                    self.go('idle')              # never play into a source we do not have
                    if p[2:] == ['voice']:       # cp_share: somebody speaks
                        self.want, self.again_at = True, self.clock() + self.AGAIN_S
                        return
                    self.want = False
                    if p[2:] == ['another', 'app', 'plays'] and not self.alert:
                        self._phone_off(self.clock())
            elif p == ['gone'] and not self.stopped:
                self._snd_gone()
        finally:
            self.lock.release()

    def _snd_gone(self):
        """cp_snd died. It cleans up on its way out, but not when it was killed: a new one does it again."""
        ours, say = self.state in ('claim', 'hold'), self.say
        if not ours and say is None:
            return
        up = self.snd.start()
        if say is not None:
            self.speaking = False
            self.snd.put('say mine')
            self._say_close()
            self.audio.put('play 0')
        if ours:
            if up and self.base is not None:
                self.snd.put('now 0x%02x %d' % self.base)
                self.snd.put('again')
            self._player_failed(self.clock())    # the source is taken again in a moment
            if not up:
                self.want = False
                self.go('idle')
            self.audio.put('play 0')

    # -- a direction over the car's own source
    def _say_go(self, state):
        self.say, self.say_at = state, self.clock()

    def _say_close(self):
        if cp_snd.MAP_CH in self.mix_open:
            self.snd.put('say away')             # the same channel: closing it would end the map's sentence
        else:
            if self.say == 'ask' and self.say_sent[-1:] and self.say_sent[-1][0] == 1:
                self.say_sent.pop()              # it was never opened
            else:
                self.say_sent.append((0, self.clock()))
            self.snd.put('say 0')
        self.say = None

    def _say_stop(self):
        """Now, in the middle of a word."""
        if self.say in ('play', 'end'):
            self._say_go('end')
            self.audio.put('play 0')
        else:
            self._say_close()
        self.speaking = False

    def _say_tick(self, now):
        s = self.say
        if s is None:
            if not self.speaking or not self.navi or self.state != 'idle' or self.want or \
                    self.siri or self.mix_open:
                return
            if not self.snd.alive() and not self.snd.start():
                self.speaking = False
                return
            self.count['says'] += 1
            self.say_sent.append((1, now))
            self.say_kept = now
            self._say_go('ask')
            self.snd.put('say 1')
        elif s != 'end' and self.mix_open:
            self._say_stop()                     # the car itself speaks or listens: one voice, and it needs the device
        elif s == 'ask' and now - self.say_at > 3.0:
            self.log('no word that the prompt channel is open')
            self.speaking = False
            self._say_close()
        elif s == 'lead' and now - self.say_at >= self.SAY_LEAD_S:
            self._say_go('play')
            self.audio.put('play 2')
        elif s == 'play' and now - self.say_at > self.SAY_MAX_S:
            self._say_stop()
        elif s == 'end' and now - self.say_at > 2.5:
            self._say_close()
        if self.say in ('lead', 'play') and now - self.say_kept >= self.KEEP_S:
            self.say_kept = now
            self.snd.put('say 1')

    # -- the source
    def _why_not(self, now):
        """None = the source may be taken; '' = wait; else the reason not to."""
        if self.base is None:
            if self.asked_at is None:
                self.asked_at = now
                self.snd.put('query')
                return ''
            return '' if now - self.asked_at < 2.5 else 'the car\'s source is not known'
        if self.base[0] in cp_snd.DISC:
            return 'a disc is the car\'s source'
        return None

    def _claim(self, now):
        why = self._why_not(now)
        if why == '':
            return
        if why is None and not self.snd.alive() and not self.snd.start():
            why = 'no way to switch the source'
        if why is not None:
            if why != self.told:
                self.told = why
                self.log('not taken: %s' % why)
            self.want = False
            return
        self.main_at = self.again_at = None
        self.seen_ours = False
        self.snd.put('base 0x%02x %d' % self.base)
        self.go('claim')
        if not self.snd.put('main 1'):
            self.want = False
            self.go('idle')
            return
        self.count['claims'] += 1
        self.want = self.interrupted = False
        self.reassert_at = None
        self.last_sound = now

    def _release(self):
        self.go('release')
        self._text_off()
        self.audio.put('play 0')
        self.want = False
        self.reassert_at = None

    def _yield(self, now, src, mute):
        """The driver chose a source: it already plays; stop, forget ours, pause the phone."""
        self.log('the driver chose source 0x%02x: let go' % src)
        over_us = self.base is not None and self.base[0] == src      # its app thinks it was on all along: it draws nothing
        self.base = (src, mute)
        self.go('idle')
        self.snd.put('away')
        self.audio.put('play 0')
        self._text_off(replay=False)
        if over_us:
            self.snd.put('paint 0x%02x' % src)
        self.want = self.interrupted = False
        self.reassert_at = self.chose_at = None
        self.count['yields'] += 1
        self._phone_off(now)

    def _player_failed(self, now):
        self._text_off()
        self.snd.put('main 0')
        if self.fails >= len(self.RETRY_S) or not self.audio.alive():
            self.log('the player does not run: given up until the next stream')
            self.want = False
            self.go('idle')
            return
        self.log('the player ended: source given back, again in %.0f s' % self.RETRY_S[self.fails])
        self.fails += 1
        self.go('retry')

    def _car(self, kind, a, b, now):
        """One line of the car's MICOM log."""
        if kind == 'chose':
            self.chose_at = now
            if self.state == 'hold' and self.reassert_at is not None:
                self._yield(now, *self.base)     # the source came first: two programs write this log
            return
        if kind == 'mix':
            if a == cp_snd.SAY_CH:
                own = [x for x in self.say_sent if x[0] == (1 if b else 0)]
                if own:
                    self.say_sent.remove(own[0])
                    return
            if b:
                self.mix_open.add(a)
                if a == cp_snd.MAP_CH:
                    self.map_at = now
            else:
                if a == cp_snd.SAY_CH and a not in self.mix_open and self.say in ('lead', 'play'):
                    self.log('the car closed the channel in our sentence: opened again')
                    self.say_sent.append((1, now))
                    self.snd.put('say again')
                    return
                self.mix_open.discard(a)
                self.mix_closed_at = now
            return
        if a == OURS and not self.seen_ours and self.main_at is not None:        # before that: another app's
            self.seen_ours, self.interrupted = True, False
        if a == OURS or a == 0xFF:
            return
        ours = self.state in ('claim', 'hold')
        if a in TRANSIENT:
            self.interrupted = ours
            return
        if not ours:
            self.chose_at = None                 # this was it
            if self.base is None or self.base[0] != a:
                self.log('the car\'s source is 0x%02x' % a)
                if self.state == 'release':
                    self.snd.put('away')         # chosen while our sound faded out: nothing to give back
                    self.go('idle')
            self.base = (a, b)
            return
        if not self.seen_ours and a not in cp_snd.DISC and (self.main_at is None or now - self.main_at < self.SEEN_S):
            # older than our own: the app before us gave it back. It is what we give back in our turn
            self.base = (a, b)
            self.snd.put('base 0x%02x %d' % self.base)
            return
        over = (self.interrupted or bool(self.mix_open) or
                (self.mix_closed_at is not None and now - self.mix_closed_at < self.MIX_CLOSED_S))
        chosen, self.chose_at = self.chose_at is not None and now - self.chose_at < self.CHOSE_S, None
        if a == self.base[0] and over and not chosen:
            self.fights = [t for t in self.fights if now - t < 60.0]
            if len(self.fights) < self.FIGHTS:
                self.fights.append(now)
                self.interrupted = False
                self.reassert_at = now + self.REASSERT_S
                return
            self.log('the car took its source back %d times in a minute' % self.FIGHTS)
        self._yield(now, a, b)

    # -- the cluster
    def _text_on(self):
        self.cluster.show(_clean(self.note) if self.note else self.np.line(), self.clock())

    def _text_off(self, replay=True):
        self.line_at = None
        self.cluster.off(replay)

    # -- time
    def tick(self):
        self.lock.acquire()
        try:
            if self.stopped:
                return
            now = self.clock()
            active = self.on or self.navi or self.state != 'idle'
            self.say_sent = [x for x in self.say_sent if now - x[1] < 5.0]
            if active and not self.watching:
                got = self.source.start()        # nobody read the log since: look back for the car's source
                if got is not None:
                    self.base = got
                else:
                    self.base = self.asked_at = None
                if not self.snd.alive():
                    self.snd.start()             # its start takes a second or more: before the music needs it
                self.mix_open.clear()
                self.log('the car\'s source: %s' % ('0x%02x' % got[0] if got else 'not in its log'))
            elif active:
                for kind, a, b in self.source.poll():
                    self._car(kind, a, b, now)
            self.watching = active
            if cp_snd.MAP_CH in self.mix_open and now - (self.map_at or 0.0) > self.MAP_MAX_S:
                self.mix_open.discard(cp_snd.MAP_CH)
            s = self.state
            self._say_tick(now)
            if s == 'idle' and self.want and self.on and self.say is None:
                if self.again_at is None:
                    self._claim(now)
                elif self.last_sound is not None and now - self.last_sound > self.REARM_S:
                    self.want, self.again_at = False, None       # the phone is silent by now
                elif now >= self.again_at:
                    self._claim(now)
            elif s == 'claim' and self.main_at is None:
                if now - self.state_at > self.CLAIM_MAX_S:
                    self.log('no word that the source was switched: given up until the next stream')
                    self.want = False
                    self.snd.put('main 0')
                    self.go('idle')
            elif s == 'claim' and now - self.main_at >= self.CLAIM_S:
                self.go('hold')
                self._text_on()
                self.audio.put('play 1')
            elif s == 'retry' and now - self.state_at >= self.RETRY_S[self.fails - 1]:
                self.go('idle')
                self.want = self.on and self.media
            elif s == 'release' and (not self.player or now - self.state_at > 2.0):
                self.snd.put('main 0')
                self.go('idle')
            elif s == 'hold':
                if self.reassert_at is not None and now >= self.reassert_at:
                    self.reassert_at = None
                    self.log('the car is done talking: source taken back')
                    self.snd.put('main 1')
                if self.ready_at is not None and now - self.ready_at > 10.0:
                    self.fails = 0
                if not self.siri and self.last_sound is not None and \
                        now - max(self.last_sound, self.siri_at) > self.hold_now:
                    self.log('no music for %.0f s' % self.hold_now)
                    self._release()
                else:
                    self._song(now)
            self.cluster.tick(now, self.np.track, self.np.position(now), quiet=bool(self.mix_open))
        finally:
            self.lock.release()

    def _song(self, now):
        if self.line_at is not None and now >= self.line_at:
            self.line_at = None
            self._text_on()

    def summary(self):
        return 'music: claims %(claims)d yields %(yields)d texts %(texts)d directions %(says)d ' \
            'errors %(errors)d' % dict(self.count, texts=self.cluster.texts) + \
            ' cluster %d' % self.cluster.states + \
            ' now-playing %d' % self.np.updates

    def stop(self, dump=None):
        """The end of the session: sound off first, then the source back (cp_snd does it at its stdin's end)."""
        self.lock.acquire()
        try:
            if self.stopped:
                return
            if self.state == 'hold':
                self._text_off()
            self.stopped = True
            self.log(self.summary())
            self.log('last stats: %s' % ' '.join(['%s=%s' % kv for kv in sorted(self.stats.items())]))
        finally:
            self.lock.release()
        self.audio.close(3.0)
        self.snd.close(5.0)
        self.cluster.close()
        if dump:
            dump_events(dump, self.events)       # no song names in it


def make(cpaudio, dev='hw:0,1', pause=None, can=None, log=None, hold_s=15.0, outdir=None,
         snd_cmd=None, player=None, source=None, on=True, navi=False, voice_player=None, voice=True, level=0):
    """The relay with its real helpers and a timer thread; None when it cannot work here."""
    log = log or (lambda s: None)
    cmd = snd_cmd or snd_command()
    if cmd is None or not cpaudio or not os.path.exists(cpaudio):
        log('music: off: %s' % ('no session bus address' if cmd is None else 'no cpaudio'))
        return None
    box = []
    snd = LineProc('cp_snd', cmd[0], cmd[1], lambda s: box[0].on_snd(s), log)
    audio = LineProc('cpaudio', [cpaudio, '--player', player or MUSIC_PLAYER % (dev, dev),
                                 '--voice-player', voice_player or PLAYER % VOICE_DEV], None, lambda s: box[0].on_audio(s),
                     log, os.path.join(outdir, 'cpaudio.err') if outdir else None)
    r = Relay(snd, audio, source or SourceLog(), pause, can, log, hold_s=hold_s, on=on, navi=navi, voice=voice, level=level)
    box.append(r)

    def run():
        while not r.stopped:
            try:
                r.tick()
            except Exception as e:
                r.log('tick: %r' % (e,))
            time.sleep(0.1)
    t = threading.Thread(target=run)
    t.daemon = True
    t.start()
    return r
